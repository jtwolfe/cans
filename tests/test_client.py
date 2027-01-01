import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cans import client
from cans.errors import CansError
from cans.protocol import canonical_json, canonicalize_envelope, parse_json, timestamp, utc_text
from cans.store import Endpoint, Mailbox


class ClientTests(unittest.TestCase):
    def test_retry_inputs_committed_before_first_attempt(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.db"
            start = timestamp("2027-01-01T00:00:00.000Z")
            a = Mailbox(path, Endpoint("endpoint-a", "agent-a", ("agent-b",)), clock=lambda: start)
            b = Mailbox(path, Endpoint("endpoint-b", "agent-b", ("agent-a",)), clock=lambda: start)
            env = parse_json(Path("tests/vectors/fixture.json").read_bytes())
            retry = client.retry_path(path)
            due = utc_text(start + timedelta(hours=1))
            with patch.object(Mailbox, "send", side_effect=TimeoutError), self.assertRaises(TimeoutError):
                client.send(a, env)
            self.assertFalse(path.exists())
            with closing(sqlite3.connect(retry)) as db:
                saved = db.execute("SELECT payload FROM attempts").fetchone()[0]
                self.assertEqual(saved, canonicalize_envelope(env))
            self.assertFalse(client.send(a, env)["duplicate"])
            request = client.prepare_defer(b, env["id"])
            self.assertEqual(request, dict(id=env["id"], until=due))
            with patch.object(Mailbox, "defer", side_effect=TimeoutError), self.assertRaises(TimeoutError):
                client.defer(b, **request)
            self.assertIsNone(b.status()["next_due"])
            with closing(sqlite3.connect(retry)) as db:
                saved = db.execute("SELECT payload FROM attempts WHERE operation='defer'").fetchone()[0]
                self.assertEqual(saved, canonical_json(due))
            restarted = replace(b, clock=lambda: start + timedelta(minutes=15))
            self.assertEqual(client.defer(restarted, **request)["until"], due)
            self.assertEqual(client.defer(restarted, **request)["until"], due)
            self.assertEqual(restarted.status()["next_due"], due)
            self.assertEqual(retry.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(CansError):
                client.defer(restarted, env["id"], "next week")

    def test_new_hour_after_lost_response_and_expiry(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.db"
            current = timestamp("2027-01-01T00:00:00.000Z")
            a = Mailbox(path, Endpoint("endpoint-a", "agent-a", ("agent-b",)), clock=lambda: current)
            b = Mailbox(path, Endpoint("endpoint-b", "agent-b", ("agent-a",)), clock=lambda: current)
            env = parse_json(Path("tests/vectors/fixture.json").read_bytes())
            mid = env["id"]
            a.send(env)
            for args in ({}, {"until": None}):
                with self.assertRaises(CansError) as caught:
                    client.defer(b, mid, **args)
                self.assertEqual(caught.exception.code, "malformed")
            request = client.prepare_defer(b, mid)
            self.assertEqual(b.status()["eligible"], 1)
            client.defer(b, **request)  # Drop the response after commit.
            current += timedelta(minutes=15)
            self.assertEqual(client.defer(replace(b), **request), dict(request, deferred=True))
            self.assertEqual(b.status()["next_due"], request["until"])
            current += timedelta(minutes=105)
            self.assertEqual(b.status()["eligible"], 1)
            second = client.prepare_defer(b, mid)
            self.assertEqual(second["until"], "2027-01-01T03:00:00.000Z")
            self.assertTrue(client.defer(b, **second)["deferred"])
            self.assertEqual(b.receive()["messages"], [])
            self.assertFalse(client.defer(b, mid, utc_text(current))["deferred"])
            self.assertEqual(b.status()["eligible"], 1)
            b.ack(mid)
            with self.assertRaises(CansError) as caught:
                client.defer(b, **second)
            self.assertEqual(caught.exception.code, "conflict")


class RetryTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "mail.db"
        self.retry = client.retry_path(self.path)
        self.now = timestamp("2027-01-01T00:00:00.000Z")
        self.a = Mailbox(self.path, Endpoint("endpoint-a", "agent-a", ("agent-b",)),
                         clock=lambda: self.now)
        self.b = Mailbox(self.path, Endpoint("endpoint-b", "agent-b", ("agent-a",)),
                         clock=lambda: self.now)
        self.env = parse_json(Path("tests/vectors/fixture.json").read_bytes())

    def budget(self, via: str = "endpoint-a") -> tuple[int, int]:
        with closing(sqlite3.connect(self.retry)) as db:
            return db.execute("""SELECT count(*), coalesce(sum(length(payload)),0)
                               FROM attempts WHERE via=?""", (via,)).fetchone()

    def test_rejected_requests_do_not_accumulate(self) -> None:
        client.send(self.a, self.env)
        mid = self.env["id"]
        self.b.ack(mid)
        for i in range(100):
            until = utc_text(self.now + timedelta(seconds=i))
            with self.assertRaises(CansError) as conflict:
                client.send(self.a, dict(self.env, body=str(i)))
            self.assertEqual(conflict.exception.code, "conflict")
            for target, code in ((str(i), "not_found"), (mid, "conflict")):
                with self.assertRaises(CansError) as rejected:
                    client.defer(self.b, target, until)
                self.assertEqual(rejected.exception.code, code)
            # A definitive rejection after staging must also release the payload.
            with self.assertRaises(CansError) as reference:
                client.send(self.a, dict(self.env, id=str(i), th=str(i), refs=["missing"]))
            self.assertEqual(reference.exception.code, "not_found")
        self.assertEqual(self.budget(), (0, 0))
        self.assertEqual(self.budget("endpoint-b"), (0, 0))

    def test_lost_response_after_commit_and_recovery_without_metadata(self) -> None:
        send = self.a.send

        def lose_response(env: dict) -> None:
            send(env)
            raise TimeoutError

        with patch.object(Mailbox, "send", side_effect=lose_response), self.assertRaises(TimeoutError):
            client.send(self.a, self.env)
        self.assertEqual(self.budget()[0], 1)
        record = self.b.get(self.env["id"])
        expected = dict(id=self.env["id"], duplicate=True, seq=1, hash=record["hash"],
                        rx=record["provenance"]["rx"])
        self.assertEqual(client.send(replace(self.a), self.env, retry=True), expected)
        self.assertEqual(self.budget()[0], 0)
        self.now += client.RETRY_TTL
        self.assertEqual(client.send(replace(self.a), self.env, retry=True), expected)
        self.assertEqual(self.b.status()["unacknowledged"], 1)

    def test_pending_retry_and_expiration_after_restart(self) -> None:
        pending = dict(self.env, id="other", th="other")
        with patch.object(Mailbox, "send", side_effect=TimeoutError):
            for env in (self.env, pending):
                with self.assertRaises(TimeoutError):
                    client.send(self.a, env)
        self.assertEqual(self.budget()[0], 2)
        restarted = replace(self.a)
        with self.assertRaises(CansError) as changed:
            client.send(restarted, dict(self.env, body="changed"), retry=True)
        self.assertEqual(changed.exception.code, "retry_unproven")
        sent = client.send(restarted, self.env, retry=True)
        self.assertFalse(sent["duplicate"])
        self.assertEqual(client.send(restarted, self.env, retry=True), dict(sent, duplicate=True))
        ack = self.b.ack(self.env["id"], "declined")
        self.assertEqual(self.budget()[0], 1)
        self.now += client.RETRY_TTL
        with self.assertRaises(CansError) as expired:
            client.send(replace(self.a), pending, retry=True)
        self.assertEqual(expired.exception.code, "retry_unproven")
        self.assertEqual(self.budget(), (0, 0))
        self.assertEqual(self.b.status()["high_water"], 1)
        self.assertEqual(self.b.ack(self.env["id"], "declined"), ack)

    def test_budgets_are_per_endpoint_and_preserve_pending_retries(self) -> None:
        size = len(canonicalize_envelope(self.env))
        for rows, limit in ((1, 2*size), (2, size)):
            with patch.object(client, "RETRY_ROWS", rows), patch.object(client, "RETRY_BYTES", limit):
                with patch.object(Mailbox, "send", side_effect=TimeoutError), self.assertRaises(TimeoutError):
                    client.send(self.a, self.env)
                with self.assertRaises(CansError) as full:
                    client.send(self.a, dict(self.env, id="msg-002", th="msg-002"))
                self.assertEqual(full.exception.code, "retry_full")
                mid = f"other-{rows}"
                other = dict(self.env, f="agent-b", t="agent-a", id=mid, th=mid)
                self.assertFalse(client.send(self.b, other)["duplicate"])
                self.assertEqual(self.budget(), (1, size))
                self.assertFalse(client.send(self.a, self.env, retry=True)["duplicate"])
                self.assertEqual(self.budget(), (0, 0))
                self.env = dict(self.env, id="msg-004", th="msg-004")

    def test_legacy_retry_file_upgrade_is_bounded(self) -> None:
        with patch.object(Mailbox, "send", side_effect=TimeoutError):
            for env in (dict(self.env, id="old", th="old"), self.env):
                with self.assertRaises(TimeoutError):
                    client.send(self.a, env)
        with closing(sqlite3.connect(self.retry)) as db, db:
            db.execute("ALTER TABLE attempts DROP COLUMN created")
        with patch.object(client, "RETRY_ROWS", 1):
            with self.assertRaises(CansError) as missing:
                client.send(self.a, dict(self.env, id="old", th="old"), retry=True)
            self.assertEqual(missing.exception.code, "retry_unproven")
            self.assertEqual(self.budget()[0], 1)
            self.assertFalse(client.send(self.a, self.env, retry=True)["duplicate"])
