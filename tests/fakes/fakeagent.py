"""Shared logic for the fake `claude` and `codex` executables used in tests.

The fakes validate their arguments exactly like XFRAME calls the real CLIs,
then replay streams recorded from the real CLIs (tests/fixtures) with small
delays. The behaviour is picked by FAKE_MODE, or per message by putting
[fake:MODE] in the prompt (handy when driving the real app through tmux).

Modes: normal, markdown, showcase, working, toolfail, denied, exit, garbage,
crash, hang, stubborn (hang and ignore SIGTERM), limit, inject, slow.

Environment:
  FAKE_STATE   directory for fake session files (required)
  FAKE_LOG     append one JSON line per invocation (argv, cwd)
  FAKE_DELAY   seconds between replayed lines (default 0.02)
  FAKE_EXIT    exit code of the interactive form (default 0)
  FAKE_NATIVE_SECONDS  how long the interactive form waits for a key (default 30)
"""

import json
import os
from pathlib import Path
import re
import signal
import sys
import time
import uuid

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
RECORDED_WORKSPACE = "/tmp/tmp.aapID4vNJk"


def state():
    path = Path(os.environ.get("FAKE_STATE") or "/nonexistent-fake-state")
    if not path.parent.exists():
        fail("FAKE_STATE must point to a writable directory")
    path.mkdir(parents=True, exist_ok=True)
    return path


def log(agent, argv):
    target = os.environ.get("FAKE_LOG")
    if target:
        with open(target, "a") as handle:
            handle.write(json.dumps({"agent": agent, "argv": argv, "cwd": os.getcwd(),
                                     "pid": os.getpid(), "pgid": os.getpgid(0)}) + "\n")


def fail(message, code=64):
    sys.stderr.write(f"fake agent: {message}\n")
    sys.exit(code)


def mode_for(prompt):
    match = re.search(r"\[fake:([a-z]+)\]", prompt or "")
    return match.group(1) if match else os.environ.get("FAKE_MODE", "normal")


def delay():
    return float(os.environ.get("FAKE_DELAY", "0.02"))


def emit(obj, pause=None):
    line = obj if isinstance(obj, str) else json.dumps(obj)
    sys.stdout.write(line + "\n")
    sys.stdout.flush()
    time.sleep(delay() if pause is None else pause)


def fixture_lines(name, replacements):
    text = (FIXTURES / name).read_text()
    for old, new in replacements.items():
        text = text.replace(old, new)
    return [line for line in text.splitlines() if line.strip()]


def valid_uuid(value):
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError, TypeError):
        return False


def hang(stubborn=False):
    """Hang with no output. Also start a grandchild, like a tool command would."""
    import subprocess
    if stubborn:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen(["sleep", "600"])
    target = os.environ.get("FAKE_LOG")
    if target:
        with open(target, "a") as handle:
            handle.write(json.dumps({"agent": "grandchild", "argv": ["sleep"], "pid": child.pid,
                                     "cwd": os.getcwd(), "pgid": os.getpgid(child.pid)}) + "\n")
    while True:
        time.sleep(1)


LONG_MARKDOWN = """## Plan for the parser fix

The bug is in how **partial lines** are buffered. Three steps:

1. Keep the unfinished tail of each chunk.
2. Join it with the next chunk before splitting.
3. Flush whatever is left when the stream closes.

- Affects `embedded.py` only
- No schema change

```python
def lines(chunks):
    tail = ""
    for chunk in chunks:
        tail += chunk
        *done, tail = tail.split("\\n")
        yield from done
    if tail:
        yield tail
```

> Note: the last line has no newline, which is exactly the case that was lost.

That is the whole change. The final line of this reply must stay visible."""

INJECT = ("Markup test: [red]not red[/] [bold]not bold[/bold] [/] [link=http://x]x[/link] "
          "and escapes: \x1b[2Jcleared? \x1b]0;pwned-title\x07 \x1b[31mred?\x1b[0m "
          "bell\x07 backspace\x08 c1\x9b31m done.\n\n`[dim]code[/dim]`")


def interactive(agent, native_id):
    """A tiny full-screen program: alternate screen, raw mode, wait for a key."""
    import termios
    import tty
    if not sys.stdin.isatty():
        fail("interactive mode needs a terminal")
    saved = termios.tcgetattr(sys.stdin)
    out = sys.stdout
    out.write("\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l")
    out.write(f"  FAKE {agent.upper()} INTERACTIVE\r\n\r\n  session {native_id}\r\n"
              f"  cwd {os.getcwd()}\r\n\r\n  press any key to exit\r\n")
    out.flush()
    try:
        tty.setraw(sys.stdin)
        import select
        select.select([sys.stdin], [], [], float(os.environ.get("FAKE_NATIVE_SECONDS", "30")))
        if select.select([sys.stdin], [], [], 0)[0]:
            os.read(sys.stdin.fileno(), 64)
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSANOW, saved)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))


# ---------------------------------------------------------------- claude ----

CLAUDE_HELP = """Usage: claude [options] [command] [prompt]
  -p, --print                 Print response and exit
  --output-format <format>    "text", "json", or "stream-json"
  --include-partial-messages  Include partial message chunks
  --verbose                   Verbose output
  --session-id <uuid>         Use a specific session ID
  -r, --resume [value]        Resume a conversation
  --model <model>             Model for the current session
  --effort <level>            Effort level
"""
CLAUDE_RECORDED_ID = "000c0041-0000-4000-8000-000000000001"


def claude(argv):
    log("claude", argv)
    if argv == ["--version"]:
        print("2.1.331 (Claude Code)")
        return
    if argv == ["--help"]:
        print(CLAUDE_HELP)
        return
    sessions = state() / "claude"
    sessions.mkdir(exist_ok=True)
    if argv and argv[0] == "-p":
        head = ["-p", "--verbose", "--output-format", "stream-json", "--include-partial-messages"]
        if (len(argv) != 9 or argv[:5] != head or argv[5] not in ("--session-id", "--resume")
                or not valid_uuid(argv[6]) or argv[7] != "--"):
            fail(f"bad print-mode arguments: {argv!r}")
        flag, native_id, prompt = argv[5], argv[6], argv[8]
        record = sessions / native_id
        if flag == "--session-id" and record.exists():
            fail(f"Error: Session ID {native_id} is already in use.", 1)
        if flag == "--resume" and not record.exists():
            for line in fixture_lines("claude_resume_missing.jsonl",
                                      {"00121e4f-0000-4000-8000-000000000004": native_id}):
                emit(line, 0)
            sys.exit(1)
        record.write_text(prompt)
        claude_turn(native_id, mode_for(prompt))
        return
    # interactive form: [--session-id|--resume ID] [-- PROMPT]
    if len(argv) < 2 or argv[0] not in ("--session-id", "--resume") or not valid_uuid(argv[1]):
        fail(f"bad interactive arguments: {argv!r}")
    if argv[0] == "--resume" and not (sessions / argv[1]).exists():
        fail(f"No conversation found with session ID: {argv[1]}", 1)
    (sessions / argv[1]).write_text("native")
    interactive("claude", argv[1])


def claude_turn(native_id, mode):
    recorded = fixture_lines("claude_turn.jsonl", {CLAUDE_RECORDED_ID: native_id,
                                                   RECORDED_WORKSPACE: os.getcwd()})
    init = recorded[0]

    def result(text, *, is_error=False, denials=(), cost=0.0042):
        emit({"type": "result", "subtype": "error_during_execution" if is_error else "success",
              "is_error": is_error, "duration_ms": 2100, "num_turns": 1, "result": text,
              "session_id": native_id, "total_cost_usd": cost,
              "usage": {"input_tokens": 12, "cache_creation_input_tokens": 1800,
                        "cache_read_input_tokens": 20000, "output_tokens": 240},
              "permission_denials": list(denials)}, 0)

    def stream_text(text, size=14):
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "message_start", "message": {"id": "msg_fake_text"}}})
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        for start in range(0, len(text), size):
            emit({"type": "stream_event", "session_id": native_id,
                  "event": {"type": "content_block_delta", "index": 0,
                            "delta": {"type": "text_delta", "text": text[start:start + size]}}})
        emit({"type": "assistant", "session_id": native_id,
              "message": {"id": "msg_fake_text", "role": "assistant",
                          "content": [{"type": "text", "text": text}]}})

    def tool(tool_id, name, data, output, is_error):
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "content_block_start", "index": 1,
                        "content_block": {"type": "tool_use", "id": tool_id, "name": name, "input": {}}}})
        emit({"type": "assistant", "session_id": native_id,
              "message": {"id": "msg_fake_tool", "role": "assistant",
                          "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": data}]}}, 0.4)
        block = {"type": "tool_result", "tool_use_id": tool_id, "content": output}
        if is_error:
            block["is_error"] = True
        emit({"type": "user", "session_id": native_id, "message": {"role": "user", "content": [block]}})

    if mode in ("normal", "slow"):
        for line in recorded:
            emit(line, delay() * (8 if mode == "slow" else 1))
        return
    if mode == "garbage":
        for index, line in enumerate(recorded):
            emit(line)
            if index == 3:
                emit("this is not json")
                emit('{"type": "stream_event", "event": {"type": "content_blo')
        return
    if mode == "crash":
        for line in recorded[:14]:      # stops after the first tool started, before its result
            emit(line)
        sys.stdout.write('{"type":"stream_event","event":{"ty')
        sys.stdout.flush()
        os.kill(os.getpid(), signal.SIGKILL)
    emit(init)
    if mode == "markdown":
        tool("toolu_fake_read", "Read", {"file_path": os.path.join(os.getcwd(), "embedded.py")},
             "1\tdef lines(chunks):", False)
        stream_text(LONG_MARKDOWN)
        result(LONG_MARKDOWN)
    elif mode == "toolfail":
        tool("toolu_fake_ok", "Read", {"file_path": os.path.join(os.getcwd(), "note.txt")}, "1\tPLUM-204", False)
        tool("toolu_fake_bash", "Bash", {"command": "pytest -q tests/test_parser.py"},
             "FAILED tests/test_parser.py::test_tail - AssertionError: lost last line\n"
             "1 failed, 4 passed in 0.31s\nexit status 1", True)
        stream_text("The note says `PLUM-204`. The parser test **fails**: the last line is lost.")
        result("done")
    elif mode == "denied":
        tool("toolu_fake_denied", "Bash", {"command": "rm -rf build/"},
             "Claude requested permissions to use Bash, but you haven't granted it yet.", True)
        stream_text("I could not run that command because permission was not granted.")
        result("done", denials=[{"tool_name": "Bash", "tool_use_id": "toolu_fake_denied",
                                 "tool_input": {"command": "rm -rf build/"}}])
    elif mode == "showcase":
        tool("toolu_fake_read", "Read", {"file_path": os.path.join(os.getcwd(), "embedded.py")},
             "1\tdef lines(chunks):", False)
        tool("toolu_fake_test", "Bash", {"command": "python -m unittest tests.test_parser"},
             "F.\nFAIL: test_last_line (tests.test_parser.LinesTest)\n"
             "AssertionError: 'tail' not found in ['a', 'b']\nRan 2 tests in 0.004s", True)
        stream_text(LONG_MARKDOWN)
        result(LONG_MARKDOWN)
    elif mode == "working":
        stream_text("Let me run the parser tests first.")
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "content_block_start", "index": 1,
                        "content_block": {"type": "tool_use", "id": "toolu_fake_slow", "name": "Bash", "input": {}}}})
        emit({"type": "assistant", "session_id": native_id,
              "message": {"id": "msg_fake_tool", "role": "assistant",
                          "content": [{"type": "tool_use", "id": "toolu_fake_slow", "name": "Bash",
                                       "input": {"command": "python -m unittest discover -s tests"}}]}})
        hang()
    elif mode == "exit":
        sys.stderr.write("node:internal/process: uncaught exception\nError: fake fatal failure\n")
        sys.exit(2)
    elif mode == "hang":
        hang()
    elif mode == "stubborn":
        hang(stubborn=True)
    elif mode == "limit":
        message = "You've hit your weekly limit · resets 8pm (America/Los_Angeles)"
        emit({"type": "assistant", "session_id": native_id, "error": "rate_limit",
              "message": {"id": "msg_fake_limit", "role": "assistant",
                          "content": [{"type": "text", "text": message}]}})
        result(message, is_error=True, cost=0)
        sys.exit(1)
    elif mode == "inject":
        stream_text(INJECT, size=9)
        result(INJECT)
    else:
        fail(f"unknown mode {mode}")


# ----------------------------------------------------------------- codex ----

CODEX_HELP = """Codex CLI
Usage: codex [OPTIONS] [PROMPT]
Commands:
  exec        Run Codex non-interactively
  resume      Resume a previous interactive session
  app-server  [experimental] Run the app server
Options:
  -m, --model <MODEL>  Model the agent should use
"""
CODEX_EXEC_RESUME_HELP = "Usage: codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]\n  --json  Print events to stdout as JSONL\n"
CODEX_RECORDED_ID = "01a00000-0000-7000-8000-000000000002"


def codex(argv):
    log("codex", argv)
    if argv == ["--version"]:
        print("codex-cli 0.167.0")
        return
    if argv == ["--help"]:
        print(CODEX_HELP)
        return
    if argv == ["exec", "resume", "--help"]:
        print(CODEX_EXEC_RESUME_HELP)
        return
    threads = state() / "codex"
    threads.mkdir(exist_ok=True)
    if argv == ["app-server"]:
        app_server(threads)
        return
    if argv[:3] == ["exec", "resume", "--json"]:
        if len(argv) != 6 or not valid_uuid(argv[3]) or argv[4] != "--":
            fail(f"bad exec arguments: {argv!r}")
        if not (threads / argv[3]).exists():
            fail(f"Error: thread/resume: no rollout found for thread id {argv[3]}", 1)
        codex_turn(argv[3], mode_for(argv[5]))
        return
    if argv[:1] == ["resume"] and len(argv) in (2, 4) and valid_uuid(argv[1]):
        if not (threads / argv[1]).exists():
            fail(f"No saved session found with ID {argv[1]}", 1)
        interactive("codex", argv[1])
    fail(f"bad arguments: {argv!r}")


def app_server(threads):
    for line in sys.stdin:
        message = json.loads(line)
        method, number = message.get("method"), message.get("id")
        if number is None:
            continue
        if method == "initialize":
            result = {"userAgent": "fake-codex"}
        elif method == "thread/start":
            thread = str(uuid.uuid4())
            (threads / thread).write_text(json.dumps(message.get("params")))
            result = {"thread": {"id": thread}}
        elif method == "thread/name/set":
            result = {}
        else:
            print(json.dumps({"id": number, "error": {"message": f"unknown method {method}"}}), flush=True)
            continue
        print(json.dumps({"id": number, "result": result}), flush=True)


def codex_turn(thread, mode):
    recorded = fixture_lines("codex_turn.jsonl", {CODEX_RECORDED_ID: thread})
    started = {"type": "thread.started", "thread_id": thread}

    def item(kind, data, done=True):
        emit({"type": "item.completed" if done else "item.started", "item": {"type": kind, **data}})

    def completed():
        emit({"type": "turn.completed", "usage": {"input_tokens": 41000, "cached_input_tokens": 30000,
                                                  "output_tokens": 180}}, 0)

    if mode in ("normal", "slow"):
        for line in recorded:
            emit(line, delay() * (8 if mode == "slow" else 1))
        return
    if mode == "garbage":
        for index, line in enumerate(recorded):
            emit(line)
            if index == 4:
                emit("Reading prompt from stdin...")
        return
    if mode == "crash":
        for line in recorded[:7]:
            emit(line)
        sys.stdout.write('{"type":"item.comp')
        sys.stdout.flush()
        os.kill(os.getpid(), signal.SIGKILL)
    emit(started)
    emit({"type": "turn.started"})
    if mode == "markdown":
        item("agent_message", {"id": "item_1", "text": LONG_MARKDOWN})
        completed()
    elif mode == "toolfail":
        command = {"id": "item_2", "command": "/bin/bash -lc 'pytest -q'", "aggregated_output": "",
                   "exit_code": None, "status": "in_progress"}
        item("command_execution", command, done=False)
        time.sleep(0.4)
        item("command_execution", {**command, "aggregated_output": "1 failed, 4 passed\n",
                                   "exit_code": 1, "status": "failed"})
        item("agent_message", {"id": "item_3", "text": "One test fails."})
        completed()
    elif mode == "denied":
        command = {"id": "item_2", "command": "/bin/bash -lc 'touch /etc/x'",
                   "aggregated_output": "touch: cannot touch '/etc/x': Read-only file system\n",
                   "exit_code": 1, "status": "failed"}
        item("command_execution", command)
        item("agent_message", {"id": "item_3", "text": "The sandbox blocked that write."})
        completed()
    elif mode == "exit":
        sys.stderr.write("Not inside a trusted directory and --skip-git-repo-check was not specified.\n")
        sys.exit(1)
    elif mode == "hang":
        hang()
    elif mode == "stubborn":
        hang(stubborn=True)
    elif mode == "limit":
        emit({"type": "error", "message": "Reconnecting... 1/5"})
        emit({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again later."}})
        sys.exit(1)
    elif mode == "inject":
        item("agent_message", {"id": "item_1", "text": INJECT})
        completed()
    else:
        fail(f"unknown mode {mode}")
