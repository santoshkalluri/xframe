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
  FAKE_NATIVE_QUICK    the interactive form ends at once with exit 0
  FAKE_CODEX_RESET     the moment (epoch seconds) Codex says its week resets
  FAKE_COMMAND        command to run for [fake:runcommand], with its output saved in FAKE_STATE
  FAKE_COMMAND_ON     optional prompt text to trigger that command during another fake mode
  FAKE_COMMAND_DELAY  seconds to wait before running that command
"""

import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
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
            handle.write(json.dumps({"agent": agent, "argv": argv, "raw_argv": sys.argv[1:], "cwd": os.getcwd(),
                                     "pid": os.getpid(), "pgid": os.getpgid(0)}) + "\n")


def fail(message, code=64):
    sys.stderr.write(f"fake agent: {message}\n")
    sys.exit(code)


FABLE_REFUSAL = ("API Error: Fable 5.2's safeguards flagged this message (https://www.anthropic.com/legal/aup). "
                 "Our intentionally broad safeguards allow us to deliver more capabilities faster, but can "
                 "sometimes flag legitimate coding and cybersecurity tasks. Claude Code can't respond to this "
                 "message with Fable 5.2. Try rephrasing the request in a new session or change your model. "
                 "Learn more: https://support.claude.com/en/articles/15363606 Details: `[cyber]` Request ID: "
                 "req_000000000000000000000071 Message ID: msg_000000000000000000000072")


def advice_mode(prompt=""):
    """The supervisor's advice (team mode): FAKE_ADVICE = "verdict|its short report|note" (the
    report first, then the strict lines), "bad" (no advice line) or "wait" (never answers until
    stopped). FAKE_ADVICE_DELAY: seconds before it answers."""
    asked = os.environ.get("FAKE_ADVICE", "reject|The worker says not all tests passed, but xframe's check "
                                          "passed. I say reject.|run the tests again and say which one failed")
    time.sleep(float(os.environ.get("FAKE_ADVICE_DELAY", "0")))
    try_number = re.search(r"try (\d+) of", prompt)
    if os.environ.get("FAKE_ADVICE_LATER") and try_number and int(try_number.group(1)) > 1:
        asked = os.environ["FAKE_ADVICE_LATER"]          # FAKE_ADVICE_LATER: its advice from try 2 on
    if asked == "wait":
        return "working"
    if asked == "bad":
        return "say|I think it is fine, probably."
    verdict, report, note = asked.split("|")
    return f"say|{report}\nadvice: {verdict}\nnote: {note}"


LEFTOVER = ("import signal, sys, time\n"
            "for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):\n"
            "    signal.signal(number, signal.SIG_IGN)\n"
            "while True:\n"
            "    time.sleep(1)\n")


def leave_one_running():
    """Like an MCP server left behind: a grandchild in its own session that ignores SIGTERM,
    SIGHUP, SIGINT and the end of its stdin. Its pid goes to the log ("leftover")."""
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", LEFTOVER], start_new_session=True, stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    target = os.environ.get("FAKE_LOG")
    if target:
        with open(target, "a") as handle:
            handle.write(json.dumps({"agent": "leftover", "argv": ["leftover"], "pid": child.pid}) + "\n")


def end_mode():
    """The supervisor's words for a whole team job: FAKE_END = its words, "empty" (an empty answer)
    or "wait" (never answers until stopped)."""
    said = os.environ.get("FAKE_END", "Done boss ✅ The whole job is done and the checks passed. I say accept.")
    if said == "wait":
        return "working"
    return "say|" + ("" if said == "empty" else said)


def add_mode(prompt):
    """Tasks to add for the owner's words on a whole team job: FAKE_ADD_PLAN (JSON) or one task for
    the first allowed worker in the prompt."""
    if os.environ.get("FAKE_ADD_PLAN"):
        return "teamplan|```json\n" + os.environ["FAKE_ADD_PLAN"] + "\n```"
    first = re.search(r'\{"agent": "([a-z]+)", "model": "([^"]*)"\}', prompt)
    agent, model = first.groups() if first else ("codex", "default")
    words = re.search(r'His words:\n"([^"]*)"', prompt)
    task = {"task": f"do what the owner asked: {words.group(1) if words else 'his words'}", "agent": agent,
            "model": model, "why": "his words", "after": [], "check": "true"}
    return "teamplan|```json\n" + json.dumps([task]) + "\n```"


def mode_for(prompt):
    prompt = (prompt or "").partition("\n\nxframe's record of this chat for ")[0]
    marker = os.environ.get("FAKE_COMMAND_ON", "[fake:runcommand]")
    if marker in prompt and os.environ.get("FAKE_COMMAND"):
        time.sleep(float(os.environ.get("FAKE_COMMAND_DELAY", "0")))
        result = subprocess.run(shlex.split(os.environ["FAKE_COMMAND"]), text=True, capture_output=True, timeout=10)
        with (state() / "command-results").open("a") as log:
            log.write(json.dumps([result.returncode, result.stdout + result.stderr]) + "\n")
        if marker == "[fake:runcommand]":
            return "say|I ran the command and ended my turn."
    if (prompt or "").startswith("Owner's message\n"):
        return "review"
    if (prompt or "").strip() == "/compact":
        return "compactmanual"
    if (prompt or "").startswith("Sum up this job."):            # xframe's end prompt (controller/plan.py)
        return end_mode()
    if (prompt or "").startswith("Add tasks for the owner's words."):
        return add_mode(prompt)
    if any(f"[fake:{m}]" in (prompt or "") for m in ("leftover", "leftover-hang", "leftover-linger")):
        leave_one_running()
        then = re.search(r"\[fake:leftover-?([a-z]*)\]", prompt).group(1)     # "", "hang" or "linger"
        return then or "normal"
    if (prompt or "").startswith("Advise on this try."):         # xframe's advice prompt (controller/plan.py)
        return advice_mode(prompt)
    if (prompt or "").startswith("Plan this job"):              # xframe's plan prompt (controller/plan.py)
        if "[fake:badplan]" in prompt:
            return "badplan"
        if "pick a worker for each" in prompt:                    # the team plan prompt
            return "teamplan|" + team_plan_text(prompt)
        return "planedit" if "Change it like this" in prompt else "plan"
    scripted = job_script(prompt)
    if scripted:
        return scripted
    if "(xframe auto:" in (prompt or ""):
        auto = auto_mode()
        if auto:
            return auto
    match = re.search(r"\[fake:([a-z][a-z0-9]*)\]", prompt)
    return match.group(1) if match else os.environ.get("FAKE_MODE", "normal")


AUTO_TEXT = {
    "autopropose": "Looks complete to me: the file is there and its test passes.\n[done?] the file and its test are done",
    "autoagree": "I checked it as well.\n[agreed] nothing is left to do",
    "autoobject": "Not yet: the README still says nothing about how to run it.",
}


def auto_mode():
    """Alt+R passes: FAKE_AUTO_CLAUDE / FAKE_AUTO_CODEX = "object,propose,agree" — one per pass, in order
    (the last one repeats); this stand-in is the one its program name says."""
    agent = Path(sys.argv[0]).name
    modes = [m for m in os.environ.get(f"FAKE_AUTO_{agent.upper()}", "").split(",") if m]
    if not modes:
        return None
    counter = state() / f"auto-{agent}"
    count = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(count + 1))
    return "auto" + modes[min(count, len(modes) - 1)]


DEFAULT_PLAN = [
    {"task": "build the login form", "agent": "codex", "after": [], "check": "test -f form.html"},
    {"task": "check the password", "agent": "codex", "after": [], "check": "test -f password.txt"},
    {"task": "write the tests", "agent": "claude", "after": [1, 2], "check": "true"},
]


def plan_text(mode):
    """The answer to xframe's plan prompt: FAKE_PLAN (JSON) or the default list; after an edit
    FAKE_PLAN_EDIT or the default with its last task reworded; badplan: prose, no list."""
    if mode == "badplan":
        return "I would start by reading app/routes.py and then decide what to do."
    chosen = os.environ.get("FAKE_PLAN_EDIT" if mode == "planedit" else "FAKE_PLAN")
    plan = json.loads(chosen) if chosen else json.loads(json.dumps(DEFAULT_PLAN))
    if mode == "planedit" and not chosen:
        plan[-1]["task"] = "write the tests for the whole login page"
    return "Here is the list:\n```json\n" + json.dumps(plan, indent=1) + "\n```"


def team_plan_text(prompt):
    """A team plan: FAKE_TEAM_PLAN (JSON), or three tasks for the first allowed worker in the prompt."""
    if os.environ.get("FAKE_TEAM_PLAN"):
        return "```json\n" + os.environ["FAKE_TEAM_PLAN"] + "\n```"
    first = re.search(r'\{"agent": "([a-z]+)", "model": "([^"]*)"\}', prompt)
    agent, model = first.groups() if first else ("codex", "default")
    plan = [dict(task, agent=agent, model=model, why=f"stand-in pick for task {n}")
            for n, task in enumerate(DEFAULT_PLAN, 1)]
    return "Here is the team plan:\n```json\n" + json.dumps(plan, indent=1) + "\n```"


def report_text(values):
    """A worker's answer that ends with xframe's three report lines ("yes,no,yes"), or none ("none")."""
    if values == "none":
        return "I did the task."
    run, passed, done = values.split(",")
    return (f"I did the task.\nxframe-report tests-run: {run}\nxframe-report all-passed: {passed}\n"
            f"xframe-report done: {done}")


def job_script(prompt):
    """Stand-in work for a job's task (FAKE_JOB_SCRIPT, JSON): {"words of the task": {"write":
    "a file", "on_try": 2, "mode": "slow"}}: from try `on_try` on, the file is written in the
    folder; the task runs in `mode`. Returns that mode or None."""
    script = json.loads(os.environ.get("FAKE_JOB_SCRIPT") or "{}")
    for words, what in script.items():
        if f"Your task: {words}" in (prompt or ""):
            found = re.search(r"This is try (\d+)", prompt)
            if what.get("write") and (int(found.group(1)) if found else 1) >= what.get("on_try", 1):
                for name in ([what["write"]] if isinstance(what["write"], str) else what["write"]):
                    Path(name).parent.mkdir(parents=True, exist_ok=True)
                    size = (what.get("bytes") or {}).get(name)            # {"file": bytes}: a file that big
                    contents = what.get("contents", {}).get(name, "written by the stand-in\n")
                    Path(name).write_text("x" * size if size else contents)
            if what.get("leftover"):
                leave_one_running()
            if what.get("machine"):                  # [tool, id, name] or a list of them: what it "started"
                import fakemachine
                for one in ([what["machine"]] if isinstance(what["machine"][0], str) else what["machine"]):
                    fakemachine.start(*one)
            if what.get("report"):
                return "report|" + what["report"]
            return what.get("mode")
    return None


def delay():
    return float(os.environ.get("FAKE_DELAY", "0.02"))


def book_commands():
    """Generated commands only. The first changes the fixture files, the next tests failure."""
    codes = [int(code) for code in os.getenv("FAKE_BOOK_CODES", "0,7").split(",")]
    for index, code in enumerate(codes, 1):
        action = ("printf new > added.txt; printf changed > note.txt; rm -f removed.txt; "
                  "mkdir -p __pycache__; touch __pycache__/ignored.pyc; " if index == 1 else
                  "API_KEY=generated_book_secret; ")
        if index == 2 and os.getenv("FAKE_BOOK_REVIEW"):
            action += "printf 'first failure line\\nAPI_KEY=generated_output_secret\\nlast failure line\\n'; "
        yield f"book_{index}", f"{action}exit {code}"


def review_answer(command, write):
    if text := os.getenv("FAKE_REVIEW_COMMAND"):
        command(text, subprocess.run(text, shell=True, capture_output=True, text=True))
    if os.getenv("FAKE_REVIEW_WRITE"):
        # Give the initial snapshot time to finish before the file tool reports its edit.
        time.sleep(.08)
        path = Path.cwd() / "reviewer.txt"
        path.write_text("Generated reviewer edit.\n")
        write(path)
    return os.getenv("FAKE_REVIEW_FIRST", "verdict: accepted") + "\n" + os.getenv(
        "FAKE_REVIEW_BODY", "I read the saved changes.")


BOOK_REPLY = "Finished the generated reply."


def stale_book(mode, command):
    """Report fixture command results around real edits to the generated workspace."""
    path = Path("note.txt" if mode in ("booknotes", "booknotestest") else "sample.py")
    if mode in ("bookstale", "bookremoved"):
        command("pwd", 0)
        command("FAKE_CHECK=1 uv run pytest -q", 0)
        time.sleep(1.05)
    elif mode == "booksame":
        # Start early enough in a second for the write and the recorded end to share it.
        while time.time() % 1 > .45:
            time.sleep(.01)
    elif mode == "bookcheckfail":
        command("pytest -q", 0)
    elif mode == "bookuncertain":
        command("python3 tests/run_all.py", 0)
        time.sleep(1.05)
    if mode == "bookremoved":
        path.unlink()
    elif mode != "bookcheckonly":
        path.write_text("changed for stale evidence")
    if mode in ("bookfresh", "bookcheckfail"):
        time.sleep(1.05)
        command("python -m unittest", 7 if mode == "bookcheckfail" else 0)
    elif mode in ("booksame", "bookcheckonly"):
        command("cargo test", 0)
    elif mode in ("bookwrapped", "booknotestest"):
        time.sleep(1.05)
        command("cd ~/proj/sub; CARGO_TARGET_DIR=../target timeout 1500 cargo test -j6 -p some-crate --test name"
                if mode == "bookwrapped" else "pytest -q", 0)
    elif mode == "bookmultiline":
        time.sleep(1.05)
        command("pwd # " + "x" * 420 + "\npython3.12 -m unittest", 0)


STALE_BOOK_MODES = ("bookstale", "bookfresh", "bookcheckfail", "booknocheck",
                    "bookcheckonly", "booksame", "bookremoved", "bookwrapped",
                    "bookuncertain", "booknotes", "booknotestest", "bookmultiline")


def structure_book(mode, command):
    time.sleep(.18)  # Let xframe finish its initial folder read.

    def edit():
        source = Path("core.py")
        text = re.sub(r"return value \+ (\d+)", lambda m: f"return value + {int(m[1]) + 1}", source.read_text())
        if os.environ.get("P6_EXTRA_SYMBOL"):
            text += "\n\ndef extra():\n    return 1\n\n\nclass Settings:\n    retries = 1\n"
        source.write_text(text)

    def check():
        python = os.environ["P6_PYTHON"]
        log = Path(os.environ["FAKE_LOG"]).with_name("check-runs")
        with log.open("a") as runs:
            runs.write("check\n")
        command(f"{shlex.quote(python)} -m unittest test_sample", [python, "-m", "unittest", "test_sample"])

    if os.environ.get("P6_SECOND_FILE"):
        with Path("decoy.py").open("a") as source:
            source.write("\nGLOBAL_MARKER = 1\n")
        time.sleep(1.05)
    first, last = (check, edit) if mode == "structurebefore" else (edit, check)
    first()
    time.sleep(1.05)  # Older saved timings establish order only across whole seconds.
    last()


def book_places(root, write, command):
    write(root / "xframe" / "edit.txt", "update", b"file tool")
    write(root / "xframe" / ".venv" / "keep.txt", "add", b"ignored file")
    write(root / "xframe" / "remove.txt", "delete", None)
    command("printf shell > shell.txt", root / "council")
    command("cd 'plain project' && printf cd > literal.txt", None)
    command("printf top > top.txt", None)


def work_steps():
    """FAKE_WORK_STEPS=N: a worker's try (a report turn) makes N tool steps before its report, each
    running FAKE_STEP_GAP seconds (default 0.3): enough to watch them."""
    return int(os.environ.get("FAKE_WORK_STEPS", "0"))


def step_gap():
    return float(os.environ.get("FAKE_STEP_GAP", "0.3"))


def step_name(n):
    """The file step n reads: FAKE_STEP_NAME with {n} in it (default step{n}.txt)."""
    return os.environ.get("FAKE_STEP_NAME", "step{n}.txt").replace("{n}", str(n))


def emit(obj, pause=None):
    if isinstance(obj, dict) and obj.get("type") == "assistant" and "uuid" not in obj:
        obj = {**obj, "uuid": str(uuid.uuid4())}
    if isinstance(obj, dict) and obj.get("type") == "assistant" and valid_uuid(obj.get("session_id")):
        # Keep the same assistant UUID in the fake native record that XFRAME sees in
        # stream-json. Edit tests can then inspect the history inherited by a fork.
        record = claude_record(obj["session_id"])
        record.parent.mkdir(parents=True, exist_ok=True)
        with open(record, "a") as handle:
            handle.write(json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n")
    line = obj if isinstance(obj, str) else json.dumps(obj)
    StreamIn.step(line)                          # a Claude turn's next step: mid-run messages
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

UNICODE_REPLY = ("修复完成 ✅ — the naïve parser now keeps 最后一行.\n\n"
                 "| file | 状态 |\n|---|---|\n| 文档.md | ✓ ok |\n| café.py | ✗ 失败 |\n\n"
                 "e\u0301 (combining) · 👩‍💻 (joined emoji)")
LONG_LINE = "A" * 5000
HUGE = "\n".join(f"line {number:05d} of the very long reply" for number in range(20000))
TABLES = """| name | value | note |
|------|------:|------|
| alpha | 1 | first |
| beta | 22 | second, longer note |

1. outer one
   - inner a
     - deeper i
   - inner b
2. outer two
"""

INJECT = ("Markup test: [red]not red[/] [bold]not bold[/bold] [/] [link=http://x]x[/link] "
          "and escapes: \x1b[2Jcleared? \x1b]0;pwned-title\x07 \x1b[31mred?\x1b[0m "
          "bell\x07 backspace\x08 c1\x9b31m done.\n\n`[dim]code[/dim]`")


def claude_record(native_id):
    """Where Claude keeps a session: <config>/projects/<folder>/<id>.jsonl, created when a
    message is sent (a native visit that sends nothing leaves none)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    folder = re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
    root = Path(base) / "projects" if base else state() / "claude"
    return root / folder / f"{native_id}.jsonl"


def codex_record(native_id):
    base = os.environ.get("CODEX_HOME")
    root = Path(base) / "sessions" / "2026" / "11" / "23" if base else state() / "codex-records"
    return root / f"rollout-2026-11-23T00-00-00-{native_id}.jsonl"


def codex_turn_record(record, text="", turn_id=None):
    """As codex 0.167.0 writes its rollout: the user's message, and a turn_context per turn."""
    record.parent.mkdir(parents=True, exist_ok=True)
    with open(record, "a") as handle:
        handle.write(json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user",
                                 "content": [{"type": "input_text", "text": text}]}}, separators=(",", ":"),
                                ensure_ascii=False) + "\n")
        handle.write(json.dumps({"type": "turn_context", "payload": {"turn_id": turn_id}},
                                separators=(",", ":")) + "\n")
        # As codex 0.167.0 writes it after each model request (shape read from real rollouts).
        handle.write(json.dumps({"timestamp": "2026-11-23T00:00:01.000Z", "type": "event_msg", "payload": {
            "type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 27104, "cached_input_tokens": 26880, "output_tokens": 93,
                                      "reasoning_output_tokens": 0, "total_tokens": 27197},
                "last_token_usage": {"input_tokens": 27104, "cached_input_tokens": 26880, "output_tokens": 93,
                                     "reasoning_output_tokens": 0, "total_tokens": 27197},
                "model_context_window": 258400}, "rate_limits": None}}, separators=(",", ":")) + "\n")


def interactive(agent, native_id, record=None):
    """A tiny full-screen program: alternate screen, raw mode, wait for a key.
    The key "m" stands for "a message was sent": only then is the session record written."""
    import termios
    import tty
    if not sys.stdin.isatty():
        fail("interactive mode needs a terminal")
    if os.environ.get("FAKE_NATIVE_QUICK"):
        # Starts and ends at once with exit 0, as the owner's real window once did.
        sys.stdout.write(f"  FAKE {agent.upper()} INTERACTIVE: started and ended\n")
        sys.stdout.flush()
        sys.exit(0)
    if os.environ.get("FAKE_NATIVE_FAIL"):
        # Dies at once with its reason on stderr, as a CLI refusing its arguments does.
        sys.stderr.write("warming up\nError: No conversation found with session ID: "
                         f"{native_id}\n")
        if detail := os.environ.get("FAKE_NATIVE_STDERR"):
            sys.stderr.write(detail + "\n")
        sys.exit(1)
    if agent == "codex" and record is not None and record.exists():
        # Like the real codex resume: settings are appended at start, message or not.
        with open(record, "a") as handle:
            handle.write('{"type":"event_msg","payload":{"type":"thread_settings_applied"}}\n')
    saved = termios.tcgetattr(sys.stdin)
    out = sys.stdout
    out.write("\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l")
    out.write(f"  FAKE {agent.upper()} INTERACTIVE\r\n\r\n  session {native_id}\r\n"
              f"  cwd {os.getcwd()}\r\n\r\n  press any key to exit\r\n")
    out.flush()
    if os.environ.get("FAKE_NATIVE_CRASH"):
        # Turn on mouse reporting and bracketed paste, then die without restoring anything.
        out.write("\x1b[?1000h\x1b[?1006h\x1b[?2004h")
        out.flush()
        tty.setraw(sys.stdin)
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGKILL)
    try:
        tty.setraw(sys.stdin)
        import select
        select.select([sys.stdin], [], [], float(os.environ.get("FAKE_NATIVE_SECONDS", "30")))
        if select.select([sys.stdin], [], [], 0)[0]:
            if b"m" in os.read(sys.stdin.fileno(), 64) and record is not None:
                record.parent.mkdir(parents=True, exist_ok=True)
                with open(record, "a") as handle:          # the real CLIs append to the record
                    handle.write('{"type":"turn_context","payload":{}}\n' if agent == "codex"
                                 else '{"type":"user","message":{"content":"native"}}\n')
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSANOW, saved)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()
    sys.exit(int(os.environ.get("FAKE_EXIT", "0")))


# ------------------------------------------------------------ voice ----

VOICE_ARGV = ["--model", "haiku", "--tools", "", "--strict-mcp-config", "--settings"]


def voice_session(argv):
    """A stand-in for Claude Code's interactive screen with voice in hold mode (what the real
    2.1.332 showed in tools/voice_trial.py): a box between two rule lines, "❯ " and a grey
    suggestion when empty, "keep holding…" under the box while Space repeats, "listening…"
    above it, the words written into the box live, "Transcribing…" after the release, then the
    final words. Ctrl+U empties the box, Backspace removes a character, Enter is refused by the
    settings' hook. Every byte received is appended to FAKE_LOG + ".voice".
    FAKE_VOICE_TEXT: the sentence; FAKE_VOICE_NOT_READY=1: a login screen, never a box;
    FAKE_VOICE_STALE=1: Space does nothing (as a hidden session gone stale after hours);
    FAKE_VOICE_LIVE=1: the words appear while it listens (the real one may show only its level
    meter, one of U+2581..U+2588, until the end)."""
    import termios
    import tty
    import select
    if argv[:6] != VOICE_ARGV or len(argv) != 7:
        fail(f"bad voice arguments: {argv!r}")
    settings = json.load(open(argv[6]))
    hook = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
    voice_on = settings.get("voice", {}).get("enabled") and settings["voice"].get("mode") == "hold"
    keys_log = (os.environ.get("FAKE_LOG") or "/dev/null") + ".voice"
    try:                                      # a full-screen program wants a controlling terminal
        os.close(os.open("/dev/tty", os.O_RDWR))
        ctty = True
    except OSError:
        ctty = False
    if os.environ.get("FAKE_LOG"):
        with open(os.environ["FAKE_LOG"] + ".voice-tty", "w") as handle:
            json.dump({"ctty": ctty, "pid": os.getpid(), "sid": os.getsid(0), "pgid": os.getpgid(0),
                       "foreground": os.tcgetpgrp(0) if ctty else None}, handle)
    out = sys.stdout
    if not sys.stdin.isatty():
        fail("voice needs a terminal")
    saved = termios.tcgetattr(sys.stdin)
    tty.setraw(sys.stdin)
    sentence = os.environ.get("FAKE_VOICE_TEXT", "find the bug in the parser")
    state = {"box": "", "mode": "", "said": "", "blocked": False, "spaces": [], "last": 0.0,
             "listen_from": 0.0, "release": 0.0}

    def draw():
        out.write("\x1b[2J\x1b[H")
        if os.environ.get("FAKE_VOICE_NOT_READY"):
            out.write("  Welcome to Claude Code\r\n\r\n  Select login method:\r\n  1. Claude account\r\n")
            out.flush()
            return
        out.write("  FAKE CLAUDE (voice)\r\n\r\n")
        if state["blocked"]:
            out.write(f"  UserPromptSubmit operation blocked by hook: {hook[:30]}\r\n")
        above = {"listening": "  listening…", "transcribing": "  Transcribing…"}.get(state["mode"], "")
        out.write(above + "\r\n")
        out.write("─" * 100 + "\r\n")
        out.write("❯ " + (state["box"] if state["box"] else '\x1b[2mTry "fix lint errors"\x1b[0m') + "\r\n")
        out.write("─" * 100 + "\r\n")
        out.write("  keep holding…\r\n" if state["mode"] == "holding" else "  ? for shortcuts\r\n")
        out.flush()

    try:
        out.write("\x1b[?1049h")
        draw()
        while True:
            ready, _, _ = select.select([sys.stdin], [], [], 0.02)
            now = time.monotonic()
            changed = False
            if ready:
                data = os.read(sys.stdin.fileno(), 1024)
                if not data:
                    break
                with open(keys_log, "ab") as handle:
                    handle.write(data)
                for byte in data:
                    char = bytes([byte])
                    if char == b" " and os.environ.get("FAKE_VOICE_STALE"):
                        pass                                    # gone stale: Space does nothing
                    elif char == b" ":
                        state["spaces"] = [t for t in state["spaces"] if now - t < 0.7] + [now]
                        state["last"] = now
                        if voice_on and state["mode"] in ("", "holding"):
                            quick = [t for t in state["spaces"] if now - t < 0.12]
                            if state["mode"] == "" and len(quick) >= 2:
                                state["mode"] = "holding"
                            elif state["mode"] == "holding" and len(quick) >= 3:
                                state["mode"] = "listening"
                                state["box"] = state["box"].rstrip(" ")      # its own spaces go
                                state["listen_from"] = now
                            elif state["mode"] == "":
                                state["box"] += " "
                        elif state["mode"] == "":
                            state["box"] += " "
                    elif char == b"\x15":
                        state["box"] = ""
                    elif char == b"\x7f":
                        state["box"] = state["box"][:-1]
                    elif char in (b"\r", b"\n"):
                        state["blocked"] = True                 # the hook refuses it
                    elif char.isalnum() or char in b".,-":
                        state["box"] += char.decode()
                    changed = True
            if state["mode"] == "listening":
                if now - state["last"] > 0.2:
                    state["mode"], state["release"] = "transcribing", now
                    changed = True
                else:
                    # As the real one: a level meter (one of U+2581..U+2588) in the box while it
                    # listens; FAKE_VOICE_LIVE=1: the words so far before it, live.
                    level = "▁▃▆█▅▂"[int((now - state["listen_from"]) / 0.1) % 6]
                    words = sentence.split()
                    count = min(len(words) - 1, int((now - state["listen_from"]) / 0.15))
                    live = " ".join(words[:max(0, count)]) if os.environ.get("FAKE_VOICE_LIVE") else ""
                    shown = (live + " " + level).strip()
                    if shown != state["box"]:
                        state["box"] = shown
                        changed = True
                if state["mode"] == "transcribing":
                    state["box"] = ""                        # the grey hint, then the words
            elif state["mode"] == "transcribing" and now - state["release"] > 0.3:
                state["mode"], state["box"] = "", sentence
                changed = True
            elif state["mode"] == "holding" and now - state["last"] > 0.2:
                state["mode"] = ""
                changed = True
            if changed:
                draw()
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSANOW, saved)


# ---------------------------------------------------------------- claude ----

CLAUDE_HELP = """Usage: claude [options] [command] [prompt]
  -p, --print                 Print response and exit
  --output-format <format>    "text", "json", or "stream-json"
  --include-partial-messages  Include partial message chunks
  --input-format <format>     "text" or "stream-json" (realtime streaming input)
  --replay-user-messages      Re-emit user messages from stdin back on stdout
  --verbose                   Verbose output
  --session-id <uuid>         Use a specific session ID
  -r, --resume [value]        Resume a conversation
  --effort <level>                      Effort level for the current session
                                        (low, medium, high, xhigh, max)
  --model <model>                       Model for the current session. Use an
                                        alias for the latest model (e.g.
                                        'fable', 'opus', or 'sonnet') or a
                                        model's full name.
"""
CLAUDE_RECORDED_ID = "000c0041-0000-4000-8000-000000000001"


def stdin_prompt(argv, where):
    """Like the real CLIs: the prompt arrives on stdin. The log shows it after a "--" so the
    tests read it the same way; a prompt on the command line is refused (it would be
    visible in ps and limited in size)."""
    if "--" in argv:
        fail(f"prompt on the command line: {argv!r}")
    time.sleep(float(os.environ.get("FAKE_STDIN_DELAY", "0")))    # a slow start: not read yet
    return argv[:where] + ["--", sys.stdin.read()]


class StreamIn:
    """`--input-format stream-json`, as the real claude 2.1.332 reads it: one JSON user line per
    message; stdin stays open. Lines that come while the turn runs are handed over at its next
    step (the next line it writes): echoed back (--replay-user-messages) and answered at the end
    with "[got mid-run: <text>]". FAKE_NO_STEER=1: they are never read. The process ends when
    stdin closes."""
    on = False
    replay = False
    waiting = []        # read from stdin, not handed over yet
    got = []            # handed over during this turn
    closed = None       # threading.Event: stdin reached its end

    @classmethod
    def start(cls, argv):
        import threading
        argv = list(argv)
        if argv[5:7] != ["--input-format", "stream-json"]:
            return stdin_prompt(argv, len(argv))
        cls.replay = argv[7:8] == ["--replay-user-messages"]
        argv = argv[:5] + argv[7 + cls.replay:]
        time.sleep(float(os.environ.get("FAKE_STDIN_DELAY", "0")))
        if "--" in argv:
            fail(f"prompt on the command line: {argv!r}")
        first = sys.stdin.readline()
        try:
            prompt = cls.text(json.loads(first))
        except ValueError:
            fail(f"not a stream-json user line: {first[:200]!r}")
        cls.on, cls.closed = True, threading.Event()

        def read():
            for line in sys.stdin:
                if line.strip():
                    cls.waiting.append(cls.text(json.loads(line)))
            cls.closed.set()
        threading.Thread(target=read, daemon=True).start()
        return argv + ["--", prompt]

    @staticmethod
    def text(line):
        content = (line.get("message") or {}).get("content")
        return content if isinstance(content, str) else "".join(b.get("text", "") for b in content or [])

    @classmethod
    def echo(cls, text, native_id):
        if cls.replay:
            sys.stdout.write(json.dumps({"type": "user", "session_id": native_id, "isReplay": True,
                                         "message": {"role": "user", "content": [{"type": "text", "text": text}]}})
                             + "\n")

    @classmethod
    def step(cls, line):
        """Before each line it writes: what came on stdin is handed over now; the result line
        carries what it got mid-run in its answer."""
        if not cls.on:
            return
        native = None
        try:
            native = json.loads(line).get("session_id") if line.startswith("{") else None
        except ValueError:
            pass
        while cls.waiting and not os.environ.get("FAKE_NO_STEER"):
            text = cls.waiting.pop(0)
            log("claude", ["stream:read", text])
            cls.got.append(text)
            ack_gate = os.environ.get("FAKE_STEER_ACK_GATE")
            while ack_gate and not Path(ack_gate).exists():
                time.sleep(0.02)
            cls.echo(text, native)
        if cls.got and re.search(r'"type": ?"result"', line):
            said = " ".join(f"[got mid-run: {t}]" for t in cls.got)
            cls.got = []
            sys.stdout.write(json.dumps({"type": "assistant", "session_id": native, "message": {
                "id": "msg_fake_mid", "role": "assistant", "content": [{"type": "text", "text": said}]}}) + "\n")

    @classmethod
    def end(cls):
        """As the real one: it ends once its stdin is closed."""
        if cls.on:
            sys.stdout.flush()
            cls.closed.wait(30)


def claude(argv):
    if argv[:1] == ["--autocompact"]:
        if os.environ.get("FAKE_CLAUDE_OLD_HELP") or not argv[1:2] or not argv[1].isdecimal():
            fail(f"bad --autocompact option: {argv!r}")
        argv = argv[2:]
    initialize = ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                  "--verbose", "--no-session-persistence"]
    if argv == initialize:
        log("claude", argv)
        line = sys.stdin.readline()
        rest = sys.stdin.read()
        mode = os.environ.get("FAKE_CLAUDE_INITIALIZE", "answer")
        if mode == "old":
            fail("broken stream-json message", 1)
        try:
            request = json.loads(line)
        except ValueError:
            fail("bad initialize request", 1)
        expected = {"type": "control_request", "request_id": "init-1",
                    "request": {"subtype": "initialize"}}
        if request != expected or rest:
            fail(f"bad initialize request: {line!r}", 1)
        if mode == "nothing":
            time.sleep(60)
            return
        if mode == "garbage":
            print("this is not json")
            return
        if mode == "nonzero":
            fail("initialize failed", 7)
        if mode == "no-models":
            print(json.dumps({"type": "control_response", "response": {
                "subtype": "success", "request_id": "init-1", "response": {}}}))
            return
        if mode != "answer":
            fail(f"unknown initialize mode: {mode}", 2)
        fixture = Path(os.environ.get("FAKE_CLAUDE_INITIALIZE_FILE") or
                       FIXTURES / "claude_initialize_models.json")
        print(json.dumps(json.loads(fixture.read_text()),
                         separators=(",", ":")))
        return
    if argv[:1] == ["-p"]:
        argv = StreamIn.start(argv)
    log("claude", argv)
    if argv == ["--version"]:
        if reason := os.environ.get("FAKE_CLAUDE_START_ERROR"):
            fail(reason, 127)
        time.sleep(float(os.environ.get("FAKE_CLAUDE_VERSION_DELAY", "0")))
        print(os.environ.get("FAKE_CLAUDE_VERSION", "2.1.331") + " (Claude Code)")
        return
    if argv == ["--help"]:
        print(CLAUDE_HELP)
        if os.environ.get("FAKE_CLAUDE_HOOK_EVENTS"):
            print("  --include-hook-events  Include hook lifecycle events in the output stream")
        if os.environ.get("FAKE_CLAUDE_OLD_HELP"):
            print("  --verbose  Verbose output (this build lacks --autocompact support)")
        else:
            print("  --autocompact <auto|tokens>  Auto-compact window size")
        return
    if argv == ["auth", "status"]:
        time.sleep(float(os.environ.get("FAKE_LOGIN_DELAY", "0")))
        if os.environ.get("FAKE_CLAUDE_AUTH") == "broken":
            sys.stderr.write("Error: could not read credentials\n")
            sys.exit(1)
        state_file = os.environ.get("FAKE_LOGIN_FILE")     # a login that changes while XFRAME runs
        logged_in = os.environ.get("FAKE_CLAUDE_LOGIN") != "out" and not (
            state_file and os.path.exists(state_file) and open(state_file).read().strip() == "out")
        api = os.environ.get("FAKE_CLAUDE_AUTH") == "api"
        method = ("api_key" if api else "claude.ai") if logged_in else "none"
        plan = None if (api or not logged_in) else os.environ.get("FAKE_CLAUDE_PLAN", "max")
        try:                    # as the real one (2.1.331): the start folder's settings decide
            helper = json.load(open(".claude/settings.json")).get("apiKeyHelper")
        except (OSError, ValueError, AttributeError):
            helper = None
        if helper:
            logged_in, method, plan = True, "api_key_helper", None
        print(json.dumps({"loggedIn": logged_in, "authMethod": method, "subscriptionType": plan}))
        sys.exit(0 if logged_in else 1)
    if argv and argv[0] == "-p":
        head = ["-p", "--verbose", "--output-format", "stream-json", "--include-partial-messages"]
        rest = argv[5:]
        hook_events = rest[:1] == ["--include-hook-events"]
        if hook_events and os.environ.get("FAKE_CLAUDE_HOOK_EVENTS"):
            rest = rest[1:]
        options = {}
        while rest[:1] and rest[0] in ("--model", "--effort") and len(rest) > 1:
            options[rest[0]] = rest[1]
            rest = rest[2:]
        if rest[2:6] == ["--permission-mode", "default", "--permission-prompt-tool", "stdio"]:
            rest = rest[:2] + rest[6:]
        fork = (len(rest) == 7 and rest[0] == "--resume" and valid_uuid(rest[1])
                and rest[2] == "--resume-session-at" and valid_uuid(rest[3])
                and rest[4] == "--fork-session" and rest[5] == "--")
        normal = len(rest) == 4 and rest[0] in ("--session-id", "--resume") \
            and valid_uuid(rest[1]) and rest[2] == "--"
        if (argv[:5] != head or not (normal or fork)
                or options.get("--effort", "low") not in ("low", "medium", "high", "xhigh", "max")):
            fail(f"bad print-mode arguments: {argv!r}")
        flag, old_id = rest[0], rest[1]
        prompt = rest[6] if fork else rest[3]
        if fork and os.environ.get("FAKE_EDIT_REFUSE"):
            fail("unknown option --resume-session-at", 2)
        native_id = str(uuid.uuid4()) if fork else old_id
        chosen = options.get("--model", "claude-haiku-5-5")
        # As the real one: an alias is reported as the full name it stands for (FAKE_ALIAS_VERSION).
        if chosen in ("fable", "opus", "sonnet", "haiku"):
            chosen = f"claude-{chosen}-{os.environ.get('FAKE_ALIAS_VERSION', '5-5')}"
        os.environ["FAKE_REPORTED_MODEL"] = chosen
        if options.get("--model", "").startswith("bogus"):
            # Like the real CLI: the init line names the model, then the API refuses it.
            emit({"type": "system", "subtype": "init", "session_id": native_id, "model": options["--model"],
                  "cwd": os.getcwd(), "tools": []}, 0)
            emit({"type": "result", "subtype": "error_during_execution", "is_error": True,
                  "session_id": native_id, "result": f"model {options['--model']} not found",
                  "total_cost_usd": 0, "usage": {}}, 0)
            sys.exit(1)
        record = claude_record(native_id)
        if "[fake:skillreject]" in prompt:
            fail("generated turn rejected before delivery", 1)
        if flag == "--session-id" and record.exists():
            fail(f"Error: Session ID {native_id} is already in use.", 1)
        if flag == "--resume" and not fork and not record.exists():
            for line in fixture_lines("claude_resume_missing.jsonl",
                                      {"00121e4f-0000-4000-8000-000000000004": native_id}):
                emit(line, 0)
            sys.exit(1)
        if fork and not claude_record(old_id).exists():
            fail(f"No conversation found with session ID: {old_id}", 1)
        record.parent.mkdir(parents=True, exist_ok=True)
        if fork:
            kept, found = [], False
            for line in claude_record(old_id).read_text().splitlines():
                kept.append(line)
                try:
                    found = json.loads(line).get("uuid") == rest[3]
                except (ValueError, AttributeError):
                    pass
                if found:
                    break
            if not found:
                fail(f"No assistant message found with UUID: {rest[3]}", 1)
            record.write_text("\n".join(kept) + "\n")
        with open(record, "a") as handle:                     # Claude appends a "user" line per message
            handle.write(json.dumps({"type": "user", "message": {"content": prompt}}, separators=(",", ":")) + "\n")
        if StreamIn.on:
            StreamIn.echo(prompt, native_id)                   # its own first message, shown again
        claude_turn(native_id, mode_for(prompt), prompt, hook_events=hook_events)
        StreamIn.end()
        return
    if "--settings" in argv:
        voice_session(argv)
        return
    # interactive form: [--model M] [--effort E] (--session-id|--resume) ID
    rest = list(argv)
    while rest[:1] and rest[0] in ("--model", "--effort") and len(rest) > 1:
        rest = rest[2:]
    if len(rest) != 2 or rest[0] not in ("--session-id", "--resume") or not valid_uuid(rest[1]):
        fail(f"bad interactive arguments: {argv!r}")
    record = claude_record(rest[1])
    if rest[0] == "--resume" and not record.exists():
        fail(f"No conversation found with session ID: {rest[1]}", 1)
    if rest[0] == "--session-id" and record.exists():
        fail(f"Error: Session ID {rest[1]} is already in use.", 1)
    interactive("claude", rest[1], record)


def claude_turn(native_id, mode, prompt="", *, hook_events=False):
    weekly_reset = int(time.time()) + 6 * 86400
    recorded = fixture_lines("claude_turn.jsonl", {CLAUDE_RECORDED_ID: native_id,
                                                   RECORDED_WORKSPACE: os.getcwd(),
                                                   '"resetsAt":1796097600': f'"resetsAt":{weekly_reset}',
                                                   '"utilization":0.01': '"utilization":'
                                                   + os.environ.get("FAKE_CLAUDE_UTIL", "0.01"),
                                                   "claude-haiku-5-5": os.environ.get("FAKE_REPORTED_MODEL",
                                                                                      "claude-haiku-5-5"),
                                                   # As the owner's real Claude sends it: a second window.
                                                   '"status":"allowed"}}},"uuid"':
                                                   '"status":"allowed"},"seven_day_overage_included":{"utilization":'
                                                   + os.environ.get("FAKE_CLAUDE_OVERAGE_UTIL", "0.05")
                                                   + f',"resetsAt":{weekly_reset},"status":"'
                                                   + os.environ.get("FAKE_CLAUDE_OVERAGE_STATUS", "allowed")
                                                   + '"}}},"uuid"'})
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

    def tool(tool_id, name, data, output, is_error, wait=0.0, work=None):
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "content_block_start", "index": 1,
                        "content_block": {"type": "tool_use", "id": tool_id, "name": name, "input": {}}}})
        emit({"type": "assistant", "session_id": native_id,
              "message": {"id": "msg_fake_tool", "role": "assistant",
                          "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": data}]}}, 0.4)
        time.sleep(wait)                         # the step is running meanwhile
        if work is not None:
            run = work()
            output, is_error = run.stdout, bool(run.returncode)
        block = {"type": "tool_result", "tool_use_id": tool_id, "content": output}
        if is_error:
            block["is_error"] = True
        emit({"type": "user", "session_id": native_id, "message": {"role": "user", "content": [block]}})

    if mode == "gate":                            # [fake:gate]: starts, then waits for the file FAKE_GATE
        emit(recorded[0])
        while not Path(os.environ["FAKE_GATE"]).exists():
            time.sleep(0.05)
        recorded, mode = recorded[1:], "normal"
    if mode in ("normal", "slow"):
        for line in recorded:
            emit(line, delay() * (8 if mode == "slow" else 1))
        return
    if mode == "linger":                 # the whole answer, its output closed, but it does not end
        for line in recorded:
            emit(line)
        sys.stdout.flush()
        os.close(1)
        time.sleep(60)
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
    if mode == "history":
        users = []
        for line in claude_record(native_id).read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "user" and isinstance(event.get("message", {}).get("content"), str):
                users.append(event["message"]["content"])
        text = "FAKE HISTORY:\n" + "\n---\n".join(users)
        stream_text(text)
        result(text)
        return
    if mode == "skilluse":
        tool("generated-skill", "Skill", {"skill": os.environ["FAKE_SKILL_NAME"]}, "Opened the skill.", False)
        stream_text("Generated answer after opening the skill.")
        result("Generated answer after opening the skill.")
        return
    if mode == "skillecho":
        block = re.search(r"\n\nxframe (?:hint|cue|reminder) \(.*", prompt, re.S)
        response = "Generated echo." + (block[0] if block else "") + "\n\nGenerated answer after the echo."
        stream_text(response, size=7)
        result(response)
        return
    if mode == "workersecho":
        block = re.search(r"\n\nxframe · workers outside this chat,.*?xframe sends you a message when it ends\.",
                          prompt, re.S)
        response = "Generated echo." + (block[0] if block else "") + "\n\nGenerated answer after the echo."
        stream_text(response, size=7)
        result(response)
        return
    if mode == "bookliteral":
        for index, (command, cwd) in enumerate(json.loads(os.environ["FAKE_BOOK_LITERAL"])):
            tool(str(index), "Bash", {"command": command}, "", False,
                 work=lambda: subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True))
        answer = os.getenv("FAKE_LITERAL_REPLY", BOOK_REPLY)
        stream_text(answer)
        result(answer)
        return
    if mode == "review":
        text = review_answer(
            lambda command, run: tool("review-command", "Bash", {"command": command}, run.stdout, bool(run.returncode)),
            lambda path: tool("review-write", "Write", {"file_path": str(path)}, "", False))
        stream_text(text)
        result(text)
        return
    if mode == "booktoolpaths":
        directory = Path.cwd() / "xframe" / ("a" * 200) / ("b" * 200)
        directory.mkdir(parents=True)
        for name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            path = directory / f"{name}-API_KEY=generated_book_path_secret"
            path.write_text(name)
            key = "notebook_path" if name == "NotebookEdit" else "file_path"
            tool(name, name, {key: str(path)}, "", False)
        stream_text(BOOK_REPLY)
        result(BOOK_REPLY)
        return
    if mode == "bookplaces":
        root = Path.cwd()

        def write(path, kind, content):
            if content is None:
                path.unlink()
                return  # Claude has no file deletion tool
            path.write_bytes(content)
            tool(kind, "Write" if kind == "add" else "Edit", {"file_path": str(path)}, "", False)

        def place_command(text, cwd):
            if cwd is not None:
                text = f"cd {cwd.name} && {text}"
            code = subprocess.run(text, shell=True).returncode
            tool(text, "Bash", {"command": text}, "", code != 0)

        book_places(root, write, place_command)
        stream_text(BOOK_REPLY)
        result(BOOK_REPLY)
        return
    if mode in STALE_BOOK_MODES:
        stale_book(mode, lambda text, code: tool(text, "Bash", {"command": text}, "", code != 0))
        stream_text(BOOK_REPLY)
        result(BOOK_REPLY)
        return
    if mode in ("book", "bookquiet"):
        if mode == "book":
            for key, command in book_commands():
                code = subprocess.run(command, shell=True).returncode
                tool(key, "Bash", {"command": command}, "", code != 0)
        stream_text(BOOK_REPLY)
        result(BOOK_REPLY)
        return
    if mode in ("compactlate", "compactquiet"):
        # Two orders seen by cold testers, both after a 320,000 reading: "compactlate" gives the lower
        # reading first and reports the compaction after it; "compactquiet" reports it and gives no reading.
        mark = {"type": "system", "subtype": "compact_boundary", "session_id": native_id, "uuid": str(uuid.uuid4()),
                "compact_metadata": {"trigger": "auto", "pre_tokens": 320000, "post_tokens": 157404}}
        reading = {"type": "assistant", "session_id": native_id, "message": {
            "role": "assistant", "id": "msg_compaction", "usage": {"input_tokens": 157404},
            "content": [{"type": "text", "text": "Reply after the reading."}]}}
        for line in ((reading, mark) if mode == "compactlate" else (mark,)):
            emit(line, 0)
        emit({"type": "result", "subtype": "success", "is_error": False, "session_id": native_id,
              "modelUsage": {json.loads(init)["model"]: {"contextWindow": 1000000}}}, 0)
    elif mode in ("compactauto", "compactmanual", "compactbad", "fill", "low", "near", "steady"):
        # "steady": a reply in a chat that stays the size compactauto left it (no compaction).
        def system(subtype, **data):
            emit({"type": "system", "subtype": subtype, "session_id": native_id,
                  "uuid": str(uuid.uuid4()), **data}, 0)

        if mode in ("compactauto", "compactmanual"):
            stream_text("Before compaction.")
            system("status", status="compacting")
            gate = os.environ.get("FAKE_COMPACT_GATE")
            while gate and not Path(gate).exists():
                time.sleep(0.05)
            system("status", status=None)
            metadata = {"trigger": "auto" if mode == "compactauto" else "manual",
                        "pre_tokens": int(os.environ.get("FAKE_PRE_COMPACT", "370246"))}
            if mode == "compactauto":
                metadata["post_tokens"] = int(os.environ.get("FAKE_POST_COMPACT", "157321"))
            system("compact_boundary", compact_metadata=metadata)
        elif mode == "compactbad":
            system("compact_boundary", compact_metadata=["auto", 370246])
            system("compact_boundary", compact_metadata={"trigger": "other", "pre_tokens": 370246})
            system("compact_boundary", compact_metadata={"trigger": "auto", "pre_tokens": True})
            system("status", status=["compacting"])
        used = {"fill": 320000, "low": 278000, "near": 300000, "compactauto": 157404}.get(mode, 157321)
        emit({"type": "assistant", "session_id": native_id, "message": {
            "role": "assistant", "id": "msg_compaction", "usage": {"input_tokens": used},
            "content": [{"type": "text", "text": "Reply after the reading."}]}}, 0)
        window = int(os.environ.get("FAKE_CONTEXT_WINDOW", "1000000"))
        emit({"type": "result", "subtype": "success", "is_error": False, "session_id": native_id,
              "modelUsage": {json.loads(init)["model"]: {"contextWindow": window}}}, 0)
    elif mode in ("plan", "planedit", "badplan"):
        stream_text(plan_text(mode))
        result(plan_text(mode))
    elif mode in AUTO_TEXT:
        stream_text(AUTO_TEXT[mode])
        result(AUTO_TEXT[mode])
    elif mode.startswith(("teamplan|", "report|", "say|")):
        text = report_text(mode.split("|", 1)[1]) if mode.startswith("report|") else mode.split("|", 1)[1]
        if mode.startswith("teamplan|"):          # FAKE_PLAN_LOOK=N: N reads first (each sent twice, as Claude does)
            for n in range(int(os.environ.get("FAKE_PLAN_LOOK", "0"))):
                tool(f"toolu_fake_look_{n}", "Read", {"file_path": os.path.join(os.getcwd(), f"part{n}")},
                     "1\ta = 1", False)
        if mode.startswith("report|"):            # a worker's try: FAKE_WORK_STEPS reads first (see work_steps)
            for n in range(work_steps()):
                tool(f"toolu_fake_step_{n}", "Read", {"file_path": os.path.join(os.getcwd(), step_name(n))},
                     "1\tx", False, wait=step_gap())
        stream_text(text)
        result(text)
    elif mode == "markdown":
        tool("toolu_fake_read", "Read", {"file_path": os.path.join(os.getcwd(), "embedded.py")},
             "1\tdef lines(chunks):", False)
        stream_text(LONG_MARKDOWN)
        result(LONG_MARKDOWN)
    elif mode in ("recfixorphan", "recfixorphanerror"):
        tool("paired", "mcp__catalog__known", {}, "", False)
        emit({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "unknown", "content": "unpaired-private-body",
             "is_error": mode == "recfixorphanerror"}]}})
        result("done")
    elif mode in ("recfixpending", "recfixfail"):
        tool("known", "mcp__catalog__recorded", {}, "", False)
        if mode == "recfixpending":
            tool("pending", "mcp__catalog__waiting", {}, "", False, wait=60)
        else:
            result("Generated reply failure.", is_error=True)
    elif mode == "rec1":
        if not hook_events:
            emit({"type": "system", "subtype": "hook_response", "session_id": native_id,
                  "uuid": str(uuid.uuid4()), "hook_id": "rec1-setup", "hook_event": "SessionStart",
                  "hook_name": "SessionStart:startup", "exit_code": 0, "outcome": "success",
                  "output": "Catalog ready.", "stdout": "Catalog ready.", "stderr": ""})
        for name in ("lookup", "refresh"):
            tool("rec1-" + name, "mcp__catalog__" + name, {"query": "rec1-private-argument"},
                 "rec1-private-result", name == "refresh")
        if hook_events:
            emit({"type": "system", "subtype": "hook_started", "session_id": native_id,
                  "uuid": str(uuid.uuid4()), "hook_id": "rec1-post", "hook_event": "PostToolUse",
                  "hook_name": "PostToolUse:mcp__catalog__lookup"})
            emit({"type": "system", "subtype": "hook_response", "session_id": native_id,
                  "uuid": str(uuid.uuid4()), "hook_id": "rec1-post", "hook_event": "PostToolUse",
                  "hook_name": "PostToolUse:mcp__catalog__lookup", "exit_code": 0, "outcome": "success",
                  "output": "Catalog check passed.", "stdout": "Catalog check passed.", "stderr": ""})
        tool("rec1-shell", "Bash", {"command": "echo checked"},
             "PreToolUse:Bash hook error: Write approval required. API_KEY=rec1-private-hook", True)
        stream_text("Catalog check complete.")
        result("done", denials=[{"tool_name": "Bash", "tool_use_id": "rec1-shell",
                                "tool_input": {"command": "echo checked"}}])
    elif mode == "toolfail":
        tool("toolu_fake_ok", "Read", {"file_path": os.path.join(os.getcwd(), "note.txt")}, "1\tPLUM-204", False)
        tool("toolu_fake_bash", "Bash", {"command": "pytest -q tests/test_parser.py"},
             "FAILED tests/test_parser.py::test_tail - AssertionError: lost last line\n"
             "1 failed, 4 passed in 0.31s\nexit status 1", True)
        stream_text("The note says `PLUM-204`. The parser test **fails**: the last line is lost.")
        result("done")
    elif mode in ("denied", "hookblock", "hookanddenied"):
        denials = []

        def denied_call(tool_id, command, output):
            data = {"command": command}
            tool(tool_id, "Bash", data, output, True)
            denials.append({"tool_name": "Bash", "tool_use_id": tool_id, "tool_input": data})

        if mode in ("hookblock", "hookanddenied"):
            denied_call("toolu_fake_hook", os.getenv("FAKE_HOOK_COMMAND", "curl https://example.invalid"),
                        "PreToolUse:Bash hook error: Blocked web shell action; use mcp__mitmproxy__send_request; "
                        "override with MCP_WEB_FALLBACK=1 and state why.")
        if mode in ("denied", "hookanddenied"):
            denied_call("toolu_fake_denied", os.getenv("FAKE_DENIED_COMMAND", "rm -rf build/"),
                        "Claude requested permissions to use Bash, but you haven't granted it yet.")
        if mode == "denied":
            stream_text("I could not run that command because permission was not granted.")
        result("done", denials=denials)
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
    elif mode == "unicode":
        tool("toolu_fake_uni", "Read", {"file_path": os.path.join(os.getcwd(), "文档/naïve 🐛.md")},
             "", False)
        stream_text(UNICODE_REPLY)
        result(UNICODE_REPLY)
    elif mode == "longline":
        stream_text(LONG_LINE, size=500)
        result(LONG_LINE)
    elif mode == "huge":
        text = HUGE
        stream_text(text, size=8000)
        result("huge")
    elif mode == "tables":
        stream_text(TABLES, size=20)
        result(TABLES)
    elif mode == "fence":
        stream_text("Here is the start of the file:\n\n```python\ndef unfinished():\n    return 1\n", size=10)
        hang()
    elif mode == "flood":
        # 50 MB on stdout: one giant non-JSON line, then many valid-but-pointless events.
        sys.stdout.write("x" * (40 * 1024 * 1024) + "\n")
        filler = json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"},
                             "pad": "y" * 1000})
        for _ in range(10 * 1024):
            sys.stdout.write(filler + "\n")
        sys.stdout.flush()
        stream_text("Still here after the flood.")
        result("done")
    elif mode == "lines":
        stream_text("FIRST: LANTERN\nSECOND: COBALT", size=7)
        result("FIRST: LANTERN\nSECOND: COBALT")
    elif mode == "badusage":
        for info in ({"unifiedWindows": {"seven_day": {"utilization": "lots"}}}, {"unifiedWindows": None},
                     "not a dict", {"unifiedWindows": {"five_hour": {"utilization": 0.5, "resetsAt": "soon"}}}):
            emit({"type": "rate_limit_event", "session_id": native_id, "rate_limit_info": info})
        stream_text("Odd usage events were skipped.")
        result("done")
    elif mode == "unknown":
        emit({"type": "brand_new_event", "data": {"nested": [1, 2, 3]}})
        emit({"type": "stream_event", "session_id": native_id, "event": {"type": "future_block_kind"}})
        emit({"type": "assistant", "session_id": native_id,
              "message": {"id": "m", "content": [{"type": "hologram", "data": 1}]}})
        stream_text("Unknown events were ignored.")
        result("done")
    elif mode == "noresult":
        stream_text("I will stop without a result event.")
        sys.exit(0)
    elif mode == "stderr":
        sys.stderr.write("Error: API key expired. Run claude login.\n")
        sys.exit(1)
    elif mode == "hang":
        hang()
    elif mode == "stubborn":
        hang(stubborn=True)
    elif mode == "limit":
        message = "You've hit your weekly limit · resets 8pm (America/Los_Angeles)"
        resets = int(time.time()) + 3 * 3600
        emit({"type": "rate_limit_event", "session_id": native_id, "uuid": "u",
              "rate_limit_info": {"status": "rejected", "resetsAt": resets, "rateLimitType": "seven_day",
                                  "overageStatus": "rejected", "isUsingOverage": False,
                                  "unifiedWindows": {"seven_day": {"utilization": 1.0, "resetsAt": resets,
                                                                   "status": "rejected"}}}})
        emit({"type": "assistant", "session_id": native_id, "error": "rate_limit",
              "message": {"id": "msg_fake_limit", "role": "assistant",
                          "content": [{"type": "text", "text": message}]}})
        result(message, is_error=True, cost=0)
        sys.exit(1)
    elif mode == "fable":
        # The refusal text Claude Code prints for Fable 5.2.
        emit({"type": "assistant", "session_id": native_id, "error": "invalid_request",
              "isApiErrorMessage": True,
              "message": {"id": "msg_fake_refusal", "role": "assistant",
                          "content": [{"type": "text", "text": FABLE_REFUSAL}]}})
        result(FABLE_REFUSAL, is_error=True, cost=0)
        sys.exit(1)
    elif mode == "inject":
        stream_text(INJECT, size=9)
        result(INJECT)
    elif mode == "secrets":
        tool("toolu_fake_env", "Bash", {"command": "env; cat ~/.ssh/id_rsa"}, SECRETS, False)
        stream_text("Your environment has an Anthropic key and a GitHub token set.")
        result("done")
    elif mode == "badkey":
        # What the real CLI says when the API key in use is refused.
        result("Invalid API key · Please run /login", is_error=True, cost=0)
        sys.exit(1)
    elif mode == "longtext":
        text = "\n".join(f"line {n}" for n in range(300))
        stream_text(text, size=8)
        result(text)
    elif mode == "hostile":
        # Hostile bytes in every field a Claude stream can carry.
        emit({"type": "rate_limit_event", "session_id": native_id, "rate_limit_info": {
            "unifiedWindows": {"SRC-STREAMWINDOW" + HOSTILE: {"utilization": 0.85,
                                                              "resetsAt": int(time.time()) + 3600}}}})
        tool("toolu_" + "h1", "SRC-TOOLNAME" + HOSTILE, {"command": "echo SRC-TOOLIN" + HOSTILE},
             "SRC-TOOLOUT" + HOSTILE, True)
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "message_start", "message": {"id": "msg_h"}}})
        emit({"type": "stream_event", "session_id": native_id,
              "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
        reply = "SRC-REPLY " + HOSTILE + " end"
        for char in reply:              # one character per delta: every sequence is split
            emit({"type": "stream_event", "session_id": native_id,
                  "event": {"type": "content_block_delta", "index": 0,
                            "delta": {"type": "text_delta", "text": char}}}, 0)
        emit({"type": "assistant", "session_id": native_id,
              "message": {"id": "msg_h", "role": "assistant", "content": [{"type": "text", "text": reply}]}})
        result(reply)
    elif mode == "hostileerr":
        sys.stderr.write("SRC-STDERR " + HOSTILE + "\n")
        sys.exit(3)
    elif mode == "ignoreterm":
        # A tool child in the same process group that ignores SIGTERM (only SIGKILL stops it).
        child = subprocess.Popen([sys.executable, "-c",
                                  "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                                  "time.sleep(120)"])
        with open(os.environ["FAKE_LOG"], "a") as handle:
            handle.write(json.dumps({"agent": "termproof", "argv": [], "cwd": os.getcwd(),
                                     "pid": child.pid, "pgid": os.getpgid(child.pid)}) + "\n")
        hang()
    elif mode == "orphanstdout":
        # A daemon that keeps the agent's own stdout open after the agent exits.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 start_new_session=True, stdin=subprocess.DEVNULL)
        with open(os.environ["FAKE_LOG"], "a") as handle:
            handle.write(json.dumps({"agent": "background", "argv": [], "cwd": os.getcwd(),
                                     "pid": child.pid, "pgid": child.pid}) + "\n")
        stream_text("Started a daemon that kept my output open.")
        result("done")
    elif mode == "background":
        # What `setsid sleep 120 &` in a tool does: a process outliving the turn that keeps
        # every inherited file descriptor open.
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                                 start_new_session=True, close_fds=False,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        with open(os.environ["FAKE_LOG"], "a") as handle:
            handle.write(json.dumps({"agent": "background", "argv": [], "cwd": os.getcwd(),
                                     "pid": child.pid, "pgid": child.pid}) + "\n")
        stream_text("Started a daemon in the background.")
        result("done")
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
CODEX_EXEC_RESUME_HELP = """Usage: codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]
  -m, --model <MODEL>
          Model the agent should use

      --json
          Print events to stdout as JSONL
"""
CODEX_RECORDED_ID = "01a00000-0000-7000-8000-000000000002"


def codex(argv):
    while argv[:1] == ["-c"] and len(argv) > 1:
        argv = argv[2:]           # provider profiles pass their local settings before the subcommand
    if argv[:3] == ["exec", "resume", "--json"] and argv[-1:] == ["-"]:
        argv = stdin_prompt(argv[:-1], len(argv) - 1)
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
        rest = argv[3:]
        while rest[:1] in (["--model"], ["-c"]) and len(rest) > 1:
            rest = rest[2:]
        if len(rest) != 3 or not valid_uuid(rest[0]) or rest[1] != "--":
            fail(f"bad exec arguments: {argv!r}")
        if not (threads / rest[0]).exists():
            fail(f"Error: thread/resume: no rollout found for thread id {rest[0]}", 1)
        record = codex_record(rest[0])
        codex_turn_record(record, rest[2])
        mode = mode_for(rest[2])
        if mode == "untrusted":
            fail("Not inside a trusted directory and --skip-git-repo-check was not specified.", 1)
        codex_turn(rest[0], mode)
        return
    if argv[:1] == ["resume"]:
        rest = argv[1:]
        while rest[:1] and rest[0] in ("-m", "-c") and len(rest) > 1:
            rest = rest[2:]
        if len(rest) == 1 and valid_uuid(rest[0]):
            if not (threads / rest[0]).exists():
                fail(f"No saved session found with ID {rest[0]}", 1)
            interactive("codex", rest[0], codex_record(rest[0]))
    fail(f"bad arguments: {argv!r}")


APPSERVER_THREAD = "01a00000-0000-7000-8000-000000000003"
APPSERVER_WORKSPACE = "/tmp/xframe-rec.xm10d2"
FAKE_MODELS = [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                "supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "high", "xhigh")]},
               {"id": "gpt-6.2-astra", "model": "gpt-6.2-astra", "isDefault": False,
                "supportedReasoningEfforts": [{"reasoningEffort": e} for e in ("low", "medium", "high")]}]


def app_server(threads):
    """The fake `codex app-server`: the same JSON-RPC lines the real one speaks (see the
    recorded fixture codex_appserver_turn.jsonl). FAKE_CODEX_APPSERVER=off makes it refuse
    turns, so XFRAME falls back to `codex exec`."""
    import threading
    lock = threading.Lock()
    stop = threading.Event()

    def out(message, split=None):
        """One JSON line. split=seconds writes it in two halves with a pause between (a reply
        stream that is mid-line when something else happens, as on a slow network)."""
        with lock:
            data = (message if isinstance(message, str) else json.dumps(message)) + "\n"
            if split:
                sys.stdout.write(data[:len(data) // 2])
                sys.stdout.flush()
                time.sleep(split)
                data = data[len(data) // 2:]
            sys.stdout.write(data)
            sys.stdout.flush()

    running = {}
    for line in sys.stdin:
        message = json.loads(line)
        method, number = message.get("method"), message.get("id")
        params = message.get("params") or {}
        if method is None and number is not None:          # a reply to one of our own requests
            log("codex", ["app-server:reply", str(number),
                          json.dumps(message.get("result", message.get("error")))])
            APPROVAL_ANSWERS[number] = message
            continue
        if number is None:
            continue
        if method == "initialize":
            result = {"userAgent": "fake-codex"}
        elif method == "thread/start":
            time.sleep(float(os.environ.get("FAKE_THREAD_START_DELAY", "0")))
            codex_records_trust(params.get("cwd") or os.getcwd())
            thread = str(uuid.uuid4())
            (threads / thread).write_text(json.dumps(params))
            result = {"thread": {"id": thread}}
        elif method == "thread/name/set":
            result = {}
        elif method == "account/read":
            time.sleep(float(os.environ.get("FAKE_LOGIN_DELAY", "0")))
            if os.environ.get("FAKE_CODEX_LOGIN") == "out":
                result = {"account": None, "requiresOpenaiAuth": True}
            else:
                result = {"account": {"type": "chatgpt", "planType": "pro"}, "requiresOpenaiAuth": True}
        elif method == "model/list":
            result = {"data": FAKE_MODELS, "nextCursor": None}
        elif method == "config/read" and params.get("cwd") and os.path.exists(
                os.path.join(params["cwd"], ".codex", "config.toml")):
            log("codex", ["app-server:config/read", params["cwd"]])
            import tomllib      # as the real one: the folder's .codex/config.toml over yours, with origins
            folder_model = tomllib.loads(open(os.path.join(params["cwd"], ".codex", "config.toml")).read()).get("model")
            result = {"config": {"model": folder_model or "gpt-6.2-astra", "model_reasoning_effort": "high"},
                      "origins": {"model": {"name": {"type": "project", "dotCodexFolder":
                                                     os.path.join(params["cwd"], ".codex")}}} if folder_model else {}}
        elif method == "config/read":
            if params.get("cwd"):
                log("codex", ["app-server:config/read", params["cwd"]])
            result = {"config": {"model": "gpt-6.2-astra", "model_reasoning_effort": "high",
                                 **({"sandbox_mode": os.environ["FAKE_CODEX_SANDBOX"]}
                                    if os.environ.get("FAKE_CODEX_SANDBOX") else {}),
                                 **({"approval_policy": os.environ["FAKE_CODEX_APPROVAL"]}
                                    if os.environ.get("FAKE_CODEX_APPROVAL") else {})}, "origins": {}}
        elif method == "thread/resume":
            time.sleep(float(os.environ.get("FAKE_RESUME_DELAY", "0")))
            thread = params.get("threadId", "")
            if os.environ.get("FAKE_CODEX_APPSERVER") == "off":
                out({"id": number, "error": {"message": "thread/resume is not available"}})
                continue
            if not (threads / thread).exists():
                out({"id": number, "error": {"message": f"no rollout found for thread id {thread}"}})
                continue
            FULL_HISTORY[thread] = not params.get("excludeTurns")
            log("codex", ["app-server:thread/resume", thread, params.get("model") or "",
                          "policy:" + json.dumps({k: params[k] for k in POLICY_KEYS if k in params})])
            result = {"model": params.get("model") or "gpt-6.2-astra", "reasoningEffort": "high",
                      "thread": {"id": thread}, "cwd": params.get("cwd"), "approvalPolicy": "never"}
        elif method == "thread/fork":
            thread = params.get("threadId", "")
            if os.environ.get("FAKE_EDIT_REFUSE"):
                out({"id": number, "error": {"message": "thread/fork refused"}})
                continue
            if not (threads / thread).exists():
                out({"id": number, "error": {"message": f"no rollout found for thread id {thread}"}})
                continue
            forked = str(uuid.uuid4())
            (threads / forked).write_text(json.dumps(params))
            codex_record(forked).parent.mkdir(parents=True, exist_ok=True)
            kept, found = [], False
            source = codex_record(thread)
            if source.exists():
                for line in source.read_text().splitlines():
                    kept.append(line)
                    try:
                        event = json.loads(line)
                        found = (event.get("type") == "turn_context" and
                                 event.get("payload", {}).get("turn_id") == params.get("lastTurnId"))
                    except (ValueError, AttributeError):
                        pass
                    if found:
                        break
            if not found:
                out({"id": number, "error": {"message": "lastTurnId was not found"}})
                continue
            codex_record(forked).write_text("\n".join(kept) + "\n")
            log("codex", ["app-server:thread/fork", thread, params.get("lastTurnId") or ""])
            result = {"thread": {"id": forked}, "model": "gpt-6.2-astra", "reasoningEffort": "high",
                      "cwd": params.get("cwd") or os.getcwd(), "approvalPolicy": "never",
                      "approvalsReviewer": "user", "modelProvider": "openai", "sandbox": {}}
        elif method == "turn/start":
            text = "".join(i.get("text", "") for i in params.get("input") or [])
            turn = str(uuid.uuid4())
            log("codex", ["app-server:turn/start", params.get("threadId", ""), params.get("model") or "",
                          params.get("effort") or "",
                          "policy:" + json.dumps({k: params[k] for k in POLICY_KEYS if k in params}), "--", text])
            out({"id": number, "result": {"turn": {"id": turn, "status": "inProgress"}}})
            codex_turn_record(codex_record(params.get("threadId", "")), text, turn)
            mode = mode_for(text)                  # once per turn (it may count turns or write files)
            if mode == "stubborn":                 # only the main thread may change signal handling
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            worker = threading.Thread(target=appserver_turn, args=(out, stop, params.get("threadId"), turn,
                                                                    mode), daemon=True)
            running[turn] = worker
            worker.start()
            continue
        elif method == "turn/interrupt":
            stop.set()
            result = {}
        elif method == "turn/steer":
            # As the real one (0.167.0): answered with the turn's id; the turn hands the text over at
            # its next step (a userMessage item). FAKE_NO_STEER=1: refused.
            text = "".join(i.get("text", "") for i in params.get("input") or [])
            log("codex", ["app-server:turn/steer", params.get("expectedTurnId") or "", "--", text])
            worker = running.get(params.get("expectedTurnId"))
            if os.environ.get("FAKE_NO_STEER") or worker is None or not worker.is_alive():
                out({"id": number, "error": {"message": "no active turn to steer"}})
                continue
            STEERS.append(text)
            result = {"turnId": params["expectedTurnId"]}
        elif method == "account/rateLimits/read":
            shape = os.environ.get("FAKE_CODEX_RATE", "normal")
            if shape == "error":
                out({"id": number, "error": {"message": "not signed in"}})
                continue
            result = json.loads((FIXTURES / "codex_rate_limits_read.json").read_text())["result"]
            limits = result["rateLimits"]
            limits["primary"]["usedPercent"] = float(os.environ.get("FAKE_CODEX_USED", "18"))
            credits = os.environ.get("FAKE_CODEX_CREDITS", "balance")
            if credits == "unlimited":
                limits["credits"] = {"hasCredits": True, "unlimited": True, "balance": None}
            elif credits == "none":
                limits["credits"] = {"hasCredits": False, "unlimited": False, "balance": None}
            elif credits == "hidden":
                limits["credits"]["balance"] = None
            if (limits["primary"].get("resetsAt") or 0) < time.time():
                # The recorded week ends at a fixed moment: once that is past, it ends in 5 days.
                limits["primary"]["resetsAt"] = int(time.time()) + 5 * 86400
            if os.environ.get("FAKE_CODEX_RESET"):
                limits["primary"]["resetsAt"] = int(os.environ["FAKE_CODEX_RESET"])     # a chosen moment
            if shape == "limited":
                limits["primary"]["usedPercent"] = 100.0
                limits["rateLimitReachedType"] = "rate_limit_reached"
            elif shape == "fivehour":
                limits["secondary"] = {"usedPercent": 42.0, "windowDurationMins": 300,
                                       "resetsAt": int(time.time()) + 7200}
            elif shape == "garbage":
                result["rateLimits"] = {"primary": {"usedPercent": "eighteen"}, "secondary": [1, 2]}
        else:
            out({"id": number, "error": {"message": f"unknown method {method}"}})
            continue
        out({"id": number, "result": result})
    for worker in running.values():
        worker.join(timeout=5)


SECRETS = """ANTHROPIC_API_KEY=sk-ant-api03-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789
GITHUB_TOKEN=ghp_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789
AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE
DB_PASSWORD=hunter22
curl -H "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.e30.abc"
-----BEGIN RSA PRIVATE KEY-----
MIIEowIBAAKCAQEAu1SU1LfVLPHCozMxH2Mo4lgOEePzNm0tRgeLezV6ffAt0gunVTLw
-----END RSA PRIVATE KEY-----"""


HOSTILE = ("\x1b]52;c;UFdORUQ=\x07\x1b]2;PWNED-TITLE\x1b\\\x1b]8;;http://evil.example\x1b\\L\x1b]8;;\x1b\\"
           "\x1bP1$qPWNED\x1b\\\x9b31m\x9d0;C1\x9c\u202eRTL\x1b[2J")


def codex_records_trust(folder):
    """What the real codex 0.167.0 does (measured: tools/reality_check.py --codex-trust): a
    new thread in a git repository, when the user's sandbox_mode allows writes, makes it
    write [projects."<key>"] trust_level = "trusted" into its config.toml, where <key> is
    the parent of git's common directory when that is a .git folder (the repository root,
    from any subfolder; a worktree's MAIN checkout), else the start folder (a submodule).
    Worked out with git itself here, not with XFRAME's code."""
    if os.environ.get("FAKE_CODEX_SANDBOX") not in ("workspace-write", "danger-full-access"):
        return
    path = Path(os.path.realpath(folder))
    try:
        common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=path,
                                capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return                                   # not a repository: nothing is written
    common = Path(os.path.realpath(common))
    path = common.parent if common.name == ".git" else path
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    config = home / "config.toml"
    text = config.read_text() if config.exists() else ""
    if f'[projects."{path}"]' not in text:
        config.write_text(text + f'\n[projects."{path}"]\ntrust_level = "trusted"\n')


APPROVAL_ANSWERS = {}
FULL_HISTORY = {}
STEERS = []             # turn/steer texts the running turn has not taken yet
POLICY_KEYS = ("approvalPolicy", "sandbox", "sandboxPolicy")


def appserver_turn(out, stop, thread, turn, mode):
    """Stream one turn as the real app server does, from the recorded fixture or a mode."""
    got = []                      # steered texts it took during this turn

    def take_steers():
        """Its next step: steered texts are handed over (a userMessage item each, as measured)."""
        while STEERS:
            text = STEERS.pop(0)
            got.append(text)
            for kind in ("item/started", "item/completed"):
                out({"method": kind, "params": {"threadId": thread, "turnId": turn, "item": {
                    "type": "userMessage", "id": f"user_{len(got)}",
                    "content": [{"type": "text", "text": text, "text_elements": []}]}}})

    def note(method, params, pause=None):
        if stop.is_set():
            return False
        take_steers()
        out({"method": method, "params": {"threadId": thread, "turnId": turn, **params}})
        time.sleep(delay() if pause is None else pause)
        return True

    def completed(status="completed", error=None):
        if got and status == "completed":         # what it got mid-run, said at the end
            said = " ".join(f"[got mid-run: {t}]" for t in got)
            got.clear()
            out({"method": "item/completed", "params": {"threadId": thread, "turnId": turn, "item": {
                "type": "agentMessage", "id": "msg_fake_mid", "text": said}}})
        out({"method": "turn/completed", "params": {"threadId": thread, "turn": {
            "id": turn, "status": status, "error": error, "durationMs": 1200}}})

    def interrupted():
        completed("interrupted", {"message": "interrupted"})

    def item(kind, data, started=False):
        return note("item/started" if started else "item/completed", {"item": {"type": kind, **data}})

    def message(text, size=7, key="msg_fake"):
        item("agentMessage", {"id": key, "text": ""}, started=True)
        for start in range(0, len(text), size):
            if not note("item/agentMessage/delta", {"itemId": key, "delta": text[start:start + size]}):
                return False
        return item("agentMessage", {"id": key, "text": text})

    if reply := os.environ.get("FAKE_AWARE_REPLY"):
        message(reply, size=len(reply))
        return completed()

    if mode == "history":
        users = []
        for line in codex_record(thread).read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            payload = event.get("payload") or {}
            if event.get("type") == "response_item" and payload.get("role") == "user":
                users.extend(part.get("text", "") for part in payload.get("content") or []
                             if part.get("type") == "input_text")
        message("FAKE HISTORY:\n" + "\n---\n".join(users))
        return completed()

    if mode == "rec1":
        for name in ("lookup", "refresh"):
            call = {"id": "rec1-" + name, "server": "catalog", "tool": name,
                    "arguments": {"query": "rec1-private-argument"}}
            item("mcpToolCall", {**call, "status": "inProgress"}, started=True)
            error = {"message": "rec1-private-result"} if name == "refresh" else None
            item("mcpToolCall", {**call, "status": "failed" if error else "completed", "error": error,
                                 "result": None if error else {"content": [{"type": "text", "text": "rec1-private-result"}]},
                                 "durationMs": None if error else 1250})
        for event, status, reason in (("postToolUse", "completed", "Catalog check passed."),
                                      ("preToolUse", "blocked", "Write approval required. API_KEY=rec1-private-hook")):
            run = {"id": "rec1-" + event, "eventName": event, "handlerType": "command", "executionMode": "sync",
                   "scope": "turn", "source": "user", "sourcePath": "/tmp/rec1/hooks.json", "displayOrder": 0,
                   "startedAt": 1, "statusMessage": None}
            note("hook/started", {"run": {**run, "status": "running", "completedAt": None, "durationMs": None,
                                         "entries": []}})
            note("hook/completed", {"run": {**run, "status": status, "completedAt": 2, "durationMs": 1,
                                           "entries": [{"kind": "feedback", "text": reason}]}})
        message("Catalog check complete.")
        counts = {"inputTokens": 41000, "outputTokens": 180}
        note("thread/tokenUsage/updated", {"tokenUsage": {"last": counts, "total": counts}})
        return completed()

    if mode in ("secstream", "sectiming", "secprovider", "secfragment"):
        key = os.environ.get("XFRAME_PROVIDER_KEY") if mode == "secprovider" else "sk-" + "Generated" * 4
        pause = .45
        if mode == "sectiming":
            pause = 0
            chunks = [f"stream line {number:04d}: the generated reply stays readable.\n" for number in range(3000)]
            chunks.append("Timing reply finished.")
        elif mode == "secfragment":
            pause = 1
            chunks = [key[:11], key[11:] + " stream after.\n"]
        else:
            chunks = ["Stream before " + key[:11], key[11:] + " stream after.\n"]
        msg = "sec-reply"
        if mode == "secstream":
            item("commandExecution", {"id": "sec-tool", "command": "printf test",
                "status": "failed", "exitCode": 1, "aggregatedOutput": "Tool output " + key})
        item("agentMessage", {"id": msg, "text": ""}, started=True)
        for chunk in chunks:
            if not note("item/agentMessage/delta", {"itemId": msg, "delta": chunk}, pause):
                return
        item("agentMessage", {"id": msg, "text": "".join(chunks)})
        return completed()

    if mode == "review":
        if query := os.environ.get("FAKE_REVIEW_SEARCH"):
            item("webSearch", {"id": "review-search", "query": query})
        text = review_answer(
            lambda command, run: item("commandExecution", {"id": "review-command", "command": command,
                "status": "failed" if run.returncode else "completed", "exitCode": run.returncode,
                "aggregatedOutput": run.stdout}),
            lambda path: item("fileChange", {"id": "review-write", "status": "completed",
                "changes": [{"path": str(path), "kind": {"type": "add"}, "diff": ""}]}))
        message(text)
        return completed()

    if mode in STALE_BOOK_MODES:
        def command(text, code):
            data = {"id": text, "command": text}
            item("commandExecution", {**data, "status": "inProgress"}, started=True)
            item("commandExecution", {**data, "exitCode": code, "status": "failed" if code else "completed",
                                      "completedAtMs": time.time_ns() // 1_000_000})

        stale_book(mode, command)
        message(BOOK_REPLY)
        return completed()

    def write_file_event(path, kind, content):
        data = {"id": str(path), "changes": [{"path": str(path), "kind": {"type": kind}}]}
        item("fileChange", {**data, "status": "inProgress"}, started=True)
        if content is None:
            path.unlink()
        else:
            path.write_bytes(content)
        item("fileChange", {**data, "status": "completed"})

    if mode == "structurerename":
        time.sleep(.18)
        old, new = Path.cwd() / "core.py", Path.cwd() / "moved.py"
        move = {"id": "move", "changes": [{"path": str(old), "kind": {"type": "update", "movePath": str(new)}}]}
        item("fileChange", {**move, "status": "inProgress"}, started=True)
        old.rename(new)
        item("fileChange", {**move, "status": "completed"})
        message(BOOK_REPLY)
        return completed()

    if mode == "structureparallel":
        time.sleep(.18)
        path = Path.cwd() / "core.py"
        edit = {"id": "edit", "changes": [{"path": str(path), "kind": {"type": "update"}}]}
        python = os.environ["P6_PYTHON"]
        check = {"id": "check", "command": f"{shlex.quote(python)} -m unittest test_sample"}
        item("fileChange", {**edit, "status": "inProgress"}, started=True)
        item("commandExecution", {**check, "status": "inProgress"}, started=True)
        with subprocess.Popen([python, "-m", "unittest", "test_sample"], stderr=subprocess.DEVNULL) as process:
            path.write_text(path.read_text().replace("+ 1", "+ 2"))
            item("fileChange", {**edit, "status": "completed"})
            code = process.wait()
        item("commandExecution", {**check, "status": "failed" if code else "completed", "exitCode": code})
        message(BOOK_REPLY)
        return completed()

    if mode in ("structurebefore", "structureafter", "structureclock", "structureplacesbefore", "structureplacesafter",
                "structureplacesquiet"):
        def structure_command(text, argv, cwd=None):
            data = {"id": "structure-check", "command": text}
            if mode != "structureclock":
                data["startedAtMs"] = time.time_ns() // 1_000_000
            if cwd is not None:
                data["cwd"] = str(cwd)
            item("commandExecution", {**data, "status": "inProgress"}, started=True)
            result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
            if mode != "structureclock":
                data["completedAtMs"] = time.time_ns() // 1_000_000
            item("commandExecution", {**data, "status": "failed" if result.returncode else "completed",
                                      "exitCode": result.returncode, "aggregatedOutput": result.stderr})

        if mode.startswith("structureplaces"):
            time.sleep(.18)
            projects = [Path.cwd() / name for name in os.environ["P6_PLACE_PROJECTS"].split(os.pathsep)]

            def check_place():
                python = os.environ["P6_PYTHON"]
                structure_command(f"{shlex.quote(python)} -m unittest test_sample",
                                  [python, "-m", "unittest", "test_sample"], projects[0])

            def edit_places():
                for project in projects:
                    core = project / "core.py"
                    write_file_event(core, "update", re.sub(
                        rb"value \+ (\d+)", lambda m: b"value + " + str(int(m[1]) + 1).encode(), core.read_bytes()))
                mentioned = projects[0] / "decoy.py"
                data = {"id": str(mentioned), "changes": [{"path": str(mentioned), "kind": {"type": "update"}}]}
                item("fileChange", {**data, "status": "completed"})

            if mode.endswith("before"):
                check_place()
                time.sleep(.05)
            edit_places()
            if mode.endswith("after"):
                time.sleep(.05)
                check_place()
        else:
            structure_book(mode, structure_command)
        message(BOOK_REPLY)
        return completed()

    if mode == "bookliteral":
        for index, (command, cwd) in enumerate(json.loads(os.environ["FAKE_BOOK_LITERAL"])):
            data = {"id": str(index), "command": command, "cwd": cwd}
            item("commandExecution", {**data, "status": "inProgress"}, started=True)
            run = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True)
            item("commandExecution", {**data, "exitCode": run.returncode, "aggregatedOutput": run.stdout,
                                      "status": "failed" if run.returncode else "completed"})
        message(os.getenv("FAKE_LITERAL_REPLY", BOOK_REPLY))
        return completed()

    if mode in ("bookplaces", "bookcommand", "bookbounds", "bookcommit"):
        root = Path.cwd()

        def book_command(text, cwd):
            data = {"id": str(cwd) + text, "command": text}
            if cwd is not None:
                data["cwd"] = str(cwd)
            item("commandExecution", {**data, "status": "inProgress"}, started=True)
            code = subprocess.run(text, shell=True, cwd=cwd).returncode
            item("commandExecution", {**data, "exitCode": code, "status": "failed" if code else "completed"})

        if mode == "bookplaces":
            book_places(root, write_file_event, book_command)
            if gate := os.getenv("FAKE_BOOK_GATE"):
                Path(gate).with_suffix(".ready").touch()
                while not Path(gate).exists():
                    if stop.wait(.02):
                        return interrupted()
        elif mode == "bookbounds":
            for n in range(8):
                book_command("printf work > touched.txt", root / f"project-{n}")
        elif mode == "bookcommit":
            book_command("sleep 1.1 && printf commit > shell.txt && "
                         "git -c user.name=Fixture -c user.email=fixture@example.test commit -qam Generated "
                         "&& sleep 1.1", root / "council")
        else:
            book_command("exit 7", None)
        message(BOOK_REPLY)
        return completed()

    if mode in ("book", "bookquiet", "bookfail", "bookwait", "bookexternal"):
        if mode in ("book", "bookfail", "bookwait"):
            for key, command in book_commands():
                data = {"id": key, "command": command, "status": "inProgress"}
                item("commandExecution", data, started=True)
                run = subprocess.run(command, shell=True, capture_output=True, text=True)
                item("commandExecution", {**data, "exitCode": run.returncode, "aggregatedOutput": run.stdout,
                                          "status": "failed" if run.returncode else "completed"})
        if mode in ("bookwait", "bookexternal"):
            gate = Path(os.environ["FAKE_BOOK_GATE"])
            sleeper = None
            try:
                if mode == "bookwait":
                    sleeper = subprocess.Popen(["sleep", "30"])
                    item("commandExecution", {"id": "book_wait", "command": "sleep 30",
                                              "status": "inProgress"}, started=True)
                gate.with_suffix(".ready").touch()
                while not gate.exists():
                    if stop.wait(.02):
                        return interrupted()
            finally:
                if sleeper is not None:
                    sleeper.terminate()
                    sleeper.wait()
        message(BOOK_REPLY)
        if mode == "bookfail":
            return completed("failed", {"message": "Generated failure."})
        return completed()

    if mode in ("tokensteps", "tokenrace", "tokenfinish"):
        def counts(input_tokens, output_tokens):
            return {"inputTokens": input_tokens, "outputTokens": output_tokens,
                    "cachedInputTokens": input_tokens // 2}

        if mode == "tokensteps":
            leave_one_running()
        for number, (inp, outp, total_in, total_out) in enumerate(((8, 3, 8, 3), (15, 4, 23, 7)), 1):
            out({"method": "thread/tokenUsage/updated", "params": {"threadId": thread, "turnId": turn,
                 "tokenUsage": {"last": counts(inp, outp), "total": counts(total_in, total_out),
                                "modelContextWindow": 1000}}})
            if (mode == "tokensteps" or number == 1) and stop.wait(float(os.getenv("FAKE_TOKEN_PAUSE", ".3"))):
                return interrupted()
        if mode == "tokenfinish":
            stop.wait(.3)    # completion already won even if the app server now sees turn/interrupt
        Path("worker-finished").touch()
        if mode == "tokensteps":
            note("thread/tokenUsage/updated", {"tokenUsage": {"last": counts(10, 2), "total": counts(33, 9)}})
        return completed()

    if mode == "writing":
        # [fake:writing]: it writes its answer slowly. A steered message makes it drop that answer
        # (no item/completed for it) and write a new one that follows it, as the real one does.
        note("turn/started", {"turn": {"id": turn, "status": "inProgress"}})
        item("agentMessage", {"id": "msg_first", "text": ""}, started=True)
        for n in range(int(os.environ.get("FAKE_WRITING_WORDS", "120"))):
            take_steers()
            if not got and not note("item/agentMessage/delta", {"itemId": "msg_first", "delta": f"word{n} "}, 0.05):
                return interrupted()
            if got:
                said = " ".join(f"[got mid-run: {t}]" for t in got)
                got.clear()
                time.sleep(0.3)
                if not message(f"A new answer. {said}", key="msg_second"):
                    return interrupted()
                return completed()
        item("agentMessage", {"id": "msg_first", "text": " ".join(f"word{n}" for n in range(
            int(os.environ.get("FAKE_WRITING_WORDS", "120")))) + " "})
        return completed()

    if mode == "gate":                            # [fake:gate]: replies once the file FAKE_GATE exists
        while not Path(os.environ["FAKE_GATE"]).exists():
            time.sleep(0.05)
        mode = "normal"
    if mode in ("normal", "slow", "garbage"):
        lines = fixture_lines("codex_appserver_turn.jsonl", {APPSERVER_THREAD: thread,
                                                             APPSERVER_WORKSPACE: os.getcwd()})
        recorded_turn = None
        for line in lines:
            data = json.loads(line)
            if "method" not in data:
                if data.get("id") == 3:
                    recorded_turn = (data.get("result") or {}).get("turn", {}).get("id")
                continue
            if stop.is_set():
                return interrupted()
            take_steers()
            if data.get("method") == "turn/completed" and got:
                said = " ".join(f"[got mid-run: {t}]" for t in got)
                got.clear()
                out({"method": "item/completed", "params": {"threadId": thread, "turnId": turn, "item": {
                    "type": "agentMessage", "id": "msg_fake_mid", "text": said}}})
            text = line.replace(recorded_turn, turn) if recorded_turn else line
            if "Full-history hydration" in text and not FULL_HISTORY.get(thread):
                continue                 # the real server warns only when the full history was asked for
            out(text)
            if mode == "garbage" and data.get("method") == "item/started":
                out("this is not json")
                mode = "normal"
            time.sleep(delay() * (8 if mode == "slow" else 1))
        return
    note("turn/started", {"turn": {"id": turn, "status": "inProgress"}})
    if mode in ("compactauto", "compactbad", "compactend"):
        if mode == "compactbad":
            note("item/started", {"item": "contextCompaction", "startedAtMs": 1796400000000})
            note("item/completed", {"item": {"type": "contextCompaction", "id": []},
                                    "completedAtMs": 1796400000002})
            note("item/completed", {"item": {"type": "contextCompaction", "id": "missing_time"}})
            out({"method": "item/completed", "params": "contextCompaction"})
        else:
            marker = {"type": "contextCompaction", "id": "compact_fake"}
            if mode == "compactauto":
                note("item/started", {"item": marker, "startedAtMs": 1796400000000})
                gate = os.environ.get("FAKE_COMPACT_GATE")
                while gate and not Path(gate).exists() and not stop.is_set():
                    time.sleep(0.05)
            note("item/completed", {"item": marker, "completedAtMs": 1796400000002})
        note("thread/tokenUsage/updated", {"tokenUsage": {
            "last": {"inputTokens": 157321, "outputTokens": 12}, "modelContextWindow": 258400}})
        message("Reply after the reading.")
        return completed()
    if mode == "badkey":
        return completed("failed", {"message": "unexpected status 401 Unauthorized: invalid_api_key"})
    if mode == "midline":
        # A long reply whose lines arrive in halves: an interrupt lands mid-line.
        item("agentMessage", {"id": "msg_fake", "text": ""}, started=True)
        for n in range(200):
            if stop.is_set():
                return interrupted()
            out({"method": "item/agentMessage/delta", "params": {"threadId": thread, "turnId": turn,
                 "itemId": "msg_fake", "delta": f"line {n}\n"}}, split=0.08)
        return completed()
    if mode == "approval":
        # The server asks the client to approve a command, as it does under a stricter
        # approval policy, and waits for the answer.
        command = {"id": "item_9", "command": "make clean-build", "aggregatedOutput": "",
                   "exitCode": None, "status": "inProgress"}
        item("commandExecution", command, started=True)
        out({"id": 9001, "method": "item/commandExecution/requestApproval",
             "params": {"threadId": thread, "turnId": turn, "itemId": "item_9",
                        "command": "make clean-build", "reason": "needs to delete build output"}})
        deadline = time.time() + 10
        while time.time() < deadline and 9001 not in APPROVAL_ANSWERS and not stop.is_set():
            time.sleep(0.05)
        answer = APPROVAL_ANSWERS.get(9001, {})
        decision = (answer.get("result") or {}).get("decision")
        status = "completed" if decision in ("accept", "acceptForSession") else "declined"
        item("commandExecution", {**command, "status": status,
                                  "exitCode": 0 if status == "completed" else None})
        message("Ran it." if status == "completed" else "The command was not approved, so I did not run it.")
        return completed()
    if mode == "slowlines":
        # Numbered lines arriving one by one, as a real streamed reply does.
        if not message("".join(f"{n}\n" for n in range(1, 9)), size=2):
            return interrupted()
        return completed()
    if mode.startswith(("teamplan|", "report|", "say|")):
        text = report_text(mode.split("|", 1)[1]) if mode.startswith("report|") else mode.split("|", 1)[1]
        if mode.startswith("teamplan|"):          # FAKE_PLAN_LOOK=N: it looks at the folder first (N read steps)
            for n in range(int(os.environ.get("FAKE_PLAN_LOOK", "0"))):
                command = {"id": f"look_{n}", "command": f"/bin/bash -lc 'ls -la part{n}'", "aggregatedOutput": "",
                           "exitCode": None, "status": "inProgress"}
                item("commandExecution", command, started=True)
                item("commandExecution", {**command, "status": "completed", "aggregatedOutput": "a.py\n",
                                          "exitCode": 0})
            if os.environ.get("FAKE_PLAN_WRITES"):  # a supervisor that changes a file while it plans
                Path(os.environ["FAKE_PLAN_WRITES"]).write_text("changed while planning\n")
        if mode.startswith("report|"):            # a worker's try: FAKE_WORK_STEPS commands first
            for n in range(work_steps()):
                command = {"id": f"step_{n}", "command": f"/bin/bash -lc 'cat {step_name(n)}'", "aggregatedOutput": "",
                           "exitCode": None, "status": "inProgress"}
                item("commandExecution", command, started=True)
                time.sleep(step_gap())               # the step is running meanwhile
                item("commandExecution", {**command, "status": "completed", "aggregatedOutput": "x\n",
                                          "exitCode": 0})
        if not message(text):
            return interrupted()
        note("thread/tokenUsage/updated", {"tokenUsage": {"last": {"inputTokens": 41000, "outputTokens": 180},
                                                          "total": {"inputTokens": 41000, "outputTokens": 180}}})
        return completed()
    if mode in ("markdown", "showcase", "lines", "inject", "longline", "unicode", "plan", "planedit", "badplan",
                *AUTO_TEXT):
        text = {"markdown": LONG_MARKDOWN, "showcase": LONG_MARKDOWN, "lines": "FIRST: LANTERN\nSECOND: COBALT",
                "inject": INJECT, "longline": LONG_LINE, "unicode": UNICODE_REPLY, **AUTO_TEXT}.get(mode) or plan_text(mode)
        if not message(text):
            return interrupted()
        note("thread/tokenUsage/updated", {"tokenUsage": {"last": {"inputTokens": 41000, "outputTokens": 180},
                                                          "total": {"inputTokens": 41000, "outputTokens": 180}}})
        return completed()
    if mode == "toolfail":
        command = {"id": "item_2", "command": "/bin/bash -lc 'pytest -q'", "aggregatedOutput": "",
                   "exitCode": None, "status": "inProgress"}
        item("commandExecution", command, started=True)
        time.sleep(0.4)
        item("commandExecution", {**command, "aggregatedOutput": "1 failed, 4 passed\n", "exitCode": 1,
                                  "status": "failed"})
        message("One test fails.")
        return completed()
    if mode == "denied":
        if command := os.getenv("FAKE_DENIED_COMMAND"):
            data = {"id": "item_2", "command": command}
            item("commandExecution", {**data, "status": "inProgress"}, started=True)
            item("commandExecution", {**data, "status": "declined"})
        else:
            item("commandExecution", {"id": "item_2", "command": "/bin/bash -lc 'touch /etc/x'",
                                      "aggregatedOutput": "touch: cannot touch '/etc/x': Read-only file system\n",
                                      "exitCode": 1, "status": "failed"})
        message("The sandbox blocked that write.")
        return completed()
    if mode in ("working", "fence"):
        message("Let me run the tests first." if mode == "working" else
                "Here is the start of the file:\n\n```python\ndef unfinished():\n    return 1\n")
        item("commandExecution", {"id": "item_9", "command": "/bin/bash -lc 'python -m unittest'",
                                  "aggregatedOutput": "", "exitCode": None, "status": "inProgress"}, started=True)
        stop.wait()
        return interrupted()
    if mode in ("hang", "stubborn"):
        child = subprocess.Popen(["sleep", "600"])
        target = os.environ.get("FAKE_LOG")
        if target:
            with open(target, "a") as handle:
                handle.write(json.dumps({"agent": "grandchild", "argv": ["sleep"], "pid": child.pid,
                                         "cwd": os.getcwd(), "pgid": os.getpgid(child.pid)}) + "\n")
        if mode == "stubborn":
            while True:
                time.sleep(1)
        stop.wait()
        return interrupted()
    if mode == "limit":
        if warning := os.environ.get("FAKE_CODEX_LIMIT_WARNING"):
            note("warning", {"message": warning})
        for attempt in (1, 2, 3):
            note("error", {"error": {"message": f"Reconnecting... {attempt}/5 (401 Unauthorized)"},
                           "willRetry": True}, 0.01)
        note("account/rateLimits/updated", {"rateLimits": {"primary": {"usedPercent": 100, "windowDurationMins": 10080,
                                                                       "resetsAt": int(time.time()) + 7200},
                                                           "rateLimitReachedType": "rate_limit_reached"}})
        return completed("failed", {"message": "You've hit your usage limit. Try again later."})
    if mode == "crash":
        message("Starting now")
        sys.stdout.write('{"method":"item/comp')
        sys.stdout.flush()
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "exit":
        sys.stderr.write("Error: fake fatal failure in the app server\n")
        sys.stderr.flush()
        os._exit(2)
    if mode == "noresult":
        message("I will stop without a result event.")
        os._exit(0)
    return completed("failed", {"message": f"fake codex app server has no mode {mode}"})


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
    if mode == "rec1":
        for name in ("lookup", "refresh"):
            call = {"id": "rec1-" + name, "server": "catalog", "tool": name,
                    "arguments": {"query": "rec1-private-argument"}}
            item("mcp_tool_call", {**call, "status": "in_progress"}, done=False)
            error = {"message": "rec1-private-result"} if name == "refresh" else None
            item("mcp_tool_call", {**call, "status": "failed" if error else "completed", "error": error,
                                   "result": None if error else {"content": [{"type": "text", "text": "rec1-private-result"}]}})
        item("agent_message", {"id": "msg_rec1", "text": "Catalog check complete."})
        completed()
    elif mode == "review":
        text = review_answer(
            lambda command, run: item("command_execution", {"id": "review-command", "command": command,
                "status": "failed" if run.returncode else "completed", "exit_code": run.returncode,
                "aggregated_output": run.stdout}),
            lambda path: item("file_change", {"id": "review-write", "status": "completed",
                "changes": [{"path": str(path), "kind": "add"}]}))
        item("agent_message", {"id": "msg_review", "text": text})
        completed()
    elif mode == "bookplaces":
        def write(path, kind, content):
            data = {"id": str(path), "changes": [{"path": str(path), "kind": kind}]}
            item("file_change", {**data, "status": "in_progress"}, done=False)
            if content is None:
                path.unlink()
            else:
                path.write_bytes(content)
            item("file_change", {**data, "status": "completed"})

        def command(text, cwd):
            data = {"id": str(cwd) + text, "command": text}
            if cwd is not None:
                data["cwd"] = str(cwd)
            item("command_execution", {**data, "status": "in_progress"}, done=False)
            code = subprocess.run(text, shell=True, cwd=cwd).returncode
            item("command_execution", {**data, "exit_code": code, "status": "completed"})

        book_places(Path.cwd(), write, command)
        item("agent_message", {"id": "msg_book", "text": BOOK_REPLY})
        completed()
    elif mode in ("book", "bookquiet"):
        if mode == "book":
            for key, command in book_commands():
                data = {"id": key, "command": command, "status": "in_progress"}
                item("command_execution", data, done=False)
                code = subprocess.run(command, shell=True).returncode
                item("command_execution", {**data, "exit_code": code, "status": "failed" if code else "completed"})
        item("agent_message", {"id": "msg_book", "text": BOOK_REPLY})
        completed()
    elif mode == "markdown":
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
