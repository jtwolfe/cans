"""Shared adapter configuration and operation dispatch."""
import argparse
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import client
from .database import Record, audit, private_file
from .errors import CansError, UnavailableError, malformed
from .protocol import Limits, parse_json
from .store import Endpoint, Mailbox

# Allow escaped wire-sized envelopes plus JSON-RPC framing, independent of send policy.
MAX_REQUEST_BYTES = 1_048_576


def parse_request(data: bytes) -> Any:
    if len(data) > MAX_REQUEST_BYTES:
        raise CansError("too_large", "Request exceeds transport limit")
    return parse_json(data)


OPERATIONS = {
    "send": set(),
    "retry_send": set(),
    "receive": {"limit", "thread", "view", "include_deferred"},
    "ack": {"id", "disp"},
    "prepare_defer": {"id"},
    "defer": {"id", "until"},
    "status": {"since", "limit"},
    "get": {"id"},
    "outbound": {"id"},
}


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise malformed("Invalid command arguments")


def parser(prog: str, description: str) -> Parser:
    result = Parser(prog=prog, description=description, allow_abbrev=False)
    result.add_argument("--config", default=os.environ.get("CANS_CONFIG"),
                        help="private local endpoint JSON file (default CANS_CONFIG)")
    return result


@dataclass(frozen=True)
class Adapter:
    box: Mailbox
    admin: bool = False

    @classmethod
    def load(cls, config: str | None) -> "Adapter":
        if not config:
            raise UnavailableError()
        try:
            path = Path(config).absolute()
            private_file(path)
            options = parse_json(path.read_bytes())
            fields = {"database", "via", "sender", "recipients", "registry", "admin",
                      "limits", "timeout_ms"}
            if (not isinstance(options, dict) or options.keys() - fields
                    or type(options.get("database")) is not str
                    or type(options.get("admin", False)) is not bool):
                raise malformed("Invalid endpoint configuration")
            endpoint = Endpoint(options["via"], options["sender"], options["recipients"],
                                options.get("registry"))
            database = Path(options["database"])
            if not database.is_absolute() or not database.name:
                raise malformed("Expected absolute database path")
            limits = Limits(**options.get("limits", {}))
            box = Mailbox(database, endpoint, limits, timeout_ms=options.get("timeout_ms", 5000))
            return cls(box, options.get("admin", False))
        except (OSError, RuntimeError) as exc:
            raise UnavailableError() from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise malformed("Invalid endpoint configuration") from exc

    def call(self, operation: str, args: Any) -> Record:
        if type(args) is not dict or operation not in OPERATIONS:
            raise malformed("Invalid tool or arguments")
        if operation in ("send", "retry_send"):
            return client.send(self.box, args, retry=operation == "retry_send")
        if args.keys() - OPERATIONS[operation]:
            raise malformed("Unexpected argument")
        if operation in ("get", "outbound", "ack", "prepare_defer", "defer") and "id" not in args:
            raise malformed("Missing message ID")
        if operation == "prepare_defer":
            return client.prepare_defer(self.box, **args)
        if operation == "defer":
            return client.defer(self.box, **args)
        return {"receive": self.box.receive, "status": self.box.status,
                "get": self.box.get, "ack": self.box.ack,
                "outbound": self.box.outbound}[operation](**args)

    def audit(self, args: Any) -> Record:
        if not self.admin:
            raise CansError("out_of_scope", "Administrator configuration required")
        if args != {}:
            raise malformed("Unexpected audit arguments")
        return audit(self.box.path, self.box.timeout_ms)
