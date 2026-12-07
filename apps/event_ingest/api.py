import ipaddress
from dataclasses import asdict

from anonymizeip import anonymize_ip
from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import ValidationError

from apps.event_ingest.interfaces import IngestTaskMessage
from apps.issue_events.constants import IssueEventType
from glitchtip.partition_manager import UUID7Helper

from .authentication import EventAuthHttpRequest, event_auth
from .pii_scrubber import resolve_scrubber
from .schema import (
    CSPIssueEventSchema,
    EventIngestSchema,
    EventUser,
    SecuritySchema,
)
from .tasks import ingest_event
from .utils import serialize_for_vtasks

router = Router(auth=event_auth)


class EventIngestOut(Schema):
    event_id: str


def get_ip_address(request: EventAuthHttpRequest) -> str | None:
    """
    The client's IP address for event data, anonymized when the project
    scrubs IPs, or None when it isn't a public address. Anonymizing here
    keeps the full address out of redis and postgres.

    REMOTE_ADDR is the address ``glitchtip.proxy_headers.ProxyHeaders``
    resolved, which reads X-Forwarded-For only from TRUSTED_PROXIES. Other
    client-IP headers are not read because any client can set them. The Rust
    /envelope/ path reads the same address, so both paths agree.
    """
    try:
        ip = ipaddress.ip_address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return None
    # A dual-stack listener reports IPv4 peers as ::ffff:a.b.c.d
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if not ip.is_global:
        return None
    if request.auth.should_scrub_ip_addresses:
        return anonymize_ip(str(ip))
    return str(ip)


@router.post("/{project_id}/store/", response=EventIngestOut)
async def event_store(
    request: EventAuthHttpRequest,
    payload: EventIngestSchema,
    project_id: int,
):
    """
    Event store is the original event ingest API from OSS Sentry but is used less often
    Unlike Envelope, it accepts only one Issue event.
    """
    if await cache.aadd("uuid" + payload.event_id.hex, True) is False:
        raise ValidationError([{"message": "Duplicate event id"}])

    if client_ip := get_ip_address(request):
        if payload.user:
            payload.user.ip_address = client_ip
        else:
            payload.user = EventUser(ip_address=client_ip)

    issue_type = IssueEventType.ERROR if payload.exception else IssueEventType.DEFAULT
    scrubber = resolve_scrubber(
        request.auth.scrub_config, settings.GLITCHTIP_PII_SCRUB_DEFAULT
    )
    primary_id = UUID7Helper.from_datetime()
    issue_event = IngestTaskMessage(
        project_id=project_id,
        organization_id=request.auth.organization_id,
        payload=scrubber.scrub_event(payload.dict() | {"type": issue_type}),
        received=timezone.now(),
        update_first_event=request.auth.first_event is None,
        uuid=primary_id.hex,
    )
    await ingest_event.aenqueue(serialize_for_vtasks(asdict(issue_event)))
    return {"event_id": payload.event_id.hex}


@router.post("/{project_id}/security/")
async def event_security(
    request: EventAuthHttpRequest,
    payload: SecuritySchema,
    project_id: int,
):
    """
    Accept Security (and someday other) issue events.
    Reformats event to make CSP browser format match more standard
    event format.
    """
    event = CSPIssueEventSchema(csp=payload.csp_report.dict(by_alias=True))
    if client_ip := get_ip_address(request):
        if event.user:
            event.user.ip_address = client_ip
        else:
            event.user = EventUser(ip_address=client_ip)
    scrubber = resolve_scrubber(
        request.auth.scrub_config, settings.GLITCHTIP_PII_SCRUB_DEFAULT
    )
    primary_id = UUID7Helper.from_datetime()
    issue_event = IngestTaskMessage(
        project_id=project_id,
        organization_id=request.auth.organization_id,
        payload=scrubber.scrub_event(event.dict(by_alias=True)),
        received=timezone.now(),
        update_first_event=request.auth.first_event is None,
        uuid=primary_id.hex,
    )
    await ingest_event.aenqueue(serialize_for_vtasks(asdict(issue_event)))
    return HttpResponse(status=201)
