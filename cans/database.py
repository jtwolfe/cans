"""Private local SQLite files, transactions and verified pigeonhole snapshots."""
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import CansError, UnavailableError, integrity_error
from .protocol import (
    WIRE_LIMITS, canonical_json, decode_envelope, identifier, integer, parse_json, record_hash,
    timestamp,
)

SCHEMA = (
    "CREATE TABLE schema_meta (version INTEGER PRIMARY KEY)",
    "INSERT INTO schema_meta VALUES (1)",
    """CREATE TABLE messages (
        seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, sender TEXT NOT NULL,
        recipient TEXT NOT NULL, thread TEXT NOT NULL, envelope BLOB NOT NULL,
        provenance BLOB NOT NULL, prev TEXT, hash TEXT NOT NULL,
        UNIQUE(recipient, id))""",
    "CREATE INDEX inbox ON messages(recipient, seq, thread)",
    """CREATE TABLE threads (
        thread TEXT PRIMARY KEY NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL,
        hash TEXT NOT NULL, seq INTEGER NOT NULL REFERENCES messages(seq))""",
    """CREATE TABLE acknowledgements (
        recipient TEXT NOT NULL, id TEXT NOT NULL,
        disp TEXT NOT NULL CHECK(disp IN ('handled','declined')), first_acked_at TEXT NOT NULL,
        PRIMARY KEY(recipient, id), FOREIGN KEY(recipient,id) REFERENCES messages(recipient,id))""",
    """CREATE TABLE delivery_state (
        recipient TEXT NOT NULL, id TEXT NOT NULL, n INTEGER NOT NULL CHECK(n>=0), until TEXT,
        PRIMARY KEY(recipient, id), FOREIGN KEY(recipient,id) REFERENCES messages(recipient,id))""",
)

Record = dict[str, Any]


def private_file(path: Path, create: bool = False) -> None:
    """Require a private, owned directory and regular files outside a worktree."""
    if not path.is_absolute() or path.resolve() != path or ".." in path.parts:
        raise UnavailableError()
    if any((p / ".git").is_file() or (p / ".git" / "HEAD").exists() for p in path.parents):
        raise UnavailableError()
    if create:
        path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = path.parent.lstat()
    if (directory.st_uid != os.getuid() or not stat.S_ISDIR(directory.st_mode)
            or stat.S_IMODE(directory.st_mode) != 0o700):
        raise UnavailableError()
    if create and not path.exists():
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
        except FileExistsError:
            pass
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            info = Path(str(path) + suffix).lstat()
        except FileNotFoundError:
            if suffix:
                continue
            raise
        if (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
            raise UnavailableError()


@contextmanager
def transaction(path: Path, timeout_ms: int, *, write: bool, audit: bool = False,
                schema: tuple[str, ...] = SCHEMA) -> Iterator[sqlite3.Connection]:
    try:
        private_file(path, create=not audit)
        uri = path.as_uri() + ("?mode=ro" if audit else "?mode=rw")
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None,
                                     timeout=timeout_ms / 1000)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            empty = not db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            db.execute("BEGIN IMMEDIATE" if (empty or write) and not audit else "BEGIN")
            # A competing initializer may have committed while we waited for the lock.
            if empty and not audit and not db.execute("SELECT 1 FROM sqlite_master").fetchone():
                for statement in schema:
                    db.execute(statement)
            # No operation in the reference schema has implicit trigger side effects.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
                raise integrity_error()
            if audit and [r[0] for r in db.execute("PRAGMA integrity_check")] != ["ok"]:
                raise integrity_error()
            yield db
            db.commit()
            # Closing the connection rolls back on every exceptional path.
    except sqlite3.DatabaseError as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
                    sqlite3.SQLITE_CONSTRAINT, sqlite3.SQLITE_SCHEMA) or not code:
            raise integrity_error() from exc
        raise UnavailableError() from exc
    except (OSError, ValueError, RuntimeError, OverflowError) as exc:
        raise UnavailableError() from exc


def pair(env: Record) -> tuple[str, str]:
    return min(env["f"], env["t"]), max(env["f"], env["t"])


@dataclass
class Snapshot:
    records: dict[str, Record] = field(default_factory=dict)
    heads: dict[str, tuple[str, str, str, int]] = field(default_factory=dict)
    delivery: dict[str, tuple[int, str | None]] = field(default_factory=dict)
    acks: dict[str, tuple[str, str]] = field(default_factory=dict)
    last: int = 0

    def depth(self, env: Record) -> int:
        """Resolve only earlier records with the same participant pair."""
        depth = 0
        for ref in env["refs"] + ([env["re"]] if env["re"] else []):
            record = self.records.get(ref)
            if not record or pair(record["envelope"]) != pair(env):
                raise CansError("not_found", "Reference not found")
            if ref == env["re"]:
                if record["envelope"]["th"] != env["th"]:
                    raise CansError("conflict", "Reply belongs to another thread")
                depth = record["provenance"]["depth"] + 1
        return depth

    def append(self, row: sqlite3.Row) -> None:
        env = decode_envelope(row["envelope"], WIRE_LIMITS)
        provenance = parse_json(row["provenance"])
        seq = integer(row["seq"], self.last + 1)
        mid, thread = env["id"], env["th"]
        head = self.heads.get(thread)
        prev = head[2] if head else None
        if (mid in self.records or (not head and thread != mid)
                or (head and head[:2] != pair(env))
                or (mid, env["f"], env["t"], thread, prev) !=
                (row["id"], row["sender"], row["recipient"], row["thread"], row["prev"])
                or canonical_json(env) != row["envelope"]
                or canonical_json(provenance) != row["provenance"]
                or not isinstance(provenance, dict)
                or provenance.keys() != {"via", "sender", "rx", "registry", "depth"}
                or provenance["sender"] != env["f"]
                or integer(provenance["depth"]) != self.depth(env)
                or not isinstance(provenance["registry"], (str, type(None)))):
            raise integrity_error()
        identifier(provenance["via"])
        timestamp(provenance["rx"])
        record = dict(seq=seq, envelope=env, provenance=provenance, prev=prev, hash=row["hash"])
        if record_hash(record) != record["hash"]:
            raise integrity_error()
        self.records[mid] = record
        self.heads[thread] = (*pair(env), record["hash"], seq)
        self.last = seq

    def load(self, db: sqlite3.Connection) -> None:
        if [r[0] for r in db.execute("SELECT version FROM schema_meta")] != [1]:
            raise integrity_error()
        for row in db.execute("SELECT * FROM messages ORDER BY seq"):
            self.append(row)
        heads = {th: (a, b, digest, seq) for th, a, b, digest, seq in
                 db.execute("SELECT thread,a,b,hash,seq FROM threads")}
        if self.heads != heads:
            raise integrity_error()
        for recipient, mid, n, until in db.execute("SELECT recipient,id,n,until FROM delivery_state"):
            if self.records[mid]["envelope"]["t"] != recipient or mid in self.delivery:
                raise integrity_error()
            if until is not None:
                timestamp(until)
            self.delivery[mid] = (integer(n), until)
        if self.records.keys() != self.delivery.keys():
            raise integrity_error()
        for recipient, mid, disp, at in db.execute(
                "SELECT recipient,id,disp,first_acked_at FROM acknowledgements"):
            if (self.records[mid]["envelope"]["t"] != recipient or mid in self.acks
                    or self.delivery[mid][1] is not None or disp not in ("handled", "declined")):
                raise integrity_error()
            timestamp(at)
            self.acks[mid] = (disp, at)


def verified(db: sqlite3.Connection) -> Snapshot:
    snapshot = Snapshot()
    try:
        snapshot.load(db)
    except (CansError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise integrity_error() from exc
    return snapshot


def audit(path: Path, timeout_ms: int = 5000) -> Record:
    with transaction(path, timeout_ms, write=False, audit=True) as db:
        state = verified(db)
        return {"ok": True, "messages": len(state.records), "threads": len(state.heads),
                "high_water": state.last or None}
