"""Span-v2 ingest: streamed spans land where transactions do.

Fixtures are real envelopes captured from sentry-python 3.0.2 (Django),
@sentry/node 11.21.0 (express) and, for comparison, sentry-python 2.70.0,
with machine details removed.
"""

import json
import math
import time
from datetime import datetime, timedelta
from pathlib import Path

from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from model_bakery import baker

from apps.event_ingest.process_event import (
    process_span_events,
    process_transaction_events,
)
from apps.event_ingest.schema import (
    InterchangeTransactionEvent,
    SpanIngestTaskMessage,
    SpanV2Payload,
)
from apps.event_ingest.tests.utils import run_async_closing
from apps.performance.models import SpanStaging, TransactionGroup
from apps.projects.models import TransactionEventProjectHourlyStatistic

FIXTURES = Path(__file__).parents[2] / "event_ingest/tests/test_data/spans"


def read_items(name: str) -> list[tuple[dict, dict]]:
    lines = (FIXTURES / name).read_bytes().splitlines()
    return [
        (json.loads(lines[i]), json.loads(lines[i + 1]))
        for i in range(1, len(lines), 2)
    ]


def rebase(spans: list[dict], shift: float) -> list[dict]:
    """Move captured spans to the present, keeping their relative timing."""
    for span in spans:
        span["start_timestamp"] += shift
        if "end_timestamp" in span:
            span["end_timestamp"] += shift
    return spans


def fixture_spans(*names: str) -> list[list[dict]]:
    """Span items of each fixture, shifted together so they stay in order."""
    groups = [
        body["items"]
        for name in names
        for header, body in read_items(name)
        if header["type"] == "span"
    ]
    newest = max(s["start_timestamp"] for g in groups for s in g)
    shift = time.time() - 60 - newest
    return [rebase(g, shift) for g in groups]


@override_settings(GLITCHTIP_ENABLE_DUCKDB="true")
class SpanIngestTestCase(TransactionTestCase):
    def setUp(self):
        self.project = baker.make("projects.Project")
        self.organization = self.project.organization

    def ingest(self, *span_items: list[dict]):
        messages = [
            SpanIngestTaskMessage(
                project_id=self.project.id,
                organization_id=self.organization.id,
                received=timezone.now(),
                spans=SpanV2Payload(items=items).items,
            )
            for items in span_items
        ]
        run_async_closing(process_span_events, messages)

    def groups(self):
        return {
            (g.transaction, g.op, g.method): (g.count, g.error_count)
            for g in TransactionGroup.objects.all()
        }

    def billed(self):
        return sum(
            TransactionEventProjectHourlyStatistic.objects.values_list(
                "count", flat=True
            )
        )

    def test_sdk_envelopes(self):
        """Each segment is one transaction; each child is a staged span."""
        cases = [
            (
                "python3_django_request.envelope",
                {("/items/{item_id}/", "http.server", "GET"): (1, 0)},
                6,
            ),
            (
                "node11_express.envelope",
                {
                    ("GET /users/:id", "http.server", "GET"): (2, 0),
                    ("GET /outbound", "http.server", "GET"): (1, 0),
                    ("GET /boom", "http.server", "GET"): (1, 1),
                },
                15,
            ),
        ]
        for name, groups, children in cases:
            with self.subTest(name):
                TransactionGroup.objects.all().delete()
                SpanStaging.objects.all().delete()
                TransactionEventProjectHourlyStatistic.objects.all().delete()
                (items,) = fixture_spans(name)
                self.ingest(items)

                self.assertEqual(self.groups(), groups)
                self.assertEqual(self.billed(), sum(c for c, _ in groups.values()))
                segments = {s["span_id"]: s["name"] for s in items if s["is_segment"]}
                staged = list(SpanStaging.objects.all())
                self.assertEqual(len(staged), children)
                for row in staged:
                    # In-envelope children take their segment's final name,
                    # not the placeholder some carry from before routing.
                    self.assertEqual(row.transaction_name, segments[row.transaction_id])

    def test_segment_split_across_envelopes(self):
        """A request longer than the SDK's 5 s flush arrives in two envelopes.
        The segment is counted once and every child is kept; children sent
        ahead of their segment keep the name stamped on them, which is the
        framework's placeholder for spans that ended before routing."""
        early, late = fixture_spans(
            "python3_django_slow_children.envelope",
            "python3_django_slow_segment.envelope",
        )
        self.ingest(early)
        self.ingest(late)

        self.assertEqual(self.groups(), {("/slow/", "http.server", "GET"): (1, 0)})
        self.assertEqual(self.billed(), 1)
        self.assertEqual(
            sorted(SpanStaging.objects.values_list("transaction_name", "description")),
            [
                ("/slow/", "early work"),
                ("/slow/", "late work"),
                ("generic WSGI request", "django.db.close_old_connections"),
                ("generic WSGI request", "django.db.reset_queries"),
            ],
        )

    def test_sdk_upgrade_keeps_transaction_group(self):
        """The same Django route from sentry-python 2 (transaction) and 3
        (segment span) lands in one TransactionGroup."""
        ((_, transaction),) = [
            item
            for item in read_items("python2_django_transaction.envelope")
            if item[0]["type"] == "transaction"
        ]
        start = timezone.now() - timedelta(minutes=1)
        duration = datetime.fromisoformat(
            transaction["timestamp"]
        ) - datetime.fromisoformat(transaction["start_timestamp"])
        transaction |= {
            "start_timestamp": start.isoformat(),
            "timestamp": (start + duration).isoformat(),
        }
        run_async_closing(
            process_transaction_events,
            [
                InterchangeTransactionEvent(
                    project_id=self.project.id,
                    organization_id=self.organization.id,
                    received=timezone.now(),
                    payload=transaction,
                )
            ],
        )
        (items,) = fixture_spans("python3_django_request.envelope")
        self.ingest(items)

        self.assertEqual(
            self.groups(), {("/items/{item_id}/", "http.server", "GET"): (2, 0)}
        )
        self.assertEqual(SpanStaging.objects.count(), 12)

    def test_hostile_spans(self):
        """Malformed or extreme spans are dropped or bounded, never fatal."""
        now = time.time()

        def span(**overrides):
            return {
                "span_id": "a" * 16,
                "name": "n",
                "is_segment": False,
                "start_timestamp": now - 1,
                "end_timestamp": now,
                "attributes": {},
            } | overrides

        segment_attrs = {"sentry.op": {"value": "http.server", "type": "string"}}
        cases = [
            # (label, spans, groups, billed, staged)
            ("children without a segment", [span()] * 3, {}, 0, 3),
            (
                "segment with no name or attributes",
                [span(is_segment=True, name="", attributes=None)],
                {("", "", ""): (1, 0)},
                1,
                0,
            ),
            (
                "out of retention and far future",
                [span(start_timestamp=now - 10**9), span(start_timestamp=now + 10**7)],
                {},
                0,
                0,
            ),
            (
                "overflowing timestamp",
                [span(start_timestamp=1e300, end_timestamp=1e300)],
                {},
                0,
                0,
            ),
            ("no end", [span(end_timestamp=None)], {}, 0, 1),
            (
                "end before start, end at the float limit",
                [
                    span(end_timestamp=now - 5),
                    span(span_id="b" * 16, end_timestamp=1e308),
                    span(
                        is_segment=True, end_timestamp=1e308, attributes=segment_attrs
                    ),
                ],
                {("n", "http.server", ""): (1, 0)},
                1,
                2,
            ),
            (
                "huge name",
                [
                    span(
                        is_segment=True,
                        name="x\x00" * 50_000,
                        attributes=segment_attrs,
                    ),
                    span(name="y" * 100_000),
                ],
                {("x" * 512, "http.server", ""): (1, 0)},
                1,
                1,
            ),
            (
                # One value Postgres rejects would fail every message in the
                # worker batch, other tenants' included.
                "values a varchar or text column rejects",
                [
                    span(
                        is_segment=True,
                        attributes={
                            "sentry.op": {"value": "o" * 300, "type": "string"},
                            "http.request.method": {"value": "m" * 300},
                            "sentry.release": {"value": "r\x00" * 300},
                            "sentry.environment": {"value": "e\x00"},
                        },
                    ),
                    span(
                        span_id="a\x00b",
                        attributes={"sentry.segment.id": {"value": "c\x00d"}},
                    ),
                ],
                {("n", "o" * 255, "m" * 255): (1, 0)},
                1,
                1,
            ),
        ]
        for label, spans, groups, billed, staged in cases:
            with self.subTest(label):
                TransactionGroup.objects.all().delete()
                SpanStaging.objects.all().delete()
                TransactionEventProjectHourlyStatistic.objects.all().delete()
                self.ingest(spans)
                self.assertEqual(self.groups(), groups)
                self.assertEqual(self.billed(), billed)
                self.assertEqual(SpanStaging.objects.count(), staged)
                for group in TransactionGroup.objects.all():
                    self.assertLess(group.avg_duration, math.inf)
                for row in SpanStaging.objects.all():
                    self.assertLessEqual(len(row.description), 500)
                    self.assertTrue(0 <= row.duration < math.inf, row.duration)
