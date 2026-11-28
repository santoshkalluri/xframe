"""While a reply runs and nothing on screen changes, xframe does no work: the agents line is
redrawn when its words change (once a second, for "working Ns"), never with a full relayout; the
running line once a second; the spinner still turns. Stand-in agents only."""

import os
import time
import unittest
from unittest import mock

from helpers import Sandbox

from test_app import plain_screen, until
from test_step16 import run, send, to


class QuietRedraw(unittest.TestCase):
    def test_a_running_reply_redraws_only_what_changes(self):
        with Sandbox(FAKE_DELAY="0.01") as box:
            gate = box.workspace.parent / "gate"
            os.environ["FAKE_GATE"] = str(gate)            # the Sandbox puts the environment back

            async def scenario(pilot, app):
                from ui.app import AgentsLine, RunningLine, StatusLine
                await to(pilot, app, "claude")
                await send(pilot, app, "[fake:gate] hello")         # its reply starts, then waits
                await until(pilot, lambda: app.panes["claude"].replying, timeout=20)
                await pilot.pause(1.2)
                calls = {"agents": [], "running": 0, "status": 0}
                agents_refresh, running_refresh, status_refresh = (AgentsLine.refresh, RunningLine.refresh,
                                                                   StatusLine.refresh)

                def agents(self, *args, **kwargs):
                    calls["agents"].append(kwargs.get("layout", False))
                    return agents_refresh(self, *args, **kwargs)

                def running(self, *args, **kwargs):
                    calls["running"] += 1
                    return running_refresh(self, *args, **kwargs)

                def status(self, *args, **kwargs):
                    calls["status"] += 1
                    return status_refresh(self, *args, **kwargs)
                spins = set()
                with mock.patch.object(AgentsLine, "refresh", agents), \
                        mock.patch.object(RunningLine, "refresh", running), \
                        mock.patch.object(StatusLine, "refresh", status):
                    started = time.monotonic()
                    while time.monotonic() - started < 3.0:
                        spins.add(app.glyphs.spin(app.frame))
                        await pilot.pause(0.05)
                screen = plain_screen(app)
                gate.write_text("go\n")
                await until(pilot, lambda: not app.running, timeout=30)
                return calls, spins, screen
            calls, spins, screen = run(box, scenario, size=(146, 40))
            self.assertRegex(screen, r"working [3-9]s")                 # the seconds still count
            self.assertGreater(len(spins), 2)                              # the spinner still turns
            self.assertGreater(calls["status"], 15)                        # (its line follows the spinner)
            self.assertTrue(1 <= len(calls["agents"]) <= 6, calls)         # about once a second, not 12 times
            self.assertFalse(any(calls["agents"]), calls)                  # never a relayout
            self.assertTrue(1 <= calls["running"] <= 6, calls)


if __name__ == "__main__":
    unittest.main()
