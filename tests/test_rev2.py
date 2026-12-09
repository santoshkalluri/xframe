"""Independent chat review with generated work and the installed stand-ins."""
import codecs
from collections import deque
import json
import os
import unittest
from unittest.mock import patch

from helpers import Sandbox

import chat_memory
import history
from line_input import TerminalInput
import metrics
import review
from test_review import line_mode, plain_partner, plain_source
from test_step16 import run, send, settle, to
from test_app import plain_screen


class ReviewCycles(unittest.TestCase):
    def test_plain_review_key_requires_empty_input_and_cannot_arrive_in_a_paste(self):
        reader = TerminalInput.__new__(TerminalInput)
        reader.decoder = codecs.getincrementaldecoder("utf-8")()
        reader.fd, reader.pending, reader.paste = 0, "", None
        reader.keys, reader.history = deque(), []
        reader.lines, reader.closed, reader.editor = deque(), False, None
        reader.on_parked = reader.on_enter = reader.on_edit = reader.on_escape = reader.collecting = None
        with patch("line_input._paint"):
            reader._feed(b"\x12")
            self.assertIs(reader.read(""), reader.REVIEW)
            reader._feed(b"\x12\r")
            self.assertEqual(reader.read("unfinished"), "unfinished")
            reader._feed(b"\x1b[200~draft\x12 text\x1b[201~\r")
            self.assertEqual(reader.read(""), "draft text")

    def test_saved_chain_accepts_or_hands_the_decision_to_the_owner(self):
        for final in ("accepted", "incorrect conclusion"):
            with self.subTest(final=final), Sandbox(FAKE_REVIEW_FIRST="verdict: insufficient evidence\nCheck the output.") as box:
                ws = plain_source(box, "Implement the generated example [fake:bookquiet]")
                plain_partner(box, ws)
                resume = f"/resume {ws.session}"
                first = line_mode(box, resume, "/review claude", "/sessions")
                self.assertIn("1 review open", first)
                self.assertIn("/review revise", first)
                self.assertEqual(len(box.turn_calls()), 2)
                line_mode(box, resume, "/review revise")
                sent = box.turn_calls()[-1]["argv"][-1]
                self.assertIn("Run the missing check and show its output.", sent)
                self.assertIn("Check the output.", sent)
                with patch.dict(os.environ, FAKE_REVIEW_FIRST=f"verdict: {final}\nThe output differs."):
                    line_mode(box, resume, "/review claude")
                self.assertIn("Implement the generated example", box.turn_calls()[-1]["argv"][-1])
                reopened = line_mode(box, resume, "/sessions")
                if final == "accepted":
                    self.assertNotIn("review open", reopened)
                    self.assertIn("accepted after two review rounds", line_mode(box, resume, "/review"))
                else:
                    self.assertIn("1 review open", reopened)
                    stopped = line_mode(box, resume, "/review", "/review revise", "/review done")
                    self.assertEqual(metrics.report(box.db, box.workspace)["folder"]["today"]["incorrect_conclusion"], 1)
                    self.assertIn("Two review rounds", stopped)
                    self.assertIn("closed by the owner", stopped)
                    self.assertNotIn("review open", line_mode(box, resume, "/sessions"))
                self.assertEqual(len(box.turn_calls()), 4)

    def test_question_is_saved_for_the_owner_and_clears_on_answer(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: human judgment required\nBoth colours worked. Which colour do you prefer?") as box:
            ws = plain_source(box, "Pick a colour [fake:bookquiet]")
            resume = f"/resume {ws.session}"
            line_mode(box, resume, "/review")
            self.assertIn("open question from Claude Code: Which colour do you prefer?", line_mode(box, resume))
            self.assertNotIn("Which colour", chat_memory.block(box.db, ws.thread.id).text)
            line_mode(box, resume, "Use blue. [fake:bookquiet]")
            self.assertEqual(chat_memory.question_lines(box.db, ws.thread.id), [])

    def test_owner_close_keeps_original_verdict_and_other_open_replies(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: blocked\nCannot open the generated fixture.") as box:
            ws = plain_source(box, "Inspect sample A [fake:bookquiet]")
            resume = f"/resume {ws.session}"
            first = line_mode(box, resume, "/review", "Inspect sample B [fake:bookquiet]", "/review", "/sessions")
            self.assertIn("2 reviews open", first)
            self.assertIn("1 review open", line_mode(box, resume, "/review done", "/sessions"))
            self.assertEqual(metrics.report(box.db, box.workspace)["folder"]["today"]["blocked"], 2)
            self.assertNotIn("closed", next(history.chat_reviews(box.db, ws.turn_id)))
            closed = box.db.execute("SELECT json_extract(payload,'$.closed'),json_extract(payload,'$.verdict') "
                                    "FROM turn_events WHERE kind='chat_review' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual(tuple(closed), ("closed by the owner", "blocked"))
            self.assertIn("closed by the owner", line_mode(box, resume, "/evidence"))

    def test_offer_requires_a_finished_claim_and_observed_changes(self):
        for answer, files, offered in (
                ("Finished the example.", [{"kind": "changed"}], True),
                ("The task is complete.", [{"kind": "new"}], True),
                ("Finished a first pass. Still working.", [{"kind": "changed"}], False),
                ("```text\nFinished.\n```", [{"kind": "changed"}], False),
                ("I am still checking.", [{"kind": "changed"}], False),
                ("Finished the example.", [{"kind": "reported"}], False),
                ("Finished the example.", [], False)):
            with self.subTest(answer=answer, files=files):
                self.assertEqual(review.eligible(answer, {"files": files}), offered)

    def test_focused_reviewer_can_request_proof_and_close_before_a_second_review(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: insufficient evidence",
                     FAKE_REVIEW_BODY="Please check the saved heading.") as box:
            writer = plain_source(box, "Change the heading [fake:bookquiet]")
            reviewer = plain_partner(box, writer)
            line_mode(box, f"/resume {writer.session}", "/review claude")
            line_mode(box, f"/resume {reviewer}", "/review revise")
            self.assertEqual(box.turn_calls()[-1]["agent"], "codex")
            self.assertIn("Please check the saved heading.", box.turn_calls()[-1]["argv"][-1])
            output = line_mode(box, f"/resume {writer.session}", "/review done", "/review claude", "/sessions")
            self.assertIn("closed by the owner", output)
            self.assertNotIn("review open", output.split("closed by the owner")[-1])
            self.assertEqual(len(box.turn_calls()), 3)

    def test_two_verdict_history_opens_without_rewriting_the_record(self):
        with Sandbox() as box:
            ws = plain_source(box, "Read a generated note [fake:bookquiet]")
            resume = f"/resume {ws.session}"
            plain_partner(box, ws)
            line_mode(box, resume, "/review claude")
            old = json.dumps({"reviewer_turn": ws.turn_id + 1, "agent": "claude", "name": "Claude Code",
                              "no_command": True, "time": 1, "verdict": "needs revision"})
            with box.db:
                box.db.execute("UPDATE turn_events SET payload=? WHERE turn_id=? AND kind='chat_review'",
                               (old, ws.turn_id))
            output = line_mode(box, resume, "/sessions", "/evidence")
            self.assertIn("1 review open", output)
            self.assertIn("reviewed by Claude Code: needs revision", output)
            self.assertEqual(box.db.execute("SELECT payload FROM turn_events WHERE kind='chat_review'").fetchone()[0], old)

    def test_older_unreviewed_reply_uses_its_saved_evidence(self):
        with Sandbox() as box:
            ws = plain_source(box, "Update the sample [fake:book]")
            with box.db:
                box.db.execute("DELETE FROM turn_events WHERE turn_id=? AND kind='chat_review_offer'", (ws.turn_id,))
            async def scenario(pilot, app):
                await app.resume_conversation(ws.thread.id)
                await to(pilot, app, "codex")
                await pilot.pause(.3)
                self.assertEqual(plain_screen(app).count("not reviewed · ctrl+r asks Claude Code"), 1)
                await pilot.press("ctrl+r")
                await settle(pilot, app, 1)
                self.assertEqual(next(history.chat_reviews(box.db, ws.turn_id))["verdict"], "accepted")
            run(box, scenario, size=(146, 32))

    def test_one_next_step_survives_reopening_without_another_send(self):
        with Sandbox(FAKE_REVIEW_FIRST="verdict: insufficient evidence") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Update the note [fake:book]")
                await settle(pilot, app, 1)
                self.assertIn("not reviewed · ctrl+r asks Claude Code", plain_screen(app))
                await pilot.press("ctrl+r")
                await settle(pilot, app, 2)
                step = "ctrl+r asks the writer to run the missing check and show its output"
                self.assertEqual(plain_screen(app).count(step), 1)
                await app.resume_conversation(app.thread.id)
                await pilot.pause(.3)
                self.assertEqual(plain_screen(app).count(step), 1)
                self.assertEqual(len(box.turn_calls()), 2)
            run(box, scenario, size=(146, 38))

    def test_one_signed_in_agent_reviews_in_a_distinct_session(self):
        with Sandbox(agents=("codex",)) as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Make the sample [fake:book]")
                await settle(pilot, app, 1)
                source = app.ws.turn_id
                hint = "not reviewed · ctrl+r asks Codex in a fresh session"
                self.assertEqual(plain_screen(app).count(hint), 1)
                await pilot.press("ctrl+r")
                await settle(pilot, app, 2)
                self.assertNotIn(hint, plain_screen(app))
                self.assertEqual(next(history.chat_reviews(box.db, source))["verdict"], "accepted")
                self.assertEqual(len({r[0] for r in box.db.execute("SELECT native_id FROM turns")}), 2)
            run(box, scenario, size=(146, 32))
