"""Masking and review with generated files and stand-in agents."""

import json
import os
import subprocess
import sys
import unittest

from helpers import ROOT, Sandbox
import redact
import test_mask2
from test_catchup import add_entry, talk
from test_chat_evidence import book, git, repo
from test_evidence1 import reply, saved_tool
from test_p5_send import last_prompt
from test_review import line_mode, preview
from test_step16 import turns


SECRET_VALUES = ("EscReadPass37061", "EscReadKey37162", "EscHerePass37263")
MARK = "[redacted: secret]"
INNER = {"password": SECRET_VALUES[0], "api_key": SECRET_VALUES[1], "next": "ordinary"}
NESTED = json.dumps({"record": json.dumps(INNER)})
TWICE = json.dumps({"record": NESTED})
ESCAPED_HEREDOC = r'{\"password\":\"EscHerePass37263\"}'
REFERENCES = """API_KEY=${TOKEN}
API_KEY=$TOKEN
secret = fixture_value
token = config.token_2
password = settings.password
password = os.environ["KEY"]
secret = get_secret()
X-API-Key: ${TEST_API_KEY}
Cookie: session=${TEST_SESSION}
Authorization: Bearer ${TEST_BEARER}"""
SUBFOLDER_SECRET = "generated_alpha_file.txt"


def set_commands(box, *commands):
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(box.workspace)) for command in commands])


def review_fixture(box):
    root = box.workspace
    (root / "note.txt").write_text("before")
    (root / "old.txt").write_text("rename me")
    (root / "mode.sh").write_text("#!/bin/sh\n")
    (root / "mode.sh").chmod(0o644)
    (root / "in-real").mkdir()
    (root / "in-real/linked.txt").write_text("before")
    (root / "in-link").symlink_to("in-real", target_is_directory=True)
    outside = box.dir / "outside"
    outside.mkdir()
    (outside / "sibling.txt").write_text("before")
    (root / "out-link").symlink_to(outside, target_is_directory=True)
    (root / "nested").mkdir()
    (root / "nested/checked.py").write_text("# generated check target\n")
    (root / "nested/test_generated.py").write_text(
        "import unittest\nfrom pathlib import Path\n"
        "class Generated(unittest.TestCase):\n"
        "    def test_file(self):\n"
        "        self.assertTrue(Path('checked.py').is_file())\n")
    repo(root, ".")
    set_commands(box,
                 "sleep .25; printf after > note.txt; printf new > created.txt; git mv old.txt renamed.txt",
                 "chmod +x mode.sh; mkdir -p folder-only; exit 7",
                 "printf outside > out-link/sibling.txt; printf inside > in-link/linked.txt",
                 "cd nested && /usr/bin/python3 -m unittest -q",
                 "sleep 1.18; rm nested/checked.py")


def filename_fixture(box):
    (box.workspace / "make-names.py").write_text(
        "from pathlib import Path\n"
        "Path('silver').mkdir()\n"
        f"Path('silver/API_KEY={SUBFOLDER_SECRET}').write_text('first')\n"
        "Path('silver/API_KEY=generated_beta_file.txt').write_text('second')\n")
    set_commands(box, "sleep .15; /usr/bin/python3 make-names.py")


class Mask3(unittest.TestCase):
    def test_escaped_assignments_keep_both_levels_and_stream_splits(self):
        expected = json.dumps({"record": json.dumps(dict(INNER, password=MARK, api_key=MARK))})
        for raw, masked in ((NESTED, expected), (TWICE, json.dumps({"record": expected}))):
            for mask in (redact.text, redact.terminal, redact.command):
                with self.subTest(mask=mask.__name__, raw=raw):
                    self.assertEqual(mask(raw), masked)
                    self.assertEqual(mask(masked), masked)
            stream = redact.Stream()
            self.assertEqual("".join(stream.feed(char) for char in raw) + stream.end(), masked)
        self.assertEqual(redact.command(ESCAPED_HEREDOC), ESCAPED_HEREDOC.replace(SECRET_VALUES[2], MARK))

    def test_escaped_tool_output_is_masked_on_both_agents_and_in_packs(self):
        test_mask2.Handoffs().check_handoffs(
            "\n".join((NESTED, TWICE, ESCAPED_HEREDOC)), SECRET_VALUES)

    def test_code_and_shell_references_stay_readable_in_evidence_and_fresh(self):
        command = f"cat <<'END'\n{REFERENCES}\nEND\npassword='LiteralPass37464'; exit 7"
        for agent, recipient in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(agent=agent), Sandbox(FAKE_REVIEW_COMMAND=command) as box:
                ws, live = reply(box, "Generated code [fake:review]", agent)
                other = add_entry(box, ws, recipient)
                expanded = line_mode(box, f"/resume {ws.session}", "/evidence")
                fresh = line_mode(box, f"/resume {other.session}", "/fresh show")
                references = REFERENCES.splitlines()
                for reference in references[:3]:
                    with self.subTest(surface="live", reference=reference):
                        self.assertIn(reference, live)
                before = len(turns(box))
                for session, command_line in (
                    (other.session, "/catchup send Continue the generated code fixture"),
                    (ws.session, f"/review {recipient}"),
                    (other.session, "/fresh Continue the generated code fixture"),
                ):
                    line_mode(box, f"/resume {session}", command_line)
                sent = turns(box)[before:]
                self.assertEqual([agent for agent, _, _ in sent], [recipient] * 3)
                surfaces = (
                    ("compact", saved_tool(box, ws)["summary"]),
                    ("reopened evidence", expanded),
                    ("fresh preview", fresh),
                    *((name, pack) for name, (_, _, pack) in zip(
                        ("catch-up received", "review received", "fresh received"), sent)),
                )
                for name, surface in surfaces:
                    with self.subTest(surface=name):
                        for reference in references[2:] + references[:2]:
                            self.assertIn(reference, surface)
                        self.assertIn(MARK, surface)
                        self.assertNotIn("LiteralPass37464", surface)

    def test_nested_filenames_are_masked_in_saved_evidence_awareness_and_find(self):
        with Sandbox(awareness=True) as box:
            filename_fixture(box)
            ws, _ = reply(box, "Your task: silver [fake:bookliteral]", "claude")
            other = add_entry(box, ws, "codex")
            talk(other, "Your task: quartz [fake:bookquiet]")
            detail, listed = (
                subprocess.check_output(
                    [sys.executable, str(ROOT / "cli.py"), "--db", str(box.db_path), "find", *args],
                    cwd=box.workspace, text=True, timeout=10)
                for args in (("--turn", str(ws.turn_id)), ("api_key",)))
            evidence = line_mode(box, f"/resume {ws.session}", "/evidence")
            for name, surface in (
                ("saved paths", str(book(box, ws.turn_id)["files"])),
                ("awareness", last_prompt(box, "codex")),
                ("evidence", evidence), ("find detail", detail), ("find list", listed),
            ):
                with self.subTest(surface=name):
                    self.assertIn("silver/API_KEY=" + MARK, surface)
                    self.assertNotIn(SUBFOLDER_SECRET, surface)
                    self.assertNotIn("generated_beta_file.txt", surface)

    def test_review_shows_content_and_executable_mode_with_directory_links(self):
        for agent, recipient in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(agent=agent), Sandbox() as box:
                review_fixture(box)
                ws, _ = reply(box, "Generated Git move and checks [fake:bookliteral]", agent)
                ground = git(box, "diff")
                for expected in ("+after", "new mode 100755", "deleted file mode", "+inside"):
                    self.assertIn(expected, ground)
                self.assertEqual((box.dir / "outside" / "sibling.txt").read_text(), "outside")
                add_entry(box, ws, recipient)
                shown = preview(box, ws)
                before = len(turns(box))
                line_mode(box, f"/resume {ws.session}", f"/review {recipient}")
                (_, _, sent), = turns(box)[before:]
                for name, pack in (("preview", shown), ("received", sent)):
                    with self.subTest(surface=name):
                        for line in ("+after", "new mode 100755", "deleted file mode", "+inside"):
                            self.assertIn(line, pack)
                        self.assertNotIn("File details unavailable.", pack)
                        self.assertNotIn("sibling.txt\n", pack.partition("Commands xframe saw")[0])
