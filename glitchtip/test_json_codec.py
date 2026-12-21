from django.test import SimpleTestCase

from glitchtip import json_codec


class JsonCodecTests(SimpleTestCase):
    def test_dumps_writes_non_finite_floats_as_null(self):
        # OTLP double attributes can be NaN or infinite; jsonb refuses those, and
        # failing the dump would drop the whole log batch.
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(value=value):
                self.assertEqual(
                    json_codec.dumps({"a": [value, 1.5], "b": (value,)}),
                    b'{"a":[null,1.5],"b":[null]}',
                )

    def test_loads(self):
        for data in (
            b'{"a":1}',
            bytearray(b'{"a":1}'),
            memoryview(b'{"a":1}'),
            '{"a":1}',
        ):
            with self.subTest(type=type(data).__name__):
                self.assertEqual(json_codec.loads(data), {"a": 1})
        for data in (
            b'{"a":NaN}',
            b'{"a":Infinity}',
            b'{"a":[1e400]}',
            b"[-1" + b"0" * 400 + b".5]",
            b"{bad",
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                json_codec.loads(data)
        # In range, or inside a string: accepted as before.
        self.assertEqual(
            json_codec.loads(b'{"a":1e300,"id":"4e512"}'), {"a": 1e300, "id": "4e512"}
        )
