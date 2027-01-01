"""Local MCP tools over newline-delimited JSON-RPC 2.0 on standard streams."""
import json
import sys
from typing import Any

from . import __version__
from .adapter import MAX_REQUEST_BYTES, OPERATIONS, Adapter, parse_request, parser
from .errors import CansError
from .protocol import canonical_json
from .schemas import TOOLS

VERSIONS = ("2025-11-25", "2025-06-18")
JSON = dict[str, Any]


def error(rid: Any, code: int, message: str, data: JSON | None = None) -> JSON:
    detail: JSON = dict(code=code, message=message)
    if data:
        detail["data"] = data
    return dict(jsonrpc="2.0", id=rid, error=detail)


def dispatch(adapter: Adapter, request: Any) -> JSON | None:
    if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
            or type(request.get("method")) is not str
            or ("id" in request and type(request["id"]) not in (int, str))):
        return error(None, -32600, "Invalid Request")
    if "id" not in request:
        # Notifications (including initialized and cancelled) never invoke a tool.
        return None
    rid, method = request["id"], request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return error(rid, -32602, "Invalid params")
    result: JSON
    if method == "initialize":
        version = params.get("protocolVersion")
        result = dict(protocolVersion=version if version in VERSIONS else VERSIONS[0],
                      capabilities={"tools": {"listChanged": False}},
                      serverInfo={"name": "cans", "version": __version__})
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        if (not isinstance(name, str) or name not in OPERATIONS
                or params.keys() - {"name", "arguments", "_meta"}):
            return error(rid, -32602, "Invalid tool or params")
        try:
            output = adapter.call(name, params.get("arguments", {}))
        except CansError as exc:
            output = exc.result()
        result = dict(content=[dict(type="text", text=canonical_json(output).decode())],
                      isError="error" in output, structuredContent=output)
    else:
        return error(rid, -32601, "Method not found")
    return dict(jsonrpc="2.0", id=rid, result=result)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser("cans-mcp", "CANS v0.1 local pigeonhole server over stdio MCP").parse_args(argv)
        adapter = Adapter.load(args.config)
    except CansError as exc:
        print(canonical_json(exc.result()).decode(), file=sys.stderr)
        return 1
    stream = sys.stdin.buffer
    while line := stream.readline(MAX_REQUEST_BYTES + 1):
        if len(line) > MAX_REQUEST_BYTES and not line.endswith(b"\n"):
            # Discard the rest of this frame without dispatching a suffix as another call.
            while chunk := stream.readline(MAX_REQUEST_BYTES):
                if chunk.endswith(b"\n"):
                    break
        try:
            response = dispatch(adapter, parse_request(line))
        except CansError as exc:
            response = error(None, -32700, "Parse error", exc.result())
        if response is not None:
            # The outer JSON-RPC frame permits negative error codes, unlike CANS.
            frame = json.dumps(response, ensure_ascii=False, allow_nan=False,
                               sort_keys=True, separators=(",", ":"))
            sys.stdout.buffer.write(frame.encode() + b"\n")
            sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
