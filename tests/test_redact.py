"""Redaction regression tests with generated secret values."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import redact


class QuotedAssignments(unittest.TestCase):
    def test_masks_entire_quoted_secret_assignment(self):
        examples = (
            ('APP_PASSWORD="first second" after', 'APP_PASSWORD="[redacted: secret]" after'),
            ("'passwd': 'a b', next", "'passwd': '[redacted: secret]', next"),
            ("api key = `first second` after", "api key = `[redacted: secret]` after"),
            (r'secret="first \"second\" third" after', 'secret="[redacted: secret]" after'),
            ('auth_token="first second\nkeep this line', 'auth_token="[redacted: secret]\nkeep this line'),
            ("ACCESS_KEY: 'first second\r\nkeep this line", "ACCESS_KEY: '[redacted: secret]\r\nkeep this line"),
            ("token=`first second\\", "token=`[redacted: secret]"),
        )
        for value, expected in examples:
            with self.subTest(value=value):
                self.assertEqual(redact.text(value), expected)
                self.assertEqual(redact.text(expected), expected)

        self.assertEqual(redact.text('label="first second"'), 'label="first second"')
        self.assertEqual(redact.text("password=first`second"), "password=[redacted: secret]")

    def test_code_is_not_masked_as_a_command(self):
        for code in ("posts.sort(key=lambda post: post.date, reverse=True)", "max(xs, key=len)",
                     "d = dict(key=value, token=tok)", "keys=list(d)"):
            with self.subTest(code=code):
                self.assertEqual(redact.terminal(code), code)
        self.assertEqual(redact.command("cli --api-key mango DB_PASSWORD=z"),
                         "cli --api-key [redacted: secret] DB_PASSWORD=[redacted: secret]")
