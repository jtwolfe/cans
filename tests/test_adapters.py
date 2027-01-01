"""Exercise real stdio entry points with offline, private mock endpoints."""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from cans.adapter import MAX_REQUEST_BYTES, Adapter
from cans.protocol import canonical_json, normalize, parse_json, timestamp

VECTORS = Path(__file__).parent / "vectors"
FIXTURE = parse_json((VECTORS / "fixture.json").read_bytes())
TOOLS = {"send", "retry_send", "receive", "ack", "prepare_defer", "defer", "status", "get", "outbound"}
JSON = dict[str, Any]

# Use an audit hook in child processes to fail on any socket, subprocess,
# command execution or attempt to open a supplied artifact. Freeze store time
# only for cross-adapter byte comparison on independent databases.
GUARD = """
import sys, runpy, os
def guard(event, args):
    if (event.startswith('socket.') or event in ('os.system', 'subprocess.Popen', 'os.exec')
        or (event == 'open' and str(args[0]).endswith('untrusted.artifact'))):
        raise AssertionError(event)
sys.addaudithook(guard)
if os.environ.get('FREEZE_CANS_TEST'):
    import cans.store
    class Frozen(cans.store.datetime):
        @classmethod
        def now(cls, tz):
            return cls.fromisoformat("2027-01-01T00:00:00.000Z")
    cans.store.datetime = Frozen
runpy.run_module(sys.argv.pop(1), run_name='__main__')
"""


def rpc(method: str, params: JSON, rid: int = 1) -> JSON:
    return dict(jsonrpc="2.0", id=rid, method=method, params=params)


class AdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.a = self.config("a")
        self.b = self.config("b")

    def config(self, who: str, db: str = "mail", **options: Any) -> Path:
        other = "b" if who == "a" else "a"
        config = dict(database=str(self.root / (db + ".db")), via="endpoint-" + who,
                      sender="agent-" + who, recipients=["agent-" + other]) | options
        path = self.root / (db + who + ".json")
        path.write_bytes(canonical_json(config))
        path.chmod(0o600)
        return path

    def invoke(self, config: Path, data: bytes, op: str | None = None,
               freeze: bool = False) -> subprocess.CompletedProcess[bytes]:
        module = "cans" if op else "cans.mcp"
        cmd = [sys.executable, "-c", GUARD, module] if freeze else [sys.executable, "-m", module]
        if op:
            cmd.extend([op, "--config", str(config)])
        result = subprocess.run(cmd, input=data, capture_output=True, timeout=10,
                                env={**os.environ, "CANS_CONFIG": str(config),
                                     "FREEZE_CANS_TEST": "yes" if freeze else ""})
        self.assertEqual(result.stderr, b"")
        return result

    def call(self, config: Path, op: str, args: JSON, mcp: bool = False,
             freeze: bool = False) -> JSON:
        if mcp:
            request = rpc("tools/call", dict(name=op, arguments=args))
            result = self.invoke(config, canonical_json(request) + b"\n", freeze=freeze)
            self.assertEqual(result.returncode, 0)
            response = parse_json(result.stdout)
            self.assertEqual(response["id"], 1)
            payload = response["result"]
            output = payload["structuredContent"]
            self.assertEqual(payload["content"], [dict(type="text", text=canonical_json(output).decode())])
            self.assertEqual(payload["isError"], "error" in output)
            return output
        result = self.invoke(config, canonical_json(args), op, freeze)
        output = parse_json(result.stdout)
        self.assertEqual(result.returncode != 0, "error" in output)
        self.assertEqual(result.stdout, canonical_json(output) + b"\n")
        return output

    def test_rpc_lifecycle_and_only_scoped_tools(self) -> None:
        requests = [
            rpc("initialize", {"protocolVersion": "2025-06-18"}),
            dict(jsonrpc="2.0", method="notifications/initialized"),
            rpc("tools/list", {}, 2),
            rpc("ping", {}, 3),
            rpc("tools/call", dict(name="audit"), 4),
            rpc("resources/list", {}, 5),
            dict(jsonrpc="2.0", method="tools/call", params=dict(name="send", arguments=FIXTURE)),
            rpc("tools/call", dict(name="status"), 6),
        ]
        response = self.invoke(self.a, b"\n".join(map(canonical_json, requests)) + b"\n")
        lines = [json.loads(line) for line in response.stdout.splitlines()]
        self.assertEqual([line["id"] for line in lines], list(range(1, 7)))
        self.assertEqual(lines[0]["result"]["protocolVersion"], "2025-06-18")
        tools = lines[1]["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, TOOLS)
        for tool in tools:
            for key in ("inputSchema", "outputSchema"):
                self.assertEqual(tool[key]["type"], "object")
                self.assertFalse(tool[key]["additionalProperties"])
                self.assertTrue(tool[key]["properties"])
        self.assertEqual(lines[2]["result"], {})
        self.assertEqual(lines[3]["error"]["code"], -32602)
        self.assertEqual(lines[4]["error"]["code"], -32601)
        self.assertEqual(self.call(self.b, "status", {})["unacknowledged"], 0)

    def test_shared_vectors_and_bytes(self) -> None:
        for mcp, db in [(False, "cli"), (True, "mcp")]:
            a, b = self.config("a", db), self.config("b", db)
            outputs = []
            for vector in parse_json((VECTORS / "records.json").read_bytes()):
                name = vector["name"]
                env = parse_json((VECTORS / f"{name}.json").read_bytes())
                sent = self.call(a, "send", env, mcp, freeze=True)
                self.assertEqual(sent["hash"], vector["hash"])
                full = self.call(b, "get", dict(id=env["id"]), mcp, freeze=True)
                self.assertEqual(canonical_json(full["envelope"]),
                                 (VECTORS / f"{name}.canonical").read_bytes())
                outputs.extend([sent, full])
            for op, payload in (("status", {}), ("receive", {}), ("receive", {"view": "full"}),
                                ("prepare_defer", dict(id="msg-001")),
                                ("defer", dict(id="msg-001", until="2027-01-01T01:00:00.000Z")),
                                ("ack", dict(id="msg-001")),
                                ("ack", dict(id="msg-002", disp="declined"))):
                outputs.append(self.call(b, op, payload, mcp, freeze=True))
            for mid, disp in (("msg-001", "handled"), ("msg-002", "declined")):
                state = self.call(a, "outbound", dict(id=mid), mcp, freeze=True)
                self.assertEqual((state["n"], state["disp"]), (2, disp))
                outputs.append(state)
            if not mcp:
                expected = canonical_json(outputs)
            else:
                self.assertEqual(canonical_json(outputs), expected)
            compact = outputs[5]["messages"][1]
            self.assertEqual((compact["rx"], compact["n"], compact["rv"], compact["ev"]),
                             (FIXTURE["ts"], 1, "ref", ["β", "α"]))

    def test_errors_and_invalid_json(self) -> None:
        for op, args, code in [
            ("retry_send", FIXTURE, "retry_unproven"),
            ("send", dict(FIXTURE, f="agent-c"), "out_of_scope"),
            ("send", dict(FIXTURE, t="unknown"), "unknown_id"),
            ("send", dict(FIXTURE, v="c0.3"), "malformed"),
            ("send", dict(FIXTURE, provenance={}), "malformed"),
            ("send", dict(FIXTURE, body="x"*65537), "too_large"),
            ("outbound", dict(id="absent"), "not_found"),
            ("get", dict(id="absent"), "not_found"),
            ("get", dict(id="~msg"), "unknown_id"),
            ("defer", dict(id="msg-001"), "malformed"),
            ("defer", dict(id="msg-001", until=None), "malformed"),
            ("ack", dict(disp="handled"), "malformed"),
            ("receive", dict(include_deferred="yes"), "malformed"),
            ("status", dict(sender="agent-b"), "malformed"),
        ]:
            cli = self.call(self.a, op, args)
            self.assertEqual(cli["error"]["code"], code)
            self.assertEqual(cli, self.call(self.a, op, args, mcp=True))
        for case in parse_json((VECTORS / "rejected.json").read_bytes()):
            if "replace" in case:
                for mcp in (False, True):
                    result = self.call(self.a, "send", FIXTURE | case["replace"], mcp)
                    self.assertEqual(result["error"]["code"], case["code"])
        invalid = [case["input"].encode() for case in
                   parse_json((VECTORS / "rejected.json").read_bytes()) if "input" in case]
        for data in [*invalid, b'{"a":Infinity}', b'{"body":"\xff"}']:
            cli_error = self.invoke(self.a, data, "send")
            self.assertEqual(cli_error.returncode, 2)
            request = (b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
                       b'"params":{"name":"send","arguments":' + data + b'}}\n')
            mcp_error = json.loads(self.invoke(self.a, request).stdout)["error"]
            self.assertEqual(parse_json(cli_error.stdout), mcp_error["data"])
            self.assertEqual(mcp_error["data"]["error"]["code"], "malformed")

    def test_duplicate_under_tighter_policy_both_transports(self) -> None:
        sent = self.call(self.a, "send", FIXTURE)
        tightened = self.config("a", limits=dict(body_bytes=5, sends_per_minute=0))
        for mcp in (False, True):
            self.assertEqual(self.call(tightened, "retry_send", FIXTURE, mcp), dict(sent, duplicate=True))
            self.assertEqual(self.call(tightened, "send", normalize(FIXTURE), mcp),
                             dict(sent, duplicate=True))
            for change, code in ((dict(body="changed"), "conflict"), (dict(body=0), "malformed"),
                                 (dict(id="new", th="new"), "too_large")):
                self.assertEqual(self.call(tightened, "send", FIXTURE | change, mcp)["error"]["code"], code)
        revoked = self.config("a", recipients=[])
        for mcp in (False, True):
            self.assertEqual(self.call(revoked, "send", FIXTURE, mcp)["error"]["code"], "unknown_id")
            self.assertEqual(self.call(self.b, "send", FIXTURE, mcp)["error"]["code"], "out_of_scope")

    def test_transport_bounds_and_mcp_frame_recovery(self) -> None:
        prefix = b" " * (MAX_REQUEST_BYTES + 1)
        result = self.invoke(self.a, prefix + canonical_json(FIXTURE), "send")
        self.assertEqual(parse_json(result.stdout)["error"]["code"], "too_large")
        line = canonical_json(rpc("tools/call", dict(name="send", arguments=FIXTURE))) + b"\n"
        ping = canonical_json(rpc("ping", {}, 2)) + b"\n"
        error, ok = map(json.loads, self.invoke(self.a, prefix + line + ping).stdout.splitlines())
        self.assertEqual(error["error"]["data"], parse_json(result.stdout))
        self.assertEqual(ok["id"], 2)
        self.assertEqual(self.call(self.b, "status", {})["eligible"], 0)

    def test_shared_limits_offline_delivery_and_audit(self) -> None:
        a = self.config("a", limits={"sends_per_minute": 1})
        unsigned = {k: v for k, v in FIXTURE.items() if k != "f"}
        receipt = self.call(a, "send", unsigned, mcp=True)
        self.assertFalse(receipt["duplicate"])
        self.assertEqual(self.call(a, "send", normalize(FIXTURE)), dict(receipt, duplicate=True))
        other = dict(FIXTURE, id="msg-002", th="msg-002")
        for mcp in (True, False):
            self.assertEqual(self.call(a, "send", other, mcp)["error"]["code"], "rate_limited")
            self.assertEqual(self.call(a, "send", dict(FIXTURE, body="change"), mcp)["error"]["code"],
                             "conflict")
        self.assertEqual(self.call(self.b, "status", {})["eligible"], 1)
        self.assertEqual(self.call(self.b, "receive", {})["messages"][0]["id"], "msg-001")
        request = self.call(self.b, "prepare_defer", dict(id="msg-001"), True)
        defer = self.call(self.b, "defer", request, True)
        self.assertTrue(defer["deferred"])
        self.assertEqual(self.call(self.b, "defer", request), defer)
        self.assertEqual(self.call(self.b, "audit", {})["error"]["code"], "out_of_scope")
        admin = self.config("a", admin=True)
        self.assertEqual(self.call(admin, "audit", {})["messages"], 1)

    def test_skill_examples_and_round_trip(self) -> None:
        guide = Path("skills/cans/SKILL.md").read_text()
        first, reply = [parse_json(x.encode()) for x in re.findall(r"```json\n(.*?)\n```", guide, re.S)]
        for mcp in (True, False):
            a, b = self.config("a", str(mcp)), self.config("b", str(mcp))
            self.assertEqual(self.call(a, "send", first, mcp)["seq"], 1)
            self.assertEqual(self.call(b, "status", {}, not mcp)["eligible"], 1)
            received = self.call(b, "receive", {}, not mcp)["messages"][0]
            self.assertEqual(received["body"], first["body"])
            args = dict(id=first["id"])
            request = self.call(b, "prepare_defer", args, not mcp)
            self.assertTrue(self.call(b, "defer", request, not mcp)["deferred"])
            early = self.call(b, "receive", dict(include_deferred=True), not mcp)
            self.assertEqual(early["messages"][0]["n"], 2)
            self.assertEqual(self.call(b, "send", reply, not mcp)["seq"], 2)
            self.assertTrue(self.call(b, "ack", args, not mcp)["acked"])
            self.assertEqual(self.call(a, "receive", {}, mcp)["messages"][0]["re"], first["id"])
            self.assertEqual(self.call(a, "get", args, mcp)["envelope"], normalize(first))
            self.assertTrue(self.call(a, "ack", dict(id=reply["id"], disp="declined"), mcp)["acked"])

    def test_opaque_content_no_execution_listener_or_file_access(self) -> None:
        marker = self.root / "untrusted.artifact"
        body = f"$(touch {marker}) '; DROP TABLE messages; --"
        env = dict(FIXTURE, body=body, art=[str(marker), "https://example.invalid/"], ev=[str(marker)])
        for mcp in (False, True):
            self.assertEqual(self.call(self.a, "send", env, mcp, freeze=True)["seq"], 1)
            result = self.call(self.b, "receive", {}, mcp, freeze=True)
            self.assertEqual(result["messages"][0]["body"], body)
        self.assertFalse(marker.exists())

    def test_sizes(self) -> None:
        plain = {k: v for k, v in FIXTURE.items() if k not in ("ctx", "k")}
        plain["body"] = "hello"
        values: dict[str, list[int]] = {}
        frames = []
        for view in ("compact", "full"):
            a = Adapter.load(str(self.config("a", view)))
            recipient = self.config("b", view)
            b = Adapter.load(str(recipient))
            a = Adapter(replace(a.box, clock=lambda: timestamp(FIXTURE["ts"])))
            send = plain if view == "compact" else normalize(plain)
            samples = {"send": send, "empty status": b.call("status", {}),
                       "empty receive": b.call("receive", {"view": view})}
            a.call("send", send)
            request = rpc("tools/call", dict(name="receive", arguments={"view": view}))
            frame = self.invoke(recipient, canonical_json(request) + b"\n")
            frames.append(len(frame.stdout.rstrip(b"\n")))
            samples["receive"] = parse_json(frame.stdout)["result"]["structuredContent"]
            args = dict(id=plain["id"])
            samples["outbound"] = a.call("outbound", args)
            b.call("ack", args)
            samples["handled"] = a.call("outbound", args)
            for key, data in samples.items():
                values.setdefault(key, []).append(len(canonical_json(data)))
        print("MCP receive frame compact / full (bytes):", frames)
        self.assertEqual(frames, [440, 1464])
        self.assertEqual(values, {"send": [129, 185], "empty status": [291, 291],
                                  "empty receive": [47, 47], "receive": [150, 626],
                                  "outbound": [105, 105], "handled": [132, 132]})
        for label, counts in values.items():
            print(label, "compact / full (bytes, approximate tokens):",
                  " / ".join(f"{n} B, {n / 4:.1f}" for n in counts))

    def test_documented_config_cold_restore_and_release_boundary(self) -> None:
        readme = Path("README.md").read_text()
        self.assertIn("requires the operator's authorization", readme)
        self.assertIn("complete history and privacy review", readme)
        config = parse_json(readme.split("```json\n")[1].split("\n```")[0].encode())
        config["database"] = str(self.root / "mail.db")
        self.a.write_bytes(canonical_json(config))
        self.call(self.a, "send", FIXTURE)
        self.call(self.b, "receive", {})
        request = self.call(self.b, "prepare_defer", {"id": "msg-001"})
        deadline = self.call(self.b, "defer", request)
        with TemporaryDirectory() as restored:
            copy = Path(restored) / "private"
            shutil.copytree(self.root, copy)
            admin = copy / self.a.name
            recipient = copy / self.b.name
            for path in (admin, recipient):
                restored_config = parse_json(path.read_bytes())
                restored_config.update(database=str(copy / "mail.db"), admin=path == admin)
                path.write_bytes(canonical_json(restored_config))
            self.assertEqual(self.call(admin, "audit", {})["messages"], 1)
            self.assertEqual(self.call(recipient, "defer", request), deadline)
            result = self.call(recipient, "receive", {"include_deferred": True})
            self.assertEqual(result["messages"][0]["n"], 2)
        self.assertEqual(self.call(self.b, "status", {})["deferred"], 1)
