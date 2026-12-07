"""Alt+X: stop the selected agent's reply now and hear him: his waiting message goes at once (no
pause), text in the input stays, only that reply stops; no reply: a task's try stops; a menu or a
question open: nothing. Stand-ins only."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, to  # noqa: E402
from test_step20 import said  # noqa: E402

PAUSED = "enter sends the next"


def hint_row(app):
    return plain_screen(app).splitlines()[-2]


def sent(box):
    return [c["argv"][-1] for c in box.turn_calls()]


class StopAndHear(unittest.TestCase):
    def test_his_waiting_message_goes_at_once_and_nothing_pauses(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None, timeout=15)
                await pilot.pause(0.3)
                alone = hint_row(app)
                await send(pilot, app, "listen to me")                 # it waits for the reply
                await pilot.pause(0.3)
                waiting = (list(app.queue), hint_row(app))
                await pilot.press("alt+x")
                await until(pilot, lambda: any("listen to me" in s for s in sent(box)) and not app.running,
                            timeout=20)
                await pilot.pause(0.4)
                return alone, waiting, list(app.queue), app.panes["claude"].paused, said(app), plain_screen(app)
            alone, (queue, row), after, paused, notes, screen = run(box, scenario, size=(146, 40))
        self.assertIn("alt+x stop it", alone)
        self.assertEqual(queue, [("claude", "listen to me")])
        self.assertIn("esc take back last waiting", row)
        self.assertIn("alt+x stop it and send yours", row)
        self.assertEqual((after, paused), ([], False))
        self.assertFalse([n for n in notes if PAUSED in n])                 # no pause note
        self.assertIn("interrupted", screen)                               # the first reply's own end line
        self.assertIn("listen to me", screen)

    def test_text_in_the_input_stays_and_nothing_is_sent(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None, timeout=15)
                app.composer.set_value("half a thought")
                await pilot.press("alt+x")
                await until(pilot, lambda: not app.running, timeout=15)
                await pilot.pause(0.6)
                return app.composer.text, sent(box)
            text, calls = run(box, scenario)
        self.assertEqual(text, "half a thought")
        self.assertEqual(len(calls), 1)                                    # only the first message

    def test_only_the_selected_reply_stops(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "codex works [fake:hang]")
                await to(pilot, app, "claude")
                await send(pilot, app, "claude works [fake:hang]")
                await until(pilot, lambda: app.panes["claude"].ws.busy and app.panes["codex"].ws.busy, timeout=15)
                await pilot.press("alt+x")
                await until(pilot, lambda: not app.panes["claude"].ws.busy, timeout=15)
                await pilot.pause(0.5)
                return app.panes["codex"].ws.busy
            self.assertTrue(run(box, scenario))

    def test_a_menu_or_a_question_keeps_his_keys(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None, timeout=15)
                await pilot.press("alt+t")                                 # the jobs list
                await pilot.pause(0.4)
                await pilot.press("alt+x")
                await pilot.pause(0.6)
                menu = (app.chooser.is_open, app.ws.busy)
                await pilot.press("escape")
                app.start_ask("job-new", "What is the job?")
                await pilot.press("alt+x")
                await pilot.pause(0.6)
                return menu, (app.ask is not None, app.ws.busy), said(app)
            menu, question, notes = run(box, scenario)
        self.assertEqual(menu, (True, True))                               # nothing stopped, the menu stays
        self.assertEqual(question, (True, True))
        self.assertFalse([n for n in notes if "supervisor" in n])

    def test_no_reply_running_a_task_try_stops(self):
        from test_supervisor import cut_off, long_try, started
        with long_try() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                await pilot.press("alt+x")
                return await cut_off(pilot, app), app.jobs.newest_attempt(1)["outcome"]
            (menu, _), outcome = run(box, scenario, size=(146, 40))
        self.assertEqual((menu, outcome), ("job-stopped", "interrupted"))

    def test_a_reply_running_in_another_entry_keeps_the_task_running(self):
        from test_supervisor import long_try, started
        with long_try() as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.try_steps, timeout=30)
                busy, idle = ("codex", "claude")
                await to(pilot, app, busy)
                await send(pilot, app, "Keep running [fake:stubborn]")
                await until(pilot, lambda: app.panes[busy].replying, timeout=20)
                await to(pilot, app, idle)
                await pilot.press("alt+x")
                await pilot.pause(.6)
                return (plain_screen(app), app.jobs.newest_attempt(1)["outcome"], app.panes[busy].replying,
                        app.panes[busy].stopping)
            screen, outcome, replying, stopping = run(box, scenario, size=(146, 40))
        self.assertIn("Claude Code has no running reply.", screen)
        self.assertEqual((outcome, replying, stopping), ("running", True, False))

    def test_a_supervisor_turn_is_left_alone_with_a_note(self):
        from test_supervisor import ONE, WRITES, started, team
        with team(ONE, WRITES, FAKE_ADVICE="wait") as box:
            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: app.advice_waiting, timeout=30)
                await pilot.pause(0.3)
                await pilot.press("alt+x")
                await pilot.pause(0.8)
                return bool(app.advice_waiting), app.panes["codex"].ws.busy, said(app)
            waiting, busy, notes = run(box, scenario, size=(146, 40))
        self.assertEqual((waiting, busy), (True, True))
        self.assertIn("The supervisor is working for the team job; Alt+T has its stop rows.", notes)


if __name__ == "__main__":
    unittest.main()
