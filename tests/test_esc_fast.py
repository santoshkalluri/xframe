"""Stop feedback, using generated turns and the same stand-ins as the terminal replay."""
import os
import selectors
import shlex
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from helpers import FAKES, ROOT, Sandbox
from test_app import plain_screen, until
from test_step16 import run, send, to
from test_supervisor import started, team
from test_token_limit import job_with_worker

STOPPING = "stopping…"
STAND_IN = ROOT / "tools/esc-fast/slow_agent.py"


def install_stand_ins(box):
    os.environ.update(ESC_FAKE_DIR=str(FAKES), ESC_MARKS=str(box.dir))
    for agent in ("claude", "codex"):
        executable = box.bin / agent
        executable.unlink()
        executable.symlink_to(STAND_IN)


async def reply(pilot, app, box, agent):
    await to(pilot, app, agent)
    await send(pilot, app, "Hold this reply [fake:hang]")
    await until(pilot, lambda: (box.dir / f"ready-{agent}").exists())


class EscapeInputWait(unittest.TestCase):
    def test_linux_driver_waits_for_only_the_held_lone_escape(self):
        from textual import constants
        from textual.drivers import linux_driver
        from ui import paste

        with patch.multiple(linux_driver, selectors=selectors, XTermParser=linux_driver.XTermParser), \
                patch.dict(os.environ, {"TILIX_ID": "test"}):
            os.environ.pop("SSH_CONNECTION", None)
            paste.install()
            self.assertIs(linux_driver.XTermParser, paste.SafePasteParser)
            self.assertIsNot(linux_driver.selectors, selectors)
            paste.install()
            with linux_driver.selectors.SelectSelector() as selector:
                parser = linux_driver.XTermParser()
                with patch.object(constants, "ESCAPE_DELAY", 0.03), patch.object(
                    paste.time, "monotonic", return_value=10.0
                ) as clock, patch.object(selectors.SelectSelector, "select", return_value=[]) as wait:
                    selector.select(0.1)
                    wait.assert_called_with(0.1)
                    self.assertEqual(list(parser.feed("\x1b")), [])
                    clock.return_value = 10.01
                    selector.select(0.1)
                    self.assertAlmostEqual(wait.call_args.args[0], 0.02)
                    self.assertEqual(list(parser.tick()), [])
                    clock.return_value = 10.031
                    self.assertEqual([event.key for event in parser.tick()], ["escape"])
                    selector.select(0.1)
                    wait.assert_called_with(0.1)
                    self.assertEqual(list(parser.feed("\x1b")), [])
                    clock.return_value = 10.05
                    self.assertEqual([event.key for event in parser.feed("[A")], ["up"])
                    selector.select(0.1)
                    wait.assert_called_with(0.1)
                    self.assertEqual(list(parser.feed("\x1b]11;rgb:00")), [])
                    selector.select(0.1)
                    wait.assert_called_with(0.1)

    def test_unknown_or_remote_terminal_keeps_the_old_wait(self):
        from textual.drivers import linux_driver
        from ui import paste

        with patch.multiple(linux_driver, selectors=selectors, XTermParser=linux_driver.XTermParser), \
                patch.dict(os.environ, {}, clear=True):
            paste.install()
            self.assertIs(linux_driver.selectors, selectors)
            os.environ.update(TILIX_ID="test", SSH_CONNECTION="remote")
            paste.install()
            self.assertIs(linux_driver.selectors, selectors)

    def test_cli_starts_silently_without_the_linux_selector_hook(self):
        code = """
import selectors
from unittest.mock import patch

import cli
import termprobe
from agents import profiles
from textual.drivers import linux_driver
from ui import app, paste

with patch.object(linux_driver.LinuxDriver, 'run_input_thread', lambda self: None), \\
     patch.object(termprobe, 'probe_background', return_value=('', '')), \\
     patch.object(profiles, 'load'), patch.object(app, 'XframeApp') as make_app:
    instance = make_app.return_value
    instance.return_code = 0
    instance.groups_to_stop = ()
    instance.closing_transcript = None
    assert cli.interactive(None) == 0
    instance.run.assert_called_once()
    assert linux_driver.selectors is selectors
    assert linux_driver.XTermParser is paste.SafePasteParser
"""
        env = dict(os.environ, TERM="xterm-256color", TILIX_ID="test")
        for name in ("XFRAME_PLAIN", "SSH_CONNECTION"):
            env.pop(name, None)
        fallback = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, text=True,
                                  stdin=subprocess.DEVNULL, capture_output=True, check=True)
        self.assertEqual((fallback.stdout, fallback.stderr), ("", ""))


class FastEscape(unittest.TestCase):
    def check_chat_stop(self, agent, key):
        with Sandbox() as box:
            install_stand_ins(box)

            async def scenario(pilot, app):
                await reply(pilot, app, box, agent)
                await pilot.press(key)
                during = plain_screen(app)
                await until(pilot, lambda: not app.running)
                return during, plain_screen(app)

            during, after = run(box, scenario)
        self.assertIn(STOPPING, during)
        self.assertNotIn(STOPPING, after)
        self.assertIn("interrupted", after)

    def test_claude_stop_is_visible_until_it_ends(self):
        self.check_chat_stop("claude", "escape")

    def test_codex_stop_is_visible_until_it_ends(self):
        self.check_chat_stop("codex", "escape")

    def test_alt_x_also_shows_stopping(self):
        self.check_chat_stop("claude", "alt+x")

    def test_second_esc_does_not_take_back_a_waiting_message(self):
        with Sandbox(ESC_FAKE_DELAY="1") as box:
            install_stand_ins(box)

            async def scenario(pilot, app):
                await reply(pilot, app, box, "claude")
                await pilot.press("escape")
                await send(pilot, app, "Wait for the stopped reply")
                await pilot.press("escape")
                queue, taken_back = list(app.queue), app.composer.text
                app.composer.set_value("Keep this draft")
                app.action_escape()
                app.action_escape()
                draft = app.composer.text
                await until(pilot, lambda: not app.running)
                return queue, taken_back, draft

            queue, taken_back, draft = run(box, scenario)
        self.assertEqual((queue, taken_back), ([("claude", "Wait for the stopped reply")], ""))
        self.assertEqual(draft, "Keep this draft")

    def test_team_try_shows_stopping_until_the_job_line_says_stopped(self):
        with Sandbox() as box:
            install_stand_ins(box)
            _, job, _ = job_with_worker(box, mode="hang", cap=None)

            async def scenario(pilot, app):
                await app.job_next(job)
                await until(pilot, lambda: (box.dir / "ready-codex").exists())
                await pilot.press("escape")
                during = plain_screen(app)
                await until(pilot, lambda: app.job_run is None)
                return during, plain_screen(app)

            during, after = run(box, scenario)
        self.assertRegex(during, rf"team job .*{STOPPING}")
        self.assertNotIn(STOPPING, after)
        self.assertRegex(after, r"team job .*· stopped")

    def test_supervisors_turn_shows_stopping(self):
        with team(FAKE_ADVICE="wait") as box:
            install_stand_ins(box)

            async def scenario(pilot, app):
                await started(pilot, app)
                await until(pilot, lambda: (box.dir / "ready-advice").exists(), timeout=30)
                await pilot.press("escape")
                during = plain_screen(app)
                await until(pilot, lambda: not app.running)
                return during, plain_screen(app)

            during, after = run(box, scenario, size=(146, 40))
        self.assertIn(STOPPING, during)
        self.assertNotIn(STOPPING, after)

    def test_terminal_command_shows_stopping_after_the_next_clock_tick_too(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                marker = box.dir / "ready-command"
                command = ("import pathlib, signal, sys, time; "
                           "signal.signal(signal.SIGTERM, lambda *_: (time.sleep(1.4), sys.exit())); "
                           f"pathlib.Path({str(marker)!r}).touch(); signal.pause()")
                app.set_terminal_mode(True)
                await send(pilot, app, shlex.join([sys.executable, "-c", command]))
                await until(pilot, marker.exists)
                await pilot.press("escape")
                during = plain_screen(app)
                await pilot.pause(1.03)
                after_tick = plain_screen(app)
                await until(pilot, lambda: app.terminal_run is None)
                return during, after_tick, plain_screen(app)

            during, after_tick, after = run(box, scenario)
        for screen in (during, after_tick):
            self.assertRegex(screen, rf"terminal +{STOPPING}")
        self.assertNotIn(STOPPING, after)
        self.assertRegex(after, r"terminal +[\d.]+s +stopped")

    def test_chat_codex_stop_has_a_deadline_even_while_the_server_keeps_printing(self):
        with Sandbox(ESC_FAKE_NOISY="1") as box:
            install_stand_ins(box)

            async def scenario(pilot, app):
                await reply(pilot, app, box, "codex")
                await pilot.press("escape")
                await until(pilot, lambda: not app.running, timeout=5)
                sent_at = int((box.dir / "stop-codex").read_text())
                return (time.monotonic_ns() - sent_at) / 1e9, plain_screen(app)

            elapsed, screen = run(box, scenario)
        self.assertLess(elapsed, 1.85, f"Codex kept the turn open for {elapsed:.2f}s after interrupt")
        self.assertIn("Output after interrupt.", screen)
        self.assertIn("interrupted", screen)

    def test_the_300_ms_window_keeps_quick_double_tap_and_defers_a_single_tap(self):
        with Sandbox() as box:
            install_stand_ins(box)

            async def scenario(pilot, app):
                await reply(pilot, app, box, "codex")
                # Drive the app's actions directly to isolate the gesture timer from the
                # terminal parser's delay and Pilot's paint waits.
                app.composer.set_value("Double tap clears me")
                app.action_escape()
                during_double_window = plain_screen(app)
                app.action_escape()
                after_double = (app.composer.text, (box.dir / "stop-codex").exists())
                app.composer.set_value("Single tap keeps me")
                app.action_escape()
                during_single_window = plain_screen(app)
                await until(pilot, lambda: (box.dir / "stop-codex").exists(), timeout=1)
                stopped, draft = plain_screen(app), app.composer.text
                await until(pilot, lambda: not app.running)
                return app.ESC_DOUBLE, after_double, during_double_window, during_single_window, stopped, draft

            window, after_double, first, single, stopped, draft = run(box, scenario)
        self.assertEqual(window, .3)
        self.assertNotIn(STOPPING, first)
        self.assertEqual(after_double, ("", False))
        self.assertNotIn(STOPPING, single)
        self.assertIn(STOPPING, stopped)
        self.assertEqual(draft, "Single tap keeps me")

    def test_cli_sets_textual_delay_only_when_unset(self):
        code = """
import builtins
import cli
import termprobe
from agents import profiles

termprobe.probe_background = lambda: ('', '')
profiles.load = lambda db: None
original_import = builtins.__import__

def at_app_import(name, *args, **kwargs):
    if name == 'ui.app':
        from textual.constants import ESCAPE_DELAY
        print(ESCAPE_DELAY)
        raise SystemExit(0)
    return original_import(name, *args, **kwargs)

builtins.__import__ = at_app_import
cli.interactive(None)
"""
        env = dict(os.environ, TERM="xterm-256color")
        env.pop("ESCDELAY", None)
        env.pop("XFRAME_PLAIN", None)
        delays = [
            subprocess.check_output([sys.executable, "-c", code], cwd=ROOT, env=test_env, text=True).strip()
            for test_env in (env, dict(env, ESCDELAY="73"))
        ]
        self.assertEqual(delays, ["0.03", "0.073"])
