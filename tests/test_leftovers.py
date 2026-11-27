"""What an agent leaves running is closed when that agent process ends (the keeper,
agents/keeper.py): after a turn, after a task's try, and when XFRAME is left. A process XFRAME did
not start is never touched. Stand-in agents only."""

import json
import subprocess
import sys
import unittest

from helpers import Sandbox, alive

from agents.base import closed_at_exit
from test_app import plain_screen, until
from test_step16 import run, send, settle, to
from test_team import card, start_team, team_box

IGNORES_TERM = ("import signal, time\n"
                "for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):\n"
                "    signal.signal(number, signal.SIG_IGN)\n"
                "while True:\n"
                "    time.sleep(1)\n")


def leftovers(box):
    return [c["pid"] for c in box.calls() if c.get("agent") == "leftover"]


class NotOurs:
    """A process XFRAME did not start: same program, same kind (own session, ignores SIGTERM)."""

    def __enter__(self):
        self.process = subprocess.Popen([sys.executable, "-c", IGNORES_TERM], start_new_session=True,
                                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
        return self.process

    def __exit__(self, *exc):
        self.process.kill()
        self.process.wait()


async def gone(pilot, pids):
    await until(pilot, lambda: pids and not any(alive(p) for p in pids), timeout=10)


class AfterATurn(unittest.TestCase):
    def test_each_agent_s_leftover_is_closed_and_said_once_and_nothing_else_is_touched(self):
        for agent in ("claude", "codex"):
            with Sandbox() as box, NotOurs() as other:
                async def scenario(pilot, app):
                    await to(pilot, app, agent)
                    await send(pilot, app, "[fake:leftover] hello")
                    await settle(pilot, app, 1)
                    await gone(pilot, leftovers(box))
                    await pilot.pause(0.3)
                    return plain_screen(app)
                screen = run(box, scenario)
                self.assertEqual(len(leftovers(box)), 1, agent)
                self.assertFalse(any(alive(p) for p in leftovers(box)), agent)
                self.assertRegex(screen, r"Closed 1 leftover program: python[0-9.]*\.", agent)
                self.assertEqual(screen.count("leftover program"), 1, agent)
                self.assertIsNone(other.poll(), agent)            # not started by XFRAME: still running

    def test_an_agent_that_does_not_end_is_stopped_and_its_leftover_still_closed(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "[fake:leftover-linger] hello")
                await settle(pilot, app, 1)
                await gone(pilot, leftovers(box))
                await pilot.pause(0.3)
                return plain_screen(app)
            screen = run(box, scenario)
            self.assertFalse(any(alive(p) for p in leftovers(box)))
            self.assertRegex(screen, r"Closed 1 leftover program")

    def test_a_turn_that_leaves_nothing_says_nothing(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hello")
                await settle(pilot, app, 1)
                return plain_screen(app)
            self.assertNotIn("leftover", run(box, scenario))


class AfterATry(unittest.TestCase):
    def test_a_workers_leftover_is_closed_when_its_try_ends(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes", "leftover": True}}
        with team_box(script) as box, NotOurs() as other:
            async def scenario(pilot, app):
                await start_team(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, 1)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            self.assertEqual(len(leftovers(box)), 1)
            self.assertFalse(any(alive(p) for p in leftovers(box)))
            self.assertRegex(screen, r"closed 1 leftover program: python[0-9.]*")   # on the try's quiet line
            self.assertIsNone(other.poll())


class WhenLeaving(unittest.TestCase):
    def test_leaving_while_a_turn_runs_closes_what_it_left_and_says_so(self):
        with Sandbox() as box, NotOurs() as other:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "[fake:leftover-hang] hello")
                await until(pilot, lambda: leftovers(box), timeout=20)
                await pilot.pause(0.3)
                return leftovers(box)                     # XFRAME is left with the turn still running
            pids = run(box, scenario)
            line = closed_at_exit()                       # what cli.py does after the app has ended
            self.assertFalse(any(alive(p) for p in pids))
            self.assertRegex(line, r"^closed \d+ leftover programs?: .*python")
            self.assertIsNone(other.poll())
            grandchildren = [c["pid"] for c in box.calls() if c.get("agent") == "grandchild"]
            self.assertFalse(any(alive(p) for p in grandchildren))


class ReportFolder(unittest.TestCase):
    def test_one_private_folder_old_reports_removed_and_a_foreign_one_never_used(self):
        import os
        import tempfile
        import time
        from agents.base import report_folder
        with tempfile.TemporaryDirectory() as runtime:
            saved = os.environ.get("XDG_RUNTIME_DIR")
            os.environ["XDG_RUNTIME_DIR"] = runtime
            try:
                folder = report_folder()
                self.assertEqual(folder, os.path.join(runtime, f"xframe-keeper-{os.getuid()}"))
                self.assertEqual(os.stat(folder).st_mode & 0o777, 0o700)
                old, new = os.path.join(folder, "old.json"), os.path.join(folder, "new.json")
                for path in (old, new):
                    open(path, "w").close()
                os.utime(old, (time.time() - 7200, time.time() - 7200))
                self.assertEqual(report_folder(), folder)                     # the same folder again
                self.assertEqual(sorted(os.listdir(folder)), ["new.json"])     # the stale report is gone
                os.chmod(folder, 0o777)                                       # not private: not used
                other = report_folder()
                self.assertNotEqual(other, folder)
                os.rmdir(other)
            finally:
                if saved is None:
                    os.environ.pop("XDG_RUNTIME_DIR", None)
                else:
                    os.environ["XDG_RUNTIME_DIR"] = saved


if __name__ == "__main__":
    unittest.main()
