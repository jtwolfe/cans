import json
import os
import subprocess
import sys
import unittest

from cans import WIRE_VERSION
from cans.errors import CansError
from cans.protocol import canonicalize_envelope, decode_envelope, record_hash
from cans.store import Mailbox


# Never inherit a developer's configured endpoint when testing missing configuration.
UNCONFIGURED = {k: v for k, v in os.environ.items() if k != "CANS_CONFIG"}


def run_module(module: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", module, *args], input="{}", capture_output=True,
                          text=True, env=UNCONFIGURED, timeout=10)


class SmokeTests(unittest.TestCase):
    def test_wire_version_and_import(self) -> None:
        self.assertEqual(WIRE_VERSION, "c0.1")
        self.assertTrue(hasattr(Mailbox, "defer"))

    def test_protocol_fail_closed(self) -> None:
        for operation, value in ((canonicalize_envelope, {}), (decode_envelope, b"{}"), (record_hash, {})):
            with self.subTest(operation=operation.__name__), self.assertRaises(CansError):
                operation(value)

    def test_cli_help(self) -> None:
        result = run_module("cans", "--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("CANS", result.stdout)
        self.assertIn("pigeonhole", result.stdout)

    def test_cli_operations_fail_closed(self) -> None:
        for operation in ("send", "retry_send", "receive", "ack", "prepare_defer", "defer",
                          "status", "get", "outbound"):
            with self.subTest(operation=operation):
                result = run_module("cans", operation)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout)["error"]["code"], "unavailable")

    def test_mcp_fail_closed(self) -> None:
        help_result = run_module("cans.mcp", "--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertIn("pigeonhole", help_result.stdout)
        result = run_module("cans.mcp")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("unavailable", result.stderr)
