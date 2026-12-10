"""Follow the launcher while this process is still running its old build."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parent
INTERVAL = 60
READY_TIMEOUT = 2
RESUME = "XFRAME_RESTART_CHAT"
RESTARTED = "restarted · now on the installed build"
BUSY = "a reply is still running · /restart when it is done"
FAILED = "could not restart xframe · this window is still open"


def launcher_program():
    if "XFRAME_STATE_DIR" in os.environ:
        stand_in = os.environ.get("XFRAME_LAUNCHER")
        return os.path.abspath(stand_in) if stand_in else None
    program = shutil.which("xframe")
    return os.path.abspath(program) if program else None


def file_state(program):
    try:
        stat = os.stat(program)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def build_folder(program):
    try:
        run = subprocess.run([program, "where"], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=READY_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if run.returncode == 0 and len(lines := run.stdout.splitlines()) == 1 and os.path.isabs(lines[0]):
        return Path(lines[0])
    return None


def launcher_db(program):
    """The installed shell launcher prepends one --db pair before the user's arguments."""
    try:
        with open(program, encoding="utf-8") as source:
            last = source.read(8192).splitlines()[-1]
        words = shlex.split(last, comments=True)
    except (OSError, ValueError, IndexError):
        return []
    if len(words) == 5 and words[0] == "exec" and words[2] == "--db" and words[4] == "$@":
        return words[2:4]
    return []


class BuildUpdate:
    def __init__(self, notify=None):
        self.program = launcher_program()
        self.launcher = None
        self.launcher_args = []
        self.ready = threading.Event()
        self.changed = threading.Event()
        self.wake = threading.Event()
        self.closed = False
        self.headline = None
        if self.program:
            threading.Thread(target=self._watch, args=(notify,), name="xframe-build", daemon=True).start()
        else:
            self.ready.set()

    @property
    def notice(self):
        if self.headline:
            return self.headline + " · /restart loads it here, your chat stays"

    def check_soon(self):
        self.wake.set()

    def close(self):
        self.closed = True
        self.wake.set()

    def _watch(self, notify):
        program = self.program
        state = file_state(program)
        try:
            if state is None:
                return
            args = launcher_db(program)
            if build_folder(program) != ROOT:
                return
            self.launcher_args = args
            self.launcher = program
        finally:
            self.ready.set()
        while not self.closed:
            self.wake.wait(INTERVAL)
            self.wake.clear()
            if self.closed:
                return
            current = file_state(program)
            if current == state:
                continue
            if current is not None and build_folder(program) == ROOT:
                state = current
                continue
            if not self.closed:
                stamp = current[0] // 1_000_000_000 if current is not None else time.time()
                self.headline = "xframe was updated at " + time.strftime("%H:%M", time.localtime(stamp))
                self.changed.set()
                if notify is not None:
                    notify(self.notice)
            return

    def restart(self, state):
        program = self.launcher or str(ROOT / "xframe")
        args = sys.argv[1:]
        if self.launcher_args and args[:len(self.launcher_args)] == self.launcher_args:
            args = args[len(self.launcher_args):]
        sys.stdout.flush()
        os.environ[RESUME] = json.dumps(state)
        try:
            os.execv(program, [program, *args])
        finally:
            os.environ.pop(RESUME, None)


def take_restart():
    try:
        state = json.loads(os.environ.pop(RESUME, "null"))
    except ValueError:
        return None
    if isinstance(state, dict) and "chat" in state and ("entry" in state or {"entries", "selected"} <= state.keys()):
        return state
