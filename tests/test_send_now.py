"""Alt+S: his message goes to the selected agent now, while its reply runs; the agent keeps
working and reads it at its next step. Both stand-ins learn it as the real ones do (Claude: one
more stream-json user line on stdin, echoed back when read; Codex: turn/steer, then a userMessage
item). A refused or unread one goes after the reply, as before. Stand-ins only."""
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, to  # noqa: E402
from test_step20 import said  # noqa: E402

MID = "sent while it works · it reads it at its next step"


def users(box):
    """[(turn id, text, mid)] of the user events, in order."""
    rows = sqlite3.connect(box.db_path).execute(
        "SELECT turn_id, payload FROM turn_events WHERE kind='user' ORDER BY seq").fetchall()
    return [(turn, json.loads(p).get("text"), bool(json.loads(p).get("mid"))) for turn, p in rows]


def prompts(box, agent):
    return [c["argv"][-1] for c in box.turn_calls() if c["agent"] == agent]


async def running_gate(pilot, app, box, agent="claude"):
    """A reply of `agent` that waits at its start until the gate file exists."""
    await to(pilot, app, agent)
    await send(pilot, app, "work on it [fake:gate]")
    await until(pilot, lambda: app.ws.turn is not None and app.ws.turn.sent, timeout=20)
    await pilot.pause(0.5)


class SendNow(unittest.TestCase):
    def test_claude_reads_a_waiting_message_mid_run_and_it_is_not_sent_again(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)          # the Sandbox puts the environment back

            async def scenario(pilot, app):
                await running_gate(pilot, app, box)
                await send(pilot, app, "also check the tests")             # it waits for the reply
                await pilot.pause(0.3)
                hint = plain_screen(app).splitlines()[-2]
                await pilot.press("alt+s")
                await until(pilot, lambda: MID in plain_screen(app), timeout=10)
                waiting = list(app.queue)
                gate.write_text("go")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(1.0)
                return hint, waiting, plain_screen(app), app.panes["claude"].paused
            hint, waiting, screen, paused = run(box, scenario, size=(146, 50))
            calls = prompts(box, "claude")
            logged = users(box)
        self.assertIn("alt+s send now", hint)
        self.assertIn("alt+x stop it and send yours", hint)
        self.assertEqual(waiting, [])
        self.assertIn("[got mid-run: also check the tests]", screen)          # the stand-in got it
        self.assertIn("also check the tests  read", screen)
        self.assertNotIn("interrupted", screen)                               # the reply was not stopped
        self.assertEqual(len(calls), 1)                                       # never sent again
        self.assertEqual([(t, m) for _, t, m in logged], [("work on it [fake:gate]", False),
                                                          ("also check the tests", True)])
        self.assertEqual(logged[0][0], logged[1][0])                          # in the same turn
        self.assertFalse(paused)

    def test_typed_text_goes_and_the_input_is_cleared(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)          # the Sandbox puts the environment back

            async def scenario(pilot, app):
                await running_gate(pilot, app, box)
                app.composer.set_value("one more thing")
                await pilot.pause(0.2)
                hint = plain_screen(app).splitlines()[-2]
                await pilot.press("alt+s")
                await until(pilot, lambda: MID in plain_screen(app), timeout=10)
                typed = app.composer.text
                gate.write_text("go")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(0.6)
                return hint, typed, plain_screen(app)
            hint, typed, screen = run(box, scenario, size=(146, 50))
            calls = prompts(box, "claude")
        self.assertIn("alt+s send now", hint)
        self.assertEqual(typed, "")
        self.assertIn("[got mid-run: one more thing]", screen)
        self.assertEqual(len(calls), 1)

    def test_claude_that_never_reads_it_gets_it_after_the_reply(self):
        with Sandbox(FAKE_NO_STEER="1") as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)          # the Sandbox puts the environment back

            async def scenario(pilot, app):
                await running_gate(pilot, app, box)
                await send(pilot, app, "also check the tests")
                await pilot.press("alt+s")
                await pilot.pause(0.5)
                gate.write_text("go")
                await until(pilot, lambda: len(prompts(box, "claude")) == 2 and not app.running, timeout=40)
                await pilot.pause(0.6)
                return said(app), plain_screen(app)
            notes, screen = run(box, scenario, size=(146, 50))
            calls = prompts(box, "claude")
            logged = users(box)
        self.assertIn("Claude Code could not take it mid-run; it goes after this reply.", notes)
        self.assertNotIn("[got mid-run", screen)
        self.assertEqual(calls[1], "also check the tests")                    # as a normal next message
        self.assertEqual([m for _, _, m in logged], [False, False])          # never recorded as read mid-run

    def test_codex_drops_its_half_answer_and_writes_a_new_one(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "write it out [fake:writing]")
                await until(pilot, lambda: "word3" in plain_screen(app), timeout=20)
                app.composer.set_value("make it short")
                await pilot.press("alt+s")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(0.6)
                from ui.items import Reply
                return [r.source for r in app.query(Reply)], plain_screen(app)
            replies, screen = run(box, scenario, size=(146, 50))
            calls = prompts(box, "codex")
            steers = [c for c in box.calls() if c["argv"][:1] == ["app-server:turn/steer"]]
            logged = users(box)
        half, new = replies[-2], replies[-1]
        self.assertTrue(half.startswith("word0 word1 word2 word3"), replies)  # what it had written stays
        self.assertNotIn("A new answer", half)
        self.assertEqual(new, "A new answer. [got mid-run: make it short]")  # then the new one, once
        self.assertEqual(sum(r.count("word0 ") for r in replies), 1)
        self.assertEqual(len(steers), 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("make it short  read", screen)
        self.assertEqual([(t, m) for _, t, m in logged][-1], ("make it short", True))
        self.assertEqual(logged[-1][0], logged[-2][0])

    def test_codex_that_refuses_it_gets_it_after_the_reply(self):
        with Sandbox(FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "write it out [fake:writing]")
                await until(pilot, lambda: "word3" in plain_screen(app), timeout=20)
                await send(pilot, app, "make it short")
                await pilot.press("alt+s")
                await until(pilot, lambda: "could not take it mid-run" in " ".join(said(app)), timeout=10)
                back = list(app.queue)
                await until(pilot, lambda: len(prompts(box, "codex")) == 2 and not app.running, timeout=40)
                return back, said(app)
            back, notes = run(box, scenario, size=(146, 50))
            calls = prompts(box, "codex")
        self.assertEqual(back, [("codex", "make it short")])                # back in its line at once
        self.assertIn("Codex could not take it mid-run; it goes after this reply.", notes)
        self.assertEqual(calls[1], "make it short")

    def test_a_menu_open_keeps_his_keys(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)          # the Sandbox puts the environment back

            async def scenario(pilot, app):
                await running_gate(pilot, app, box)
                await send(pilot, app, "also check the tests")
                await pilot.press("alt+t")                                   # the jobs list
                await pilot.pause(0.4)
                await pilot.press("alt+s")
                await pilot.pause(0.6)
                state = (app.chooser.is_open, list(app.queue), MID in plain_screen(app))
                gate.write_text("go")
                return state
            self.assertEqual(run(box, scenario), (True, [("claude", "also check the tests")], False))

    def test_a_quiet_supervisor_turn_is_left_alone(self):
        from test_supervisor import ONE, WRITES, started, team
        with team(ONE, WRITES, FAKE_ADVICE="wait") as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.advice_waiting, timeout=30)
                app.composer.set_value("hello there")
                await pilot.press("alt+s")
                await pilot.pause(0.8)
                return app.composer.text, said(app)
            text, notes = run(box, scenario, size=(146, 40))
            steers = [c for c in box.calls() if c["argv"][:1] == ["app-server:turn/steer"]]
        self.assertEqual(text, "hello there")
        self.assertIn("Alt+S works on a chat reply only.", notes)
        self.assertEqual(steers, [])


async def reopened(pilot, app):
    """After a restart: the chat opened again from /sessions (its newest), as he does."""
    await send(pilot, app, "/sessions")
    await pilot.pause(0.4)
    await pilot.press("enter")
    await pilot.pause(1.0)
    return plain_screen(app)


def order(screen, *words):
    """Where each of `words` first is on the screen (-1: not there)."""
    return [screen.find(w) for w in words]


class AfterARestart(unittest.TestCase):
    def test_codex_reloads_in_the_order_it_was_shown(self):
        with Sandbox() as box:
            async def live(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "write it out [fake:writing]")
                await until(pilot, lambda: "word3" in plain_screen(app), timeout=20)
                app.composer.set_value("make it red")
                await pilot.press("alt+s")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(0.6)
                return plain_screen(app)
            shown = run(box, live, size=(146, 60))
            again = run(box, reopened, size=(146, 60))
            db = sqlite3.connect(box.db_path)
            texts = [json.loads(p) for k, p in db.execute(
                "SELECT kind, payload FROM turn_events WHERE kind='text' ORDER BY seq")]
            import scrollback                           # what is printed into the terminal at exit
            db.row_factory = sqlite3.Row
            printed = scrollback.render(db, [r[0] for r in db.execute("SELECT DISTINCT native_id FROM turns")], 0,
                                        colour=False)
        for screen in (shown, again):
            first, half, mid, new = order(screen, "write it out", "word0 word1", "make it red  read", "A new answer")
            self.assertTrue(0 <= first < half < mid < new, (first, half, mid, new, screen))
            self.assertEqual(screen.count("word0 word1"), 1, screen)               # the half answer once
            self.assertNotIn("❯ make it red", screen)                              # not a band above the reply
        self.assertEqual(sum(t["text"].startswith("word0") for t in texts), 1)   # kept once in the db
        first, half, mid, new = order(printed, "> write it out", "word0 word1", "  > make it red  (sent while",
                                      "A new answer")
        self.assertTrue(0 <= first < half < mid < new, printed)

    def test_claude_reloads_in_the_order_it_was_shown(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_GATE"] = str(gate)          # the Sandbox puts the environment back

            async def live(pilot, app):
                await running_gate(pilot, app, box)
                await send(pilot, app, "also check the tests")
                await pilot.press("alt+s")
                await until(pilot, lambda: MID in plain_screen(app), timeout=10)
                gate.write_text("go")
                await until(pilot, lambda: not app.running, timeout=30)
                await pilot.pause(0.6)
                return plain_screen(app)
            shown = run(box, live, size=(146, 60))
            again = run(box, reopened, size=(146, 60))
        for screen in (shown, again):
            first, mid, got = order(screen, "work on it", "also check the tests  read",
                                    "[got mid-run: also check the tests]")
            self.assertTrue(0 <= first < mid < got, (first, mid, got, screen))
            self.assertNotIn("❯ also check the tests", screen)


if __name__ == "__main__":
    unittest.main()
