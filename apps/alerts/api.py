from django.db.models import Exists, QuerySet
from django.http import Http404, HttpResponse
from django.shortcuts import aget_object_or_404
from ninja import Router, Status

from apps.organizations_ext.constants import ROLES
from apps.projects.models import Project
from glitchtip.api.permissions import (
    OrgScope,
    OrgScopedHttpRequest,
    org_scoped,
    org_scoped_list,
)

from .constants import RecipientType
from .models import AlertRecipient, ProjectAlert
from .schema import ProjectAlertIn, ProjectAlertSchema, TestAlertResultSchema
from .webhooks import send_test_notification

router = Router()

RECIPIENT_CONFIG_KEYS = {"bot_email", "api_key", "channel", "topic"}


def _prepare_recipient_data(recipient: dict) -> dict:
    """Move Zulip-specific flat fields into a config dict for storage."""
    config_data = {}
    cleaned = {}
    for key, value in recipient.items():
        if key in RECIPIENT_CONFIG_KEYS:
            config_data[key] = value
        else:
            cleaned[key] = value
    if config_data:
        cleaned["config"] = config_data
    return cleaned


RECIPIENT_SECRET_SCOPES = frozenset({"project:write", "project:admin"})


def _can_see_recipient_secrets(request: OrgScopedHttpRequest) -> Exists | None:
    """Whether the caller could edit these alerts, as a gate on the list query.

    The list route admits project:read, so the caller's role is unknown here.
    Same rule as the write routes: a role holding a write scope, capped by
    the token's scopes. None when the token alone rules it out.
    """
    required = RECIPIENT_SECRET_SCOPES
    if request.auth.auth_type == "token":
        required = required & set(request.auth.data.get_scopes())
        if not required:
            return None
    roles = tuple(i for i, r in enumerate(ROLES) if required & r["scopes"])
    scope = request.org_scope
    return OrgScope(scope.user_id, scope.org_id, required, roles).gate()


def get_project_alert_queryset(user_id: int, organization_slug: str, project_slug: str):
    return ProjectAlert.objects.filter(
        project__organization__users=user_id,
        project__organization__slug=organization_slug,
        project__slug=project_slug,
    ).prefetch_related("alertrecipient_set")


@router.get(
    "projects/{slug:organization_id_or_slug}/{slug:project_slug}/alerts/",
    response=list[ProjectAlertSchema],
    by_alias=True,
)
@org_scoped_list(["project:read", "project:write", "project:admin"], ProjectAlert)
async def list_project_alerts(
    request: OrgScopedHttpRequest,
    response: HttpResponse,
    organization_id_or_slug: str,
    project_slug: str,
):
    # The slug alone is not unique across orgs; the gate scopes this to the org.
    qs = ProjectAlert.objects.filter(project__slug=project_slug).prefetch_related(
        "alertrecipient_set"
    )
    if can_see_secrets := _can_see_recipient_secrets(request):
        qs = qs.annotate(show_recipient_secrets=can_see_secrets)
    return qs


@router.post(
    "projects/{slug:organization_id_or_slug}/{slug:project_slug}/alerts/",
    response={201: ProjectAlertSchema},
    by_alias=True,
)
@org_scoped(["project:write", "project:admin"], Project)
async def create_project_alert(
    request: OrgScopedHttpRequest,
    qs: QuerySet[Project],
    organization_id_or_slug: str,
    project_slug: str,
    payload: ProjectAlertIn,
):
    project = await aget_object_or_404(qs, slug=project_slug)
    data = payload.dict(exclude_unset=True)
    recipients = data.pop("alert_recipients", [])
    project_alert = await project.projectalert_set.acreate(**data)
    await AlertRecipient.objects.abulk_create(
        [
            AlertRecipient(alert=project_alert, **_prepare_recipient_data(recipient))
            for recipient in recipients
        ]
    )
    project_alert = await ProjectAlert.objects.prefetch_related(
        "alertrecipient_set"
    ).aget(id=project_alert.id)
    project_alert.show_recipient_secrets = True  # write scope checked above
    return project_alert


@router.put(
    "projects/{slug:organization_id_or_slug}/{slug:project_slug}/alerts/{alert_id}/",
    response=ProjectAlertSchema,
    by_alias=True,
)
@org_scoped(["project:write", "project:admin"], ProjectAlert)
async def update_project_alert(
    request: OrgScopedHttpRequest,
    qs: QuerySet[ProjectAlert],
    organization_id_or_slug: str,
    project_slug: str,
    alert_id: int,
    payload: ProjectAlertIn,
):
    qs = qs.filter(project__slug=project_slug).prefetch_related("alertrecipient_set")
    alert = await aget_object_or_404(qs, id=alert_id)

    data = payload.dict(exclude_unset=True)
    alert_recipients = data.pop("alert_recipients", [])
    for attr, value in data.items():
        setattr(alert, attr, value)
    await alert.asave()

    # Create/Delete recipients as needed
    delete_recipient_ids = set(
        {id async for id in alert.alertrecipient_set.values_list("id", flat=True)}
    )
    for recipient in alert_recipients:
        prepared = _prepare_recipient_data(recipient)
        lookup = {
            "alert": alert,
            "recipient_type": prepared.pop("recipient_type"),
            "url": prepared.pop("url", ""),
        }
        new_recipient, created = await AlertRecipient.objects.aupdate_or_create(
            **lookup, defaults=prepared
        )
        if not created:
            delete_recipient_ids.discard(new_recipient.pk)
    if delete_recipient_ids:
        await alert.alertrecipient_set.filter(pk__in=delete_recipient_ids).adelete()

    alert = await qs.aget(id=alert.id)
    alert.show_recipient_secrets = True  # write scope checked above
    return alert


@router.delete(
    "projects/{slug:organization_id_or_slug}/{slug:project_slug}/alerts/{alert_id}/",
    response={204: None},
)
@org_scoped(["project:admin"], ProjectAlert)
async def delete_project_alert(
    request: OrgScopedHttpRequest,
    qs: QuerySet[ProjectAlert],
    organization_id_or_slug: str,
    project_slug: str,
    alert_id: int,
):
    result, _ = await qs.filter(project__slug=project_slug, id=alert_id).adelete()
    if result:
        return Status(204, None)
    raise Http404


@router.post(
    "projects/{slug:organization_id_or_slug}/{slug:project_slug}/alerts/{alert_id}/test/",
    response=list[TestAlertResultSchema],
    by_alias=True,
)
@org_scoped(["project:write", "project:admin"], ProjectAlert)
async def test_project_alert(
    request: OrgScopedHttpRequest,
    qs: QuerySet[ProjectAlert],
    organization_id_or_slug: str,
    project_slug: str,
    alert_id: int,
    recipient_id: int | None = None,
):
    alert = await aget_object_or_404(
        qs.filter(project__slug=project_slug).select_related("project__organization"),
        id=alert_id,
    )
    recipients = alert.alertrecipient_set.all()
    if recipient_id is not None:
        recipients = recipients.filter(id=recipient_id)
    results = []
    async for recipient in recipients:
        if recipient.recipient_type == RecipientType.EMAIL:
            results.append(
                {"recipient_type": "email", "status": "skipped", "message": None}
            )
            continue
        try:
            await send_test_notification(
                recipient.url,
                recipient.recipient_type,
                alert.project,
                tags_to_add=recipient.tags_to_add,
                config=recipient.config,
            )
            results.append(
                {
                    "recipient_type": recipient.recipient_type,
                    "status": "sent",
                    "message": None,
                }
            )
        except Exception as e:
            results.append(
                {
                    "recipient_type": recipient.recipient_type,
                    "status": "error",
                    "message": str(e),
                }
            )
    return results
