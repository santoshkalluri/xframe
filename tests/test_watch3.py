"""Keep the machine watch installed with a stand-in systemctl and private homes."""

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
from test_app import until
from ui.app import XframeApp


UNIT = "xframe-watch.service"
RUNNING = "machine watch   running without a window, also after a restart"
OFF = "machine watch   switched off by you (systemctl --user enable --now xframe-watch turns it on)"
NO_SYSTEMD = "machine watch   this system has no user systemd: the watch runs only while an xframe window is open"
GUARDS = ("XFRAME_NO_NOTICE", "XFRAME_MACHINE_READINGS", "XFRAME_NO_DISK")
SYSTEMCTL = """\
import json
import os
from pathlib import Path
import sys
import time

folder = Path(os.environ["WATCH_TEST"])
state_file = folder / "systemctl-state"
state = json.loads(state_file.read_text())
user, verb, *args = sys.argv[1:]
assert user == "--user"
with (folder / "systemctl-calls").open("a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
if state.get("hang") == verb:
    time.sleep(20)
if state.get("pause") == verb:
    while not (folder / "release").exists():
        time.sleep(0.01)
if state.get("fail") == verb:
    sys.exit("systemctl detail that should stay out of setup")
if verb == "show":
    print("UnitFileState=" + state["enabled"])
    print("ActiveState=" + ("active" if state["running"] else "inactive"))
    print("Transient=" + ("yes" if state["transient"] else "no"))
    sys.exit()
if verb == "stop":
    state["running"] = False
elif verb == "daemon-reload":
    if state["transient"] and not state["running"]:
        state["transient"] = False
        state["enabled"] = "disabled"
elif verb == "enable":
    if state["transient"]:
        sys.exit("cannot enable a transient unit")
    assert args == ["xframe-watch.service"]
    state["enabled"] = "enabled"
elif verb in ("start", "restart"):
    assert args == ["xframe-watch.service"]
    assert not state["transient"]
    assert state["enabled"] == "enabled"
    state["running"] = True
else:
    sys.exit("unexpected command")
temporary = state_file.with_suffix(".tmp")
temporary.write_text(json.dumps(state))
temporary.replace(state_file)
"""


class WatchService(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(agents=("claude",)))
        self.config = self.box.dir / "config"
        self.unit = self.config / "systemd/user" / UNIT
        self.stamp = self.box.dir / "state/watch-service.stamp"
        self.log = self.box.dir / "systemctl-calls"
        self.systemctl = self.box.bin / "systemctl"
        self.systemctl.write_text(f"#!{sys.executable}\n" + SYSTEMCTL)
        self.systemctl.chmod(0o700)
        (self.box.bin / "python3").symlink_to(sys.executable)
        self.launcher = self.box.bin / "xframe"
        self.launcher.symlink_to(ROOT / "xframe")
        self.state_file = self.box.dir / "systemctl-state"
        self.state_file.write_text(json.dumps(dict(enabled="", running=False, transient=False)))
        os.environ.update(PATH=str(self.box.bin), XDG_CONFIG_HOME=str(self.config),
                          WATCH_TEST=str(self.box.dir), FAKE_CLAUDE_LOGIN="in",
                          XFRAME_WATCH_SYSTEMCTL=str(self.systemctl))
        for name in GUARDS:
            os.environ.pop(name, None)
        self.enterContext(patch("machine_watch.monitor", return_value=None))

    def state(self, **changes):
        state = json.loads(self.state_file.read_text())
        if changes:
            state.update(changes)
            self.state_file.write_text(json.dumps(state))
        return state

    def verbs(self):
        return [json.loads(line)[1] for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def setup(self, *args):
        cli = os.path.relpath(ROOT / "cli.py", self.box.workspace)
        run = subprocess.run([sys.executable, cli, "setup", *args],
                             cwd=self.box.workspace, capture_output=True, text=True, timeout=10)
        self.assertEqual(run.stderr, "")
        self.assertEqual(run.returncode, 0)
        return run.stdout

    def watch_row(self, expected):
        self.assertEqual([row for row in self.setup().splitlines() if row.startswith("machine watch")],
                         [expected])

    def test_first_setup_and_unchanged_setup(self):
        self.watch_row(RUNNING)
        before = self.unit.stat()
        unit = self.unit.read_text()
        self.assertIn("Description=xframe machine watch (stop: systemctl --user stop xframe-watch)\n", unit)
        self.assertIn(f'ExecStart=:"{self.launcher.resolve()}" watch\n', unit)
        self.assertIn("Restart=always\nRestartSec=30\n", unit)
        self.assertIn("WantedBy=default.target\n", unit)
        self.assertEqual(self.verbs(), ["show", "daemon-reload", "enable", "start"])
        self.assertTrue(self.state()["running"])
        self.watch_row(RUNNING)
        self.assertEqual(self.unit.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.verbs()[4:], ["show"])

    def test_changed_launcher_rewrites_and_restarts(self):
        self.watch_row(RUNNING)
        new_launcher = self.box.dir / 'new "watch" % $HOME'
        new_launcher.write_text("#!/bin/sh\n")
        new_launcher.chmod(0o700)
        self.launcher.unlink()
        self.launcher.symlink_to(new_launcher)
        self.watch_row(RUNNING)
        escaped = str(new_launcher).replace('"', r'\"').replace("%", "%%")
        self.assertIn(f'ExecStart=:"{escaped}" watch\n', self.unit.read_text())
        self.assertEqual(self.verbs()[4:], ["show", "daemon-reload", "restart"])

    def test_default_config_and_launcher(self):
        self.launcher.unlink()
        del os.environ["XDG_CONFIG_HOME"]
        self.watch_row(RUNNING)
        unit = self.box.home / ".config/systemd/user" / UNIT
        self.assertIn(f'ExecStart=:"{ROOT / "cli.py"}" watch\n', unit.read_text())

    def test_transient_service_is_replaced(self):
        self.state(enabled="transient", running=True, transient=True)
        self.watch_row(RUNNING)
        self.assertEqual(self.verbs(), ["show", "stop", "daemon-reload", "enable", "restart"])
        self.assertEqual(self.state(), dict(enabled="enabled", running=True, transient=False))

    def test_disabled_by_you_stays_off(self):
        self.watch_row(RUNNING)
        self.state(enabled="disabled", running=False)
        self.watch_row(OFF)
        self.assertEqual(self.verbs()[4:], ["show"])
        self.assertFalse(self.state()["running"])

    def test_disabled_by_you_stays_off_when_xframe_starts_from_another_path(self):
        self.watch_row(RUNNING)
        self.state(enabled="disabled", running=False)
        unit = next(self.config.rglob("xframe-watch.service"))
        unit.write_text(unit.read_text().replace("ExecStart=", "ExecStart=/elsewhere"))
        self.watch_row(OFF)
        self.assertEqual(self.verbs()[4:], ["show"])
        self.assertFalse(self.state()["running"])

    def test_enabled_service_that_is_down_starts(self):
        self.watch_row(RUNNING)
        self.state(running=False)
        self.watch_row(RUNNING)
        self.assertEqual(self.verbs()[4:], ["show", "start"])

    def test_no_systemctl(self):
        self.systemctl.unlink()
        self.watch_row(NO_SYSTEMD)
        self.assertFalse(self.config.exists())

    def test_hanging_systemctl(self):
        self.state(hang="show")
        start = time.monotonic()
        self.watch_row(NO_SYSTEMD)
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(self.verbs(), ["show"])
        self.assertFalse(self.config.exists())

    def test_failing_systemctl(self):
        self.state(fail="show")
        self.watch_row(NO_SYSTEMD)
        self.assertEqual(self.verbs(), ["show"])
        self.assertFalse(self.config.exists())

    def test_failed_enable_can_be_retried(self):
        self.state(fail="enable")
        self.watch_row("machine watch   could not set up the user systemd service")
        self.assertFalse(self.unit.exists())
        self.state(fail="")
        self.watch_row(RUNNING)
        self.assertTrue(self.state()["running"])

    def test_json_setup_keeps_agent_output(self):
        facts = json.loads(self.setup("--json"))
        self.assertTrue(any(fact["id"] == "claude" and fact["state"] == "ready" for fact in facts))
        self.assertTrue(self.state()["running"])

    def test_window_starts_quietly_once_a_day(self):
        class TimedApp(XframeApp):
            def on_mount(self):
                start = time.monotonic()
                super().on_mount()
                self.mount_seconds = time.monotonic() - start

        async def scenario():
            self.state(pause="show")
            app = TimedApp(self.box.db, self.box.workspace)
            async with app.run_test() as pilot:
                self.assertLess(app.mount_seconds, 0.75)
                await until(pilot, lambda: self.verbs() == ["show"], timeout=1)
                self.assertFalse(self.unit.exists())
                (self.box.dir / "release").touch()
                await until(pilot, lambda: self.state()["running"])
                self.assertNotIn("machine watch", app.setup_text().plain)
            calls = self.verbs()
            async with XframeApp(self.box.db, self.box.workspace).run_test() as pilot:
                await pilot.pause(0.2)
            self.assertEqual(self.verbs(), calls)
            self.stamp.write_text(str(int(time.time()) - 86401))
            async with XframeApp(self.box.db, self.box.workspace).run_test() as pilot:
                await until(pilot, lambda: self.verbs() == calls + ["show"])

        asyncio.run(scenario())

    def test_test_environment_guards_skip_all_service_work(self):
        async def window():
            async with XframeApp(self.box.db, self.box.workspace).run_test() as pilot:
                await pilot.pause(0.05)

        for name in GUARDS:
            with self.subTest(name=name), patch.dict(os.environ, {name: ""}):
                self.assertNotIn("machine watch", self.setup())
                asyncio.run(window())
                self.assertEqual(self.verbs(), [])
                self.assertFalse(self.config.exists())
                self.assertFalse(self.stamp.exists())

    def test_a_run_with_its_own_state_folder_never_reaches_the_real_systemctl(self):
        """An older test drops XFRAME_NO_DISK. With the session bus in its environment it would have
        asked the real manager about the real watch, and stopped it."""
        import watch_service
        real = self.box.dir / "real/systemctl"
        real.parent.mkdir()
        real.write_text(f"#!{sys.executable}\nimport pathlib\npathlib.Path({str(self.box.dir / 'real-was-called')!r}).touch()\n")
        real.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{real.parent}{os.pathsep}{os.environ['PATH']}"}):
            os.environ.pop("XFRAME_WATCH_SYSTEMCTL")
            self.assertEqual(watch_service.setup(), "")
            watch_service._check(True)
            self.assertNotIn("machine watch", self.setup())
        self.assertFalse((self.box.dir / "real-was-called").exists())
        self.assertFalse(self.config.exists())
        self.assertFalse(self.stamp.exists())

    def test_a_failed_daily_try_is_made_again(self):
        import watch_service
        self.state(fail="enable")
        self.assertEqual(watch_service._check(True), watch_service.FAILED)
        self.assertFalse(self.stamp.exists() and self.stamp.read_text().strip())
        self.state(fail="")
        self.assertEqual(watch_service._check(True), watch_service.RUNNING)
        self.assertTrue(self.stamp.read_text().strip().isdecimal())
        self.assertEqual(watch_service._check(True), "")

    def test_notice_can_use_the_login_bus_without_a_display(self):
        from machine_watch import Alert, notice

        os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
        warning = Alert("disk", True, "disk almost full")
        with patch("shutil.which", return_value="/fake/notify-send"), patch("subprocess.Popen") as start:
            notice(warning)
            start.assert_not_called()
            with socket.socket(socket.AF_UNIX) as bus:
                bus.bind(str(self.box.dir / "bus"))
                notice(warning)
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0],
                             ["/fake/notify-send", "-a", "xframe", "-u", "critical", "xframe", warning.text])
