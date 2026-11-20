"""Tests for review4.modules.secrets (item 40).

scan_text is unit-tested directly (fast, no snapshot). One module-level
test runs the module over a synthetic diff packet to check the added-lines
scan, the cap, and that no secret value ever reaches the summary.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from review4.diffparse import parse_diff
from review4.modules import secrets as secrets_mod
from review4.modules.base import ModuleContext

AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
GH_TOKEN = "ghp_" + "a" * 36
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart"
HIGH_ENTROPY = "K7m9Qw2xR8vN4pL6sT1yU5aB3eF0gH9jD"


class TestScanText(unittest.TestCase):
    def test_named_patterns(self):
        cases = [
            (f'const k = "{AWS_KEY}";', "aws_access_key"),
            (f'const t = "{GH_TOKEN}";', "github_token"),
            (f'const t = "{JWT}";', "jwt"),
            ('const k = "xoxb-123456789012-abcdefghij";', "slack_token"),
            ("-----BEGIN RSA PRIVATE KEY-----", "private_key"),
            ('const apiKey = "sk_live_9f2Kd8xQ1mZ";', "api_key_assignment"),
            ('const u = "postgres://bob:s3cretpass@db:5432/app";',
             "connection_string"),
        ]
        for text, name in cases:
            found = secrets_mod.scan_text(text)
            self.assertIn(name, [n for n, _ in found], text)

    def test_high_entropy_string(self):
        found = secrets_mod.scan_text(f'const s = "{HIGH_ENTROPY}";')
        self.assertIn("high_entropy_string", [n for n, _ in found])

    def test_no_false_positives(self):
        clean = [
            'const greeting = "hello world, this is a normal sentence";',
            'const path = "/usr/local/bin/review4";',
            'const url = "https://example.com/api/v1/status";',
            'const word = "aaaaaaaaaaaaaaaaaaaa";',
            'const num = "12345678901234567890";',
            "export const x = 1;",
        ]
        for text in clean:
            self.assertEqual(secrets_mod.scan_text(text), [], text)

    def test_redaction_never_shows_full_value(self):
        for name, value in [("aws_access_key", AWS_KEY),
                            ("github_token", GH_TOKEN),
                            ("high_entropy_string", HIGH_ENTROPY)]:
            redacted = secrets_mod._redacted(value)
            self.assertNotIn(value, redacted)
            self.assertNotIn(value[4:-2], redacted)
            self.assertTrue(redacted.startswith(value[:4]))
            self.assertTrue(redacted.endswith(value[-2:]))


class TestSecretsModule(unittest.TestCase):
    def _run(self, diff_text: str):
        packet = parse_diff(diff_text)
        ctx = ModuleContext(snapshot_dir="/nonexistent", diff=packet,
                            shared={}, rules=[], config={}, log=[])
        return secrets_mod.run(ctx)

    def test_added_lines_scanned_removed_lines_ignored(self):
        diff = (
            "diff --git a/src/a.ts b/src/a.ts\n"
            "--- a/src/a.ts\n"
            "+++ b/src/a.ts\n"
            "@@ -1,2 +1,3 @@\n"
            " export const a = 1;\n"
            f'-const old = "{AWS_KEY}";\n'
            f'+const k = "{AWS_KEY}";\n'
            f'+const s = "{HIGH_ENTROPY}";\n')
        res = self._run(diff)
        self.assertEqual(res.status, "done")
        # One hit for the added AWS key; the removed line is not scanned.
        # The high-entropy string is a second hit.
        self.assertEqual(len(res.items), 2)
        self.assertEqual(res.items[0].kind, "secret")
        self.assertEqual(res.items[0].file, "src/a.ts")
        self.assertEqual(res.items[0].line, 2)
        for it in res.items:
            self.assertNotIn(AWS_KEY, it.summary)
            self.assertNotIn(HIGH_ENTROPY, it.summary)
            self.assertEqual(it.confidence, "heuristic")

    def test_clean_diff_reports_nothing(self):
        diff = (
            "diff --git a/src/a.ts b/src/a.ts\n"
            "--- a/src/a.ts\n"
            "+++ b/src/a.ts\n"
            "@@ -1,1 +1,2 @@\n"
            " export const a = 1;\n"
            '+export const b = "hello world";\n')
        res = self._run(diff)
        self.assertEqual(res.status, "done")
        self.assertEqual(res.items, [])

    def test_lock_files_are_not_scanned(self):
        # A lockfile integrity hash looks like a high-entropy secret;
        # it must not be reported, and must not eat the item cap.
        diff = (
            "diff --git a/package-lock.json b/package-lock.json\n"
            "--- a/package-lock.json\n"
            "+++ b/package-lock.json\n"
            "@@ -1,1 +1,2 @@\n"
            " {\n"
            f'+  "integrity": "sha512-{HIGH_ENTROPY}==",\n'
            "diff --git a/yarn.lock b/yarn.lock\n"
            "--- a/yarn.lock\n"
            "+++ b/yarn.lock\n"
            "@@ -1,1 +1,2 @@\n"
            " # yarn lockfile\n"
            f'+  integrity sha512-{HIGH_ENTROPY}==\n'
            "diff --git a/src/a.ts b/src/a.ts\n"
            "--- a/src/a.ts\n"
            "+++ b/src/a.ts\n"
            "@@ -1,1 +1,2 @@\n"
            " export const a = 1;\n"
            f'+const k = "{AWS_KEY}";\n')
        res = self._run(diff)
        self.assertEqual(res.status, "done")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].file, "src/a.ts")
        self.assertEqual(res.details["lock_files_skipped"], 2)


if __name__ == "__main__":
    unittest.main()
