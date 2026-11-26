"""Checks for the supervisor's step 6 findings."""

import asyncio
import json
import os
import re
import threading
import time
import unittest

from helpers import Sandbox

import agents  # noqa: E402
from workspace import Workspace  # noqa: E402


class RecheckShowsChecking(unittest.TestCase):
    """1: while a check runs, the state is "checking"; never the last check's answer."""

    def window_states(self, agent, env_before, env_after):
        with Sandbox(**env_before) as box:
            ws = Workspace(box.db, box.workspace)
            agents.get(agent).check_once(ws.path)
            self.assertEqual(ws.status(agent).state, "ready")
        with Sandbox(FAKE_LOGIN_DELAY="1.5", **env_after) as box:      # a new executable on PATH
            ws = Workspace(box.db, box.workspace)
            worker = threading.Thread(target=agents.get(agent).check_once, args=(ws.path,))
            worker.start()
            seen = set()
            while worker.is_alive():
                seen.add(ws.status(agent).state)
                time.sleep(0.02)
            worker.join()
            return seen, ws.status(agent).state

    def test_a_new_check_never_shows_the_old_ready(self):
        for agent, out in (("claude", {"FAKE_CLAUDE_LOGIN": "out"}), ("codex", {"FAKE_CODEX_LOGIN": "out"})):
            with self.subTest(agent=agent):
                seen, final = self.window_states(agent, {}, out)
                self.assertNotIn("ready", seen)
                self.assertIn("checking", seen)
                self.assertEqual(final, "not logged in")

    def test_checking_again_in_the_same_run(self):
        with Sandbox(FAKE_LOGIN_DELAY="1") as box:
            ws = Workspace(box.db, box.workspace)
            adapter = agents.get("claude")
            adapter.check_once(ws.path)
            os.environ["FAKE_CLAUDE_LOGIN"] = "out"          # logged out in its own terminal
            adapter.mark_checking()                          # as the app does when it decides to look again
            worker = threading.Thread(target=adapter.check_once, args=(ws.path, True))
            worker.start()
            seen = set()
            while worker.is_alive():
                seen.add(ws.status("claude").state)
                time.sleep(0.02)
            self.assertEqual(seen - {"checking"}, set(), seen)
            self.assertEqual(ws.status("claude").state, "not logged in")

    def test_a_login_check_that_breaks_is_unknown(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            adapter = agents.get("claude")

            def broken(workspace=None):
                raise RuntimeError("credential store locked")
            adapter.account = broken
            try:
                adapter.check_once(ws.path, again=True)
            finally:
                del adapter.account
            status = ws.status("claude")
            self.assertEqual(status.state, "login unknown")
            self.assertIn("credential store locked", status.reason)

    def test_app_rechecks_after_the_native_terminal(self):
        from test_app import ready, until
        from ui.app import XframeApp
        with Sandbox() as box:
            async def main():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    await until(pilot, lambda: app.ws.status("claude").state == "ready", timeout=10)
                    os.environ["FAKE_CLAUDE_LOGIN"] = "out"
                    os.environ["FAKE_LOGIN_DELAY"] = "1"
                    app.check_agents(["claude"], again=True)        # what the return from ctrl+t does
                    await pilot.pause(0.4)
                    during = app.ws.status("claude").state, app.query_one("StatusLine").render()
                    await until(pilot, lambda: app.ws.status("claude").state == "not logged in", timeout=10)
                    return during
            (state, line) = asyncio.run(main())
            self.assertEqual(state, "checking")
            self.assertNotIn("ready", str(line))


import test_tmux  # noqa: E402


class NativeReturnRechecks(unittest.TestCase):
    """1, in a real terminal: logging out inside the agent's own terminal shows on return."""
    R = test_tmux.RealTerminalTest
    setUp, tmux, screen, wait_for, keys, started = R.setUp, R.tmux, R.screen, R.wait_for, R.keys, R.started
    wait_window, window_keys, close_window = R.wait_window, R.window_keys, R.close_window

    def test_logout_in_the_native_terminal(self):
        with Sandbox() as box:
            login = box.dir / "login-state"
            with self.started(box, f"FAKE_LOGIN_FILE={login}"):
                self.wait_for(re.compile(r"●  Claude Code[^\n]*\n(?:.*\n)+  new chat · ready"))
                self.keys("C-t")
                self.wait_window("FAKE CLAUDE INTERACTIVE")  # its own window
                login.write_text("out")                     # the user logs out in there
                self.close_window("q")
                self.wait_for(re.compile(r"Claude Code( \([^)]+\))? window closed"))
                screen = self.wait_for("not logged in", 15)
                self.assertNotIn("new chat · ready", screen.splitlines()[-2])


class EarlyLineBreaks(unittest.TestCase):
    """A paste that arrives between the start-up probe and the full screen meets the terminal
    in cooked mode, where its line breaks become ctrl+j. Seen once under load: the break was
    lost ("redline two"). Before the input exists, Enter and ctrl+j are kept as line breaks."""

    def test_keys_before_the_input_exists(self):
        from textual import events
        from ui.app import XframeApp
        with Sandbox() as box:
            app = XframeApp(box.db, box.workspace)
            for key, char in (("i", "i"), ("n", "n"), ("ctrl+j", "\n"), ("enter", "\r"), ("x", "x")):
                app.on_key(events.Key(key, char))
            self.assertEqual(app.typeahead, "in\n\nx")


class RefusalKeepsTheDraft(unittest.TestCase):
    """2, in a real terminal: a refused multi-line draft is never in the way of the suggested
    next step, and survives it."""
    R = test_tmux.RealTerminalTest
    setUp, tmux, screen, wait_for, keys, started = R.setUp, R.tmux, R.screen, R.wait_for, R.keys, R.started
    wait_window, window_keys, close_window = R.wait_window, R.window_keys, R.close_window

    def test_a_draft_waits_with_one_line_and_goes_once_the_agent_trusts_the_folder(self):
        # Step 27: no question of XFRAME's own; Claude Code's own window is where it is answered.
        with Sandbox(trusted=False) as box, self.started(box):
            (box.workspace / ".claude").mkdir(exist_ok=True)            # it carries config
            (box.workspace / ".claude" / "settings.json").write_text("{}")
            self.wait_for(re.compile(r"●  Claude Code[^\n]*\n(?:.*\n)+  new chat · ready"))
            self.keys("-l", "first line of the draft")
            self.keys("C-j")
            self.keys("-l", "second line [fake:lines]")
            self.keys("Enter")
            screen = self.wait_for("Claude Code needs your OK for this folder. Press Tab+→")
            self.assertIn("waits until Claude Code is allowed in this folder", screen)
            self.assertNotIn("trust this folder", screen)
            self.assertEqual(box.turn_calls(), [])
            self.keys("Tab")
            self.keys("Right")                                 # its own window
            self.wait_window("FAKE CLAUDE INTERACTIVE")
            (box.claude_home / ".claude.json").write_text(json.dumps(
                {"projects": {str(box.workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
            self.close_window("q")                            # answered there, then closed
            self.wait_for("SECOND: COBALT", 30)
            self.assertEqual([c["argv"][-1] for c in box.turn_calls()],
                             ["first line of the draft\nsecond line [fake:lines]"])   # sent once, whole

    def test_esc_takes_the_waiting_draft_back_whole_and_ctrl_c_clears_it_all(self):
        with Sandbox(trusted=False) as box, self.started(box):
            (box.workspace / ".claude").mkdir(exist_ok=True)            # it carries config
            (box.workspace / ".claude" / "settings.json").write_text("{}")
            self.wait_for(re.compile(r"●  Claude Code[^\n]*\n(?:.*\n)+  new chat · ready"))
            self.keys("-l", "line one")
            self.keys("C-j")
            self.keys("-l", "line two")
            self.keys("Enter")
            self.wait_for("needs your OK for this folder")
            self.keys("Escape")                               # the waiting message comes back
            time.sleep(0.5)
            tail = self.screen()[-500:]
            self.assertIn("line one", tail)
            self.assertIn("line two", tail)
            self.keys("C-c")                                  # clears the whole input, every line
            time.sleep(0.4)
            tail = self.screen()[-400:]
            self.assertNotIn("line one", tail)
            self.assertNotIn("line two", tail)


if __name__ == "__main__":
    unittest.main()
