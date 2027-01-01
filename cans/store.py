"""One externally bound endpoint on a local, shared SQLite pigeonhole store."""
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .database import Record, Snapshot, pair, transaction, verified
from .errors import CansError, UnavailableError, malformed
from .protocol import (
    DEFAULTS, MAX_INTEGER, WIRE_LIMITS, Limits, canonical_json, identifier, integer, normalize, record_hash,
    timestamp, utc_text,
)


def now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Endpoint:
    via: str
    sender: str
    recipients: tuple[str, ...]
    registry: str | None = None

    def __post_init__(self) -> None:
        identifier(self.via)
        identifier(self.sender)
        if not isinstance(self.recipients, (tuple, list)):
            raise malformed("Invalid recipients")
        for recipient in self.recipients:
            identifier(recipient)
        object.__setattr__(self, "recipients", tuple(self.recipients))
        if self.registry is not None and not isinstance(self.registry, str):
            raise malformed("Invalid registry version")
        canonical_json(self.registry)

    def authorize(self, env: Record) -> None:
        if env["f"] != self.sender:
            raise CansError("out_of_scope", "Sender does not match endpoint")
        if env["t"] not in self.recipients:
            raise CansError("unknown_id", "Unbound destination")


def receipt(record: Record, duplicate: bool = False) -> Record:
    return dict(id=record["envelope"]["id"], seq=record["seq"], hash=record["hash"],
                rx=record["provenance"]["rx"], duplicate=duplicate)


def project(record: Record, view: str, n: int, until: str | None) -> Record:
    if view == "full":
        result = dict(record, receipt=receipt(record), n=n)
    else:
        env = record["envelope"]
        result = {k: env[k] for k in ("id", "f", "th", "body")}
        result.update(seq=record["seq"], rx=record["provenance"]["rx"], n=n)
        result.update({k: env[k] for k, v in DEFAULTS.items() if env[k] != v})
    if until:
        result["until"] = until
    return result


def message_id(value: Any) -> str:
    # No alias index. Explicit alias requests can never select a prefix match.
    if isinstance(value, str) and value.startswith("~"):
        raise CansError("unknown_id", "Unresolved alias")
    return identifier(value)


@dataclass(frozen=True)
class Mailbox:
    path: Path
    endpoint: Endpoint
    limits: Limits = Limits()
    clock: Callable[[], datetime] = now
    timeout_ms: int = 5000

    def __post_init__(self) -> None:
        integer(self.timeout_ms, 0, 2**31 - 1)

    def _duplicate(self, state: Snapshot, env: Record) -> Record | None:
        old = state.records.get(env["id"])
        if not old:
            return None
        if old["envelope"]["f"] != env["f"]:
            raise CansError("not_found", "Message not found")
        if canonical_json(env) != canonical_json(old["envelope"]):
            raise CansError("conflict", "Message ID already committed")
        return receipt(old, duplicate=True)

    def check_send(self, env: Record) -> Record | None:
        """Check a wire-normalized client request before saving a retry payload."""
        self.endpoint.authorize(env)
        try:
            exists = self.path.exists()
        except OSError as exc:
            raise UnavailableError() from exc
        if exists:
            with transaction(self.path, self.timeout_ms, write=False) as db:
                duplicate = self._duplicate(verified(db), env)
                if duplicate:
                    return duplicate
        normalize(env, self.limits)
        return None

    def send(self, envelope: Mapping[str, Any]) -> Record:
        env = normalize(envelope, WIRE_LIMITS)
        self.endpoint.authorize(env)
        mid, thread = env["id"], env["th"]
        data = canonical_json(env)
        with transaction(self.path, self.timeout_ms, write=True) as db:
            state = verified(db)
            duplicate = self._duplicate(state, env)
            if duplicate:
                return duplicate
            normalize(env, self.limits)
            head = state.heads.get(thread)
            if head and head[:2] != pair(env):
                if env["f"] not in head[:2]:
                    raise CansError("not_found", "Thread not found")
                raise CansError("out_of_scope", "Thread participants differ")
            if not head and thread != mid:
                raise CansError("not_found", "Thread not found")
            rx = utc_text(self.clock())
            self._rate(state, timestamp(rx))
            depth = state.depth(env)
            if depth > self.limits.depth:
                raise CansError("depth_exceeded", "Reply depth exceeds policy")
            provenance = dict(via=self.endpoint.via, sender=self.endpoint.sender, rx=rx,
                              registry=self.endpoint.registry, depth=depth)
            seq, prev = integer(state.last + 1), head[2] if head else None
            record = dict(envelope=env, provenance=provenance, seq=seq, prev=prev)
            record["hash"] = record_hash(record)
            db.execute("""INSERT INTO messages
                       (seq,id,sender,recipient,thread,envelope,provenance,prev,hash)
                       VALUES (?,?,?,?,?,?,?,?,?)""",
                       (seq, mid, env["f"], env["t"], thread, data, canonical_json(provenance),
                        prev, record["hash"]))
            db.execute("""INSERT INTO threads(thread,a,b,hash,seq) VALUES (?,?,?,?,?)
                       ON CONFLICT(thread) DO UPDATE SET hash=excluded.hash,seq=excluded.seq""",
                       (thread, *pair(env), record["hash"], seq))
            db.execute("INSERT INTO delivery_state(recipient,id,n) VALUES (?,?,0)", (env["t"], mid))
            return receipt(record)

    def _rate(self, state: Snapshot, current: datetime) -> None:
        recent = 0
        for record in state.records.values():
            p = record["provenance"]
            if p["via"] == self.endpoint.via:
                age = current - timestamp(p["rx"])
                if age < timedelta(minutes=1):
                    recent += 1
        if recent >= self.limits.sends_per_minute:
            raise CansError("rate_limited", "Endpoint send budget exhausted")

    def _visible(self, state: Snapshot, mid: str, recipient_only: bool = True) -> Record:
        record = state.records.get(mid)
        if record:
            env = record["envelope"]
            if env["t"] == self.endpoint.sender or (
                    not recipient_only and env["f"] == self.endpoint.sender):
                return record
        raise CansError("not_found", "Message not found")

    def get(self, id: str) -> Record:
        mid = message_id(id)
        with transaction(self.path, self.timeout_ms, write=False) as db:
            return self._visible(verified(db), mid, recipient_only=False)

    def outbound(self, id: str) -> Record:
        mid = message_id(id)
        with transaction(self.path, self.timeout_ms, write=False) as db:
            state = verified(db)
            record = state.records.get(mid)
            if not record or record["envelope"]["f"] != self.endpoint.sender:
                raise CansError("not_found", "Message not found")
            disp, at = state.acks.get(mid, (None, None))
            return dict(id=mid, committed=True, rx=record["provenance"]["rx"],
                        n=state.delivery[mid][0], disp=disp, first_acked_at=at)

    def ack(self, id: str, disp: str = "handled") -> Record:
        mid = message_id(id)
        if disp not in ("handled", "declined"):
            raise malformed("Invalid disposition")
        with transaction(self.path, self.timeout_ms, write=True) as db:
            state = verified(db)
            self._visible(state, mid)
            if mid in state.acks:
                original, at = state.acks[mid]
                if original != disp:
                    raise CansError("conflict", "Disposition already committed")
            else:
                at = utc_text(self.clock())
                key = (self.endpoint.sender, mid)
                db.execute("""INSERT INTO acknowledgements(recipient,id,disp,first_acked_at)
                           VALUES (?,?,?,?)""", (*key, disp, at))
                db.execute("UPDATE delivery_state SET until=NULL WHERE recipient=? AND id=?", key)
            return dict(id=mid, acked=True, disp=disp, first_acked_at=at)

    def _check_defer(self, state: Snapshot, mid: str, due: datetime) -> bool:
        self._visible(state, mid)
        if mid in state.acks:
            raise CansError("conflict", "Already acknowledged")
        delta = due - timestamp(utc_text(self.clock()))
        if delta.total_seconds() > self.limits.defer_days * 86400:
            raise CansError("too_large", "Deferral exceeds scheduling horizon")
        return delta > timedelta(0)

    def check_defer(self, id: str, until: str) -> None:
        mid = message_id(id)
        due = timestamp(until)
        with transaction(self.path, self.timeout_ms, write=False) as db:
            self._check_defer(verified(db), mid, due)

    def defer(self, id: str, until: str | None = None) -> Record:
        mid = message_id(id)
        due = timestamp(until)
        with transaction(self.path, self.timeout_ms, write=True) as db:
            active = self._check_defer(verified(db), mid, due)
            db.execute("UPDATE delivery_state SET until=? WHERE recipient=? AND id=?",
                       (until if active else None, self.endpoint.sender, mid))
            return dict(id=mid, deferred=active, until=until)

    def _inbox(self, state: Snapshot, thread: str | None = None) -> list[Record]:
        return [r for r in state.records.values() if r["envelope"]["t"] == self.endpoint.sender
                and (thread is None or r["envelope"]["th"] == thread)]

    def receive(self, limit: int = 20, thread: str | None = None, view: str = "compact",
                include_deferred: bool = False) -> Record:
        integer(limit, 1, 50)
        if limit > self.limits.receive_limit:
            raise CansError("too_large", "Retrieval exceeds configured limit")
        if thread is not None:
            identifier(thread)
        if view not in ("compact", "full") or type(include_deferred) is not bool:
            raise malformed("Invalid receive options")
        with transaction(self.path, self.timeout_ms, write=True) as db:
            state = verified(db)
            current = utc_text(self.clock())
            inbox = self._inbox(state, thread)
            messages = []
            remaining = 0
            for record in inbox:
                mid = record["envelope"]["id"]
                n, due = state.delivery[mid]
                active = due if due and due > current else None
                if mid in state.acks or (active and not include_deferred):
                    continue
                if len(messages) == limit:
                    remaining += 1
                    continue
                if n == MAX_INTEGER:
                    raise CansError("too_large", "Delivery counter exhausted")
                db.execute("UPDATE delivery_state SET n=n+1 WHERE recipient=? AND id=?",
                           (self.endpoint.sender, mid))
                messages.append(project(record, view, n + 1, active))
            return dict(messages=messages, remaining=remaining,
                        high_water=inbox[-1]["seq"] if inbox else None)

    def status(self, since: int | None = None, limit: int = 20) -> Record:
        integer(limit, 1, 50)
        if since is not None:
            integer(since)
        with transaction(self.path, self.timeout_ms, write=False) as db:
            state = verified(db)
            current = utc_text(self.clock())
            inbox = self._inbox(state)
            eligible, deferred = [], []
            for record in inbox:
                mid = record["envelope"]["id"]
                until = state.delivery[mid][1]
                if mid not in state.acks:
                    if until and until > current:
                        deferred.append(until)
                    else:
                        eligible.append(dict(id=mid, seq=record["seq"]))
            result = dict(ready=True, limits=asdict(self.limits), oldest=eligible[:limit],
                          unacknowledged=len(eligible) + len(deferred), eligible=len(eligible),
                          deferred=len(deferred), next_due=min(deferred, default=None),
                          high_water=inbox[-1]["seq"] if inbox else None)
            if since is not None:
                result["new"] = sum(r["seq"] > since for r in inbox)
            return result
