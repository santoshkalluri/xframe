"""Step 25: Ctrl+R attaches another agent's finished reply to the next message. Fakes only."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402


def claude_prompts(box):
    return [c["argv"][-1] for c in box.calls() if c["agent"] == "claude" and c["argv"][:1] == ["-p"]]


def relay_rows(app):
    from ui.app import RelayLine
    line = app.query_one("#relay", RelayLine)
    return str(line.render()).splitlines() if line.display else []


async def two_codex_replies(pilot, app):
    await to(pilot, app, "codex")
    await send(pilot, app, "first question")
    await settle(pilot, app, 1)
    await send(pilot, app, "second question")
    await settle(pilot, app, 2)
    await to(pilot, app, "claude")


class Attach(unittest.TestCase):
    def test_attach_cycle_and_drop(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press("ctrl+r")                               # nothing to attach yet
                await pilot.pause(0.2)
                nothing = (app.attachment, plain_screen(app))
                await two_codex_replies(pilot, app)
                seen = []
                for _ in range(4):
                    await pilot.press("ctrl+r")
                    await pilot.pause(0.1)
                    seen.append((app.attachment and app.attachment["id"], relay_rows(app)))
                await pilot.press("escape")
                await pilot.pause(0.1)
                return nothing, seen, app.attachment, relay_rows(app), plain_screen(app)
            (none, empty_screen), seen, after_esc, rows_after, screen = run(box, scenario)
        self.assertIsNone(none)
        self.assertIn("No finished reply from another agent to attach yet.", empty_screen)
        newest, older, wrapped, again = seen
        self.assertRegex(newest[1][0], r"^  ↪ Codex's last reply is attached → Claude Code  \".+\" \(\d+ lines?\)$")
        self.assertEqual(newest[1][1].strip(), "ctrl+r again: an older reply or another agent's · esc: drop it")
        self.assertRegex(older[1][0], r"^  ↪ An older reply of Codex is attached → Claude Code  ")
        self.assertNotEqual(newest[0], older[0])
        self.assertEqual(wrapped, (None, []))                             # then nothing attached
        self.assertEqual(again[0], newest[0])
        self.assertIsNone(after_esc)                                      # Esc drops it
        self.assertEqual(rows_after, [])
        self.assertIn("Message Claude Code", screen)                     # nothing else happened

    def test_the_receiver_gets_the_framed_reply_and_the_band_shows_the_mark(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                import history
                await two_codex_replies(pilot, app)
                await pilot.press("ctrl+r")
                item = dict(app.attachment)
                await send(pilot, app, "do you agree with this?")
                await settle(pilot, app, 3)
                await pilot.press("ctrl+r")
                await send(pilot, app, "")                               # an empty message carries it too
                await settle(pilot, app, 4)
                return item, plain_screen(app), history.finished_replies(app.ws.db, app.thread.id)
            item, screen, replies = run(box, scenario, size=(146, 60))
            prompts = claude_prompts(box)
        codex = next(r for r in replies if r["id"] == item["id"])
        self.assertEqual(codex["agent"], "codex")
        self.assertEqual(prompts[0], "do you agree with this?\n\n[Reply from Codex (gpt-6.2-astra):]\n" + codex["text"])
        self.assertEqual(prompts[1], "[Reply from Codex (gpt-6.2-astra):]\n" + codex["text"])
        self.assertNotIn("✓ Shell", prompts[0])                          # only the agent's words
        self.assertRegex(screen, r"❯ do you agree with this\?   ↪ with Codex's reply +→ Claude Code")
        band = next(row for row in screen.splitlines() if "do you agree with this?" in row)
        self.assertNotIn(codex["text"][:20], band)                       # not repeated in the band
        self.assertEqual(screen.count("[Reply from Codex"), 0)

    def test_queued_then_taken_back_and_reopened(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await two_codex_replies(pilot, app)
                await send(pilot, app, "busy [fake:slow]")
                await until(pilot, lambda: app.panes["claude"].replying)
                await pilot.press("ctrl+r")
                await send(pilot, app, "waits with it")
                await pilot.pause(0.2)
                waiting = plain_screen(app)
                await pilot.press("escape")                               # back into the empty input
                await pilot.pause(0.2)
                back = (app.composer.text, app.attachment is not None, list(app.queue))
                await send(pilot, app, "waits with it")
                await settle(pilot, app, 4)
                return waiting, back, app.thread.id
            waiting, back, conversation = run(box, scenario, size=(146, 50))
            prompts = claude_prompts(box)

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return plain_screen(app)
            reopened = run(box, again, size=(146, 60))
        self.assertRegex(waiting, r"waiting  Claude Code 1  waits with it  ↪ with Codex's reply +→ Claude Code")
        self.assertEqual(back, ("waits with it", True, []))               # it came back attached
        self.assertTrue(prompts[-1].startswith("waits with it\n\n[Reply from Codex (gpt-6.2-astra):]\n"))
        self.assertRegex(reopened, r"❯ waits with it   ↪ with Codex's reply +→ Claude Code")
        self.assertNotIn("[Reply from Codex", reopened)

    def test_turning_to_the_author_drops_it_with_a_hint(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await two_codex_replies(pilot, app)
                await pilot.press("ctrl+r")
                before = app.attachment is not None
                await pilot.press("tab")                                  # a lone Tab: to Codex
                await until(pilot, lambda: app.current == "codex" and not app.switch_mode, timeout=3)
                await pilot.pause(0.2)
                return before, app.attachment, plain_screen(app)
            before, after, screen = run(box, scenario)
        self.assertTrue(before)
        self.assertIsNone(after)
        self.assertIn("Codex's reply is no longer attached", screen)


class Help(unittest.TestCase):
    def test_help_names_terminal_voice_and_ctrl_r_in_plain_words(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0].plain
            text = run(box, scenario)
        self.assertRegex(text, r"/terminal +Run shell commands in this folder; the agents do not see them")
        self.assertRegex(text, r"/voice +Hold Space to talk")
        self.assertRegex(text, r"ctrl\+r +attach another agent's last reply to your next message")
        self.assertRegex(text, r"space +hold to talk")


if __name__ == "__main__":
    unittest.main()
