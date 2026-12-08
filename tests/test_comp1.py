"""After a compaction: xframe notices it even when the agent does not say so, and the next
message tells the agent that the full record of the chat can be looked up. Stand-ins only."""
import json
import unittest

from helpers import Sandbox
import aware
import history
import sessions
from test_catchup import talk
from test_p5_send import last_prompt
from workspace import Workspace


def compactions(box):
    """(turn, trigger) for every saved compaction notice, in order."""
    found = []
    for turn, payload in box.db.execute(
            "SELECT turn_id, payload FROM turn_events WHERE kind='notice' ORDER BY id"):
        mark = (json.loads(payload).get("compaction") or {})
        if mark.get("boundary_id"):
            found.append((turn, mark.get("trigger")))
    return found


def notices(box):
    return [json.loads(payload).get("text", "") for payload, in box.db.execute(
        "SELECT payload FROM turn_events WHERE kind='notice' ORDER BY id")]


def user_rows(box):
    return [aware.saved_row(json.loads(payload)) for payload, in box.db.execute(
        "SELECT payload FROM turn_events WHERE kind='user' ORDER BY id")]


class Drop(unittest.TestCase):
    """A compaction the agent's stream never reported (seen in the owner's real records)."""

    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True))
        self.ws = Workspace(self.box.db, self.box.workspace)
        self.ws.set_agent("claude")

    def test_a_large_context_that_shrinks_unreported_is_saved_as_a_compaction(self):
        talk(self.ws, "Fill the chat. [fake:fill]")           # the stand-in reports 320,000 tokens in use
        self.assertEqual(compactions(self.box), [])
        second = talk(self.ws, "A small next step.")          # an ordinary reply: about 22,000
        self.assertEqual(compactions(self.box), [(second, "seen")])
        line = next(text for text in notices(self.box) if text.startswith("Chat compacted here"))
        self.assertIn("Chat compacted here by Claude Code · about 320,000 → about ", line)
        self.assertTrue(line.endswith("tokens (seen from the context size)"), line)
        talk(self.ws, "Another small step.")
        self.assertEqual(compactions(self.box), [(second, "seen")], "one drop is one compaction")

    def test_a_reported_compaction_is_not_saved_twice(self):
        talk(self.ws, "Fill the chat. [fake:fill]")
        turn = talk(self.ws, "Read this [fake:compactauto]")   # reported by the agent; the reading also drops
        self.assertEqual(compactions(self.box), [(turn, "auto")])

    def test_a_report_that_comes_after_its_lower_reading_is_one_compaction(self):
        talk(self.ws, "Fill the chat. [fake:fill]")
        turn = talk(self.ws, "Reading first, report after. [fake:compactlate]")
        self.assertEqual(compactions(self.box), [(turn, "seen")])
        talk(self.ws, "The chat stays this size. [fake:steady]")
        self.assertEqual(compactions(self.box), [(turn, "seen")])

    def test_a_report_with_no_reading_explains_the_next_lower_reading(self):
        talk(self.ws, "Fill the chat. [fake:fill]")
        turn = talk(self.ws, "Report at the end, no reading. [fake:compactquiet]")
        self.assertEqual(compactions(self.box), [(turn, "auto")])
        talk(self.ws, "First reading after it. [fake:steady]")
        self.assertEqual(compactions(self.box), [(turn, "auto")])

    def test_shallow_falls_and_small_chats_are_not_compactions(self):
        talk(self.ws, "Near the limit. [fake:near]")           # 300,000
        talk(self.ws, "A little lower. [fake:low]")            # 278,000: less than 40% lost
        self.assertEqual(compactions(self.box), [])
        self.assertFalse(history.compaction_drop(59_999, 1_000), "a small chat can shrink without a compaction")
        self.assertFalse(history.compaction_drop(100_000, 60_001))
        self.assertTrue(history.compaction_drop(100_000, 60_000))
        self.assertFalse(history.compaction_drop(None, 10_000))
        self.assertFalse(history.compaction_drop(100_000, 0))


class Recall(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True))
        self.ws = Workspace(self.box.db, self.box.workspace)
        self.ws.set_agent("claude")

    @staticmethod
    def line(first, last):
        """The line as it was when the message left: it counts the turns before that message."""
        return aware.RECALL.format(turns=f" (its turns here have numbers from {first} to {last})")

    def test_the_message_after_a_compaction_carries_the_lookup_line_once(self):
        first = talk(self.ws, "Start the work.")
        self.assertTrue(last_prompt(self.box).endswith(aware.CUE), "a new session gets the first-message line")
        talk(self.ws, "Read this [fake:compactauto]")
        self.assertNotIn("This chat was compacted", last_prompt(self.box))
        owner = "What did we decide at the start? [fake:steady]"
        third = talk(self.ws, owner)
        prompt = last_prompt(self.box)
        self.assertTrue(prompt.startswith(owner), prompt)
        self.assertTrue(prompt.endswith(self.line(first, third - 1)), prompt)
        self.assertIn('run xframe find "words", or xframe find --turn N', prompt)
        self.assertNotIn(aware.CUE, prompt, "the two lines never come together")
        self.assertEqual(user_rows(self.box)[-1], "kept: 0 of your rules · " + aware.RECALL_ROW)
        talk(self.ws, "And the next thing? [fake:steady]")
        self.assertNotIn("This chat was compacted", last_prompt(self.box), "said once per compaction")

    def test_each_new_compaction_brings_the_line_again(self):
        first = talk(self.ws, "Start the work.")
        talk(self.ws, "Read this [fake:compactauto]")
        talk(self.ws, "First question after it. [fake:steady]")
        self.assertIn("This chat was compacted", last_prompt(self.box))
        again = talk(self.ws, "Read this again [fake:compactauto]")
        talk(self.ws, "Second question after it. [fake:steady]")
        self.assertTrue(last_prompt(self.box).endswith(self.line(first, again)))

    def test_an_unreported_compaction_brings_the_line_too(self):
        first = talk(self.ws, "Fill the chat. [fake:fill]")
        small = talk(self.ws, "A small next step.")           # the drop is seen during this reply
        talk(self.ws, "What was the port again?")
        self.assertTrue(last_prompt(self.box).endswith(self.line(first, small)))

    def test_a_chat_older_than_awareness_gets_the_line_after_a_compaction(self):
        # The owner's long chat was created before sessions were marked for the first-message line.
        old = sessions.create_session(self.box.db, "claude", str(self.box.workspace), "Old chat")
        ws = Workspace(self.box.db, self.box.workspace)
        ws.resume(old)
        first = talk(ws, "Start the work.")
        self.assertNotIn(aware.CUE, last_prompt(self.box))
        compacted = talk(ws, "Read this [fake:compactauto]")
        talk(ws, "What did we decide? [fake:steady]")
        self.assertTrue(last_prompt(self.box).endswith(self.line(first, compacted)), last_prompt(self.box))

    def test_the_agents_own_slash_command_gets_no_line(self):
        talk(self.ws, "Start the work.")
        talk(self.ws, "Read this [fake:compactauto]")
        talk(self.ws, "/compact")                             # what "//compact" sends to the agent
        self.assertNotIn("This chat was compacted", last_prompt(self.box))
        talk(self.ws, "And now an ordinary question. [fake:steady]")
        self.assertIn("This chat was compacted", last_prompt(self.box), "the line waits for an ordinary message")

    def test_awareness_off_sends_nothing(self):
        talk(self.ws, "Start the work.")
        talk(self.ws, "Read this [fake:compactauto]")
        sessions.set_setting(self.box.db, "aware", "off")
        owner = "What did we decide? [fake:steady]"
        talk(self.ws, owner)
        self.assertEqual(last_prompt(self.box), owner)


if __name__ == "__main__":
    unittest.main()
