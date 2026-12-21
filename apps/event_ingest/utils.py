import hashlib
import math
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from .schema import EventMessage

if TYPE_CHECKING:
    from apps.issue_events.models import IssueEventType


def default_hash_input(title: str, culprit: str, type: "IssueEventType") -> str:
    return title + culprit + str(type)


def generate_hash(
    title: str, culprit: str, type: "IssueEventType", extra: list[str] | None = None
) -> str:
    """Generate insecure hash used for grouping issues"""
    if extra:
        hash_input = "".join(
            [
                default_hash_input(title, culprit, type)
                if part == "{{ default }}"
                else (part or "")
                for part in extra
            ]
        )
    else:
        hash_input = default_hash_input(title, culprit, type)
    return hashlib.md5(hash_input.encode()).hexdigest()


def transform_parameterized_message(message: str | EventMessage) -> str:
    """
    Accept str or Event Message interface
    Returns formatted string with interpolation

    Both examples would return "Hello there":
    {
        "message": "Hello %s",
        "params": ["there"]
    }
    {
        "message": "Hello {foo}",
        "params": {"foo": "there"}
    }
    """
    if isinstance(message, str):
        return message
    if not message.formatted and message.message:
        params = message.params
        # Formatting is best-effort: some SDKs ship mismatched templates
        # (e.g. %d with a string param) which would otherwise crash the
        # whole ingest batch. Fall back to the raw template on failure.
        try:
            if isinstance(params, list) and params:
                return message.message % tuple(params)
            elif isinstance(params, dict):
                return message.message.format(**params)
        except (TypeError, ValueError, KeyError, IndexError):
            pass
        return message.message
    return message.formatted


Replacable = str | dict | list
KNOWN_BADS = ["\u0000"]


def _clean_string(s: str) -> str:
    for char in KNOWN_BADS:
        s = s.replace(char, "")
    return s


def remove_bad_chars(obj: Replacable) -> Replacable:
    """Remove charachers which postgresql cannot store"""

    if isinstance(obj, dict):
        return {
            _clean_string(key): remove_bad_chars(value) for key, value in obj.items()
        }
    elif isinstance(obj, (list, tuple)):
        return [remove_bad_chars(item) for item in obj]
    elif isinstance(obj, str):
        return _clean_string(obj)
    else:
        return obj


def serialize_for_vtasks(obj: Any) -> Any:
    """
    Serialize objects to JSON-compatible types for vtasks.

    Converts datetime objects to ISO format strings and UUID objects to hex strings.
    This is needed because vtasks' normalize_json doesn't handle these types.
    NaN and infinity become None: vtasks refuses them, and they reach here from
    OTLP protobuf doubles and from SDK-captured values.
    """
    # Runs over every ingested event: exact types first, since nearly every
    # value is a str, int, dict or list.
    kind = type(obj)
    if kind is str or kind is int or kind is bool or obj is None:
        return obj
    if kind is dict:
        return {key: serialize_for_vtasks(value) for key, value in obj.items()}
    if kind is list or kind is tuple:
        return [serialize_for_vtasks(item) for item in obj]
    if kind is float:
        return obj if math.isfinite(obj) else None
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return obj.hex
    if isinstance(obj, dict):
        return {key: serialize_for_vtasks(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [serialize_for_vtasks(item) for item in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj
