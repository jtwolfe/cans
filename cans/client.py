"""Prepare concrete requests and retain bounded retry data for uncertain outcomes."""
from collections.abc import Callable, Mapping
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any

from .database import Record, transaction
from .errors import CansError, UnavailableError, integrity_error, malformed
from .protocol import WIRE_LIMITS, canonical_json, normalize, timestamp, utc_text
from .store import Mailbox, message_id

RETRY_ROWS = 128
RETRY_BYTES = 1_048_576
RETRY_TTL = timedelta(hours=24)
RETRY_SCHEMA = (
    """CREATE TABLE attempts (
        via TEXT NOT NULL, sender TEXT NOT NULL, operation TEXT NOT NULL,
        id TEXT NOT NULL, request BLOB NOT NULL, payload BLOB NOT NULL, created TEXT,
        PRIMARY KEY(via,sender,operation,id,request))""",
)
Key = tuple[str, str, str, str, bytes]
MATCH = "via=? AND sender=? AND operation=? AND id=? AND request=?"


def retry_path(path: Path) -> Path:
    return path.with_name(path.name + ".retries")


def _stage(box: Mailbox, key: Key, data: bytes, retry: bool) -> None:
    scope = key[:2]
    now = box.clock()
    with transaction(retry_path(box.path), box.timeout_ms, write=True, schema=RETRY_SCHEMA) as db:
        # Pre-r4 files have no timestamps. Give legacy rows one bounded recovery window.
        if "created" not in {row["name"] for row in db.execute("PRAGMA table_info(attempts)")}:
            db.execute("ALTER TABLE attempts ADD COLUMN created TEXT")
            db.execute("UPDATE attempts SET created=?", (utc_text(now),))
            db.execute("""DELETE FROM attempts WHERE rowid IN (
                          SELECT rowid FROM (
                              SELECT rowid, row_number() OVER newest AS position,
                                     sum(length(payload)) OVER newest AS bytes
                              FROM attempts
                              WINDOW newest AS (PARTITION BY via,sender ORDER BY rowid DESC)
                          ) WHERE position > ? OR bytes > ?)""", (RETRY_ROWS, RETRY_BYTES))
        db.execute("DELETE FROM attempts WHERE via=? AND sender=? AND created<=?",
                   (*scope, utc_text(now - RETRY_TTL)))
        row = db.execute("SELECT payload FROM attempts WHERE " + MATCH, key).fetchone()
        if row is not None:
            if row[0] != data:
                raise integrity_error()
            return
        count, size = db.execute("""SELECT count(*), coalesce(sum(length(payload)),0)
                                  FROM attempts WHERE via=? AND sender=?""", scope).fetchone()
        if not retry and count < RETRY_ROWS and size + len(data) <= RETRY_BYTES:
            db.execute("""INSERT INTO attempts(via,sender,operation,id,request,payload,created)
                          VALUES (?,?,?,?,?,?,?)""", (*key, data, utc_text(now)))
            return
    # Commit cleanup even when this request cannot proceed.
    if retry:
        raise CansError("retry_unproven", "No matching committed or pending send")
    raise CansError("retry_full", "Pending retry budget exhausted")


def _deliver(box: Mailbox, key: Key, deliver: Callable[[], Record]) -> Record:
    try:
        result = deliver()
    except CansError as exc:
        if exc.code not in ("unavailable", "integrity_error"):
            _forget(box, key)
        raise
    _forget(box, key)
    return result


def _forget(box: Mailbox, key: Key) -> None:
    # A transient cleanup failure cannot undo a known store outcome. Expiry will reclaim it.
    try:
        path = retry_path(box.path)
        if path.exists():
            with transaction(path, box.timeout_ms, write=True, schema=RETRY_SCHEMA) as db:
                db.execute("DELETE FROM attempts WHERE " + MATCH, key)
    except (UnavailableError, OSError):
        pass


def send(box: Mailbox, envelope: Mapping[str, Any], *, retry: bool = False) -> Record:
    if not isinstance(envelope, Mapping):
        raise malformed("Expected envelope")
    # A matching f is a check on a portable fixture. Only the binding sets f.
    if "f" in envelope and envelope["f"] != box.endpoint.sender:
        raise CansError("out_of_scope", "Sender does not match endpoint")
    env = normalize({**envelope, "f": box.endpoint.sender}, WIRE_LIMITS)
    data = canonical_json(env)
    key = (box.endpoint.via, box.endpoint.sender, "send", env["id"], sha256(data).digest())
    duplicate = box.check_send(env)
    if duplicate:
        _forget(box, key)
        return duplicate
    try:
        _stage(box, key, data, retry)
    except CansError as exc:
        if exc.code in ("retry_unproven", "retry_full"):
            # A concurrent send may have committed and removed its pending row.
            duplicate = box.check_send(env)
            if duplicate:
                return duplicate
        raise
    return _deliver(box, key, lambda: box.send(env))


def prepare_defer(box: Mailbox, id: str) -> Record:
    """Return a new explicit request. Only defer delivers it."""
    mid = message_id(id)
    until = utc_text(box.clock() + timedelta(hours=1))
    box.check_defer(mid, until)
    return dict(id=mid, until=until)


def defer(box: Mailbox, id: str, until: str | None = None) -> Record:
    mid = message_id(id)
    timestamp(until)
    box.check_defer(mid, until)
    data = canonical_json(until)
    key = (box.endpoint.via, box.endpoint.sender, "defer", mid, data)
    _stage(box, key, data, retry=False)
    return _deliver(box, key, lambda: box.defer(mid, until))
