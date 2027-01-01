"""CANS v0.1 wire values, envelope validation and deterministic encoding."""
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, NoReturn

from . import WIRE_VERSION
from .errors import CansError, malformed

MAX_INTEGER = 2**53 - 1
ID_PATTERN = r"[A-Za-z0-9._:-]{1,128}"
UTC_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z"
KINDS = ("fyi", "ask", "reply", "proposal", "decision")
REVIEWS = ("none", "need", "ref")
DEFAULTS = {"re": None, "k": "fyi", "rv": "none", "ctx": "", "refs": [], "art": [], "ev": []}
FIELDS = {"v", "f", "t", "id", "ts", "th", "body"} | DEFAULTS.keys()


def integer(value: Any, minimum: int = 0, maximum: int = MAX_INTEGER) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise malformed("Expected integer in range")
    return value


@dataclass(frozen=True)
class Limits:
    body_bytes: int = 65536
    context_bytes: int = 512
    envelope_bytes: int = 131072
    reference_count: int = 16
    reference_bytes: int = 1024
    depth: int = 64
    sends_per_minute: int = 60
    defer_days: int = 30
    receive_limit: int = 50

    def __post_init__(self) -> None:
        for value in asdict(self).values():
            integer(value)
        integer(self.receive_limit, 1, 50)
        integer(self.context_bytes, 0, 512)
        integer(self.envelope_bytes, 1, 131072)
        integer(self.reference_count, 0, 16)
        integer(self.reference_bytes, 0, 1024)


# Local policy may tighten after delivery. History keeps the wire bounds.
WIRE_LIMITS = Limits(body_bytes=131072)


def _reject(value: str) -> NoReturn:
    raise malformed("Invalid number")


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise malformed("Duplicate JSON key")
    return result


def _check_json(value: Any) -> None:
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise malformed()
            key.encode()
            _check_json(item)
    elif type(value) is list:
        for item in value:
            _check_json(item)
    elif type(value) is str:
        value.encode()
    elif type(value) is int:
        integer(value)
    elif value is not None and type(value) is not bool:
        raise malformed()


def parse_json(data: bytes) -> Any:
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                           parse_float=_reject, parse_constant=_reject)
        _check_json(value)
        return value
    except (ValueError, RecursionError, AttributeError) as exc:
        raise malformed("Invalid JSON or Unicode") from exc


def canonical_json(value: Any) -> bytes:
    try:
        _check_json(value)
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode()
    except (ValueError, RecursionError) as exc:
        raise malformed("Invalid JSON or Unicode") from exc


def identifier(value: Any) -> str:
    if type(value) is not str or not re.fullmatch(ID_PATTERN, value):
        raise malformed("Invalid identifier")
    return value


def timestamp(value: Any) -> datetime:
    if type(value) is not str or not re.fullmatch(UTC_PATTERN, value):
        raise malformed("Expected UTC timestamp with milliseconds")
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise malformed("Invalid timestamp") from exc


def utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _size(actual: int, maximum: int) -> None:
    if actual > maximum:
        raise CansError("too_large", "Envelope exceeds configured limits")


def _text(value: Any, maximum: int) -> None:
    if type(value) is not str:
        raise malformed("Expected text")
    try:
        _size(len(value.encode()), maximum)
    except UnicodeError as exc:
        raise malformed("Invalid Unicode") from exc


def normalize(envelope: Mapping[str, Any], limits: Limits = Limits()) -> dict[str, Any]:
    if not isinstance(envelope, Mapping):
        raise malformed("Expected envelope")
    env = {**DEFAULTS, **envelope}
    if env.keys() != FIELDS or env["v"] != WIRE_VERSION:
        raise malformed("Invalid fields or wire version")
    for key in ("f", "t", "id", "th"):
        identifier(env[key])
    if env["f"] == env["t"]:
        raise malformed("Participants must be distinct")
    timestamp(env["ts"])
    if env["re"] is not None:
        identifier(env["re"])
    if env["k"] not in KINDS or env["rv"] not in REVIEWS:
        raise malformed("Invalid kind or review status")
    _text(env["ctx"], limits.context_bytes)
    _text(env["body"], limits.body_bytes)
    if "\r" in env["ctx"] or "\n" in env["ctx"]:
        raise malformed("Expected single-line context")
    for key in ("refs", "art", "ev"):
        items = env[key]
        if type(items) is not list:
            raise malformed("Expected reference array")
        _size(len(items), limits.reference_count)
        env[key] = items.copy()
        for item in env[key]:
            _text(item, limits.reference_bytes)
            if key == "refs":
                identifier(item)
    if env["rv"] == "ref" and not env["ev"]:
        raise malformed("Missing evidence")
    if not any(env[key] for key in ("body", "ctx", "refs", "art", "ev", "re")):
        raise malformed("Missing message content")
    _size(len(canonical_json(env)), limits.envelope_bytes)
    return env


def canonicalize_envelope(envelope: Mapping[str, Any], limits: Limits = Limits()) -> bytes:
    return canonical_json(normalize(envelope, limits))


def decode_envelope(data: bytes, limits: Limits = Limits()) -> dict[str, Any]:
    return normalize(parse_json(data), limits)


def record_hash(record: Mapping[str, Any]) -> str:
    try:
        fields = {key: record[key] for key in ("envelope", "prev", "provenance", "seq")}
    except (KeyError, TypeError) as exc:
        raise malformed("Incomplete record") from exc
    fields["envelope"] = normalize(fields["envelope"], WIRE_LIMITS)
    integer(fields["seq"], 1)
    return "sha256:" + hashlib.sha256(canonical_json(fields)).hexdigest()
