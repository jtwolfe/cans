"""Shared wire vectors and field boundaries, SPEC §§3–4 and 9.1."""
import json
import unittest
from pathlib import Path

from cans.errors import CansError
from cans.protocol import (
    MAX_INTEGER, canonical_json, canonicalize_envelope, decode_envelope, parse_json, record_hash,
)

VECTORS = Path(__file__).parent / "vectors"
EXAMPLE = json.loads((VECTORS / "fixture.json").read_bytes())


class ProtocolTests(unittest.TestCase):
    def test_vectors(self) -> None:
        for vector in parse_json((VECTORS / "records.json").read_bytes()):
            name = vector.pop("name")
            data = (VECTORS / f"{name}.json").read_bytes()
            expected = (VECTORS / f"{name}.canonical").read_bytes()
            env = decode_envelope(data)
            self.assertEqual(canonicalize_envelope(env), expected)
            self.assertEqual(canonicalize_envelope(parse_json(data)), expected)
            self.assertEqual(decode_envelope(expected), env)
            self.assertEqual(record_hash(dict(vector, envelope=env)), vector["hash"])
            self.assertEqual(record_hash(dict(vector, envelope=parse_json(data))), vector["hash"])
        self.assertIn((VECTORS / "fixture.canonical").read_bytes(), Path("SPEC.md").read_bytes())

    def test_rejections(self) -> None:
        for case in parse_json((VECTORS / "rejected.json").read_bytes()):
            data = (case["input"].encode() if "input" in case
                    else canonical_json(EXAMPLE | case["replace"]))
            with self.subTest(case=case), self.assertRaises(CansError) as caught:
                decode_envelope(data)
            self.assertEqual(caught.exception.code, case["code"])

    def test_json(self) -> None:
        for data in (b'{"a":{"x":1,"\\u0078":1}}', b'"\xff"', b'\xef\xbb\xbf{}',
                     b'"\\udfff"', b'1e0', b'-Infinity', b'NaN', b'1.2', b'-1',
                     str(MAX_INTEGER + 1).encode(), b'[' * 1500):
            with self.subTest(data=data), self.assertRaises(CansError):
                parse_json(data)
        for value in (1.0, (1,), {1: "key"}, "\ud800", -1, MAX_INTEGER + 1):
            with self.subTest(value=value), self.assertRaises(CansError):
                canonical_json(value)

    def test_fields(self) -> None:
        for key in ("v", "f", "t", "th", "id", "ts", "body"):
            with self.assertRaises(CansError):
                canonicalize_envelope({k: v for k, v in EXAMPLE.items() if k != key})
        for change in ({"ctx": "a\rb"}, {"ctx": "\n"}, {"rv": "ref"}, {"rv": "approved"},
                       {"f": "agent-b"}, {"id": "x" * 129}, {"id": "a/b"}, {"th": "é"},
                       {"refs": ["a b"]}, {"ev": [None]}, {"art": "a"}, {"k": "other"},
                       {"body": "\ud800"}, {"extra": None}, {"re": False}, {"t": ""},
                       {"ts": "2027-02-29T00:00:00.000Z"}, {"ctx": "", "body": ""}):
            with self.subTest(change=change), self.assertRaises(CansError):
                canonicalize_envelope(EXAMPLE | change)
        canonicalize_envelope(dict(EXAMPLE, body="", id="A.0:-_" + "b"*122))
        canonicalize_envelope(dict(EXAMPLE, body="é"*32768, ctx="é"*256, art=["x"*1024]*16))
        for change in ({"body": "é"*32769}, {"ctx": "é"*257}, {"art": ["x"*1025]},
                       {"ev": [""]*17}, {"body": "\0"*22000}):
            with self.assertRaises(CansError) as caught:
                canonicalize_envelope(EXAMPLE | change)
            self.assertEqual(caught.exception.code, "too_large")
