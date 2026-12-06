"""Run a check with a group leader that can kill its children when xframe dies."""
import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

CHECK_OUTPUT = 20000
GROUP_TOKEN = "XFRAME_CHECK_GROUP"


def _watch_parent(parent):
    # Linux delivers this to the group leader even when xframe itself gets SIGKILL.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0):  # PR_SET_PDEATHSIG
        raise OSError(ctypes.get_errno(), "could not watch xframe")
    if os.getppid() != parent:                 # xframe died before prctl
        os._exit(1)


def kill_check(group):
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass


def recover_check(group, token):
    """Kill a surviving recorded check group, even when its original leader is gone."""
    marker = f"{GROUP_TOKEN}={token}".encode()
    if not Path("/proc").is_dir():
        return
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            # Fields after the command name start with state, ppid, pgrp, and session.
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) != group or int(fields[3]) != group:
                continue
            if marker in (entry / "environ").read_bytes().split(b"\0"):
                kill_check(group)
                return
        except (OSError, ValueError, IndexError):
            continue


async def run_check(command, folder, seconds, on_start=None):
    """Run the approved shell line unchanged. Return exit code, output tail, and timeout."""
    token = uuid.uuid4().hex
    parent = os.getpid()
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as status:
        start = asyncio.create_task(asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", str(Path(__file__).resolve()), str(status.fileno()), command, cwd=folder,
            env={**os.environ, GROUP_TOKEN: token}, stdin=asyncio.subprocess.PIPE, stdout=out,
            stderr=subprocess.STDOUT, start_new_session=True, pass_fds=(status.fileno(),),
            preexec_fn=(lambda: _watch_parent(parent)) if sys.platform == "linux" else None))
        try:
            process = await asyncio.shield(start)
        except asyncio.CancelledError:
            process = await start
            process.stdin.close()
            kill_check(process.pid)
            await process.wait()
            raise

        timed_out = False
        try:
            if on_start is not None:
                on_start(process, token)
            # Until the group is on record, the guard has permission to start nothing.
            process.stdin.write(b"1")
            process.stdin.close()
            await asyncio.wait_for(process.wait(), seconds)
        except asyncio.TimeoutError:
            timed_out = True
        finally:
            process.stdin.close()
            kill_check(process.pid)
            await process.wait()
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - CHECK_OUTPUT))
        output = out.read().decode("utf-8", "replace")
        status.seek(0)
        result = status.read()
    code = int(result) if result else process.returncode
    return (None if timed_out else code), output, timed_out


def _guard(status, command):
    # Before the handler is installed SIGTERM kills this process, which has no children yet.
    # Afterward the handler kills the whole group, including this process.
    signal.signal(signal.SIGTERM, lambda *_: kill_check(os.getpgrp()))
    if sys.stdin.buffer.read(1) != b"1":
        return 1
    result = subprocess.run(["/bin/sh", "-c", command], stdin=subprocess.DEVNULL).returncode
    # Finish the group ourselves so there is no interval where the leader has exited
    # and only xframe can kill a surviving child. Send the real exit code separately.
    os.write(status, str(result).encode())
    kill_check(os.getpgrp())
    return 1


if __name__ == "__main__":
    sys.exit(_guard(int(sys.argv[1]), sys.argv[2]))
