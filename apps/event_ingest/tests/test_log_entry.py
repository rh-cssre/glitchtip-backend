import tracemalloc

from django.test import SimpleTestCase
from pydantic import ValidationError

from apps.event_ingest.schema import EventMessage, WebIngestIssueEvent
from apps.event_ingest.utils import transform_parameterized_message


class LogEntryTestCase(SimpleTestCase):
    def test_logentry_params_with_null(self):
        """
        Verify that logentry params can contain null values in both list and dict formats.
        This matches the reported ValidationError.
        """
        data = {
            "event_id": "ff761be5f2734d4ba80240612c806460",
            "timestamp": "2026-01-23T18:36:09.757729Z",
            "logentry": {
                "message": "FTL exception for locale [%s], message '%s', args %r: %s",
                "params": [
                    "en",
                    "template-type-ai-quiz",
                    None,
                    "KeyError('template-type-ai-quiz')",
                ],
            },
        }
        try:
            event = WebIngestIssueEvent(**data)
            self.assertEqual(event.logentry.params[2], None)
        except ValidationError as e:
            self.fail(
                f"WebIngestIssueEvent raised ValidationError with null params: {e}"
            )

    def test_logentry_params_dict_with_null(self):
        data = {"logentry": {"message": "Hello {name}", "params": {"name": None}}}
        event = WebIngestIssueEvent(**data)
        self.assertEqual(event.logentry.params["name"], None)

    def test_logentry_params_list_with_dict(self):
        """Params list containing dict values should be coerced to strings."""
        data = {
            "logentry": {
                "message": "FTL exception for locale [%s], message '%s', args %r: %s",
                "params": [
                    "en",
                    None,
                    {},
                    "FluentJit(...)",
                ],
            },
        }
        event = WebIngestIssueEvent(**data)
        self.assertIsInstance(event.logentry.params[2], str)
        self.assertIsNone(event.logentry.params[1])

    def test_logentry_params_list_with_mixed_types(self):
        """Params with int, float, bool, dict should all coerce to str."""
        data = {
            "logentry": {
                "message": "%s %s %s %s",
                "params": [42, 3.14, True, {"key": "val"}],
            },
        }
        event = WebIngestIssueEvent(**data)
        for p in event.logentry.params:
            self.assertIsInstance(p, str)

    def test_tags_coercion_in_list(self):
        """
        Verify that tags in list format are coerced to strings if they are bools.
        """
        data = {"tags": [["is_test", True], ["version", 1.0]]}
        event = WebIngestIssueEvent(**data)
        # Note: WebIngestIssueEvent has a validator 'prefer_dict' for tags
        self.assertEqual(event.tags["is_test"], "True")
        self.assertEqual(event.tags["version"], "1.0")

    def test_params_fill_the_template(self):
        for message, params, expected in [
            ("%s has %d items, 100%%", ["cart", "3"], "cart has 3 items, 100%"),
            ("%-5s|%05d", ["ab", "42"], "ab   |00042"),
            ("Hi {name} {{x}}", {"name": "Ann"}, "Hi Ann {x}"),
            ("Plain text", {}, "Plain text"),
            ("%s and %s", [None, {"a": 1}], "None and {'a': 1}"),
        ]:
            with self.subTest(message=message):
                entry = EventMessage(message=message, params=params)
                self.assertEqual(entry.formatted, expected)

    def test_mismatched_params_show_the_template(self):
        for message, params in [
            ("%d items", ["many"]),
            ("%s", ["a", "b"]),
            ("%s %s", ["a"]),
            ("100% of", ["a"]),
            ("Hi {name}", {"other": "x"}),
            ("Hi {", {"other": "x"}),
            ("{name.__class__}", {"name": "x"}),
        ]:
            with self.subTest(message=message):
                entry = EventMessage(message=message, params=params)
                self.assertEqual(transform_parameterized_message(entry), message)

    def test_template_cannot_choose_how_much_memory_is_used(self):
        for message, params in [
            ("%50000000d", ["1"]),
            ("%.50000000f", ["1"]),
            ("%*d", ["50000000", "1"]),
            ("{a:>50000000}", {"a": "1"}),
            ("{a}" * 5000, {"a": "x" * 10_000}),
        ]:
            with self.subTest(message=message[:20]):
                tracemalloc.start()
                self.addCleanup(tracemalloc.stop)
                entry = EventMessage(message=message, params=params)
                result = transform_parameterized_message(entry)
                peak = tracemalloc.get_traced_memory()[1]
                self.assertLess(peak, 5_000_000)
                self.assertLessEqual(len(result), max(8192, len(message)))
