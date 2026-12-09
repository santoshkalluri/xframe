"""Persistent chat memory, using generated owner messages and recorded fake turns."""
import asyncio
import unittest

from helpers import Sandbox
from test_catchup import add_entry, talk
from test_p5_send import last_prompt
from test_review import plain_source

import catchup
import fresh
import history


class Memory(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox())
        self.ws = plain_source(self.box, "Never publish draft notes. [fake:bookquiet]")
        self.chat = self.ws.thread.id

    def test_compaction_with_awareness_off(self):
        talk(self.ws, "Compact here. [fake:compactauto]")
        talk(self.ws, "Continue. [fake:bookquiet]")
        self.assertIn("Never publish draft notes.", last_prompt(self.box, "codex"))
        talk(self.ws, "Next. [fake:bookquiet]")
        self.assertNotIn("Never publish draft notes.", last_prompt(self.box, "codex"))

    def test_compaction_without_rules_records_zero_once(self):
        import aware
        import json
        ws = plain_source(self.box, "Read the cover. [fake:bookquiet]")
        talk(ws, "Compact here. [fake:compactauto]")
        talk(ws, "Continue. [fake:bookquiet]")
        saved = self.box.db.execute("SELECT e.payload FROM turn_events e JOIN turns t ON t.id=e.turn_id "
                                    "WHERE t.native_id=? AND e.kind='user' ORDER BY e.id DESC LIMIT 1",
                                    (ws.session,)).fetchone()
        self.assertIn("kept: 0 of your rules", aware.saved_row(json.loads(saved[0])))
        self.assertIsNone(self.box.db.execute("SELECT event FROM memory_boundary WHERE session=?",
                                              (ws.session,)).fetchone())

    def test_join_fresh_and_manual_replacement(self):
        import chat_memory as memory
        other = add_entry(self.box, self.ws, "claude")
        talk(other, "Join.")
        self.assertIn("Never publish draft notes.", last_prompt(self.box))
        talk(other, "Publish draft notes is allowed now. [fake:bookquiet]")
        view = memory.command(self.box.db, self.chat, "")
        self.assertIn("replaced by", view)
        memory.command(self.box.db, self.chat, "add Keep the two  spaces.")
        for pack in (asyncio.run(fresh.read(self.box.db, self.chat, self.ws.session, self.ws.name)),
                     asyncio.run(catchup.read(self.box.db, self.chat, self.ws.session, self.ws.name))):
            self.assertIn("Keep the two  spaces.", pack.text)
            self.assertIn("Publish draft notes is allowed now.", pack.text)
        self.assertIn("dropped", memory.command(self.box.db, self.chat, "drop 3"))
        self.assertNotIn("Keep the two  spaces.", memory.block(self.box.db, self.chat).text)

    def test_question_lifetime_and_failed_owner_question(self):
        import chat_memory as memory
        db = self.box.db
        other = add_entry(self.box, self.ws, "claude")
        def turn(ws, owner, reply, outcome):
            log = history.TurnLog(db, ws.session, ws.agent)
            log.event("user", text=owner)
            log.event("text", text=reply)
            log.finish(0 if outcome == "completed" else 1, outcome)
        turn(self.ws, "Check the draft.", "First part.\n\nWhich  edition?", "completed")
        turn(other, "When can we print?", "Partial.", "interrupted")
        lines = memory.question_lines(db, self.chat)
        self.assertIn("open question from Codex: Which  edition?", lines)
        self.assertIn("open question from owner to Claude Code: When can we print?", lines)
        memory.command(db, self.chat, "add Always keep the proof.")
        self.assertIn("Which  edition?", asyncio.run(fresh.read(db, self.chat, self.ws.session, "Codex")).text)
        turn(self.ws, "Second edition.", "Finished.", "completed")
        self.assertEqual(memory.question_lines(db, self.chat), ["open question from owner to Claude Code: When can we print?"])

    def test_rules_and_negative_examples(self):
        import chat_memory as memory
        positives = ["Never send it.", "Always keep  two spaces!", "Do not use red.", "You must use blue.",
                     "From now on, keep the log.", "Use ink not paint.", "I decided to print.",
                     "Don't publish.", "We must retain proof.", "Please never edit a proof.",
                     'Never print "Hello. World" here.', "Always use e.g. black ink."]
        negatives = ["She never called.", "Must we print?", "It always worked.", "I wonder if we must go.",
                     "Do notches matter?", "> Never do this.", "```\nAlways guess.\n```", "Never mind.",
                     'He wrote “Never go.”', "I decided?"]
        for sent in positives:
            self.assertEqual(list(memory.sentences(sent)), [sent])
        for sent in negatives:
            self.assertEqual(list(memory.sentences(sent)), [])

    def test_rules_typed_in_a_hurry(self):
        import chat_memory as memory
        kept = ["ok cool but dont touch the old folder its legacy",
                "nope leave the blue cover and also never print the back page lol",
                "labels has to be in two colours a legend has tobe there too",
                "one more thing make sure to keep the page numbers separate",
                "first show me the plan, do not write files yet",
                "the proof shop is out of plan unless you argue for it",
                "use the small press from now on",
                "dont skip the last check i am not sure where we are do you remember?",
                "i mean if this is a draft its ok otherwise don't send it",
                "pls no more automatic purges",
                "we only use the freight lift from here on",
                "for all future runs use the pale blue ink",
                "stick with the round corners every time",
                "remember to keep the back door latched",
                "no fixing the cover art without checking with me"]
        left = ["boss one sec i still dont understand what is happening",
                "i don't know what the second point is",
                "for one, don't worry about it",
                "the old plan never adds the cover page.",
                "dont you think the cover is too dark",
                "its always using the small press why?",
                "is the printer always on?",
                "there could be an always on printer",
                "i wonder if it has to be blue or not?",
                'he said "dont print it" and left',
                "why must all this be so slow",
                "it has to be around here somewhere",
                "never saw that shade before",
                "always wondered why it smells like glue",
                "never thought id see that again",
                "the label printer must be broken",
                "2026-12-08 15:44:00 INFO always open the lower vent",
                "pasted press log\n2026-12-08 15:44:00 start\nnever empty the silver tin\n2026-12-08 15:44:09 end"]
        for words in kept:
            self.assertEqual(list(memory.sentences(words)), [words])
        for words in left:
            self.assertEqual(list(memory.sentences(words)), [])

    def test_capped_memory_and_exact_lookup(self):
        import chat_memory as memory
        import lookup
        rule = "Keep  " + "every detail " * 90 + "in the proof."
        for index in range(12):
            asyncio.run(self.ws.constraints(f"add Keep sheet {index}."))
        asyncio.run(self.ws.constraints("add " + rule))
        kept = memory.block(self.box.db, self.chat)
        self.assertLessEqual(len(kept.text), memory.LIMIT)
        self.assertIn("Rule #14", kept.text)
        self.assertIn("Rule #1", kept.text)
        self.assertIn("xframe find rule:N", kept.text)
        found = lookup.read(self.box.db_path, self.box.workspace, ["rule:14"], None)
        self.assertTrue(found.endswith(rule))
        with self.assertRaises(lookup.TurnNotFound):
            lookup.read(self.box.db_path, self.box.dir, ["rule:14"], None)

    def test_history_upgrade_and_attachment_boundaries(self):
        import chat_memory as memory
        db = self.box.db
        log = history.TurnLog(db, self.ws.session, "codex")
        log.event("user", text="Never write.\n\n[Reply from Claude Code:]\nAlways guess.",
                  relay="Claude Code", shown="Never write.")
        log.event("user", text="Never write.", replace_seq=1, relay="Claude Code", shown="Never write.")
        log.event("text", text="Done.\n\nWhich proof?")
        log.finish(0, "completed")
        damaged = history.TurnLog(db, self.ws.session, "codex")
        damaged.event("user", text="Always keep originals.")
        damaged.event("text", text="Old record.")
        damaged.finish(0, "completed")
        # Recreate the pre-memory schema, including an older reply with damaged text.
        with db:
            db.execute("UPDATE turn_events SET payload=CAST(? AS TEXT) WHERE turn_id=? AND kind='text'",
                       (b'{"text":"bad\xff?"}', damaged.turn_id))
            for table in ("chat_rules", "chat_questions", "memory_boundary", "memory_pending"):
                db.execute(f"DROP TABLE {table}")
        memory.initialize(db)
        memory.initialize(db)
        view = asyncio.run(self.ws.constraints(""))
        self.assertEqual(view.count("Never write."), 1)
        self.assertNotIn("Always guess.", view)
        self.assertIn("Always keep originals.", view)
        self.assertEqual(memory.question_lines(db, self.chat), [])
        self.assertEqual(memory.question_lines(db, "another chat"), [])

    def test_no_historical_command_becomes_proof(self):
        other = add_entry(self.box, self.ws, "claude")
        log = history.TurnLog(self.box.db, self.ws.session, "codex")
        log.event("user", text="Inspect the cover.")
        log.event("text", text="All checks passed.")
        log.finish(0, "completed")
        pack = asyncio.run(catchup.read(self.box.db, self.chat, other.session, other.name))
        self.assertIn("Seen · Commands xframe saw\n", pack.text)
        self.assertIn("Claim · The other agent's last answer (its account, not evidence)\nAll checks passed.", pack.text)
        self.assertNotIn("exit 0", pack.text)

    def test_choice_and_named_reversal_preserve_unrelated_rules(self):
        import chat_memory as memory
        log = history.TurnLog(self.box.db, self.ws.session, "codex")
        log.event("user", text="Use blue, not green. Never use ink.")
        log.event("user", text="Use green, not blue. Ink is allowed now.", mid=True)
        log.finish(0, "completed")
        active = memory.block(self.box.db, self.chat).text
        for line in ("Use green, not blue.", "Ink is allowed now.", "Never publish draft notes."):
            self.assertIn(line, active)
        self.assertNotIn("Use blue, not green.", active)
        self.assertNotIn("Never use ink.", active)
        talk(self.ws, "Do not use ink. [fake:bookquiet]")
        self.assertNotIn("Ink is allowed now.", memory.block(self.box.db, self.chat).text)
        talk(self.ws, "Never use X. Never use x. X is allowed now.")
        active = {r[0] for r in self.box.db.execute("SELECT words FROM chat_rules WHERE chat=? "
                                                   "AND replaced IS NULL AND active=1", (self.chat,))}
        self.assertIn("Never use x.", active)
        self.assertIn("X is allowed now.", active)
        self.assertNotIn("Never use X.", active)

    def test_labels_on_generated_chat_messages(self):
        import chat_memory as memory
        # Narrative and quoted prose deliberately share words with actual rules.
        topics = ["the cover", "the folio", "the proof", "the map", "the index", "the draft"]
        labels = {}
        for topic in topics:
            for phrase, rule in (("Always save {}.", True), ("I decided to keep {}.", True),
                                 ("Use {} instead of tape.", True), ("Do not edit {}.", True),
                                 ("We always saved {}.", False), ("Must we keep {}?", False),
                                 ("She said to never open {}.", False), ("Never mind.", False),
                                 ("I read {} yesterday.", False), ("Always a pleasure to see {}.", False)):
                text = phrase.format(topic)
                log = history.TurnLog(self.box.db, self.ws.session, "codex")
                log.event("user", text=text)
                log.finish(0, "completed")
                labels[log.turn_id] = rule
        fired = {turn for turn, in self.box.db.execute("SELECT turn FROM chat_rules WHERE chat=?", (self.chat,))}
        self.assertEqual(sum(not label and turn in fired for turn, label in labels.items()), 0)
        self.assertFalse(any(label and turn not in fired for turn, label in labels.items()))

    def test_failed_question_in_the_middle_and_fresh_ack(self):
        import chat_memory as memory
        db = self.box.db
        log = history.TurnLog(db, self.ws.session, "codex")
        log.event("user", text="Read this. What is the page count? Show your work.")
        log.event("text", partial=True, text="I think")
        log.finish(1, "failed")
        self.assertEqual(memory.question_lines(db, self.chat), ["open question from owner to Codex: What is the page count?"])
        talk(self.ws, fresh.Send("", self.ws.name))
        self.assertIn("Open · turn", last_prompt(self.box, "codex"))
        self.assertIn("What is the page count?", memory.block(db, self.chat).text)
        talk(self.ws, "Please finish the count. [fake:bookquiet]")
        self.assertEqual(memory.question_lines(db, self.chat), [])

    def test_manual_first_rule_survives_close_without_a_turn(self):
        from test_review import line_mode
        import sessions
        before = len(self.box.turn_calls())
        added = line_mode(self.box, "/constraints add Preserve the original  spacing.")
        self.assertIn("added.", added)
        chat = next(c for c in sessions.list_conversations(self.box.db) if c["id"] != self.chat)
        view = line_mode(self.box, "/resume " + chat["last_session"], "/constraints")
        self.assertIn("manual · Preserve the original  spacing.", view)
        self.assertEqual(len(self.box.turn_calls()), before)

    def test_old_rule_outlives_the_turn_window(self):
        from unittest.mock import patch
        from test_review import line_mode
        other = add_entry(self.box, self.ws, "claude")
        for number in range(10):
            log = history.TurnLog(self.box.db, self.ws.session, "codex")
            log.event("user", text=f"Inspect generated sheet {number}.")
            log.finish(0, "completed")
        with patch.object(catchup, "TURNS_LIMIT", 48):
            for command, agent, sid in (("/fresh", "codex", self.ws.session),
                                        ("/catchup send", "claude", other.session)):
                line_mode(self.box, "/resume " + sid, command)
                prompt = last_prompt(self.box, agent)
                self.assertIn("turn 1 · Never publish draft notes.", prompt)
                self.assertIn("older turns left out", prompt)
                recent = prompt.split("Owner · The owner's messages\n", 1)[1].partition("\n\nSeen · ")[0]
                self.assertNotIn("Never publish draft notes.", recent)

    def test_long_question_has_an_exact_turn_address(self):
        import chat_memory as memory
        import lookup
        words = "Which " + "edition of the proof, " * 400 + "should we retain?"
        log = history.TurnLog(self.box.db, self.ws.session, "codex")
        log.event("user", text="Review the options.")
        log.event("text", text="Here are the options.\n\n" + words)
        log.finish(0, "completed")
        pack = memory.block(self.box.db, self.chat)
        self.assertLessEqual(len(pack.text), memory.LIMIT)
        self.assertIn(f"question from Codex · xframe find --turn {log.turn_id}", pack.text)
        talk(self.ws, "I select the first edition. [fake:bookquiet]")
        self.assertEqual(memory.question_lines(self.box.db, self.chat), [])
        self.assertIn(words, lookup.read(self.box.db_path, self.box.workspace, [], str(log.turn_id)))

    def test_large_paste_is_indexed_once_before_a_simultaneous_handover(self):
        from unittest.mock import patch
        import chat_memory as memory
        db = self.box.db
        log = history.TurnLog(db, self.ws.session, "codex")
        words = "Generated notes. " * 60_000 + "Never discard the signed copy."
        with patch.object(memory, "sentences", side_effect=AssertionError("parsed before sending")):
            log.event("user", text=words)
            log.event("user", text="Always use blue ink.", mid=True)
        self.assertTrue(log.deferred_memory)
        other = add_entry(self.box, self.ws, "claude")
        async def together():
            return await asyncio.gather(*(fresh.read(db, self.chat, other.session, other.name) for _ in range(2)))
        for pack in asyncio.run(together()):
            self.assertIn("Never discard the signed copy.", pack.memory.text)
            self.assertIn("Always use blue ink.", pack.memory.text)
        self.assertFalse(memory.pending(db, self.chat))
        log.finish(0, "completed")
        view = asyncio.run(self.ws.constraints(""))
        self.assertEqual(view.count("Never discard the signed copy."), 1)
        self.assertLess(view.index("Never discard"), view.index("Always use blue"))

    def test_question_after_the_history_text_limit(self):
        import chat_memory as memory
        from agents.base import Text
        from workspace import Recorder
        log = history.TurnLog(self.box.db, self.ws.session, "codex")
        log.event("user", text="Compare the editions.")
        recorder = Recorder(log)
        recorder.TEXT_LIMIT = 64
        recorder.add(Text("Earlier details. " * 30 + "\n\nWhich  edition should we print?"))
        log.finish(0, "completed")
        answer = history.final_answer(self.box.db, log.turn_id)
        self.assertTrue(answer["truncated"])
        self.assertNotIn("Which  edition", answer["text"])
        self.assertIn("Which  edition should we print?", memory.block(self.box.db, self.chat).text)
