"""Keep the machine watch running under the user's systemd manager."""

import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import private_files
import sessions


UNIT = "xframe-watch.service"
TIMEOUT = 2                  # the first question ("is there a user systemd?")
CHANGE_TIMEOUT = 15          # a step that changes something: a busy manager must not leave the job half done
DAY = 24 * 60 * 60
GUARDS = ("XFRAME_NO_NOTICE", "XFRAME_MACHINE_READINGS", "XFRAME_NO_DISK")
RUNNING = "machine watch   running without a window, also after a restart"
OFF = "machine watch   switched off by you (systemctl --user enable --now xframe-watch turns it on)"
UNAVAILABLE = "machine watch   this system has no user systemd: the watch runs only while an xframe window is open"
FAILED = "machine watch   could not set up the user systemd service"


def _program():
    """The systemctl to use, or None when this run must leave the service alone. A run with its own state
    folder (XFRAME_STATE_DIR: a test, a trial) never reaches the real systemctl, whatever else its
    environment says: it only ever talks to the stand-in a test names in XFRAME_WATCH_SYSTEMCTL."""
    if any(name in os.environ for name in GUARDS):
        return None
    if "XFRAME_STATE_DIR" in os.environ:
        return os.environ.get("XFRAME_WATCH_SYSTEMCTL") or None
    return "systemctl"


def _guarded():
    return _program() is None


def _systemctl(*args):
    program = _program()
    if program is None:
        return None
    try:
        run = subprocess.run([program, "--user", *args], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, errors="replace", timeout=TIMEOUT if args[0] == "show" else CHANGE_TIMEOUT)
        return run.stdout if run.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _unit_text():
    program = shutil.which("xframe")
    launcher = str(Path(program).resolve()) if program else os.path.abspath(sys.argv[0])
    # Systemd uses its own quoting. The ":" prefix leaves dollar signs literal.
    escaped = launcher.translate(str.maketrans({
        "\\": r"\\", '"': r'\"', "%": "%%", "\n": r"\n", "\r": r"\r", "\t": r"\t",
    }))
    return f"""[Unit]
Description=xframe machine watch (stop: systemctl --user stop xframe-watch)

[Service]
Type=exec
ExecStart=:"{escaped}" watch
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
""".encode()


def _replace(path, contents):
    private_files.directory(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        scratch = Path(handle.name)
        try:
            handle.write(contents)
            handle.close()
            scratch.replace(path)
        finally:
            scratch.unlink(missing_ok=True)


def _install():
    status = _systemctl("show", "-p", "UnitFileState", "-p", "ActiveState", "-p", "Transient", UNIT)
    if not status:
        return UNAVAILABLE
    fields = dict(line.split("=", 1) for line in status.splitlines() if "=" in line)
    active = fields.get("ActiveState") == "active"
    transient = fields.get("Transient") == "yes"
    enabled = fields.get("UnitFileState") == "enabled"

    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = config / "systemd/user" / UNIT
    desired = _unit_text()
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    changed = desired != old
    if old is not None and not transient and fields.get("UnitFileState") == "disabled":
        return OFF               # the user switched it off: a moved or renamed launcher never turns it on again
    if not changed and not transient:
        if fields.get("UnitFileState") == "disabled":
            return OFF
        if not enabled:
            return FAILED
        if active:
            return RUNNING
        return RUNNING if _systemctl("start", UNIT) is not None else FAILED

    if changed:
        _replace(path, desired)
    # The transient definition wins until the old unit is stopped and the manager reloads.
    if ((transient and _systemctl("stop", UNIT) is None)
            or _systemctl("daemon-reload") is None
            or (not enabled and _systemctl("enable", UNIT) is None)):
        if changed:
            # Leave a failed installation eligible for another try.
            if old is None:
                path.unlink()
            else:
                _replace(path, old)
        return FAILED
    action = "restart" if transient or active or old is not None else "start"
    return RUNNING if _systemctl(action, UNIT) is not None else FAILED


def _check(daily):
    if _guarded():
        return ""
    try:
        path = sessions.state_dir() / "watch-service.stamp"
        private_files.directory(path.parent)
        with private_files.open_file(path, "a+") as stamp:
            fcntl.flock(stamp, fcntl.LOCK_EX | (fcntl.LOCK_NB if daily else 0))
            if daily:
                now = int(time.time())
                stamp.seek(0)
                last = stamp.read().strip()
                if last.isdecimal() and 0 <= now - int(last) < DAY:
                    return ""
            row = _install()
            if daily and row != FAILED:        # a failed try is made again at the next window start
                stamp.seek(0)
                stamp.truncate()
                stamp.write(str(now))
                stamp.flush()
            return row
    except (OSError, RuntimeError, ValueError):
        return FAILED


def setup() -> str:
    """Install or check the watch, returning a plain setup row."""
    return _check(daily=False)


def start_in_background() -> None:
    """Give windows a daily check without doing filesystem or systemd work on their thread."""
    if not _guarded():
        try:
            threading.Thread(target=_check, args=(True,), name="xframe-watch-service", daemon=True).start()
        except RuntimeError:
            pass
