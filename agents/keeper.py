"""The keeper: runs one agent process and closes whatever that agent left running.

    python3 -I keeper.py REPORT FLAGS -- command args...      (FLAGS: "-", "die", "native", "die,native")

The keeper makes itself a child subreaper (Linux), so every process the agent starts, even one
that leaves the agent's session or process group, stays below the keeper when its parent goes
away. When the agent process ends, everything still below the keeper was started by that agent
(directly or not): the keeper stops it (SIGTERM, then SIGKILL), each process checked by its start
time so a reused process id is never touched, and writes the names to REPORT (JSON). Nothing is
ever chosen by name or pattern, and nothing outside the keeper's own tree is ever signalled.

SIGTERM/SIGINT/SIGHUP to the keeper go on to the agent; if it is still there 1.5 s later it gets
SIGKILL. "die": the keeper gets SIGTERM when XFRAME's thread that started it goes away (so it
still cleans up). "native": the agent's own interactive terminal; the keeper ignores the
terminal's Ctrl+C (it is the agent's). The agent always gets SIGKILL if its keeper is gone.
Only the standard library.
"""

import json
import os
import signal
import sys
import time

PR_SET_PDEATHSIG, PR_SET_CHILD_SUBREAPER = 1, 36
GRACE = 1.5           # an agent asked to stop has this long before SIGKILL
LEFTOVER_GRACE = 1.0  # a leftover has this long after SIGTERM before SIGKILL


def prctl(option, value):
    try:
        import ctypes
        return ctypes.CDLL(None, use_errno=True).prctl(option, value, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def stat(pid):
    """(parent pid, state, start time) from /proc, or None when the process is gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            data = handle.read()
    except OSError:
        return None
    fields = data[data.rindex(b")") + 2:].split()
    return int(fields[1]), fields[0].decode(), int(fields[19])


def name(pid):
    try:
        with open(f"/proc/{pid}/comm") as handle:
            return handle.read().strip() or "?"
    except OSError:
        return "?"


def below(root):
    """[(pid, start time)] of every live process below root (zombies left out)."""
    children = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            info = stat(int(entry))
            if info is not None:
                children.setdefault(info[0], []).append((int(entry), info))
    out, todo = [], [root]
    while todo:
        for pid, (_, state, start) in children.get(todo.pop(), []):
            todo.append(pid)
            if state != "Z":
                out.append((pid, start))
    return out


def same(pid, start):
    info = stat(pid)
    return info is not None and info[2] == start and info[1] != "Z"


def reap(agent=None):
    """Collect the keeper's ended children. Returns the agent's wait status if it was one of them."""
    found = None
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return found
        if pid == 0:
            return found
        if pid == agent:
            found = status


def has_children():
    """Anything still below the keeper? (Every process the agent left is now the keeper's child,
    or below one.) True when that cannot be read, so the full look is taken."""
    try:
        with open(f"/proc/self/task/{os.getpid()}/children") as handle:
            return bool(handle.read().strip())
    except OSError:
        return True


def close_leftovers():
    """Stop everything still below the keeper. Returns their names."""
    me = os.getpid()
    names, seen = [], set()
    reap()
    if not has_children():
        return names                           # the usual case: nothing left, nothing to look for
    for _ in range(3):                         # a leftover that starts more while stopping: again
        found = [(pid, start) for pid, start in below(me) if (pid, start) not in seen]
        if not found:
            break
        for pid, start in found:
            seen.add((pid, start))
            names.append(name(pid))
            if same(pid, start):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        deadline = time.monotonic() + LEFTOVER_GRACE
        while time.monotonic() < deadline and any(same(pid, start) for pid, start in found):
            reap()
            time.sleep(0.05)
        for pid, start in found:
            if same(pid, start):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        time.sleep(0.05)
        reap()
    return names


def main():
    report, flags, argv = sys.argv[1], sys.argv[2].split(","), sys.argv[4:]
    die, native = "die" in flags, "native" in flags
    prctl(PR_SET_CHILD_SUBREAPER, 1)
    if die:
        prctl(PR_SET_PDEATHSIG, signal.SIGTERM)
    def stop(number, _frame):
        try:
            os.kill(agent, number)             # on to the agent (it may have had it already)
        except (OSError, NameError):
            pass
        if signal.getitimer(signal.ITIMER_REAL)[0] == 0:
            signal.setitimer(signal.ITIMER_REAL, GRACE)     # then SIGKILL, if it is still there

    def too_late(_number, _frame):
        try:
            os.kill(agent, signal.SIGKILL)
        except (OSError, NameError):
            pass
    signal.signal(signal.SIGALRM, too_late)
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, stop)
    if native:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    agent = os.fork()
    if agent == 0:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
            signal.signal(number, signal.SIG_DFL)
        prctl(PR_SET_PDEATHSIG, signal.SIGKILL)  # the agent never outlives its keeper
        try:
            os.execvp(argv[0], argv)
        except OSError as exc:
            os.write(2, f"{argv[0]}: {exc.strerror}\n".encode())
        os._exit(127)
    null = os.open(os.devnull, os.O_RDWR)       # the agent's pipes are its own: EOF comes when it ends
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    while True:                                # wakes the moment the agent ends (signals are handled meanwhile)
        try:
            _, status = os.waitpid(agent, 0)
            break
        except ChildProcessError:              # cannot happen for our own child; never wait forever
            status = 0
            break
    signal.setitimer(signal.ITIMER_REAL, 0)
    closed = close_leftovers()
    try:
        fd = os.open(report + ".part", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump({"closed": closed}, handle)
        os.replace(report + ".part", report)
    except OSError:
        pass
    if os.WIFSIGNALED(status):                 # end the same way the agent did: that signal, unchanged
        number = os.WTERMSIG(status)
        try:
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))   # the agent's crash, not a keeper core file
        except (ImportError, OSError, ValueError):
            pass
        try:
            signal.signal(number, signal.SIG_DFL)  # SIGKILL and SIGSTOP cannot be caught: nothing to reset
        except (OSError, ValueError):
            pass
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [number])
        os.kill(os.getpid(), number)
        time.sleep(1)                          # the signal ends it here
    sys.exit(os.waitstatus_to_exitcode(status))


if __name__ == "__main__":
    main()
