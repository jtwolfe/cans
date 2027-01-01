"""Limited release privacy checks for distributed examples.

This does not replace review of the full Git history, metadata and artifacts.
"""
import fnmatch
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ReleaseHygieneTests(unittest.TestCase):
    def test_example_and_documentation_privacy(self) -> None:
        patterns = {
            "home path": (r"(?i)(?:/ho" r"me/|/Us" r"ers/)[a-z0-9_.-]+(?:/|\b)"),
            "email": r"(?i)[\w.+-]+@[\w.-]+\.[a-z]{2,}",
            "private-key marker": r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----",
            "known credential form": (
                r"(?i)\b(?:gh[pousr]_[a-z0-9]{20,}|github_pat_[a-z0-9_]{20,}"
                r"|sk-[a-z0-9_-]{20,}|AIza[0-9a-z_-]{30,}|AKIA[A-Z0-9]{16}"
                r"|xox[baprs]-[a-z0-9-]{10,})\b"),
            "credential in URL": r"(?:https?|ssh)://[^\s/@:]+:[^\s/@]+@",
        }
        files = [ROOT / "README.md", ROOT / "SPEC.md", ROOT / "SECURITY.md",
                 ROOT / "skills/cans/SKILL.md", *sorted((ROOT / "tests/vectors").iterdir())]
        for path in files:
            for label, expression in patterns.items():
                with self.subTest(path=path.relative_to(ROOT), category=label):
                    self.assertFalse(bool(re.search(expression, path.read_text(encoding="utf-8"))),
                                     "Potential private data; review the file locally.")

    def test_host_scheduling_does_not_claim_authority_or_wire_support(self) -> None:
        readme = (ROOT / "README.md").read_text()
        spec = (ROOT / "SPEC.md").read_text()
        skill = (ROOT / "skills/cans/SKILL.md").read_text()
        self.assertIn("does not schedule or wake agents", readme)
        self.assertIn("Optional host scheduling guidance (non-normative)", spec)
        self.assertIn("no more than once per minute for at most", spec)
        self.assertIn("five minutes", spec)
        self.assertIn("not a new wire field", skill)
        self.assertIn("not authorization to", skill)
        self.assertIn("not renew automatically", skill)

    def test_private_runtime_artifacts_ignored(self) -> None:
        patterns = [line.strip() for line in (ROOT / ".gitignore").read_text().splitlines()
                    if line.strip() and not line.startswith("#")]
        for filename in ("mail.sqlite3", "mail.sqlite3-journal", "mail.sqlite3.retries",
                         "mail.sqlite3.retries-journal", "cans-config-a.json", "private.key"):
            with self.subTest(filename=filename):
                self.assertTrue(any(fnmatch.fnmatchcase(filename, p) for p in patterns))


if __name__ == "__main__":
    unittest.main()
