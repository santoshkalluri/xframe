"""Interactive sessions owned by the installed Claude Code and Codex clients."""
import contextlib
import fcntl
import functools
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import termios
import time
import uuid

import embedded
from terminal_ui import choose, fit, styled

NAMES = {"claude": "Claude Code", "codex": "Codex"}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS agent_sessions (
        native_id TEXT PRIMARY KEY, agent TEXT NOT NULL, workspace TEXT NOT NULL,
        title TEXT NOT NULL, task_id INTEGER UNIQUE, updated REAL NOT NULL,
        last_exit INTEGER)""")


@functools.lru_cache(maxsize=8)
def _probe(agent, executable, modified):
    def output(*args):
        return subprocess.check_output([executable, *args], stderr=subprocess.STDOUT,
                                       text=True, timeout=8)
    version = output("--version").strip().splitlines()[-1]
    help_text = output("--help")
    if agent == "claude":
        supported = "--session-id" in help_text and "--resume" in help_text
        stream = all(flag in help_text for flag in ("stream-json", "--include-partial-messages", "--print"))
    else:
        supported = "resume" in help_text and "app-server" in help_text
        try:
            stream = supported and "--json" in output("exec", "resume", "--help")
        except subprocess.SubprocessError:
            stream = False
    return {"version": version, "sessions": supported, "embedded": stream, "model": "--model" in help_text,
            "effort": "--effort" in help_text}


def capabilities(agent):
    executable = shutil.which(agent)
    if not executable:
        return {"version": "missing from PATH", "sessions": False}
    try:
        return _probe(agent, executable, os.stat(executable).st_mtime_ns)
    except (OSError, subprocess.SubprocessError, IndexError) as exc:
        return {"version": f"capability check failed: {exc}", "sessions": False}


class ProtocolError(RuntimeError):
    pass


def codex_thread(workspace, title):
    """Reserve a durable native ID before starting the foreground terminal."""
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        ["codex", "app-server"], cwd=workspace, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=errors, bufsize=0,
    ) as process, selectors.DefaultSelector() as ready:
        ready.register(process.stdout, selectors.EVENT_READ)
        pending = bytearray()

        def send(message):
            process.stdin.write(json.dumps(message).encode() + b"\n")

        def request(number, method, params):
            send({"id": number, "method": method, "params": params})
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                while b"\n" not in pending:
                    if not ready.select(max(0, deadline - time.monotonic())):
                        raise ProtocolError(f"Codex timed out during {method}")
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        errors.seek(0)
                        detail = errors.read()[-800:].decode(errors="replace").strip()
                        raise ProtocolError(f"Codex closed during {method}. {detail}")
                    pending.extend(chunk)
                line, _, rest = pending.partition(b"\n")
                pending[:] = rest
                message = json.loads(line)
                if message.get("id") == number:
                    if "error" in message:
                        raise ProtocolError(message["error"].get("message", "Codex request failed"))
                    return message["result"]
            raise ProtocolError(f"Codex timed out during {method}")

        try:
            request(1, "initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME",
                                                      "version": "0.2.0"}})
            send({"method": "initialized"})
            thread = request(2, "thread/start", {"cwd": workspace})["thread"]["id"]
            native_id = str(uuid.UUID(thread))
            request(3, "thread/name/set", {"threadId": native_id, "name": title})
            return native_id
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()


def select_agent():
    agents = list(NAMES)
    features = [capabilities(agent) for agent in agents]
    labels = []
    for agent, info in zip(agents, features):
        controls = [key for key in ("sessions", "embedded", "model", "effort") if info.get(key)]
        version = info["version"].removesuffix(" (Claude Code)").removeprefix("codex-cli ")
        labels.append(f"{NAMES[agent]:<14}{version:<12}  {', '.join(controls)}")
    index = choose("Choose an agent", labels)
    if index is None:
        return None
    if not features[index]["sessions"]:
        print("  This CLI did not advertise managed session support.")
        return None
    return agents[index]


@contextlib.contextmanager
def session_lock(db, native_id):
    database = Path(db.execute("PRAGMA database_list").fetchone()[2])
    directories = (Path.home() / ".local/state/xframe/session-locks",
                   database.parent / (database.name + ".locks"))
    with contextlib.ExitStack() as stack:
        handles = []
        for directory in directories:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            handle = stack.enter_context((directory / str(uuid.UUID(native_id))).open("a"))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ProtocolError("This session is open in another XFRAME window.") from exc
            handles.append(handle.fileno())
        yield tuple(handles)


def native_terminal(agent, native_id, fresh, prompt, workspace, lock_fds, features):
    if agent == "claude":
        argv = ["claude", "--session-id" if fresh else "--resume", native_id]
    else:
        argv = ["codex", "resume", native_id]
    if prompt:
        argv.extend(["--", prompt])
    print(f"  {NAMES[agent]}  {native_id}\n  Workspace  {workspace}", flush=True)
    if features.get("model"):
        print("  /model opens this CLI's picker, including any model-specific controls.", flush=True)
    if features.get("effort"):
        print("  Use /effort for supported reasoning levels.", flush=True)
    print("  /exit returns to XFRAME.", flush=True)
    # The foreground CLI receives terminal interrupts. The launcher waits for its exit.
    tty_state = termios.tcgetattr(sys.stdin) if sys.stdin.isatty() else None
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        result = subprocess.run(argv, cwd=workspace, pass_fds=lock_fds, check=False)
    finally:
        signal.signal(signal.SIGINT, previous)
        if tty_state is not None:
            termios.tcsetattr(sys.stdin, termios.TCSANOW, tty_state)
    if result.returncode and sys.stdout.isatty() and os.environ.get("TERM") != "dumb":
        print("\033[?1049l\033[?2004l\033[?25h\033[0m", end="", flush=True)
    return result.returncode


def open_session(db, *, agent=None, native_id=None, workspace=None, prompt="", task_id=None, mode="native"):
    initialize(db)
    if task_id is not None:
        existing = db.execute("SELECT native_id FROM agent_sessions WHERE task_id=?", (task_id,)).fetchone()
        if existing:
            native_id, prompt = existing[0], ""
    try:
        fresh = native_id is None
        if fresh:
            workspace = str(Path(workspace or Path.cwd()).resolve())
            available = capabilities(agent)
            if mode == "embedded" and not available.get("embedded"):
                raise ProtocolError(f"{agent} does not advertise embedded turns. Use /native.")
            if not available["sessions"]:
                raise ProtocolError(f"{agent} is unavailable or lacks native session support.")
            title = " ".join(prompt.split())[:72] or f"{NAMES[agent]} session"
            native_id = str(uuid.uuid4()) if agent == "claude" else codex_thread(workspace, title)
        else:
            row = db.execute("SELECT * FROM agent_sessions WHERE native_id=?", (native_id,)).fetchone()
            if row is None:
                raise ProtocolError("Unknown XFRAME session.")
            agent, workspace = row["agent"], row["workspace"]
        with session_lock(db, native_id) as lock_fds:
            if fresh:
                with db:
                    db.execute("INSERT INTO agent_sessions VALUES (?, ?, ?, ?, ?, ?, NULL)",
                               (native_id, agent, workspace, title, task_id, time.time()))
            features = capabilities(agent)
            if not features["sessions"]:
                raise ProtocolError(f"{agent}: {features['version']}. Session ID retained.")
            if mode == "embedded":
                if not features.get("embedded"):
                    raise ProtocolError(f"{agent} does not advertise embedded turns. Use /native.")
                path_width = max(1, shutil.get_terminal_size().columns - len(NAMES[agent]) - 7)
                print("\n  " + styled(NAMES[agent], "1;36") + "   "
                      + styled(fit(workspace, path_width)[0], "2"), flush=True)
                code = embedded.run(agent, native_id, fresh, prompt, workspace, lock_fds)
            else:
                code = native_terminal(agent, native_id, fresh, prompt, workspace, lock_fds, features)
            with db:
                db.execute("UPDATE agent_sessions SET updated=?, last_exit=? WHERE native_id=?",
                           (time.time(), code, native_id))
            if code:
                print(f"  {NAMES[agent]} exited with status {code}. "
                      "See its diagnostic above. Use /sessions to retry this conversation.")
        return native_id
    except KeyboardInterrupt:
        print("  Session launch interrupted.")
        return None
    except (ProtocolError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f"  Session error: {exc}")
        return None


def pick_session(db):
    initialize(db)
    rows = db.execute("SELECT * FROM agent_sessions ORDER BY updated DESC").fetchall()
    if not rows:
        print("  No saved agent sessions. Enter a prompt to start one.")
        return None
    labels = [f"{NAMES[r['agent']]}  {fit(r['title'], 38)[0]}  {r['native_id'][:8]}  {r['workspace']}"
              for r in rows]
    index = choose("Resume or switch agent session", labels)
    return rows[index]["native_id"] if index is not None else None
