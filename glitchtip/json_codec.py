"""Fast JSON for request bodies, ingest and log storage (jiter).

``loads`` and ``dumps`` keep the behaviour the call sites had with orjson:
``loads`` takes any bytes-like object or ``str`` and refuses ``NaN``/``Infinity``,
which are not JSON and which Postgres jsonb rejects; ``dumps`` writes a
non-finite float as ``null`` rather than failing, because floats from
protobuf (OTLP attributes) can be non-finite and one should not drop a log.
Both raise ``ValueError`` on bad input.
"""

import math

import jiter


def loads(data):
    if isinstance(data, str):
        data = data.encode()
    elif not isinstance(data, bytes):
        data = bytes(data)
    return jiter.from_json(data, allow_inf_nan=False)


def _finite(obj):
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {key: _finite(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(value) for value in obj]
    return obj


def dumps(obj) -> bytes:
    try:
        return jiter.to_json(obj, allow_inf_nan=False)
    except ValueError:
        # Rare: only a non-finite float gets here, so pay for the walk only then.
        return jiter.to_json(_finite(obj), allow_inf_nan=False)
