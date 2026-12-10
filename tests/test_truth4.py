"""Regression checks for saved reply selection, masking, and check timing."""

import asyncio
import io
import json
import os
import shlex
import sys
import unittest
from contextlib import redirect_stdout

from helpers import Sandbox
from test_app import until
from test_catchup import add_entry
from test_chat_evidence import plain
from test_p6_structure import line_view, source_repo
from test_review import line_mode, plain_source, preview
from test_step16 import run, send, settle, to
from test_structure2 import AFTER, BEFORE, edit, literal

import catchup
import sessions
import linemode
import redact
import review
from workspace import Workspace


LOOK_REQUESTS = (
    "Do not change anything, even if a fix is obvious.",
    "Read notes.txt and nothing else.",
    "Read notes.txt. Leave every file untouched.",
)
SPLIT_CASES = (
    ('{"token":\n  "demoJSTokenD851028"}', '{"token":\n  "[redacted: secret]"}'),
    ('Authorization: Bearer\n  newlineBearerK048231', 'Authorization: Bearer\n  [redacted: token]'),
    ('"Authorization: Bearer"\nnewlineBearerK048231', '"Authorization: Bearer"\n[redacted: token]'),
    ('"Authorization: Bearer"\nvalue', '"Authorization: Bearer"\n[redacted: token]'),
    ('curl -H "Authorization: Bearer\nvalue" https://example.invalid',
     'curl -H "Authorization: Bearer\n[redacted: token]" https://example.invalid'),
    ('password = """\nnewlinePassS841037\n"""', 'password = """\n[redacted: secret]\n"""'),
    ('password="""\nnewlinePassS841037\n"""', 'password="""\n[redacted: secret]\n"""'),
    ("password = '''first\nsecond'''", "password = '''[redacted: secret]'''"),
    ('{"title":\n  "ordinary text"}', None),
    ('Authorization: Bearer\nThen continue with the next step.', None),
    ('description = """\nordinary text\n"""', None),
    ('secret = input()\ntoken = self.token', None),
)
REFERENCE_CASES = (
    ('curl -H "X-API-Key: ${NAME}" https://example.invalid', None),
    ('curl -H "Cookie: $NAME" https://example.invalid', None),
    ('curl -H "Cookie: session=$NAME" https://example.invalid', None),
    ('curl -H "Cookie: session=$NAME; private=literal" https://example.invalid',
     'curl -H "Cookie: [redacted: cookie]" https://example.invalid'),
    ('secret = alpha_77785193394671919', 'secret = [redacted: secret]'),
    ('secret = Tq4x9417Y19587531', 'secret = [redacted: secret]'),
    ('secret = session_value\npassword = input()\ntoken = self.token', None),
    ('secret = self.version_202612071234', None),
)


def turn(ws, prompt):
    output = io.StringIO()
    with redirect_stdout(output):
        asyncio.run(linemode.turn(ws, prompt))
    return output.getvalue()


class Truth4(unittest.TestCase):
    def test_defaults_skip_catchup_handover_and_review(self):
        with Sandbox() as box:
            literal(["printf work > ordinary.txt"])
            claude, _ = plain(box, "bookliteral", agent="claude")
            source_id = claude.turn_id
            codex = add_entry(box, claude, "codex")
            turn(codex, "Other entry [fake:bookquiet]")
            turn(claude, catchup.Send("Read the catch-up", claude.name))
            for stage in ("catch-up", "hand-over", "review"):
                with self.subTest(stage=stage):
                    if stage == "hand-over":
                        opened = line_mode(box, f"/resume {claude.session}", "/fresh Read the hand-over")
                        self.assertIn("fresh session for Claude Code", opened)
                        active = sessions.fresh_sessions(box.db, claude.thread.id)[claude.session]
                    elif stage == "review":
                        line_mode(box, f"/resume {codex.session}", "/review claude")
                    else:
                        active = claude.session
                    out = line_mode(box, f"/resume {active}", "/evidence", "/review show", "/evidence earlier")
                    self.assertIn("new  ordinary.txt", out)
                    self.assertIn("Generated reply [fake:bookliteral]", out)
                    self.assertIn("catch-up", out)
                    if stage != "catch-up":
                        self.assertIn("hand-over", out)
                    self.assertEqual(review.latest_id(box.db, claude.thread.id, active), source_id)
                    if stage == "review":
                        self.assertRegex(out, r"(?m)^  \d+  /review →")

    def test_catchup_preview_equals_default_delivery(self):
        with Sandbox() as box:
            claude, _ = plain(box, "bookquiet", agent="claude")
            codex = add_entry(box, claude, "codex")
            turn(codex, "Unseen work [fake:bookquiet]")
            out = line_mode(box, f"/resume {claude.session}", "/catchup show")
            shown = out[out.index(catchup.INTRO):].strip()
            turn(claude, catchup.Send("", claude.name))
            self.assertEqual(shown, box.turn_calls()[-1]["argv"][-1])
            self.assertTrue(shown.endswith(catchup.ENDING))

    def test_review_keeps_answer_after_mid_run_message(self):
        with Sandbox() as box:
            gate = box.dir / "release"
            os.environ["FAKE_GATE"] = str(gate)
            last_message = "Keep it to one line. " + "generated " * 1200 + "End of the note."

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Read note.txt [fake:gate]")
                await until(pilot, lambda: bool(box.turn_calls()))
                await send(pilot, app, "Please include the exact value.")
                await pilot.press("alt+s")
                await until(pilot, lambda: any(call["argv"][:1] == ["app-server:turn/steer"]
                                               for call in box.calls()))
                await send(pilot, app, last_message)
                await pilot.press("alt+s")
                await until(pilot, lambda: any(call["argv"][-1:] == [last_message]
                                               for call in box.calls()))
                gate.touch()
                await settle(pilot, app, 1)
                await send(pilot, app, "/review claude")
                await settle(pilot, app, 2)
                return box.turn_calls()[-1]["argv"][-1]

            request = run(box, scenario)
            owner = request.split("\n\nReview instructions\n", 1)[0]
            account = request.split("The first agent's account (not evidence)\n", 1)[1]
            self.assertIn("End of the note.", owner)
            self.assertLess(owner.index("Read note.txt"), owner.index("Please include the exact value."))
            self.assertLess(owner.index("Please include the exact value."), owner.index("End of the note."))
            self.assertIn("`note.txt` contained `PLUM-204`", account)

    def test_verdict_can_follow_six_prose_lines(self):
        response = "\n".join(["Generated prose."] * 6 + ["   - VeRdIcT: needs revision", "verdict: accepted"])
        with Sandbox(FAKE_REVIEW_FIRST=response) as box:
            codex = plain_source(box, "First reply [fake:bookquiet]")
            claude = add_entry(box, codex, "claude")
            turn(claude, "Open reviewer [fake:bookquiet]")
            out = line_mode(box, f"/resume {codex.session}", "/review claude", "/evidence")
            self.assertIn("reviewed by Claude Code: needs revision", out)
            self.assertNotIn("reviewed by Claude Code: accepted", out)

    def test_look_only_phrases_and_separate_change_requests(self):
        for message in LOOK_REQUESTS:
            for request, look_only in ((message, True), (message + " Update notes.txt.", False)):
                with self.subTest(request=request), Sandbox(FAKE_MODE="bookliteral") as box:
                    literal(["printf changed > notes.txt"])
                    ws = Workspace(box.db, box.workspace)
                    ws.set_agent("codex")
                    out = turn(ws, request)
                    self.assertEqual("you asked for a check" in out, look_only)
                    self.assertEqual("as a request to look only" in preview(box, ws), look_only)

    def test_split_secret_shapes_and_ordinary_code(self):
        for source, expected in SPLIT_CASES:
            with self.subTest(source=source):
                self.assertEqual(redact.terminal(source), expected or source)
                self.assertEqual(redact.terminal(expected or source), expected or source)
                self.assertEqual(redact.command(source), expected or source)

    def test_header_references_and_generated_values(self):
        for source, expected in REFERENCE_CASES:
            with self.subTest(source=source):
                self.assertEqual(redact.terminal(source), expected or source)
                self.assertEqual(redact.command(source), expected or source)

    def test_nested_check_is_placed_for_both_agents(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent), Sandbox() as box:
                nested = box.workspace / "projects/nested"
                nested.mkdir(parents=True)
                source_repo(nested)
                check = f"cd projects/nested && {shlex.quote(sys.executable)} -B -m unittest test_sample"
                literal(["sed -i 's/+ 1/+ 4/' projects/nested/core.py", check])
                ws, _ = plain(box, "bookliteral", agent=agent)
                self.assertIn(f"{AFTER} (by the order of the agent's steps): #2 {check}",
                              line_view(ws, "/evidence structure"))

    def test_checks_are_placed_around_a_removal(self):
        for agent in ("codex", "claude"):
            with self.subTest(agent=agent), Sandbox() as box:
                source_repo(box.workspace)
                (box.workspace / "remove.py").write_text("pass\n")
                (box.workspace / "other.py").write_text("pass\n")
                check = f"{shlex.quote(sys.executable)} -B -m unittest test_sample"
                opaque_removal = f"{shlex.quote(sys.executable)} -c 'import os; os.unlink(\"other.py\")'"
                literal([check, "rm remove.py", check, opaque_removal])
                ws, _ = plain(box, "bookliteral", agent=agent)
                out = line_view(ws, "/evidence structure")
                self.assertIn("The file was removed in this reply.", out)
                self.assertIn("other.py\n    Timing could not be placed (file change time unavailable)", out)
                self.assertRegex(out, BEFORE + r" \([^\n)]+\): #1 ")
                self.assertRegex(out, AFTER + r" \([^\n)]+\): #3 ")
