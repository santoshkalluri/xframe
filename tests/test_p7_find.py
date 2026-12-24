"""Phase 7 saved-turn search. All data comes from xframe's own recorders."""

import asyncio
from contextlib import redirect_stdout
from functools import lru_cache
import io
from io import StringIO
import json
from pathlib import Path
import signal
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from helpers import Sandbox
from test_app import plain_screen, ready, until
from test_route1 import TMUX, terminal

import history
import linemode
import review
import sessions
from ui.app import XframeApp
from workspace import Recorder, Workspace

try:
    import saved_find
except ModuleNotFoundError as exc:
    if exc.name != "saved_find":
        raise
    saved_find = None


SECRET = "fake_secret_never_saved_3456578"
ERROR = "Q317: pane is busy (retry #2)!"
OLD = 1760000000
NEW = 1780000000
LONG = ("The transcript contains a long saved reply with ordinary words and no special fact.\n" * 210)


def entry(db, folder, chat, agent, name, model=""):
    return sessions.create_session(db, agent, folder, name, native_id=str(uuid4()),
                                   conversation=chat, model=model)


@lru_cache(maxsize=16)
def reply_payload(answer):
    return Recorder.text_payload(answer, Recorder.TEXT_LIMIT)


def turn(db, native, agent, when, owner, answer, *, error="", book=None, tool=False, outcome=None):
    with patch.object(history.time, "time", return_value=when):
        log = history.TurnLog(db, native, agent)
        log.event("user", text=owner)
        log.text_event(reply_payload(answer), None)
        if tool:
            log.event("tool_start", id="check", name="shell", shell="python -m unittest test_pane")
            log.event("tool_end", id="check", name="shell", state="error", output="saved stdout: test-pane-14")
        if error:
            log.event("error", text=error)
        if book is not None:
            log.event("chat_evidence", files=book, folder=str(sessions.get_session(db, native)["workspace"]),
                      commands=[{"command": "check-pane --with-evidence"}], text="xframe saw a check")
        log.finish(1 if error else 0, outcome or ("failed" if error else "completed"), immediate=True)
    return log


def generate(db, folder, many=False):
    Workspace(db, folder)
    other = folder / "another"
    codex = entry(db, folder, "panes", "codex", "Pane retry notes", "gpt-6.2-sol")
    claude = entry(db, folder, "panes", "claude", "Review panes")
    extra = entry(db, folder, "panes", "codex", "Second Codex entry", "gpt-6.2-astra")
    export = entry(db, other, "export", "claude", "Export retry notes")
    turn(db, codex, "codex", OLD, "Set up the pane work", "An earlier ordinary reply.")
    later = turn(db, codex, "codex", NEW, "Owner chose the retry window",
                 LONG + "The later reply records a Lapis-715 decision.\nSecond marker: MICA-43.",
                 error=ERROR, tool=True,
                 book=[{"path": "ui/app.py", "kind": "modified"}, {"path": "docs/readme.txt", "kind": "reported"}])
    answer = "Verdict: accepted"
    checked = turn(db, claude, "claude", NEW + 1, "Please review the pane", answer)
    review.record(checked, SimpleNamespace(source_id=later.turn_id, reviewer_name="Claude Code"),
                  "claude", "", {"commands": []}, review.verdict_for(answer))
    turn(db, extra, "codex", NEW + 2, "Compare a second model", "Aster-521 marker.")
    turn(db, export, "claude", OLD + 1, "Export owner note", "Q317 pane is busy retry #2. [a%_b]",
         book=[{"path": "ui/app.py", "kind": "added"}, {"path": "deep/myapp.py", "kind": "added"}])
    turn(db, export, "claude", OLD + 2, "Check the log",
         f"Mask marker token={SECRET}\n\x1b[2JPlain marker")
    sessions.set_setting(db, "chat.target:panes", claude)
    if many:
        add_many(db, folder, 2994)
    return codex, claude, extra, later.turn_id


def add_many(db, folder, amount):
    for number in range(amount):
        if number % 20 == 0:
            agent = "claude" if number % 40 else "codex"
            chat = f"generated-{number}"
            native = entry(db, folder, chat, agent, f"Generated notes {number}")
        tail = " Timing Rune-3000." if number == amount - 1 else ""
        turn(db, native, agent, NEW + 100 + number, "Generated batch question",
             LONG + "batch reply" + tail)


class SavedFind(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox())
        self.db = self.box.db
        self.codex, self.claude, self.extra, self.later = generate(self.db, self.box.workspace)

    def search(self, text, here=None):
        self.assertIsNotNone(saved_find, "saved turn search is missing")
        return saved_find.scan(str(self.box.db_path), saved_find.parse(text), here, threading.Event())

    def line(self, *lines):
        output = StringIO()
        with patch("builtins.input", side_effect=[*lines, "/exit"]), \
                patch.object(linemode, "check_agents"), redirect_stdout(output):
            linemode.run(self.db)
        return output.getvalue()

    async def type_line(self, app, pilot, value):
        app.composer.set_value(value)
        await pilot.press("enter")

    async def wait_results(self, app, pilot):
        await until(pilot, lambda: app.chooser.is_open and app.chooser.picker.kind == "find")

    def test_words_phrases_and_saved_sources(self):
        for query in ("lAPIS-715 mica-43", '"Q317: pane is busy (retry #2)!"',
                      "owner lapis-715", '"check-pane --with-evidence"', '"python -m unittest test_pane"',
                      '"saved stdout: test-pane-14"', "ui/app.py", '"reviewed by Claude Code: accepted"'):
            with self.subTest(query=query):
                hits = self.search(query).hits
                expected = ["panes", "export"] if query in (
                    '"check-pane --with-evidence"', "ui/app.py") else ["panes"]
                self.assertEqual([hit.conversation for hit in hits], expected)
                self.assertEqual(hits[0].turn_id, self.later)
        self.assertEqual(self.search('"[a%_b]"').total, 1)
        self.assertEqual(self.search('"[a%xb]"').total, 0)
        self.assertEqual(self.search("lapis-715 absent").total, 0)
        self.assertEqual(self.search('"pane is busy!"').total, 0)
        self.assertIn("Lapis-715", self.search("owner lapis-715").hits[0].snippet)
        self.assertIn("Owner", self.search("owner lapis-715").hits[0].snippet)

    def test_fast_first_pass_gives_the_slow_results(self):
        # Only turns that can hold every word get the slow masking. The result must not change,
        # also for words that a masking mark writes and for words the saved JSON escapes.
        with self.box.db:
            raw = history.TurnLog(self.box.db, self.box.db.execute(
                "SELECT native_id FROM agent_sessions LIMIT 1").fetchone()[0], "codex")
            self.box.db.execute(
                "INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) VALUES (?, 99, 1, 'text', ?)",
                (raw.turn_id, json.dumps({"text": "older raw row: Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345"})))
        self.assertEqual(self.search("older raw token").total, 1)        # "token" is written by the mask
        for query in ("lapis-715", "ui/app.py", "token", "secret", "redacted", "older raw token", '"say \"hi\""',
                      "caf\u00e9".encode().decode("unicode_escape"), "back\\slash", "owner lapis-715", "zz-none-zz"):
            with self.subTest(query=query):
                fast = self.search(query)
                with patch.object(saved_find, "candidate_turns", return_value=None):
                    slow = self.search(query)
                self.assertEqual((fast.total, [hit.turn_id for hit in fast.hits]),
                                 (slow.total, [hit.turn_id for hit in slow.hits]))
        self.assertIsNotNone(saved_find.candidate_turns(self.box.db, ("lapis-715",)))
        self.assertIsNone(saved_find.candidate_turns(self.box.db, ("token",)))

    def test_filters_use_entry_date_path_suffix_and_current_chat(self):
        self.assertEqual(self.search("file:ui/app.py").total, 2)
        self.assertEqual(self.search("file:app.py").total, 2)
        self.assertEqual(self.search("file:myapp.py").total, 1)
        self.assertEqual(self.search(f'file:"{self.box.workspace}/ui/app.py"').total, 1)
        self.assertEqual(self.search("file:readme.txt").total, 0)
        self.assertEqual(self.search("file:app.py since:2026-01-01 by:codex chat:here", "panes").total, 1)
        self.assertEqual(self.search("file:app.py chat:here by:claude", "export").total, 1)
        self.assertEqual(self.search('aster-521 by:"CoDeX gpt-6.2-astra" since:2026-01-01').total, 1)
        self.assertEqual(self.search('by:"Codex gpt-6.2-astra" Lapis-715').total, 0)
        self.assertEqual(self.search("chat:here lapis-715").total, 0)
        self.assertEqual(self.search("since:2026-01-01 file:app.py by:claude").total, 0)

    def test_result_metadata_verdict_and_limit(self):
        result = self.search('"reviewed by Claude Code: accepted"')
        hit, = result.hits
        self.assertEqual(hit.chat_name, "Pane retry notes")
        self.assertRegex(hit.date, r"^2026-\d\d-\d\d$")
        self.assertEqual(hit.speaker, "Claude Code")
        self.assertIn("accepted", hit.snippet)
        self.assertEqual(self.search("retry window").hits[0].speaker, "owner")
        self.assertEqual(self.search("file:app.py").hits[0].speaker, "xframe saw")
        self.assertEqual(self.search("xyzzy").heading, "No saved turns match.")
        add_many(self.db, self.box.workspace, 203)
        result = self.search("batch reply")
        self.assertEqual(result.total, 203)
        self.assertEqual(len(result.hits), 200)
        self.assertIn("203", result.heading)
        self.assertIn("200", result.heading)
        self.assertIn("more", result.heading)
        self.assertGreater(result.hits[0].turn_id, result.hits[-1].turn_id)

    async def test_screen_picker_narrows_pages_escapes_and_jumps(self):
        self.assertTrue(hasattr(XframeApp, "start_find"), "full-screen /find is missing")
        add_many(self.db, self.box.workspace, 25)
        turn(self.db, self.codex, "codex", OLD + 1, "A longer earlier turn", LONG)
        long_name = entry(self.db, self.box.workspace, "long-name", "claude", "Long title " * 30)
        turn(self.db, long_name, "claude", NEW + 8, "Another chat", "A long-title marker.")
        app = XframeApp(self.db, self.box.workspace)
        async with app.run_test(size=(146, 32)) as pilot:
            await self.type_line(app, pilot, "/find batch reply")
            await self.wait_results(app, pilot)
            await pilot.press("down", "pagedown", "pageup")
            self.assertEqual(app.chooser.index, 1)
            await pilot.press(*("space" if char == " " else char for char in "generated notes 20"))
            await until(pilot, lambda: len(app.chooser.matches) == 5)
            await pilot.press("escape")
            await self.type_line(app, pilot, "/find Lapis-715\nKeep this owner draft")
            await self.wait_results(app, pilot)
            await pilot.press("m", "i", "c", "a", "escape")
            self.assertEqual(app.composer.text, "Keep this owner draft")
            await self.type_line(app, pilot, "/find Lapis-715")
            await self.wait_results(app, pilot)
            await pilot.press("enter")
            await until(pilot, lambda: app.thread.id == "panes" and "Find match" in plain_screen(app))
            self.assertEqual(app.ws.session, self.claude)

            sessions.set_setting(self.db, f"closed:{self.codex}", "1")
            await self.type_line(app, pilot, "/find Lapis-715")
            await self.wait_results(app, pilot)
            await pilot.press("enter")
            await until(pilot, lambda: all(pane.ws.session != self.codex for pane in app.panes.values()))
            self.assertEqual(app.ws.session, self.claude)
            self.assertEqual(sessions.setting(self.db, "chat.target:panes"), self.claude)
            await self.type_line(app, pilot, "/find Aster-521")
            await self.wait_results(app, pilot)
            sessions.forget_session(self.db, self.extra)
            await pilot.press("enter")
            await until(pilot, lambda: "That saved turn is no longer available." in plain_screen(app))
            self.assertEqual(app.ws.session, self.claude)
            await self.type_line(app, pilot, "/find long-title marker")
            await self.wait_results(app, pilot)
            self.assertRegex(app.chooser.render().plain, r"2026-\d\d-\d\d\s+Claude Code")

    def test_line_mode_prints_numbered_list_and_selected_turn(self):
        output = self.line("/find file:app.py", "/find open 1", "/find chat:here mica-43")
        self.assertIn("1. Pane retry notes", output)
        self.assertIn("2. Export retry notes", output)
        self.assertIn("Lapis-715", output)
        self.assertIn(ERROR, output)
        self.assertIn("reviewed by Claude Code: accepted", output)
        self.assertIn("MICA-43", output)

    async def test_search_and_open_write_and_send_nothing(self):
        evidence_path = self.box.workspace / "ui" / "app.py"
        evidence_path.parent.mkdir()
        evidence_path.write_text("Only the saved evidence belongs in the search.")
        real_open = io.open

        def forbid_evidence_read(file, *args, **kwargs):
            if isinstance(file, (str, Path)) and Path(file) == evidence_path:
                self.fail("Search opened a file named in the saved evidence.")
            return real_open(file, *args, **kwargs)

        self.enterContext(patch("builtins.open", forbid_evidence_read))
        self.enterContext(patch("io.open", forbid_evidence_read))
        legacy = "legacy_unmasked_fixture_4444"
        archived = turn(self.db, self.codex, "codex", NEW + 4, "Old note", "Legacy note")
        with self.db:  # Simulate an older version's payload from before storage masking.
            self.db.execute("UPDATE turn_events SET payload=? WHERE turn_id=? AND kind='text'",
                            (json.dumps({"text": f"Legacy note token={legacy}"}), archived.turn_id))
        for chat in ("closed", "deleted", "job:7"):
            sid = entry(self.db, self.box.workspace, chat, "codex", "Hidden chat")
            turn(self.db, sid, "codex", NEW + 7, "hidden marker", "hidden marker")
            if chat == "closed":
                sessions.set_setting(self.db, f"closed:{sid}", "1")
            elif chat == "deleted":
                sessions.forget_session(self.db, sid)
        before = list(self.db.iterdump())
        self.assertEqual(self.search("hidden marker").total, 0)
        self.assertEqual(self.search(SECRET).total, 0)
        self.assertEqual(self.search(legacy).total, 0)
        hit, = self.search('"mask marker"').hits
        self.assertIn("[redacted: secret]", hit.snippet)
        self.assertNotIn("\x1b", hit.snippet)
        output = self.line("/find Legacy note", "/find open 1", "/find file:app.py",
                           "/find open 1", "/find unique-private-query")
        self.assertNotIn(SECRET, output)
        self.assertNotIn(legacy, output)
        self.assertEqual(self.box.calls(), [])
        self.assertEqual(list(self.db.iterdump()), before)

        self.enterContext(patch.object(XframeApp, "check_agents"))
        app = XframeApp(self.db, self.box.workspace)
        async with app.run_test(size=(146, 32)) as pilot:
            await pilot.pause()
            before = list(self.db.iterdump())
            app.composer.set_value("/find Lapis-715 ephemeral-query")
            await asyncio.sleep(.35)
            await self.type_line(app, pilot, "/find Lapis-715")
            await self.wait_results(app, pilot)
            app.composer.set_value("ephemeral-filter")
            await asyncio.sleep(.35)
            app.composer.set_value("")
            await pilot.press("enter")
            await until(pilot, lambda: app.thread.id == "panes")
            await pilot.pause()
            self.assertEqual(self.box.calls(), [])
            self.assertEqual(list(self.db.iterdump()), before)
        self.assertEqual(list(self.db.iterdump()), before)

    async def test_worker_cancels_superseded_search_and_queues_picker_input(self):
        self.assertTrue(hasattr(XframeApp, "start_find"), "full-screen /find worker is missing")
        original_scan = saved_find.scan
        started = threading.Event()
        stopped = threading.Event()
        release = threading.Event()
        threads = []

        def held(path, query, here, cancelled):
            threads.append(threading.get_ident())
            if not started.is_set():
                started.set()
                deadline = time.monotonic() + 3
                while not release.is_set() and time.monotonic() < deadline and not cancelled.wait(.02):
                    pass
                if cancelled.is_set():
                    stopped.set()
            return original_scan(path, query, here, cancelled)

        app = XframeApp(self.db, self.box.workspace)
        self.enterContext(patch.object(saved_find, "scan", held))
        async with app.run_test(size=(146, 32)) as pilot:
            await ready(pilot, app)
            await self.type_line(app, pilot, "/find Lapis-715")
            await until(pilot, started.is_set)
            await pilot.press(*"my draft", "escape")
            self.assertEqual(app.composer.text, "")
            release.set()
            await until(pilot, lambda: app.find_scan is None and not app.chooser.is_open)
            self.assertFalse(app.chooser.is_open)
            started.clear()
            stopped.clear()
            release.clear()
            app.run_worker(app.start_find("older"))
            await until(pilot, started.is_set)
            app.run_worker(app.start_find("Lapis-715"))
            await self.wait_results(app, pilot)
            self.assertTrue(stopped.is_set())
            self.assertIn("Lapis-715", app.chooser.current().value.snippet)
            await pilot.press("escape")
            await self.type_line(app, pilot, "Keep replying [fake:hang]")
            await until(pilot, lambda: bool(self.box.turn_calls()))
            await self.type_line(app, pilot, "/find Lapis-715")
            await self.wait_results(app, pilot)
            self.assertTrue(app.running)
            conversation = app.thread.id
            await pilot.press("enter")
            await until(pilot, lambda: "A reply is running" in plain_screen(app))
            self.assertEqual(app.thread.id, conversation)
            self.assertTrue(app.running)
            await pilot.press("escape")
            await until(pilot, lambda: not app.running)
        self.assertTrue(all(thread != threading.get_ident() for thread in threads))

    async def test_find_preview_leaves_both_chats_selection_and_draft_rows_untouched(self):
        other = self.box.workspace / "another"
        codex = entry(self.db, other, "export", "codex", "Export retry notes", "gpt-6.2-sol")
        turn(self.db, codex, "codex", NEW + 5, "Check the export", "An ordinary reply.")
        target = [codex, None, "codex", "gpt-6.2-sol", ""]
        sessions.set_setting(self.db, "chat.target:export", json.dumps(target))
        sessions.write_draft(self.db, "draft:chat:export", json.dumps({
            "text": "Export draft for Codex", "attachment": None, "parked": [], "recipient": target}))

        self.enterContext(patch.object(XframeApp, "check_agents"))
        app = XframeApp(self.db, self.box.workspace)
        async with app.run_test(size=(146, 32)) as pilot:
            await pilot.pause()
            await app.resume_conversation("panes")
            self.assertEqual(app.ws.session, self.claude)
            attachment = next(reply for reply in app.relay_replies() if reply["session"] == self.extra)
            app.set_attachment(attachment)
            original = "Pane draft for Claude Code"
            app.composer.set_value(original)
            app.save_draft()
            sessions.set_setting(self.db, XframeApp.START_ENTRY,
                                 json.dumps(["codex", "codex", "gpt-6.2-sol", ""]))
            before = list(self.db.iterdump())
            changes = self.db.total_changes

            app.open_chooser(app.sessions_picker())
            app.composer.set_value("Export")
            await pilot.pause(.35)
            await pilot.press("escape")
            self.assertEqual(app.composer.text, original)
            self.assertEqual(app.attachment, attachment)

            await self.type_line(app, pilot, f'/find "[a%_b]"\n{original}')
            await self.wait_results(app, pilot)
            await pilot.press(*"filter", "escape")
            self.assertEqual(app.composer.text, original)
            self.assertEqual(app.attachment, attachment)

            await self.type_line(app, pilot, f'/find "[a%_b]"\n{original}')
            await self.wait_results(app, pilot)
            await pilot.press("enter")
            await until(pilot, lambda: app.thread.id == "export" and "Find match" in plain_screen(app))
            self.assertEqual(app.pane.agent, "codex")
            self.assertEqual(app.composer.text, "Export draft for Codex")
            await pilot.pause(.35)
            self.assertEqual(list(self.db.iterdump()), before)
            self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(list(self.db.iterdump()), before)
        self.assertEqual(self.db.total_changes, changes)

    async def test_first_action_in_find_preview_saves_the_selection(self):
        def stored_target():
            return json.loads(sessions.setting(self.db, "chat.target:panes"))

        app = XframeApp(self.db, self.box.workspace)
        async with app.run_test(size=(146, 32)) as pilot:
            await ready(pilot, app)
            for action, saved, expected in (("tab", self.claude, self.extra), ("/codex", self.claude, self.extra),
                                            ("/claude", self.extra, self.claude),
                                            ("/model gpt-6.2-sol", self.extra, self.codex),
                                            ("draft", self.claude, self.claude)):
                with self.subTest(action=action):
                    sessions.set_setting(self.db, "chat.target:panes", saved)
                    await self.type_line(app, pilot, "/find Aster-521")
                    await self.wait_results(app, pilot)
                    await pilot.press("enter")
                    await until(pilot, lambda: app.find_preview and app.ws.session == saved)
                    if action == "tab":
                        await pilot.press("tab")
                        self.assertTrue(app.switch_mode)
                        self.assertEqual(app.panes[app.input_target].ws.session, expected)
                        self.assertEqual(stored_target()[0], expected)
                        await pilot.press("escape")
                    elif action == "draft":
                        await pilot.press(*"new draft")
                    else:
                        await self.type_line(app, pilot, action)
                    await until(pilot, lambda: not app.find_preview and app.ws.session == expected)
                    self.assertEqual(stored_target()[0], expected)
                    self.assertEqual(sessions.setting(self.db, "last_agent"), app.pane.agent)
            await until(pilot, lambda: json.loads(
                sessions.setting(self.db, "draft:chat:panes") or "{}").get("text") == "new draft")
            draft = json.loads(sessions.setting(self.db, "draft:chat:panes"))
            self.assertEqual(draft["text"], "new draft")
            self.assertEqual(draft["recipient"][0], self.claude)

            native = entry(self.db, self.box.workspace, "preview-send", "claude", "Preview send")
            turn(self.db, native, "claude", NEW + 9, "Find the send marker", "Preview-send marker.")
            message = "Send the saved preview draft [fake:bookquiet]"
            sessions.write_draft(self.db, "draft:chat:preview-send", json.dumps({
                "text": message, "attachment": None, "parked": [],
                "recipient": [native, None, "claude", "", ""]}))
            await self.type_line(app, pilot, '/find "Preview-send marker"\nnew draft')
            await self.wait_results(app, pilot)
            await pilot.press("enter")
            await until(pilot, lambda: app.find_preview and app.thread.id == "preview-send")
            self.assertEqual(app.composer.text, message)
            finished = app.turns_finished
            await pilot.press("enter")
            self.assertFalse(app.find_preview)
            target = json.loads(sessions.setting(self.db, "chat.target:preview-send"))
            self.assertEqual(target[0], native)
            await until(pilot, lambda: app.turns_finished > finished)
            self.assertEqual(self.box.turn_calls()[-1]["agent"], "claude")

    @unittest.skipUnless(TMUX, "tmux is required")
    def test_find_keeps_draft_recipient_after_sessions_and_sigkill(self):
        def open_panes(app):
            app.send("/sessions")
            app.wait_screen("saved chats")
            app.type("Pane retry notes")
            app.keys("Enter")
            app.wait_screen("Aster-521 marker")

        def open_find_result(app):
            app.keys("Home")
            app.type('/find "[a%_b]"')
            app.keys("C-j", "Enter")
            app.wait_screen("saved turn matched")
            app.keys("Enter")
            app.wait_screen("Find match")
            app.wait_screen("Message Claude Code")

        slot = "draft:chat:panes"
        text = "Keep this draft for Claude Code"
        with terminal(self.box) as app:
            open_panes(app)
            app.wait_screen("Message Claude Code")
            app.type(text)
            saved = app.wait(lambda: sessions.setting(self.db, slot), "draft in the first chat")
            self.assertEqual(json.loads(saved)["recipient"][0], self.claude)

            open_find_result(app)
            open_panes(app)
            app.wait_screen(text)
            self.assertEqual(sessions.setting(self.db, slot), saved)
            open_find_result(app)
            app.stop(signal.SIGKILL)
            self.assertEqual(sessions.setting(self.db, slot), saved)

            app.start()
            open_panes(app)
            app.wait_screen(text)
            self.assertEqual(sessions.setting(self.db, slot), saved)
            app.keys("Enter")
            call = app.wait(lambda: next((call for call in self.box.turn_calls()
                                          if text in call["argv"]), None), "restored draft sent")
            self.assertEqual(call["agent"], "claude")

    async def test_3000_long_turns_show_results_within_one_second(self):
        self.assertTrue(hasattr(XframeApp, "start_find"), "full-screen /find worker is missing")
        add_many(self.db, self.box.workspace, 2994)
        self.assertEqual(self.db.execute("SELECT count(*) FROM turns").fetchone()[0], 3000)
        app = XframeApp(self.db, self.box.workspace)
        async with app.run_test(size=(146, 32)) as pilot:
            app.composer.set_value('/find "Timing Rune-3000"')
            started = time.perf_counter()
            app.submit_composer()

            def visible():
                return (app.chooser.is_open and app.chooser.picker.kind == "find"
                        and "Timing Rune-3000" in plain_screen(app))

            while not visible() and time.perf_counter() - started < 2:
                await asyncio.sleep(.005)
            elapsed = time.perf_counter() - started
            self.assertTrue(visible())
            self.assertLess(elapsed, 1.0)
            self.assertIn("Timing Rune-3000", app.chooser.current().value.snippet)
            print(f"Full-screen search over 3,000 turns reached the picker in {elapsed:.3f} s.")

    async def test_help_and_readme_show_two_examples(self):
        from helpers import ROOT
        help_text = self.line("/help")
        app = XframeApp(self.db, self.box.workspace)
        async with app.run_test(size=(146, 32)):
            full_help, _ = app.help_text()
            commands = [choice for choice in app.palette().choices if choice.value == "/find"]
            self.assertTrue(commands, "/find is missing from the command list")
            description = commands[0].cells[1][0]
        for guide in (help_text, full_help, description, (ROOT / "docs/GUIDE.md").read_text()):
            self.assertIn('/find "Q317: pane is busy"', guide)
            self.assertIn("/find file:ui/app.py by:codex", guide)
