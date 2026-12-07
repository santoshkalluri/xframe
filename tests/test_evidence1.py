"""Evidence regressions using generated output and the stand-in agents."""

import asyncio
from contextlib import redirect_stdout
import io
import json
import os
import subprocess
import unittest

from helpers import ROOT, Sandbox

import chat_evidence
import history
import linemode
import redact
from test_chat_evidence import book, plain
from test_review import line_mode
from ui.app import render_turn
from ui.items import ToolState
from ui.theme import Glyphs
from workspace import Recorder, Workspace


def reply(box, prompt, agent="codex"):
    ws = Workspace(box.db, box.workspace)
    ws.set_agent(agent)
    output = io.StringIO()
    with redirect_stdout(output):
        asyncio.run(linemode.turn(ws, prompt))
    return ws, output.getvalue()


def saved_tool(box, ws):
    return next(data for kind, data in history.turn_events(box.db, ws.turn_id) if kind == "tool_end")


class Evidence(unittest.TestCase):
    def test_quoted_cookies_in_live_output_command_and_saved_events(self):
        command = """printf '%s\\n' 'Cookie: "generated-double"; theme=dark' "Set-Cookie: 'generated-single'; Path=/" 'Cookie: generated-bare'; exit 7"""
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent), Sandbox(FAKE_REVIEW_COMMAND=command) as box:
                ws, live = reply(box, "Print cookies [fake:review]", agent)
                saved = saved_tool(box, ws)
                details = str(chat_evidence.details(book(box)))
                for source in (live, saved["output"], saved["summary"], saved["shell"], details):
                    self.assertIn("[redacted: cookie]", source)
                    self.assertNotRegex(source, r"generated-(?:double|single|bare)|theme=dark|Path=/")

    def test_quoted_authorization_and_key_headers(self):
        headers = (
            ('Authorization: Bearer "fixture-first with space"', "fixture-first"),
            ("Authorization: Basic 'Zml4dHVyZQ=='", "Zml4dHVyZQ=="),
            ('Authorization: "Bearer fixture-second"', "fixture-second"),
            ("Authorization: 'Basic Zml4dHVyZTI='", "Zml4dHVyZTI="),
            ('X-API-Key: "x y"', "x y"),
            ("X-Auth-Token: 'u v'", "u v"),
            ('X-Access-Token: "fixture-third"', "fixture-third"),
            ("X-API-Token: 'fixture-fourth'", "fixture-fourth"),
        )
        for header, value in headers:
            with self.subTest(header=header):
                for mask in (redact.terminal, redact.command):
                    masked = mask(header)
                    self.assertIn("[redacted:", masked)
                    self.assertNotIn(value, masked)
                    self.assertEqual(mask(masked), masked)
        encoded = json.dumps({"Cookie": "sid=generated-cookie", "X-API-Key": "generated-key", "status": 200})
        self.assertEqual(json.loads(redact.terminal(encoded)),
                         {"Cookie": "[redacted: cookie]", "X-API-Key": "[redacted: secret]", "status": 200})

    def test_multiline_cookie_command_keeps_its_saved_label(self):
        command = ('cat <<\'END\'\nCookie: "generated-cookie"\n'
                   "Set-Cookie: 'generated-set-cookie'\nEND\nexit 7")
        with Sandbox(FAKE_REVIEW_COMMAND=command) as box:
            ws, live = reply(box, "Print cookies from a here-document [fake:review]")
            summary = saved_tool(box, ws)["summary"]
            self.assertIn("Set-Cookie: [redacted: cookie] END exit 7", summary)
            self.assertIn(summary, live)
            self.assertNotIn("generated-", summary)

    def test_live_and_reopened_tool_output_keep_python_references(self):
        with Sandbox(FAKE_REVIEW_COMMAND="cat sample.py; exit 7") as box:
            (box.workspace / "sample.py").write_text(
                "secret = fixture_value\ntoken = config.token_2\nsecret = 'generated-literal'\n")
            ws, live = reply(box, "Print generated Python source [fake:review]")
            (turn, logged), = history.load(box.db, ws.session)[0]
            tool, = (row.data for row in render_turn(Glyphs(True), turn, logged)
                     if isinstance(getattr(row, "data", None), ToolState))
            replay = tool.output
            for source in (replay, live, saved_tool(box, ws)["output"]):
                self.assertIn("secret = fixture_value", source)
                self.assertIn("token = config.token_2", source)
                self.assertIn("secret = '[redacted: secret]'", source)
                self.assertNotIn("generated-literal", source)

    def test_look_only_requests_can_name_files(self):
        with Sandbox(FAKE_MODE="review", FAKE_REVIEW_WRITE="1") as box:
            for prompt in ("Please inspect sample.py and do not edit it",
                           "Check this Python file (sample.py) without editing it",
                           "Read README.md only"):
                with self.subTest(prompt=prompt):
                    (box.workspace / "reviewer.txt").unlink(missing_ok=True)
                    _, live = reply(box, prompt)
                    self.assertIn("you asked for a check · 1 file changed", live)
            for prompt in ("Please inspect sample.py and fix it", "Read README.md. Edit it.",
                           "Check this Python file (sample.py) then write a patch"):
                self.assertFalse(chat_evidence.look_only(prompt), prompt)

    def test_command_writes_through_an_outside_directory_link(self):
        with Sandbox(FAKE_REVIEW_COMMAND="sleep .2; printf outside > 'directory-link/outside.txt'; "
                                         "printf inside >> inside-link/inside.txt") as box:
            outside = box.dir / "outside"
            inside = box.workspace / "inside"
            for directory in (outside, inside):
                directory.mkdir()
            (box.workspace / "directory-link").symlink_to(outside)
            (box.workspace / "inside-link").symlink_to(inside)
            (outside / "outside.txt").write_text("before")
            (inside / "inside.txt").write_text("before")
            plain(box, "review")
            self.assertEqual((outside / "outside.txt").read_text(), "outside")
            self.assertEqual((inside / "inside.txt").read_text(), "beforeinside")
            saved = book(box)
            self.assertEqual([row["path"] for row in saved["files"]], ["inside/inside.txt"])
            self.assertRegex(" ".join(saved["notes"]), r"directory link.*outside.*not checked")

    def test_scoped_git_note_allows_ignored_files_seen_by_commands(self):
        with Sandbox() as box:
            root = box.workspace
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            (root / ".gitignore").write_text("/excluded/\n")
            excluded = root / "excluded"
            excluded.mkdir()
            (excluded / "hidden.txt").write_text("before")
            ballast = root / "ballast"
            ballast.mkdir()
            for index in range(5010):
                (ballast / str(index)).touch()
            subprocess.run(["git", "check-ignore", "-q", "excluded/hidden.txt"], cwd=root, check=True)
            command = "cd excluded && printf after > hidden.txt"
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(root))])
            plain(box, "bookliteral")
            saved = book(box)
            self.assertEqual(saved["method"], "where-the-reply-worked")
            self.assertIn(("excluded", "hidden.txt"), [(r["project"], r["path"]) for r in saved["files"]])
            self.assertIn("without using Git's ignore rules", saved["notes"][0])

    def test_codex_without_a_result_is_recorded_as_crashed(self):
        for mode, expected in (("noresult", "crashed"), ("crash", "crashed"), ("bookfail", "failed")):
            with self.subTest(mode=mode), Sandbox() as box:
                ws, _ = plain(box, mode)
                row = box.db.execute("SELECT outcome FROM turns WHERE id=?", (ws.turn_id,)).fetchone()
                self.assertEqual(row["outcome"], expected)

    def test_plain_help_and_readme_explain_evidence_shortcuts(self):
        with Sandbox() as box:
            output = line_mode(box, "Plain book [fake:book]", "Plain quiet [fake:bookquiet]",
                               "/evidence all", "/evidence earlier", "/evidence 2", "/help")
        self.assertIn("Files changed during this reply", output)
        self.assertIn("2  Plain book", output)
        expected = "/evidence earlier lists recent replies by number."
        self.assertIn(expected, output)
        readme = (ROOT / "README.md").read_text().replace("`", "")
        self.assertIn(expected, readme)
        self.assertIn("/evidence all prints the usage for /evidence N", output)

    def test_hard_kill_docs_describe_lost_tail_unfinished_turn_and_evidence(self):
        self.assertEqual(Recorder.CHECKPOINT_SECONDS, 1)
        for path in (ROOT / "docs/STATUS.md", ROOT / "README.md"):
            with self.subTest(path=path.name):
                text = " ".join(path.read_text().split())
                self.assertIn("about once a second", text)
                self.assertIn("lose the last second or two of visible text", text)
                self.assertIn("the turn never finished", text)
                self.assertIn("has no evidence record", text)


if __name__ == "__main__":
    unittest.main()
