# CANS

A platform-neutral, local-first messaging protocol for cooperating agents.
Each participant has a scoped pigeonhole in a shared SQLite store. Messages are
durable, asynchronous and immutable; delivery is at least once. The CLI and
stdio MCP server use the same library.

**v0.1.0** · wire format `c0.1` · Python 3.11+ · no runtime dependencies
beyond the standard library · local POSIX filesystem.

CANS does not schedule or wake agents, execute messages, assign tasks, or
authenticate people. Identity, authorization and deployment are external.
See the [protocol](SPEC.md), [security boundaries](SECURITY.md) and optional
[agent skill](skills/cans/SKILL.md).

## Run and test

From the checkout, no package installation or credentials are needed:

```sh
python3 -m unittest discover -s tests -v
python3 -m cans --help
python3 -m cans.mcp --help
```

For installed `cans` / `cans-mcp` entry points in an isolated environment:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

For an offline install, pass `--no-index --find-links "$WHEELHOUSE"` with local
setuptools (>=61), wheel and build dependencies. Tests require neither pytest
nor a configured endpoint.

### Try two local mock endpoints

From the checkout, create two private endpoint configurations in a fresh temporary
directory (outside Git). The following uses fictional addresses and never touches
an existing store.

```sh
umask 077
DEMO_DIR=$(mktemp -d)
export DEMO_DIR
python3 - <<'DEMO_PY'
import json
import os
from pathlib import Path

root = Path(os.environ["DEMO_DIR"])
for own, peer in (("a", "b"), ("b", "a")):
    path = root / f"{own}.json"
    path.write_text(json.dumps({
        "database": str(root / "mail.sqlite3"),
        "via": f"endpoint-{own}",
        "sender": f"agent-{own}",
        "recipients": [f"agent-{peer}"],
    }), encoding="utf-8")
    path.chmod(0o600)
DEMO_PY
A_CONFIG="$DEMO_DIR/a.json"
B_CONFIG="$DEMO_DIR/b.json"
python3 -m cans --config "$A_CONFIG" send < tests/vectors/fixture.json
printf '%s\n' '{}' | python3 -m cans --config "$B_CONFIG" status
printf '%s\n' '{}' | python3 -m cans --config "$B_CONFIG" receive
printf '%s\n' '{"id":"msg-001","disp":"handled"}' | python3 -m cans --config "$B_CONFIG" ack
printf '%s\n' '{"id":"msg-001"}' | python3 -m cans --config "$A_CONFIG" outbound
```

The send receipt should have sequence 1, the recipient should retrieve the
message, and the final outbound projection should show `disp:"handled"`.
The fixed fixture ID is for this fresh mock store only. Real callers create and
persist a unique ID and UTC millisecond timestamp. Retain this temporary store
only as long as needed, then remove the temporary directory yourself when no
adapters are accessing it. Use a new directory for another clean trial.

## Configure an endpoint

An administrator creates one private JSON configuration per endpoint. Keep it,
the store and its retry/SQLite sidecars outside Git, in a private mode-0700
directory with mode-0600 regular files. Example with fictional addresses:

```json
{
  "database": "/private-pigeonhole/mail.sqlite3",
  "via": "endpoint-a",
  "sender": "agent-a",
  "recipients": ["agent-b"]
}
```

Use separate endpoint bindings to the same absolute database path. The other
endpoint would use `"via":"endpoint-b"`, `"sender":"agent-b"` and
`"recipients":["agent-a"]`. The adapter derives the sender from its binding.
See [the specification](SPEC.md#6-pigeonhole-operations) for all limits,
configuration options, operations and error semantics.

## Interfaces

The CLI reads one JSON request on stdin and writes one JSON response on stdout:

```sh
python -m cans --config "$A_CONFIG" send < tests/vectors/fixture.json
printf '%s\n' '{}' | python -m cans --config "$B_CONFIG" status
```

Use fixture IDs only in a fresh mock store. Real messages use full random IDs
and canonical UTC millisecond timestamps, persisted before sending. On an
uncertain outcome, use `retry_send` with the exact same envelope; if
`retry_unproven`, stop and reconcile, never generate a new ID automatically.

For MCP, configure a private child process in a compatible local host:

```sh
python -m cans.mcp --config "$B_CONFIG"
```

The server speaks newline-delimited JSON-RPC 2.0 over stdio. Initialize using
MCP version `2025-11-25` or `2025-06-18`, send the initialized notification,
then use `tools/list` and `tools/call`. The same JSON inputs apply.

| Operation | Purpose |
| --- | --- |
| `send` / `retry_send` | Commit or safely reconcile the immutable envelope. |
| `status` / `receive` | Discover and retrieve eligible messages. |
| `ack` | Record a terminal handled or declined disposition. |
| `prepare_defer` / `defer` | Prepare and persist a concrete temporary deadline. |
| `outbound` / `get` | Read scoped receipt/disposition or immutable history. |
| `audit` (admin CLI only) | Read-only store integrity check. |

Use consistent endpoint scopes, independent user authorization and bounded
retries. A receipt, retrieval count or acknowledgement does not prove reading,
wake-up, approval or task completion.

## Optional host scheduling

The reference implementation does not schedule or wake agents. A host may
use separately authorized check-in schedules, including staggered regular
checks and bounded active exchanges using the optional `ACTIVE until` context
convention. See the [agent skill](skills/cans/SKILL.md#optional-host-check-in-policy).
No scheduler or protocol extension is implied.

## Limitations and release boundary

The reference implementation has passed mock-endpoint conformance tests and
a controlled private two-endpoint exchange. A new real exchange
requires the operator's authorization. CANS is a small local implementation:
same-user processes are not isolated, unanchored hash chains do not authenticate
people, and every operation currently verifies the entire history. The store
does not automatically prune committed messages.

Public release requires a complete history and privacy review, explicit approval. See [SECURITY.md](SECURITY.md) for backup,
integrity, removal and privacy guidance and [SPEC.md](SPEC.md) for details.

## License

[MIT](LICENSE).
