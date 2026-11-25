"""Step 24: hold Space to talk, through a hidden Claude Code session. The hidden program here
is the fake claude's voice stand-in (tests/fakes/fakeagent.py voice_session); the real
Claude Code is never started."""
import asyncio
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402

SENTENCE = "find the bug in the parser"


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                   # a zombie is gone for our purpose
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def voice_box(**env):
    return Sandbox(XFRAME_NO_VOICE="", FAKE_VOICE_TEXT=SENTENCE, **env)


def received(box):
    path = Path(f"{box.log}.voice")
    return path.read_bytes() if path.exists() else b""


async def voice_ready(pilot, app):
    await until(pilot, lambda: app.dictation is not None, timeout=20)


def space_key(app):
    """One Space through the driver, as the terminal delivers it (no waiting for the screen)."""
    from textual import events
    key = events.Key("space", " ")
    key.set_sender(app)
    app._driver.send_message(key)


async def hold_space(pilot, app, seconds=1.5, repeat=0.03):
    """As a keyboard does it: one Space, the repeat delay, then a Space every `repeat` s."""
    space_key(app)
    await asyncio.sleep(0.45)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        space_key(app)
        await asyncio.sleep(repeat)


class Hold(unittest.TestCase):
    def test_a_hold_puts_the_sentence_in_the_input_and_nothing_is_sent(self):
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                app.composer.set_value("please")
                await hold_space(pilot, app)
                chip = plain_screen(app)
                await until(pilot, lambda: app.dictation.state == "idle", timeout=10)
                await pilot.pause(0.6)
                return app.composer.text, chip, app.voice.box(), plain_screen(app), app.turns_finished
            text, during, left, after, finished = run(box, scenario)
            got = received(box)
        self.assertEqual(text, f"please {SENTENCE}")                    # no stray spaces
        self.assertRegex(during, r"● listening \d+s [\u2581-\u2588] ─")    # the chip and the level meter
        self.assertNotIn("listening", after)
        self.assertEqual(left, "")                                        # the hidden box is empty again
        self.assertTrue(set(got) <= {ord(" "), 0x15, 0x7f}, got)          # only Space, Ctrl+U, Backspace
        self.assertNotIn(b"\r", got)
        self.assertNotIn(b"\n", got)
        self.assertIn(b"\x15", got)
        self.assertEqual(finished, 0)                                     # nothing was sent anywhere

    def test_a_single_space_stays_a_space(self):
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                await pilot.press("a", "space")
                await pilot.pause(1.0)                                    # no repeat came
                await pilot.press("b")
                await pilot.pause(0.5)
                return app.composer.text, app.voice.box(), app.voice_chip
            text, left, chip = run(box, scenario)
            got = received(box)
        self.assertEqual(text, "a b")
        self.assertEqual(left, "")                                        # emptied with Ctrl+U
        self.assertEqual(got, b" \x15")
        self.assertEqual(chip, "")

    def test_typing_during_the_transcription_finalises_with_what_is_there(self):
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                await hold_space(pilot, app, seconds=0.9)
                await asyncio.sleep(0.2)                                  # released, not final yet
                state = app.dictation.state
                await pilot.press("x")
                at_once = (app.dictation.state, app.composer.text)
                await pilot.pause(0.8)
                return state, app.composer.text, at_once
            state, text, (after, then) = run(box, scenario)
        self.assertEqual(state, "finishing")
        self.assertEqual(after, "idle")                                   # final at the key
        self.assertEqual(text, then)                                      # and nothing changes later
        self.assertTrue(text.endswith("x"))
        self.assertTrue(SENTENCE.startswith(text[:-1]), text)            # the words so far, then the key

    def test_a_hold_while_a_reply_runs_does_not_disturb_it(self):
        with voice_box(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.panes["claude"].replying)
                await hold_space(pilot, app)
                await until(pilot, lambda: app.dictation.state == "idle", timeout=10)
                text = app.composer.text
                await settle(pilot, app, 1)
                return text, app.panes["claude"].replying, plain_screen(app)
            text, replying, screen = run(box, scenario, size=(146, 40))
            outcome = box.db.execute("SELECT outcome FROM turns").fetchall()
        self.assertEqual(text, SENTENCE)
        self.assertFalse(replying)
        self.assertEqual([r[0] for r in outcome], ["completed"])
        self.assertRegex(screen, r"●  Claude Code  [^\n]*context")         # the reply ended with its line


    def test_live_words_with_the_meter_never_put_the_meter_in_the_input(self):
        with voice_box(FAKE_VOICE_LIVE="1") as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                seen = []
                original = app.dictation.show
                app.dictation.show = lambda text: (seen.append(text), original(text))
                await hold_space(pilot, app)
                await until(pilot, lambda: app.dictation.state == "idle", timeout=10)
                await pilot.pause(0.4)
                return app.composer.text, seen
            text, seen = run(box, scenario)
        self.assertEqual(text, SENTENCE)
        self.assertTrue(any(piece and piece != SENTENCE for piece in seen))   # words came in live
        for piece in seen:
            self.assertIsNone(re.search("[\u2581-\u2588]", piece), piece)


class Session(unittest.TestCase):
    def test_voice_off_stops_the_hidden_program_and_exit_leaves_none(self):
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                first = app.voice.process.pid
                await send(pilot, app, "/voice")
                await pilot.pause(0.5)
                off = (alive(first), app.voice, plain_screen(app))
                await send(pilot, app, "/voice")
                await voice_ready(pilot, app)
                return first, off, app.voice.process.pid
            first, (first_alive, hidden, screen), second = run(box, scenario)
            import sessions
            stored = sessions.setting(box.db, "voice")
            time.sleep(0.5)
        self.assertFalse(first_alive)
        self.assertIsNone(hidden)
        self.assertIn("Voice is off.", screen)
        self.assertEqual(stored, "on")
        self.assertFalse(alive(second))                                  # gone with XFRAME

    def test_the_settings_block_every_prompt_and_never_send(self):
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                return json.loads(Path(app.voice.settings).read_text()), app.voice.argv(), str(app.voice.settings)
            settings, argv, path = run(box, scenario)
            calls = [c for c in box.calls() if c["agent"] == "claude" and "--settings" in c["argv"]]
        self.assertFalse(settings["voice"]["autoSubmit"])
        self.assertEqual(settings["voice"]["mode"], "hold")
        hook = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]
        self.assertIn("exit 2", hook["command"])
        self.assertTrue(path.startswith(str(box.dir / "state")))          # XFRAME's own state folder
        self.assertEqual(argv[1:], ["--model", "haiku", "--tools", "", "--strict-mcp-config", "--settings", path])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["cwd"], str(Path(os.path.expanduser("~")).resolve()))   # the home folder

    def test_the_hidden_program_has_the_pty_as_its_controlling_terminal(self):
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                return app.voice.process.pid
            pid = run(box, scenario)
            seen = json.loads(Path(f"{box.log}.voice-tty").read_text())
        self.assertTrue(seen["ctty"])
        self.assertEqual(seen["pid"], pid)
        self.assertEqual(seen["sid"], pid)                                # its own session
        self.assertEqual(seen["pgid"], pid)                               # and process group
        self.assertEqual(seen["foreground"], pid)                         # in front on its terminal

    def test_the_level_meter_is_never_text(self):
        import voice
        rule = "─" * 40
        for box_line, words, level in (("❯ ▃", "", "▃"), ("❯ ▁", "", "▁"), ("❯ hello ▆", "hello", "▆"),
                                       ("❯ Hello.", "Hello.", ""), ('❯ Try "fix lint errors"', "", "")):
            lines = ["", rule, box_line, rule, "  ? for shortcuts"]
            self.assertEqual(voice.prompt_box(lines), words)
            self.assertEqual(voice.meter(lines), level)

    def test_only_space_ctrl_u_and_backspace_can_be_written(self):
        import voice
        hidden = voice.Hidden("claude", "/nonexistent")
        for key in ("enter", "text", "\r", "a"):
            with self.assertRaises(ValueError):
                hidden.write(key)
        self.assertEqual(set(voice.ALLOWED.values()), {b" ", b"\x15", b"\x7f"})

    def test_not_ready_means_voice_off_with_one_note(self):
        import voice
        saved = voice.READY_SECONDS
        voice.READY_SECONDS = 2
        try:
            with voice_box(FAKE_VOICE_NOT_READY="1") as box:
                async def scenario(pilot, app):
                    await until(pilot, lambda: app.voice_failed_said, timeout=20)
                    await pilot.pause(0.3)
                    await pilot.press("a", "space", "space", "b")
                    await pilot.pause(0.3)
                    return plain_screen(app), app.voice, app.composer.text
                screen, hidden, text = run(box, scenario)
                got = received(box)
        finally:
            voice.READY_SECONDS = saved
        self.assertEqual(screen.count("Voice is off: Claude Code did not get ready. /voice turns it on again."), 1)
        self.assertIsNone(hidden)
        self.assertEqual(text, "a  b")                                    # Space is an ordinary key
        self.assertEqual(got, b"")                                        # its screen was never answered

    def test_no_voice_over_ssh_or_without_claude_logged_in(self):
        for env in ({"SSH_CONNECTION": "10.0.0.1 5000 10.0.0.2 22"}, {"FAKE_CLAUDE_LOGIN": "out"}):
            with self.subTest(env=env), voice_box(**env) as box:
                async def scenario(pilot, app):
                    await pilot.pause(2.0)
                    return app.voice
                self.assertIsNone(run(box, scenario))
                self.assertEqual([c for c in box.calls() if "--settings" in c.get("argv", [])], [])

    def test_a_dead_session_is_started_again_once_at_the_next_hold(self):
        import signal
        with voice_box() as box:
            async def scenario(pilot, app):
                await voice_ready(pilot, app)
                first = app.voice.process.pid
                os.killpg(first, signal.SIGKILL)
                await pilot.pause(0.5)
                await pilot.press("space")
                await voice_ready(pilot, app)
                return first, app.voice.process.pid, app.composer.text
            first, second, text = run(box, scenario)
        self.assertNotEqual(first, second)
        self.assertEqual(text, " ")                                       # that press was a plain space


if __name__ == "__main__":
    unittest.main()
