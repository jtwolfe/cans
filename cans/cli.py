"""One JSON request per invocation."""
import sys

from .adapter import MAX_REQUEST_BYTES, OPERATIONS, Adapter, parse_request, parser
from .errors import CansError
from .protocol import canonical_json


def main(argv: list[str] | None = None) -> int:
    command = parser("cans", "CANS v0.1 local JSON pigeonhole")
    command.epilog = ("Use prepare_defer to make a one-hour request. Save its output and pass "
                      "the same id and UTC until to defer on each attempt. Use retry_send "
                      "with the original envelope after a lost response.")
    command.add_argument("operation", choices=[*OPERATIONS, "audit"])
    try:
        options = command.parse_args(argv)
        adapter = Adapter.load(options.config)
        args = parse_request(sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1))
        result = (adapter.audit(args) if options.operation == "audit"
                  else adapter.call(options.operation, args))
        code = 0
    except CansError as exc:
        result = exc.result()
        code = 2 if exc.code == "malformed" else 1
    sys.stdout.buffer.write(canonical_json(result) + b"\n")
    return code
