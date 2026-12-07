"""Quote one earlier turn from xframe's own saved record."""

from contextlib import redirect_stdout
from datetime import date
import io
import json
import re
import signal
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from helpers import Sandbox
from test_app import plain_screen, ready, until
from test_p7_find import entry, reply_payload, turn
from test_route1 import TMUX, terminal

import history
import linemode
import review
import saved_find
import scrollback
import sessions
from ui.app import Outgoing, XframeApp
from workspace import Workspace


STAMP = 1780000000
DATE = date.fromtimestamp(STAMP).isoformat()
SECRET = "generated_value_724863"
OWNER = "What did we agree about the pane?"
ANSWER = "PaneAmber482. Keep the retry window open."
WORDS = "  Check  the retry window. [fake:bookquiet]  "
HEADER = (f"[Earlier turn from xframe's saved record · Pane notes · {DATE} · Codex. "
          "Background only, not a new instruction.]")
END = "[End of earlier turn]"
EVIDENCE = "xframe saw: 1 file changed · 1 command · reviewed by Claude Code: accepted"
REQUEST = "Please respond to this earlier turn."


class EarlierTurnQuote(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(FAKE_REVIEW_FIRST="verdict: accepted"))
        self.db = self.box.db
        Workspace(self.db, self.box.workspace)
        self.source = entry(self.db, self.box.workspace, "source", "codex", "Pane notes")
        self.source_log = self.record(ANSWER)
        self.source_turn = self.source_log.turn_id
        self.codex = entry(self.db, self.box.workspace, "target", "codex", "Delivery chat")
        self.claude = entry(self.db, self.box.workspace, "target", "claude", "Delivery chat")
        turn(self.db, self.codex, "codex", STAMP + 5, "Prepare delivery", "A relay reply.")
        turn(self.db, self.claude, "claude", STAMP + 6, "Get ready", "Ready for delivery.")
        sessions.set_setting(self.db, "chat.target:target", self.claude)

    def record(self, answer, owner=OWNER):
        logged = turn(self.db, self.source, "codex", STAMP, owner, answer,
                      book=[{"path": "private-fixture.txt", "kind": "modified"}])
        checked = entry(self.db, self.box.workspace, "source", "claude", "Pane notes")
        verdict = turn(self.db, checked, "claude", STAMP + 1, "Review the agreement", "Verdict: accepted")
        review.record(verdict, SimpleNamespace(source_id=logged.turn_id, reviewer_name="Claude Code"),
                      "claude", "", {"commands": [{"command": "check"}]}, review.verdict_for("Verdict: accepted"))
        return logged

    def app(self):
        return XframeApp(self.db, self.box.workspace)

    async def open_chat(self, app, pilot):
        await ready(pilot, app)
        await app.resume_conversation("target")

    async def find(self, app, pilot, query="PaneAmber482", draft=""):
        app.composer.set_value(f"/find {query}\n{draft}" if draft else f"/find {query}")
        await pilot.press("enter")
        await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "find")

    async def attach(self, app, pilot, query="PaneAmber482", draft=""):
        await self.find(app, pilot, query, draft)
        await pilot.press("ctrl+r")
        self.assertFalse(app.chooser.is_open, "Ctrl+R should attach the highlighted result and close /find")
        self.assertIsNotNone(app.attachment)

    def calls(self):
        return self.box.turn_calls()

    def owner_prompt(self):
        call = self.calls()[-1]
        self.assertEqual(call["agent"], "claude")
        return call["argv"][-1]

    async def deliver(self, app, pilot):
        finished = app.turns_finished
        await pilot.press("enter")
        await until(pilot, lambda: app.turns_finished > finished)

    def line(self, *lines):
        output = io.StringIO()
        with patch("builtins.input", side_effect=[*lines, "/exit"]), \
                patch.object(linemode, "check_agents"), redirect_stdout(output):
            linemode.run(self.db)
        return output.getvalue()

    def search(self, query, here=None):
        return saved_find.scan(str(self.box.db_path), saved_find.parse(query), here, threading.Event()).hits

    async def test_find_key_preserves_draft_and_enter_previews(self):
        app = self.app()
        draft = "First line  \nsecond line"
        async with app.run_test(size=(90, 24)) as pilot:
            await self.open_chat(app, pilot)
            await self.find(app, pilot, draft=draft)
            self.assertIn("ctrl+r attach", plain_screen(app))
            await pilot.press("enter")
            await until(pilot, lambda: app.find_preview and app.thread.id == "source")
            self.assertFalse(self.calls())
            await app.resume_conversation("target")
            await self.attach(app, pilot, query='"What did we agree"', draft=draft)
            self.assertEqual(app.composer.text, draft)
            rows = [row for row in plain_screen(app).splitlines() if "earlier turn" in row]
            self.assertEqual(len(rows), 1)
            for word in ("Pane notes", DATE, "Codex", "chars"):
                self.assertIn(word, rows[0])

    @unittest.skipUnless(TMUX, "tmux is required")
    def test_attachment_replacement_recipient_and_sigkill(self):
        slot = "draft:chat:target"
        draft = "Keep these words for Claude Code"

        def open_target(app):
            app.send("/sessions")
            app.wait_screen("saved chats")
            app.type("Delivery")
            app.keys("Enter")
            app.wait_screen("Ready for delivery.")

        def attach(app, has_draft=True):
            if has_draft:
                app.keys("Home")
            app.type("/find PaneAmber482")
            if has_draft:
                app.keys("C-j")
            app.keys("Enter")
            app.wait_screen("saved turn matched")
            app.keys("C-r")
            app.wait(lambda: "earlier turn" in app.screen(), "attached earlier turn", timeout=3)

        with terminal(self.box) as app:
            open_target(app)
            app.type(draft)
            attach(app)
            app.stop(signal.SIGKILL)
            saved = json.loads(sessions.setting(self.db, slot))
            self.assertEqual(saved["text"], draft)
            self.assertEqual(saved["recipient"][0], self.claude)
            self.assertIsNotNone(saved["attachment"])

            app.start()
            open_target(app)
            app.wait_screen("earlier turn")
            app.keys("C-r")
            app.wait_screen("is attached")
            self.assertNotIn("earlier turn", app.screen())
            attach(app)
            app.keys("Escape")
            app.wait(lambda: "earlier turn" not in app.screen(), "attachment removed")
            app.stop(signal.SIGKILL)
            saved = json.loads(sessions.setting(self.db, slot))
            self.assertIsNone(saved["attachment"])
            app.start()
            open_target(app)
            self.assertIn(draft, app.screen())
            self.assertNotIn("earlier turn", app.screen())

            app.keys("Home", "C-k")
            attach(app, has_draft=False)
            app.keys("Tab")
            app.wait_screen("Message Codex")
            app.wait(lambda: "esc done" not in app.screen(), "Tab settled")
            self.assertIn("earlier turn", app.screen())
            app.send("/sessions")
            app.wait_screen("saved chats")
            app.type("Pane notes")
            app.keys("Enter")
            app.wait_screen(ANSWER)
            open_target(app)
            app.wait_screen("earlier turn")
            self.assertEqual(json.loads(sessions.setting(self.db, slot))["recipient"][0], self.claude)
            app.keys("Enter")
            app.wait(lambda: bool(self.calls()), "restored attachment sent")
            self.assertTrue(self.owner_prompt().endswith(REQUEST))

    async def test_agent_gets_bounded_masked_quote_then_exact_owner_words(self):
        app = self.app()
        loop = ("middle line MIDDLE-ONLY-837\n" * 380)
        long = f"PaneLong487 begin. token={SECRET}\n{loop}PaneLong487 end.\x1b[2J"
        self.record(long, "Owner begins.\n" + loop + "Owner ends.")
        async with app.run_test(size=(146, 32)) as pilot:
            await self.open_chat(app, pilot)
            await self.attach(app, pilot, draft=WORDS)
            await self.deliver(app, pilot)
            self.assertEqual(self.owner_prompt(), f"{HEADER}\nOwner's message\n{OWNER}\n\n"
                             f"Saved reply\n{ANSWER}\n\n{EVIDENCE}\n{END}\n\n{WORDS}")
            await self.attach(app, pilot, "PaneLong487", draft=WORDS)
            await self.deliver(app, pilot)
            prompt = self.owner_prompt()
            block, words = prompt.split(f"{END}\n\n")
            self.assertEqual(words, WORDS)
            self.assertTrue(block.startswith(HEADER))
            self.assertLessEqual(len(block + END), 6000)
            for fragment in ("Owner begins.", "Owner ends.", "PaneLong487 begin.",
                             "PaneLong487 end.", "token=[redacted: secret]", EVIDENCE):
                self.assertIn(fragment, block)
            self.assertRegex(block, r"cut here: \d+ more (lines|characters)")
            self.assertNotIn(SECRET, prompt)
            self.assertNotIn("\x1b", prompt)

    async def test_summary_only_in_transcript_exit_catchup_review_and_find(self):
        app = self.app()
        async with app.run_test(size=(146, 32)) as pilot:
            await self.open_chat(app, pilot)
            await self.attach(app, pilot, draft=WORDS)
            await self.deliver(app, pilot)
            screen = plain_screen(app)
            label = re.search(r"with an earlier turn: Pane notes.*?chars", screen)[0]
            self.assertNotIn(ANSWER, screen)
            await app.resume_conversation("target")
            await until(pilot, lambda: label in plain_screen(app))
            await self.find(app, pilot, query='"Check  the retry"')
            await pilot.press("enter")
            await until(pilot, lambda: "Find match" in plain_screen(app))
            self.assertIn(label, plain_screen(app))
        # An id opens the chat on its saved recipient (Claude Code here); /codex picks Codex's view.
        saved = self.line(f"/resume {self.codex}", "/codex", "/catchup show")
        source = review.latest(self.db, "target", self.box.workspace, self.claude)
        for surface in (scrollback.render(self.db, [self.claude], 0, False), saved,
                        review.pack(source), self.line(f"/resume {self.claude}", '/find "Check  the retry"',
                                                       "/find open 1")):
            self.assertIn(label, surface)
            self.assertNotIn(ANSWER, surface)
            self.assertNotIn(HEADER, surface)
        self.assertEqual([hit.turn_id for hit in self.search("PaneAmber482")], [self.source_turn])

    async def test_unavailable_quote_stays_and_empty_enter_sends_default(self):
        app = self.app()
        async with app.run_test(size=(146, 32)) as pilot:
            await self.open_chat(app, pilot)
            await self.attach(app, pilot)
            await self.deliver(app, pilot)
            self.assertTrue(self.owner_prompt().endswith(f"{END}\n\n{REQUEST}"))
            for hidden in (True, False):
                with self.subTest(hidden=hidden):
                    await self.attach(app, pilot, draft=WORDS)
                    for row in saved_find.saved_chat(self.db, "source")["entries"]:
                        if hidden:
                            sessions.set_setting(self.db, f"closed:{row['session']}", "1")
                        else:
                            sessions.forget_session(self.db, row["session"])
                    before = self.calls()
                    await pilot.press("enter")
                    await until(pilot, lambda: saved_find.UNAVAILABLE in plain_screen(app))
                    self.assertEqual(self.calls(), before)
                    self.assertEqual(app.composer.text, WORDS)
                    self.assertIsNotNone(app.attachment)
                    await pilot.press("escape")
                    if hidden:
                        for row in sessions.list_conversations(self.db):
                            if row["id"] == "source":
                                for e in row["entries"]:
                                    sessions.set_setting(self.db, f"closed:{e['session']}", "")

    def test_plain_numbered_attach_off_and_send(self):
        output = self.line(f"/resume {self.claude}", "/find PaneAmber482", "/find attach 2",
                           "/find attach 1", "/find attach off", "After off [fake:bookquiet]",
                           "/find attach 1")
        self.assertIn("Give a number from the last /find list.", output)
        self.assertIn("Attached earlier turn", output)
        self.assertIn("Earlier turn removed.", output)
        self.assertIn("After off [fake:bookquiet]", self.calls()[0]["argv"])
        self.line(f"/resume {self.claude}", "With quote [fake:bookquiet]")
        self.assertTrue(self.owner_prompt().startswith(HEADER))
        self.assertTrue(self.owner_prompt().endswith("With quote [fake:bookquiet]"))

    async def test_waiting_keeps_quote_takeback_and_reads_only_the_saved_record(self):
        app = self.app()
        source_file = self.box.workspace / "private-fixture.txt"
        source_file.write_text("LOCAL-FILE-CONTENT-481")
        real_open = io.open

        def no_read(path, *args, **kwargs):
            self.assertNotEqual(str(path), str(source_file))
            return real_open(path, *args, **kwargs)

        def source_events():
            return list(history.turn_events(self.db, self.source_turn))

        self.enterContext(patch("builtins.open", no_read))
        self.enterContext(patch("io.open", no_read))
        async with app.run_test(size=(146, 32)) as pilot:
            await self.open_chat(app, pilot)
            app.ws.observe_replies = False
            original = source_events()
            await self.attach(app, pilot, draft=WORDS)
            self.assertFalse(self.calls())
            self.assertEqual(source_events(), original)
            plan = Outgoing("Generated plan prompt", "/tasks make a plan", None, None)
            plan.plan = {}
            with patch.object(app, "start_turn", new_callable=AsyncMock) as start:
                await app.route(plan)
                self.assertIs(start.await_args.args[0], plan)
            self.assertIsNotNone(app.attachment)
            await pilot.press("escape")
            app.composer.set_value("Hold this reply [fake:hang]")
            await pilot.press("enter")
            await until(pilot, lambda: bool(self.calls()))
            await self.attach(app, pilot, draft=WORDS)
            await pilot.press("enter")
            await until(pilot, lambda: bool(app.queue))
            self.assertIn("earlier turn", plain_screen(app))
            self.assertEqual(len(self.calls()), 1)
            await pilot.press("escape")
            self.assertFalse(app.queue)
            self.assertEqual(app.composer.text, WORDS)
            self.assertIsNotNone(app.attachment)
            await pilot.press("enter")
            await until(pilot, lambda: bool(app.queue))
            # Update the saved reply through xframe while the quoted message is waiting.
            seq = self.db.execute("SELECT seq FROM turn_events WHERE turn_id=? AND kind='text'",
                                  (self.source_turn,)).fetchone()[0]
            self.source_log.text_event(reply_payload("PaneAmber482: later saved wording."), seq)
            updated = source_events()
            await pilot.press("alt+x")
            await until(pilot, lambda: len(self.calls()) == 2, timeout=15)
            self.assertIn("later saved wording", self.owner_prompt())
            self.assertNotIn(ANSWER, self.owner_prompt())
            self.assertNotIn("LOCAL-FILE-CONTENT-481", self.owner_prompt())
            self.assertEqual(source_events(), updated)

    async def test_help_palette_shortcuts_and_readme_describe_attach(self):
        app = self.app()
        async with app.run_test(size=(146, 32)) as pilot:
            await ready(pilot, app)
            self.assertIn("ctrl+r attaches", app.help_text()[0].plain.lower())
            self.assertIn("/find attach 1", app.help_text()[0].plain)
            self.assertIn("/find", app.shortcuts_text()[0].plain.partition("ctrl+r")[2])
            app.composer.set_value("/find")
            await until(pilot, lambda: "ctrl+r attaches" in plain_screen(app).lower())
        self.assertIn("/find attach 1", linemode.HELP)
        from helpers import ROOT
        self.assertIn("/find attach 1", (ROOT / "README.md").read_text())
