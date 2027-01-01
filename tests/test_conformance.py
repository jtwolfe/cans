"""Store conformance tests using temporary files and mock endpoints only."""
import signal
import sqlite3
import subprocess
import sys
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from cans import client
from cans.database import audit
from cans.errors import CansError
from cans.protocol import (
    Limits, canonical_json, normalize, parse_json, record_hash, timestamp, utc_text,
)
from cans.store import Endpoint, Mailbox

VECTORS = Path(__file__).parent / "vectors"
START = "2027-01-01T00:00:00.000Z"
A, B, C = "agent-a", "agent-b", "agent-c"


def message(mid: str, **changes: Any) -> dict[str, Any]:
    return dict(v="c0.1", f=A, t=B, id=mid, th=mid, body="hello", ts=START) | changes


class ConformanceTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "mail.db"
        self.current = timestamp(START)
        self.a, self.b, self.c = (
            Mailbox(self.path, Endpoint("endpoint-" + name[-1], name, others),
                    clock=lambda: self.current)
            for name, others in [(A, (B, C)), (B, (A,)), (C, (A, B))]
        )

    def error(self, code: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        with self.assertRaises(CansError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def rows(self) -> dict[str, list[tuple[Any, ...]]]:
        with closing(sqlite3.connect(self.path)) as db:
            return {
                "messages": db.execute("SELECT * FROM messages ORDER BY seq").fetchall(),
                "threads": db.execute("SELECT * FROM threads ORDER BY thread").fetchall(),
                "acks": db.execute("SELECT * FROM acknowledgements ORDER BY id").fetchall(),
                "state": db.execute("SELECT * FROM delivery_state ORDER BY id").fetchall(),
            }

    def test_store_matches_both_vectors(self) -> None:
        for vector in parse_json((VECTORS / "records.json").read_bytes()):
            name = vector.pop("name")
            env = parse_json((VECTORS / f"{name}.json").read_bytes())
            self.a.send(env)
            self.assertEqual(self.b.get(env["id"]), dict(vector, envelope=normalize(env)))

    def test_round_trip_and_views(self) -> None:
        first = message("one", art=["a"], rv="ref", ev=["e"], ctx="review", k="ask")
        receipt = self.a.send(first)
        self.assertEqual(self.b.status()["oldest"], [{"seq": 1, "id": "one"}])
        self.assertEqual(self.b.receive()["messages"], [
            dict(seq=1, id="one", f=A, th="one", body="hello", rx=START, n=1,
                 art=["a"], rv="ref", ev=["e"], ctx="review", k="ask")])
        self.assertEqual(self.b.receive(view="full")["messages"],
                         [dict(self.a.get("one"), receipt=receipt, n=2)])
        self.b.send(message("two", f=B, t=A, k="reply", re="one", th="one", refs=["one"]))
        reply = self.a.get("two")
        self.assertEqual(reply["prev"], receipt["hash"])
        self.assertEqual(reply["provenance"]["depth"], 1)
        self.assertEqual(self.a.receive(thread="one")["messages"][0]["refs"], ["one"])
        self.b.ack("one")
        self.assertEqual(self.b.receive()["messages"], [])
        self.assertEqual(self.b.get("one")["hash"], receipt["hash"])
        historical = replace(self.b, endpoint=Endpoint("endpoint-b", B, ()))
        self.assertEqual(historical.get("one")["envelope"], normalize(first))
        self.a.send(message("other", refs=["one"]))
        self.assertEqual(self.b.receive(thread="one")["messages"], [])

    def test_duplicate_conflict_concurrency_and_restart(self) -> None:
        env = message("one")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.a.send, [env]*12))
        self.assertEqual(sum(not r["duplicate"] for r in results), 1)
        original = self.a.send(normalize(env))
        self.assertTrue(original["duplicate"])
        self.assertTrue(all(dict(r, duplicate=True) == original for r in results))
        self.error("conflict", self.a.send, dict(env, body="different"))
        self.error("conflict", self.a.send, dict(env, ts=self.later(1)))
        self.assertEqual(self.a.send(message("next"))["seq"], 2)
        self.assertEqual(audit(self.path)["messages"], 2)

    def later(self, seconds: float) -> str:
        return utc_text(self.current + timedelta(seconds=seconds))

    def test_receive_changes_only_n_and_cannot_starve(self) -> None:
        for mid in ("one", "two", "three", "four"):
            self.a.send(message(mid))
        due = self.later(10)
        self.b.defer("one", due)
        self.b.defer("two", self.later(20))
        before = self.rows()
        self.b.get("one")
        status = self.b.status(since=4, limit=1)
        self.assertEqual((status["unacknowledged"], status["eligible"], status["deferred"],
                          status["next_due"], status["oldest"], status["new"]),
                         (4, 2, 2, due, [dict(id="three", seq=3)], 0))
        self.assertNotIn("hello", str(status))
        self.assertEqual(before, self.rows())
        result = self.b.receive(limit=1)
        self.assertEqual(result, dict(messages=[dict(seq=3, f=A, id="three", th="three",
                                                     body="hello", rx=START, n=1)],
                                      remaining=1, high_water=4))
        before["state"][2] = (B, "three", 1, None)
        self.assertEqual(before, self.rows())
        for n, view in enumerate(("compact", "full"), 1):
            item = self.b.receive(1, include_deferred=True, view=view)["messages"][0]
            self.assertEqual((item["n"], item["until"]), (n, due))
            before["state"][1] = (B, "one", n, due)
            self.assertEqual(before, self.rows())

    def test_outbound_is_sender_only_read_only_and_hides_deferrals(self) -> None:
        for disp in ("handled", "declined"):
            sent = self.a.send(message(disp))
            original = self.a.get(disp)
            pending = dict(id=disp, committed=True, rx=sent["rx"], n=0,
                           disp=None, first_acked_at=None)
            self.assertEqual(self.a.outbound(disp), pending)
            self.b.defer(disp, self.later(60))
            self.assertEqual(self.a.outbound(disp), pending)
            for endpoint in (self.b, self.c):
                for mid in (disp, "absent"):
                    with self.assertRaises(CansError) as caught:
                        endpoint.outbound(mid)
                    self.assertEqual(caught.exception.result(),
                                     {"error": {"code": "not_found", "reason": "Message not found"}})
            for n in (1, 2):
                self.b.receive(include_deferred=True)
                before = self.rows()
                self.assertEqual(self.a.outbound(disp), dict(pending, n=n))
                self.assertEqual(self.rows(), before)
            self.current += timedelta(seconds=1)
            ack = self.b.ack(disp, disp)
            before = self.rows()
            self.assertEqual(self.a.outbound(disp), dict(pending, n=2, disp=disp,
                             first_acked_at=ack["first_acked_at"]))
            self.assertEqual(self.a.get(disp), original)
            self.assertEqual(self.rows(), before)

    def test_terminal_dispositions(self) -> None:
        for disp in ("handled", "declined"):
            self.a.send(message(disp))
            self.b.defer(disp, self.later(5))
            original = self.b.ack(disp, disp)
            self.assertEqual(original, dict(id=disp, disp=disp, acked=True,
                                            first_acked_at=utc_text(self.current)))
            self.current += timedelta(seconds=1)
            self.assertEqual(original, self.b.ack(disp, disp))
            other = "declined" if disp == "handled" else "handled"
            self.error("conflict", self.b.ack, disp, other)
            self.error("conflict", self.b.defer, disp, START)
            self.assertEqual(self.b.receive(include_deferred=True)["messages"], [])
        self.assertEqual(self.rows()["state"], [(B, "declined", 0, None), (B, "handled", 0, None)])
        self.assertEqual(self.b.status()["high_water"], 2)

    def test_defer_boundaries(self) -> None:
        self.a.send(message("m"))
        self.error("malformed", self.b.defer, "m")
        for invalid in (None, False, START[:-1] + "+00:00", "tomorrow"):
            self.error("malformed", self.b.defer, "m", invalid)
        max_due = self.later(30*86400)
        self.assertTrue(self.b.defer("m", max_due)["deferred"])
        self.error("too_large", self.b.defer, "m", self.later(30*86400 + 0.001))
        self.assertEqual(self.b.status()["next_due"], max_due)
        self.assertFalse(self.b.defer("m", START)["deferred"])
        self.assertEqual(self.b.status()["eligible"], 1)
        self.b.defer("m", self.later(1))
        until = self.later(2)
        result = self.b.defer("m", until)
        self.current += timedelta(milliseconds=1999)
        self.assertEqual(result, self.b.defer("m", until))
        self.assertEqual(self.b.receive()["messages"], [])
        self.current += timedelta(milliseconds=1)
        self.assertEqual(self.b.status()["eligible"], 1)
        self.assertNotIn("until", self.b.receive()["messages"][0])
        self.assertFalse(self.b.defer("m", START)["deferred"])

    def test_isolation_and_references(self) -> None:
        self.a.send(message("prefix-1"))
        self.a.send(message("prefix-2"))
        for mid in ("prefix-1", "absent"):
            self.error("not_found", self.c.get, mid)
            self.error("not_found", self.c.ack, mid)
            self.error("not_found", self.c.defer, mid, START)
            self.error("not_found", self.c.send, message("other", f=C, refs=[mid]))
            self.error("not_found", self.c.send, message("other", f=C, th=mid))
            self.assertEqual(self.c.receive(thread=mid)["messages"], [])
        self.assertIsNone(self.c.status()["high_water"])
        self.error("not_found", self.a.ack, "prefix-1")
        self.error("not_found", self.a.defer, "prefix-1", START)
        self.error("unknown_id", self.b.get, "~prefix")
        self.error("not_found", self.b.get, "prefix")
        self.error("out_of_scope", self.a.send, message("bad", f=C))
        self.error("unknown_id", self.a.send, message("bad", t="unknown"))
        self.error("out_of_scope", self.a.send, message("bad", t=C, th="prefix-1"))
        self.error("conflict", self.a.send, message("bad", th="prefix-1", re="prefix-2"))
        self.error("not_found", self.a.send, message("bad", th="prefix-1", re="bad"))
        self.error("not_found", self.a.send, message("bad", t=C, refs=["prefix-1"]))

    def test_duplicate_uses_wire_bounds_and_current_authorization(self) -> None:
        env = message("large", body="x"*65536, ctx="abc", art=["one"])
        receipt = self.a.send(env)
        before = self.rows()
        tighter = replace(self.a, limits=Limits(body_bytes=5, envelope_bytes=200,
                          context_bytes=0, reference_count=0, sends_per_minute=2))
        self.assertEqual(tighter.send(normalize(env)), dict(receipt, duplicate=True))
        self.error("conflict", tighter.send, dict(env, body="changed"))
        self.error("conflict", tighter.send, dict(env, t=C))
        self.error("malformed", tighter.send, dict(env, body=None))
        self.error("too_large", tighter.send, dict(env, body="x"*131073))
        self.error("too_large", tighter.send, dict(env, id="new", th="new"))
        revoked = replace(tighter, endpoint=Endpoint("endpoint-a", A, (C,)))
        self.error("unknown_id", revoked.send, env)
        self.error("out_of_scope", self.c.send, env)
        self.error("not_found", self.c.send, dict(env, f=C))
        self.assertEqual(self.rows(), before)
        self.assertEqual(tighter.send(message("next"))["seq"], 2)

    def test_limits(self) -> None:
        limited = replace(self.a, limits=Limits(depth=1, sends_per_minute=2, body_bytes=5))
        self.assertEqual(limited.status()["limits"]["body_bytes"], 5)
        self.error("too_large", limited.send, message("big", body="123456"))
        self.error("malformed", limited.send, message("v", v="c0.2"))
        limited.send(message("one"))
        reply = message("two", th="one", re="one")
        limited.send(reply)
        self.error("rate_limited", limited.send, message("three"))
        tighter = replace(limited, limits=Limits(depth=0, sends_per_minute=1))
        self.assertTrue(tighter.send(reply)["duplicate"])
        self.current += timedelta(minutes=1)
        self.error("depth_exceeded", limited.send, message("bad", th="one", re="two"))
        self.assertEqual(limited.send(message("three", th="one"))["seq"], 3)
        for limit in (0, 51, False, None, 1.0):
            self.error("malformed", self.b.receive, limit)
        self.error("malformed", self.b.receive, include_deferred=1)
        self.error("malformed", self.b.status, since=True)
        self.error("malformed", self.b.ack, "one", "approved")
        self.error("malformed", self.b.receive, view="all")

    def test_busy_and_concurrent_chain_and_counts(self) -> None:
        self.a.send(message("one"))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN IMMEDIATE")
            self.error("unavailable", replace(self.a, timeout_ms=5).send, message("busy"))
            self.error("unavailable", replace(self.b, timeout_ms=5).receive)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = pool.map(self.a.send, [message(str(i), th="one") for i in range(12)])
            self.assertEqual(sorted(r["seq"] for r in results), list(range(2, 14)))
            receives = pool.map(self.b.receive, [1]*6)
            self.assertEqual(sorted(r["messages"][0]["n"] for r in receives), list(range(1, 7)))
        self.assertEqual(audit(self.path)["high_water"], 13)
        chain = self.rows()["messages"]
        self.assertEqual([r[-2] for r in chain], [None] + [r[-1] for r in chain[:-1]])

    def kill(self, operation: str, before_commit: bool = False) -> None:
        script = """
import os, signal, sqlite3, sys
from pathlib import Path
from cans import client
from cans.store import Mailbox, Endpoint
from cans.protocol import parse_json

class Crash(sqlite3.Connection):
    def commit(self):
        # Let retry preparation and read-only preflight complete before killing the store write.
        if not self.total_changes or self.execute(
                "SELECT 1 FROM sqlite_master WHERE name='attempts'").fetchone():
            return super().commit()
        if sys.argv[2] == 'after':
            super().commit()
        os.kill(os.getpid(), signal.SIGKILL)

connect = sqlite3.connect
sqlite3.connect = lambda *a, **kw: connect(*a, factory=Crash, **kw)
a = Mailbox(Path(sys.argv[1]), Endpoint('endpoint-a', 'agent-a', ('agent-b',)))
b = Mailbox(Path(sys.argv[1]), Endpoint('endpoint-b', 'agent-b', ('agent-a',)))
env = parse_json(sys.stdin.buffer.read())
""" + operation
        result = subprocess.run([sys.executable, "-c", script, str(self.path),
                                 "before" if before_commit else "after"],
                                input=canonical_json(message("lost")), capture_output=True)
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)

    def test_client_crash_with_pending_input_and_one_durable_commit(self) -> None:
        self.a.status()
        self.kill("client.send(a, env)", before_commit=True)
        self.assertEqual(self.rows()["messages"], [])
        self.kill("client.send(a, env, retry=True)")
        record = self.b.get("lost")
        self.assertEqual(client.send(self.a, message("lost"), retry=True),
                         dict(id="lost", seq=1, duplicate=True, hash=record["hash"],
                              rx=record["provenance"]["rx"]))
        self.assertEqual(len(self.rows()["messages"]), 1)

    def test_crash_atomicity_and_lost_responses(self) -> None:
        self.a.status()
        before = self.rows()
        self.kill("a.send(env)", before_commit=True)
        self.assertEqual(before, self.rows())
        self.kill("a.send(env)")
        record = self.b.get("lost")
        self.assertEqual(self.a.send(message("lost")), dict(id="lost", seq=1, duplicate=True,
                         hash=record["hash"], rx=record["provenance"]["rx"]))
        due = utc_text(datetime.now(UTC) + timedelta(hours=1))
        self.kill(f"b.defer('lost', {due!r})")
        self.current = timestamp(due) - timedelta(minutes=1)
        self.assertEqual(self.b.status()["next_due"], due)
        before = self.rows()
        for op in ("b.receive(include_deferred=True)", "b.ack('lost')", "b.defer('lost', env['ts'])"):
            self.kill(op, before_commit=True)
            self.assertEqual(before, self.rows())
        self.kill("b.receive(include_deferred=True)")
        self.assertEqual(self.b.status()["next_due"], due)
        self.current += timedelta(minutes=1)
        self.a.send(message("new"))
        self.assertEqual(self.b.status(since=2)["oldest"][0], dict(id="lost", seq=1))
        self.assertEqual(self.b.receive(1)["messages"][0]["n"], 2)
        self.kill("b.ack('lost', 'declined')")
        self.assertEqual(self.b.ack("lost", "declined")["disp"], "declined")
        self.assertEqual(self.b.status()["eligible"], 1)

    def test_tamper_detection(self) -> None:
        self.a.send(message("one"))
        self.a.send(message("two", th="one"))
        for sql, value in (
            ("UPDATE messages SET envelope=? WHERE seq=1", canonical_json(normalize(message("one", body="tampered")))),
            ("UPDATE messages SET prev=? WHERE seq=2", None),
            ("UPDATE messages SET hash=? WHERE seq=1", "invalid"),
            ("UPDATE messages SET sender=? WHERE seq=1", C),
            ("UPDATE messages SET provenance=? WHERE seq=1", b"{}"),
            ("UPDATE threads SET a=?", C),
            ("UPDATE delivery_state SET until=?", "bad"),
            ("DELETE FROM delivery_state WHERE id=?", "one"),
        ):
            with self.subTest(sql=sql), TemporaryDirectory() as tmp:
                path = Path(tmp) / "copy.db"
                path.write_bytes(self.path.read_bytes())
                path.chmod(0o600)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(sql, (value,))
                self.error("integrity_error", audit, path)
                self.error("integrity_error", replace(self.b, path=path).receive)
                self.error("integrity_error", replace(self.a, path=path).send, message("three"))

    def test_audit_rejects_inconsistent_but_rehashed_references(self) -> None:
        self.a.send(message("one"))
        record = self.a.get("one")
        record["envelope"]["refs"] = ["missing"]
        digest = record_hash(record)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE messages SET envelope=?,hash=?",
                       (canonical_json(record["envelope"]), digest))
            db.execute("UPDATE threads SET hash=?", (digest,))
        self.error("integrity_error", audit, self.path)

    def test_unanchored_rewrite_and_truncation(self) -> None:
        self.a.send(message("one"))
        record = self.a.get("one")
        record["envelope"]["body"] = "replacement"
        digest = record_hash(record)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE messages SET envelope=?,hash=?",
                       (canonical_json(record["envelope"]), digest))
            db.execute("UPDATE threads SET hash=?", (digest,))
        self.assertTrue(audit(self.path)["ok"])
        self.a.send(message("two", th="one"))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM delivery_state WHERE id=?", ("two",))
            db.execute("DELETE FROM messages WHERE seq=?", (2,))
            db.execute("UPDATE threads SET hash=?,seq=?", (digest, 1))
        self.assertEqual(audit(self.path)["messages"], 1)

    def test_private_files_and_read_only_audit(self) -> None:
        self.a.send(message("one"))
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        unsafe = Path(str(self.path) + "-wal")
        unsafe.touch()
        unsafe.chmod(0o644)
        self.error("unavailable", self.a.status)
        unsafe.unlink()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE delivery_state SET n=1")
            journal = Path(str(self.path) + "-journal")
            self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
        original = self.path.stat().st_mtime_ns
        audit(self.path)
        self.assertEqual(original, self.path.stat().st_mtime_ns)
        link = self.path.with_name("link")
        link.symlink_to(self.path)
        self.error("unavailable", replace(self.a, path=link).status)
        self.path.chmod(0o644)
        self.error("unavailable", self.a.status)
        self.path.chmod(0o600)
        self.path.parent.chmod(0o755)
        self.error("unavailable", self.a.status)
        self.path.parent.chmod(0o700)
        missing = self.path.with_name("missing")
        self.error("unavailable", audit, missing)
        self.assertFalse(missing.exists())
        self.error("unavailable", replace(self.a, path=Path.cwd() / "unsafe.db").status)
