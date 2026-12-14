import json
import uuid

from asgiref.sync import sync_to_async
from django.core.cache import cache
from django.tasks import task_backends
from django_vtasks.serialization import deserialize

from apps.issue_events.models import IssueEvent

from .utils import (
    CLIENT_IP,
    AsgiIngestTestMixin,
    EventIngestTestCase,
    flush_rust_ingest_state,
    list_to_envelope,
    pop_rust_ingest_messages,
    run_task_messages,
)

FORGED = "1.1.1.1"
PROXY = "10.0.0.2"


class ClientIpTestCase(AsgiIngestTestMixin, EventIngestTestCase):
    """The event's user IP is the client address ProxyHeaders resolved, the
    same one login throttling uses, on the Python /store/ path and the Rust
    /envelope/ path alike."""

    def setUp(self):
        super().setUp()
        cache.clear()
        flush_rust_ingest_state()
        self.project.scrub_ip_addresses = False
        self.project.save()

    async def _store(self, **kwargs) -> str:
        event_id = uuid.uuid4().hex
        body = json.dumps({"event_id": event_id, "message": "hi"}).encode()
        status, _, _ = await self._post(
            body,
            path=f"/api/{self.project.id}/store/",
            content_type=b"application/json",
            **kwargs,
        )
        self.assertEqual(status, 200)
        await sync_to_async(task_backends["default"].flush_batches)()
        return event_id

    async def _envelope(self, **kwargs) -> str:
        event_id = uuid.uuid4().hex
        envelope = list_to_envelope(
            [{"event_id": event_id}, {"type": "event"}, {"message": "hi"}]
        )
        status, _, _ = await self._post(envelope.encode(), **kwargs)
        self.assertEqual(status, 200)
        await run_task_messages(
            [deserialize(raw) for raw in await pop_rust_ingest_messages()]
        )
        return event_id

    async def test_client_ip(self):
        cases = [
            # (label, peer, headers, stored IP); TRUSTED_PROXIES is the default
            ("direct client", CLIENT_IP, [], CLIENT_IP),
            (
                "direct client forging client-IP headers",
                CLIENT_IP,
                [
                    (b"x-forwarded-for", FORGED.encode()),
                    (b"x-real-ip", FORGED.encode()),
                    (b"cf-connecting-ip", FORGED.encode()),
                ],
                CLIENT_IP,
            ),
            (
                "client forging a hop through a trusted proxy",
                PROXY,
                [(b"x-forwarded-for", f"{FORGED}, {CLIENT_IP}".encode())],
                CLIENT_IP,
            ),
            ("IPv4-mapped peer", f"::ffff:{CLIENT_IP}", [], CLIENT_IP),
            ("private peer", PROXY, [], None),
        ]
        for label, peer, headers, expected in cases:
            for path, post in (("store", self._store), ("envelope", self._envelope)):
                with self.subTest(label, path=path):
                    event_id = await post(extra_headers=headers, client=peer)
                    event = await IssueEvent.objects.aget(event_id=event_id)
                    user = event.data.get("user") or {}
                    self.assertEqual(user.get("ip_address"), expected)
