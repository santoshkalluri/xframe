"""Scratch directories and map processes owned by a structure view."""
import private_files
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import time

_PREFIX = "xframe-structure-view-"
_NAME = re.compile(rf"{_PREFIX}([1-9][0-9]*)-([0-9]+)-[a-z0-9_]{{8}}")

# Run in a fresh interpreter so starting the map from a screen worker does not
# need a preexec_fn. Check the parent again to close the fork-to-prctl race.
_LINUX_EXEC = """
import ctypes
import os
import signal
import sys

parent = int(sys.argv[1])
PR_SET_PDEATHSIG = 1
if ctypes.CDLL(None).prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
    sys.exit(1)
if os.getppid() != parent:
    sys.exit(1)
os.execv(sys.argv[2], sys.argv[2:])
"""


def map_command(args):
    if sys.platform == "linux":
        return [sys.executable, "-I", "-c", _LINUX_EXEC, str(os.getpid()), *args]
    return args


def _process(pid):
    if sys.platform == "linux":
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            return fields[0], fields[19]
        except (OSError, IndexError, UnicodeError):
            pass
    return None, "0"


def _owns_copy(pid, birth):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OverflowError):
        return True
    state, current = _process(pid)
    return state not in ("Z", "X") and (birth == "0" or current in ("0", birth))


def clean(parent, deadline):
    """Remove only our user's abandoned structure directories."""
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if time.monotonic() >= deadline:
                    break
                match = _NAME.fullmatch(entry.name)
                if not match:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if (info.st_uid == os.getuid() and stat.S_ISDIR(info.st_mode)
                            and not _owns_copy(int(match[1]), match[2])):
                        shutil.rmtree(entry.path)
                except OSError:
                    continue
    except OSError:
        pass


def directory(parent):
    pid = os.getpid()
    _, birth = _process(pid)
    return private_files.temporary_directory(prefix=f"{_PREFIX}{pid}-{birth}-", dir=parent)
