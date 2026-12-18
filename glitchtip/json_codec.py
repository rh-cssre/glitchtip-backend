"""Fast JSON for request bodies, ingest and log storage (jiter).

``loads`` and ``dumps`` keep the behaviour the call sites had with orjson:
``loads`` takes any bytes-like object or ``str`` and refuses non-finite
numbers, the ``NaN``/``Infinity`` literals and numbers too large for a float
alike, since Postgres jsonb rejects them later; ``dumps`` writes a non-finite
float as ``null`` rather than failing, because floats from protobuf (OTLP
attributes) can be non-finite and one should not drop a log. Both raise
``ValueError`` on bad input.
"""

import math
import re

import jiter

# jiter refuses the NaN/Infinity literals but reads an overflowing number such
# as 1e400 as infinity. Only text that could hold one pays for a search of the
# parsed result; a match inside a string costs that search and nothing else.
_MAYBE_OVERFLOW = re.compile(rb"[0-9][eE]\+?0*[1-9][0-9]{2}|[0-9]{309}")


def _has_non_finite(obj) -> bool:
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, dict):
        return any(_has_non_finite(value) for value in obj.values())
    if isinstance(obj, list):
        return any(_has_non_finite(value) for value in obj)
    return False


def loads(data):
    if isinstance(data, str):
        data = data.encode()
    elif not isinstance(data, bytes):
        data = bytes(data)
    result = jiter.from_json(data, allow_inf_nan=False)
    if _MAYBE_OVERFLOW.search(data) and _has_non_finite(result):
        raise ValueError("number out of range")
    return result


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
    except UnicodeError:
        raise
    except ValueError:
        # A non-finite float is the only other ValueError; walk only then.
        return jiter.to_json(_finite(obj), allow_inf_nan=False)
