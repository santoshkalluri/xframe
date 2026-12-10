"""Saved chat names and search, using generated history only."""

import json
import unittest

from helpers import Sandbox

import history
import sessions
from ui.app import XframeApp
from ui.chooser import Chooser


class ChatNames(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox())
        self.db = self.box.db
        self.app = XframeApp(self.db, self.box.workspace)
        self.stamp = 100

    def entry(self, chat, title="hi", agent="codex", model="", folder=None, task=None):
        native = f"{chat}-{agent}"
        sessions.create_session(self.db, agent, folder or self.box.workspace, title, task_id=task,
                                native_id=native, conversation=chat, model=model)
        return native

    def turn(self, native, text, *, events=(), model=None, task=None, **payload):
        agent = native.rsplit("-", 1)[1]
        log = history.TurnLog(self.db, native, agent, task)
        with self.db:
            self.db.execute("UPDATE turns SET started=? WHERE id=?", (self.stamp, log.turn_id))
            messages = (dict(text=text, **payload), *events)
            for seq, message in enumerate(messages, 1):
                self.db.execute(
                    "INSERT INTO turn_events(turn_id, seq, stamp, kind, payload) VALUES (?, ?, ?, 'user', ?)",
                    (log.turn_id, seq, message.get("stamp", self.stamp + seq), json.dumps(message)))
        self.stamp += 10
        log.model(model)
        log.finish(0, "completed")

    def shown(self, chat):
        return next(choice.cells[1][0] for choice in self.app.sessions_picker().choices if choice.value == chat)

    def matching(self, query, picker=None):
        chooser = Chooser(self.app.glyphs)
        chooser.picker = picker if picker is not None else self.app.sessions_picker()
        chooser.filter(query)
        return [choice.value for choice in chooser.matches]

    def test_real_titles_keep_their_name_without_reading_messages(self):
        ordinary = self.entry("real", "Fix the test runner")
        task = self.entry("task", "Start the audit", task=7)
        self.turn(ordinary, "Fix the test runner and check the report")
        self.turn(ordinary, "Later ordinary request")
        self.turn(task, "Start the audit\n\nGenerated notes", task=7)
        self.turn(task, "Later task request", task=7)
        statements = []
        self.db.set_trace_callback(statements.append)
        try:
            self.assertEqual(self.shown("real"), "Fix the test runner")
            self.assertEqual(self.shown("task"), "Start the audit")
            self.app.first_ws.thread.id = "task"
            self.assertEqual(self.app.conversation_title(), "Start the audit")
        finally:
            self.db.set_trace_callback(None)
        # Titles never come from the messages. The one allowed look at events is the fresh-session
        # chain: it reads only the sessions that /fresh replaced, not every chat's turns.
        # The count of open reviews reads review records only, through their own index.
        reads = [stmt for stmt in statements if "turn_events" in stmt and "fresh_divider" not in stmt
                 and "e.kind='chat_review'" not in stmt]
        self.assertEqual(reads, [])
        for stmt in statements:
            if "e.kind='chat_review'" in stmt:
                plan = " ".join(row[3] for row in self.db.execute("EXPLAIN QUERY PLAN " + stmt))
                self.assertIn("SCAN e USING INDEX turn_events_review", plan)    # review rows only

    def test_filler_is_skipped_and_a_substantive_slash_message_is_kept(self):
        filler = ("hi", "hello", "hey", "boss", "hey boss", "yo", "ok", "test", "clear", "/team hi",
                  "hi!!", "  /TEAM, HEY, BOSS! ", "!!!", "/clear", "yes", "a 2 c")
        for i, greeting in enumerate(filler):
            with self.subTest(greeting=greeting):
                chat = f"greeting{i}"
                native = self.entry(chat, greeting)
                self.turn(native, greeting)
                self.turn(native, "/tasks your task is to take up the lane", plan=True)
                self.assertEqual(self.shown(chat), "/tasks your task is to take up the lane")

    def test_uses_second_agent_and_keeps_the_name_consistent(self):
        first = self.entry("both", "hey")
        second = self.entry("both", "Review the new workspace guide", agent="claude")
        self.turn(first, "hey")
        self.turn(second, "Review the new workspace guide")
        self.turn(first, "Later request for Codex")
        self.app.first_ws.thread.id = "both"
        self.assertEqual((self.shown("both"), self.app.conversation_title(),
                          self.app.facts(probe=False)["recent"][0]["title"]),
                         ("Review the new workspace guide",) * 3)
        self.assertEqual(sessions.list_conversations(self.db)[0]["title"], "hey")
        self.assertEqual(sessions.get_session(self.db, first)["title"], "hey")

    def test_short_messages_are_skipped_and_only_filler_keeps_the_title(self):
        for chat in ("short-only", "has-request"):
            native = self.entry(chat)
            for message in ("hi", "i", "c"):
                self.turn(native, message)
        self.turn(native, "Check the export settings")
        self.assertEqual(self.shown("short-only"), "hi")
        self.assertEqual(self.shown("has-request"), "Check the export settings")

    def test_name_redacts_older_payload_and_uses_one_line(self):
        native = self.entry("redact")
        self.turn(native, "hi")
        secret = "example_fake_secret_value"
        self.turn(native, f"Rotate token={secret}\nand check access")
        label = self.shown("redact")
        self.assertEqual(label, "Rotate token=[redacted: secret] and check access")
        self.assertNotIn(secret, label)

    def test_relay_advice_and_steering_use_only_owner_words_in_event_order(self):
        first = self.entry("history")
        second = self.entry("history", agent="claude")
        self.turn(first, "hi", events=(
            {"text": "hey\n\n[Reply from Claude Code:]\nGenerated answer", "mid": True},
            {"text": "Late steering", "mid": True, "stamp": 159},
        ))
        self.turn(second, "A generated hand-off", relay="Codex", shown="")
        self.turn(second, "A report from the supervisor", advice=True)
        self.turn(second, "An owner question\n\nA relayed answer", relay="Codex", shown="An owner question")
        self.assertEqual(self.shown("history"), "An owner question")

    def test_steering_can_supply_the_first_substantive_name(self):
        native = self.entry("steering")
        self.turn(native, "hi", events=(
            {"text": "Check the settings\n\n[Reply from Codex:]\nGenerated answer", "mid": True},
        ))
        self.turn(native, "Later request")
        self.assertEqual(self.shown("steering"), "Check the settings")

    def test_older_turns_can_join_the_chat_by_session_id(self):
        native = self.entry("older")
        self.turn(native, "hi")
        self.turn(native, "Look at the backup", model="claude-mythos-5-2")
        with self.db:
            self.db.execute("UPDATE turns SET conversation=NULL")
        self.assertEqual(self.shown("older"), "Look at the backup")
        self.assertEqual(self.matching("mythos"), ["older"])

    def test_model_search_finds_every_entry_and_older_turn_model(self):
        first = self.entry("changed", model="gpt-6.2-sol")
        second = self.entry("changed", agent="claude", model="claude-opus-5-5")
        self.turn(first, "hi", model="gpt-6.2-astra")
        self.turn(first, "Read the notes", model="gpt-6.2-sol")
        self.turn(second, "hello", model="claude-mythos-5-2")
        other = self.entry("another", agent="claude", model="claude-mythos-5-2")
        self.turn(other, "Review queue")
        self.entry("scattered-one", "Set open limits")
        self.entry("scattered-two", "Audit system trace records")
        self.entry("scattered-three", "Map your test history over sessions")
        for query in ("mythos", "opus", "astra", "sol", "claude-mythos-5-2"):
            with self.subTest(query=query):
                expected = {
                    "mythos": ["another", "changed", "scattered-three"],
                    "opus": ["changed"],
                    "astra": ["changed", "scattered-two"],
                    "sol": ["changed", "scattered-one"],
                    "claude-mythos-5-2": ["another", "changed"],
                }[query]
                self.assertEqual(self.matching(query), expected)

    def test_second_agent_title_finds_the_chat_before_scattered_letters(self):
        first = self.entry("team")
        second = self.entry("team", "Review YouTube captions", agent="claude")
        self.turn(first, "hi")
        self.turn(first, "Sort the sample clips")
        self.turn(second, "Review YouTube captions")
        self.entry("scattered", "Yesterday our unit tested unusual bugs elsewhere")

        self.assertEqual(self.shown("team"), "Sort the sample clips")
        for query in ("youtube", "you"):
            with self.subTest(query=query):
                self.assertEqual(self.matching(query), ["team", "scattered"])

    def test_second_agent_title_is_searchable_with_secrets_redacted(self):
        secret = "generatedsearchsecret"
        self.entry("team", "Sort the sample clips")
        self.entry("team", f"Check captions\ntoken={secret}", agent="claude")

        self.assertEqual(self.matching(f"token={secret}"), [])
        self.assertEqual(self.matching("captions token=[redacted:"), ["team"])

    def test_shown_name_is_ranked_and_the_old_search_words_are_available(self):
        native = self.entry("saved", folder="/generated/checkouts")
        self.turn(native, "hi")
        self.turn(native, "Guide to the export queue")
        self.entry("substring", "A guide for testing", agent="claude")
        self.entry("fuzzy", "Get usable items done eventually", agent="claude")
        self.assertEqual(self.matching("guide"), ["saved", "substring", "fuzzy"])
        self.assertEqual(self.matching("hi"), ["saved"])
        self.assertEqual(self.matching("export"), ["saved"])
        self.assertEqual(self.matching("-"), [])
        for query in ("saved", "codex", "checkouts"):
            with self.subTest(query=query):
                self.assertEqual(self.matching(query), ["saved"])

    def test_other_pickers_keep_their_search_results(self):
        model = "claude-mythos-5-2"
        self.app.ws.set_model(model)
        cases = (
            (self.app.palette(), {"/sessions": ["/sessions"], "/q": ["/exit"], "/saved-chat": []}),
            (self.app.agents_picker(), {"claude": ["claude"], "cod": ["codex", "claude"], "claude-code": []}),
            (self.app.model_picker(), {"default": [""], "claude": [model, ""], model: [model]}),
        )
        for picker, queries in cases:
            for query, expected in queries.items():
                with self.subTest(picker=picker.kind, query=query):
                    self.assertEqual(self.matching(query, picker), expected)
