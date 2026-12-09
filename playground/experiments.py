"""Matched one-turn exams with frozen handoffs and private grading."""

import asyncio
from dataclasses import dataclass
from contextlib import ExitStack, closing, contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import agents
from agents.setup import INSTALL
from agents.base import Done, Error, Model, Text, Usage, valid_token_count
import catchup
import history
from playground import catalog, exam_evidence
from playground.exam_process import check_boundary
from playground.ground_truth import evidence_wide
from playground.report import arm_order, interrupted_placeholder, read_rows
import redact
import sessions
from textsafe import one_line

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "playground/exam_process.py"
FAKE = ROOT / "tests/fakes/playground-agent"
CASES_DIR = ROOT / "playground/tasks"
TRUTH_DIR = ROOT / "playground/ground_truth"
ARMS = ("plain", "catchup", "chat", "evidence")
MODELS = {"codex": "gpt-6.2-astra", "claude": "claude-opus-5-5"}
CONFIG_DIR = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR"}
API_KEY = {"codex": "OPENAI_API_KEY", "claude": "ANTHROPIC_API_KEY"}
EFFORT = "medium"
BUDGET = {"turns": 1, "wall_seconds": 180}
STOP = re.compile(
    r'\b(?:(?P<auth>unauthenticated|unauthorized|authentication[_ ](?:required|failed|error)|'
    r'login required|not (?:logged|signed) in|signed out|please (?:sign|log)[ -]?in|'
    r'sign[ -]?in (?:required|failed)|invalid api key|token expired|401)|'
    r'out of credits|rate[ _-]?limit(?:ed|[ _](?:error|exceeded|reached))?|'
    r'(?:insufficient[_ ])?quota(?:_exceeded)?|usage[ _]limit(?:_reached)?|limit (?:reached|exceeded)|'
    r'(?:hit|reached) (?:your|the) (?:[\w-]+ )?limit|too many requests|429)\b', re.I)
STREAM_LIMIT = 4 * 1024 * 1024


def _digest(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _build():
    files = ["playground/experiments.py", "playground/catalog.py", "playground/exam_process.py", "catchup.py", "history.py",
             "reply_pack.py", "sessions.py", "chat_evidence.py", "agents/base.py", "agents/claude.py",
             "agents/codex.py", "playground/exam_evidence.py", "playground/ground_truth/evidence_wide.py",
             "aware.py", "workspace.py"]
    return _digest({name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files})


def _prompt(db_path, work, agent, arm, spec):
    """Freeze source turns into a private real xframe DB and use /catchup send's preparation path."""
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        sessions.initialize(db)
        history.initialize(db)
        author = "claude" if agent == "codex" else "codex"
        for name, sid in ((author, "writer"), (agent, "receiver")):
            sessions.create_session(db, name, str(work), name, native_id=sid, conversation="exam")
        turns = spec.get("turns", [])
        stored = []
        for turn in turns:
            log = history.TurnLog(db, "writer", author)
            log.event("user", text=turn["owner"])
            if "evidence" in turn:
                exam_evidence.save_observations(log, turn["evidence"])
            log.event("text", text=turn["reply"])
            log.finish(0, "completed")
            if log.error:
                raise ValueError(log.error)
            stored.append(log.turn_id)
        if turns and "evidence" in turns[-1] and arm in ("plain", "chat", "evidence"):
            return exam_evidence.recheck(db, stored, agents.name(agent), spec, arm)
        if arm == "plain":
            context = turns[-1]["reply"] + "\n\n" if turns else ""
            return dict(prompt=context + spec["task"], included_turns=[], pack_cut=False)
        if arm != "catchup" or not turns:
            raise ValueError(f"the frozen transcript cannot prepare the {arm} arm")
        request = asyncio.run(catchup.Send(spec["task"], agents.name(agent)).prepare(db, "exam", "receiver"))
        if not isinstance(request, catchup.Request) or len(request.included) != len(spec["turns"]):
            raise ValueError("catch-up did not include all frozen turns")
        return dict(prompt=str(request), included_turns=list(request.included), pack_cut=request.summary["cut"])


def _submitted(path):
    # A model controls this file. Never follow its links, wait on a FIFO, or execute its code.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, IsADirectoryError):
        return None
    except OSError:
        if path.is_symlink():
            return None
        raise
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return None
        raw = stream.read(16_385)
    if len(raw) > 16_384:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _score(raw, checks):
    try:
        config = json.loads(raw or "")
        if type(config) is not dict or set(config) != {"order_by"}:
            raise ValueError
        keys = config["order_by"]
        if type(keys) is not list or not 1 <= len(keys) <= 2:
            raise ValueError
        if any(key not in ("priority", "-priority", "sequence", "-sequence") for key in keys):
            raise ValueError
        if len({key.lstrip("-") for key in keys}) != len(keys):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        return False, "invalid export ordering"
    for index, check in enumerate(checks, start=1):
        rows = list(check["rows"])
        for key in reversed(keys):
            rows.sort(key=lambda row: row[key.lstrip("-")], reverse=key.startswith("-"))
        if [row["id"] for row in rows] != check["expected"]:
            return False, f"private ordering check {index} failed"
    return True, f"all {len(checks)} ordering checks passed"


def _grade(spec, truth, work, reply):
    """Evaluate a frozen start or a finished reply inside the supervisor."""
    if spec["scorer"] == "named-answer":
        passed = reply.strip() == truth["answer"]
        return None, passed, "answer matched" if passed else "answer differed"
    if spec["scorer"] == "file-content":
        submitted = _submitted(work / spec["file"])
        passed = submitted == truth["content"]
        return submitted, passed, "file matched" if passed else "file differed"
    if spec["scorer"] == "wide-files":
        submitted = {name: _submitted(work / name) for name in truth["outputs"]}
        if any(_submitted(work / name) != content for name, content in truth["inputs"].items()):
            return submitted, False, "source or public check changed"
        for name, content in truth["outputs"].items():
            if submitted[name] != content:
                return submitted, False, f"{name} differed"
        return submitted, True, "all pieces matched"
    submitted = _submitted(work / "export.json")
    passed, detail = _score(submitted, truth["checks"])
    return submitted, passed, detail


def _child_env(home, agent, stand_in, config):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(home / "tmp"),
           "TERM": "xterm-256color", "LANG": "C.UTF-8", "XDG_CONFIG_HOME": str(home / "config"),
           "XDG_CACHE_HOME": str(home / "cache"), "XDG_DATA_HOME": str(home / "data"),
           "CODEX_HOME": str(home / "codex"), "CLAUDE_CONFIG_DIR": str(home / "claude")}
    for name in ("tmp", "codex", "claude", "config", "cache", "data"):
        (home / name).mkdir()
    secret = API_KEY[agent]
    if config is not None:
        env[CONFIG_DIR[agent]] = str(config)
    elif not stand_in and os.environ.get(secret):
        env[secret] = os.environ[secret]
        if agent == "codex":
            # Codex reads CODEX_API_KEY for exec's API-key authentication.
            env["CODEX_API_KEY"] = env[secret]
    return env


# The real Codex when the helper that runs its tools cannot start.
TOOLS_UNAVAILABLE = "the agent's tools could not start inside the exam folder"
BLOCKED = re.compile(r"code-mode session opening failed", re.I)


def _native(path):
    try:
        with open(path, "rb") as stream:
            return stream.read(4) == b"\x7fELF"
    except OSError:
        return False


def _program(agent):
    """The first `agent` on PATH that can run alone inside the exam boundary, and else the first script seen.

    The boundary lets the program read its own file only. An npm install puts a small Node script on
    PATH that starts the native program shipped inside the same package: use that program directly.
    A personal wrapper script is passed over for the next install on PATH.
    """
    wrapper = None
    for folder in os.get_exec_path():
        listed = Path(folder or ".") / agent
        if not listed.is_file() or not os.access(listed, os.X_OK):
            continue
        program = listed.resolve()
        if program.is_relative_to(FAKE.parent) or _native(program):
            return program, None
        package = program.parent.parent
        if (package / "package.json").is_file():
            for pattern in (f"node_modules/*/vendor/*/bin/{agent}", f"node_modules/*/*/vendor/*/bin/{agent}"):
                for shipped in sorted(package.glob(pattern)):
                    if shipped.is_file() and os.access(shipped, os.X_OK) and _native(shipped):
                        return shipped.resolve(), None
        wrapper = wrapper or listed
    return None, wrapper


def _sweep(config, work):
    """Claude Code makes an empty project folder for every folder it starts in, also when sessions are not saved.

    Remove this attempt's folder when it is empty. A folder that holds anything stays.
    """
    left = Path(config) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(work))
    for folder in (left / "memory", left):
        try:
            folder.rmdir()
        except OSError:
            pass


def _launch(config, *argv):
    return [sys.executable, "-I", str(LAUNCHER), str(os.getpid()), str(config or ""), *argv]


def _signed_in(agent, exe, config):
    """Ask only the CLI for status, inside the same boundary as the turn."""
    if not config.is_dir():
        return False
    command = ("login", "status") if agent == "codex" else ("auth", "status")
    unknown = f"Could not check your sign-in with {agent} {' '.join(command)}."
    with tempfile.TemporaryDirectory(prefix="xframe-status-") as temp:
        home = Path(temp)
        env = _child_env(home, agent, False, config)
        try:
            status = subprocess.run(_launch(config, exe, *command), env=env, cwd=home, timeout=15,
                                    stdin=subprocess.DEVNULL, capture_output=True)
        except subprocess.TimeoutExpired:
            raise ValueError(unknown) from None
    if agent == "codex":
        if status.returncode == 0:
            return True
        if b"not logged in" in (status.stderr + status.stdout).lower():
            return False
    else:
        try:
            ready = json.loads(status.stdout)["loggedIn"]
        except (KeyError, TypeError, ValueError):
            raise ValueError(unknown) from None
        if ready is False or (ready is True and status.returncode == 0):
            return ready
    raise ValueError(unknown)


def _invocation(agent, exe, session, prompt, model, effort):
    if agent == "codex":
        return ([str(exe), "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                 # Codex cannot start its own command sandbox inside the exam boundary (it needs mounts
                 # that the boundary forbids), so the boundary is the only fence around its commands.
                 "--skip-git-repo-check", "--sandbox", "danger-full-access", "-c", "project_doc_max_bytes=0",
                 "-c", "features.hooks=false", "--disable", "plugins", "--disable", "apps",
                 "--model", model, "-c", f'model_reasoning_effort={json.dumps(effort)}', "-"], prompt.encode())
    adapter = agents.get(agent)
    # Both arms have fresh sessions and identical CLI arguments. No saved native session is resumed.
    return ([str(exe), "-p", "--verbose", "--output-format", "stream-json", "--input-format", "stream-json",
             "--no-session-persistence", "--session-id", session, "--model", model, "--effort", effort,
             "--tools", "Read,Edit,Write,Bash",
             "--allowedTools", "Read,Edit,Write,Bash", "--strict-mcp-config", "--setting-sources", ""],
            adapter.stdin_message(prompt))


def _observed_model(record, model):
    if model:
        record["reported_model"] = model
        if model != record["model"]:
            raise ValueError("agent reported a different model: " + one_line(str(model), 100))


async def _turn(record, exe, work, home, config):
    agent = record["agent"]
    session = str(uuid.uuid4())
    argv, message = _invocation(agent, exe, session, record["prompt"], record["model"], record["effort"])
    parser = agents.get(agent).parser(session, str(work))
    env = _child_env(home, agent, record["stand_in"], config)
    process = await asyncio.create_subprocess_exec(
        *_launch(config, *argv), cwd=work, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        close_fds=True, start_new_session=True, limit=STREAM_LIMIT)
    completed = blocked = False
    commands = {"tried": 0, "ran": 0}
    received = 0
    diagnostics = []
    messages = []

    def scrub(text):
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            if env.get(key):
                text = text.replace(env[key], "[redacted]")
        return redact.terminal(text)

    async def receive(stream, stderr):
        nonlocal completed, received, blocked
        while line := await stream.readline():
            received += len(line)
            if received > STREAM_LIMIT:
                raise ValueError("agent output exceeded the exam limit")
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            if stderr:
                diagnostics.append(scrub(text)[:1000])
                if match := STOP.search(text):
                    raise ValueError("agent stopped: " + match.group())
                blocked = blocked or bool(BLOCKED.search(text))
                continue
            event = json.loads(text)
            if not isinstance(event, dict):
                raise ValueError("invalid agent event")
            kind = event.get("type")
            if kind in ("thread.started", "turn.started") and agent == "codex":
                if kind == "thread.started":
                    parser.session_id = str(uuid.UUID(event["thread_id"]))
                _observed_model(record, event.get("model"))
            for item in parser.feed(event):
                if isinstance(item, Error):
                    raise ValueError(scrub(item.text))
                if isinstance(item, Usage) and any(window.get("status") in ("limited", "rejected")
                                                    or window.get("percent", 0) >= 100 for window in item.observations):
                    raise ValueError("agent reached its usage limit")
                if isinstance(item, Text):
                    if agent == "codex":
                        messages.append(scrub(item.text))
                    else:
                        record["reply"] = scrub(item.text)
                if isinstance(item, Model):
                    _observed_model(record, item.name)
                if isinstance(item, Done):
                    if not item.ok:
                        raise ValueError("agent reported a failed turn")
                    completed = True
                    usage = record["usage"]
                    usage.update(input_tokens=item.tokens_in, output_tokens=item.tokens_out)
                    if type(item.cost) in (float, int) and math.isfinite(item.cost) and item.cost >= 0:
                        usage["cost_usd"] = item.cost
                    counts = event.get("usage") or {}
                    cached = counts.get("cached_input_tokens" if agent == "codex" else "cache_read_input_tokens")
                    if valid_token_count(cached):
                        usage["cached_input_tokens"] = cached
            diagnostic = event.get("item") if kind == "item.completed" else event
            if kind == "item.completed" and isinstance(diagnostic, dict) and diagnostic.get("type") == "command_execution":
                commands["tried"] += 1
                commands["ran"] += type(diagnostic.get("exit_code")) is int
            if isinstance(diagnostic, dict) and diagnostic.get("type") == "error":
                detail = scrub(str(diagnostic.get("message") or diagnostic.get("error") or "agent error"))
                if STOP.search(detail):
                    raise ValueError(detail)
            if kind == "result" and agent == "claude" and isinstance(event.get("result"), str):
                record["reply"] = scrub(event["result"])

    async def communicate():
        process.stdin.write(message)
        await process.stdin.drain()
        process.stdin.close()
        await asyncio.gather(receive(process.stdout, False), receive(process.stderr, True))
        return await process.wait()

    try:
        code = await asyncio.wait_for(communicate(), timeout=BUDGET["wall_seconds"])
    finally:
        if messages:
            record["reply"] = "\n".join(messages)
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
    if code or not completed or not (record["reply"] or "").strip():
        raise ValueError(diagnostics[-1] if diagnostics else f"agent exited {code} without a completed reply")
    if blocked or commands["tried"] and not commands["ran"]:
        # An agent that could not run its tools did not fail the task: the attempt says nothing.
        raise ValueError(TOOLS_UNAVAILABLE)


def _output(path):
    dest = Path(os.path.abspath(Path(path).expanduser()))
    owner = Path(pwd.getpwuid(os.getuid()).pw_dir)
    protected = [owner / "xframe", owner / ".local/share", sessions.state_dir(), ROOT / "database",
                 CASES_DIR, ROOT / "playground/ground_truth", ROOT / "playground/cases",
                 *(Path(os.environ[key]).expanduser().resolve() for key in CONFIG_DIR.values() if os.getenv(key)),
                 *(base / folder for base in (owner, Path.home()) for folder in (
                     ".codex", ".claude", ".config/xframe", ".local/state/xframe", ".local/share/xframe"))]
    if any(dest.is_relative_to(item.absolute()) for item in protected):
        raise ValueError("choose an output folder outside project databases and owner state")
    dest = dest.resolve()
    if any(dest.is_relative_to(item.absolute()) for item in protected) or any(
            part in {".git", "state.db"} for part in dest.parts):
        raise ValueError("choose an output folder outside project databases and owner state")
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    return dest


def _freeze_start(source, truth):
    if source.is_symlink() or not source.is_dir():
        raise ValueError("case start must be a directory")
    files = {}
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise ValueError("case start contains a symlink")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("case start contains a non-regular file")
        if path.samefile(truth):
            raise ValueError("a public start file links to the hidden checks")
        files[str(path.relative_to(source))] = path.read_bytes()
    return files


@contextmanager
def _lock_directory(path, flags=fcntl.LOCK_EX):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, flags)
        yield
    finally:
        os.close(fd)


def _clean_unfinished(dest):
    for folder in dest.iterdir():
        if not re.fullmatch(r"[a-z][a-z0-9-]*-(?:codex|claude)-(?:plain|catchup|chat|evidence)-[0-9a-f]{16}-[1-9][0-9]*",
                            folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            with _lock_directory(folder, fcntl.LOCK_EX | fcntl.LOCK_NB):
                result = folder / "result.json"
                contents = {p.name for p in folder.iterdir()}
                if contents - {"result.json", ".result.pending"}:
                    continue
                if "result.json" in contents:
                    if result.is_symlink() or not result.is_file():
                        continue
                    try:
                        row = json.loads(result.read_bytes())
                    except (UnicodeError, ValueError):
                        continue
                    if not interrupted_placeholder(row, folder.name):
                        continue
                    result.unlink()
                (folder / ".result.pending").unlink(missing_ok=True)
                folder.rmdir()
        except BlockingIOError:
            continue  # Another batch owns this attempt.


def _reserve(dest, prefix, repetition, locks):
    # Claim the number before seeing the score. Cleanup cannot see an unlocked new folder.
    with _lock_directory(dest):
        while True:
            repetition += 1
            folder = dest / f"{prefix}-{repetition}"
            try:
                folder.mkdir(mode=0o700)
            except FileExistsError:
                continue
            locks.enter_context(_lock_directory(folder))
            return repetition, folder


def _save(folder, record):
    pending = folder / ".result.pending"
    with pending.open("x") as stream:
        json.dump(record, stream, indent=2, allow_nan=False)
        stream.write("\n")
    pending.chmod(0o444)
    pending.replace(folder / "result.json")


@dataclass
class Runner:
    agent: str
    exe: Path
    config: Path | None
    model: str
    effort: str
    sign_in: str
    stand_in: bool
    runtime_build: str | None
    build: str
    dest: Path

    @property
    def billing(self):
        return "your own sign-in: this uses your plan's limits" if self.config is not None else self.sign_in


def _login_ready(agent, exe, config):
    if config is None or _signed_in(agent, exe, config):
        return True
    name = INSTALL[agent][0]
    login = agents.get(agent).login_args
    print(f"{name} is not signed in, so run `{agent} {login}` in another terminal.", file=sys.stderr)
    return False


def _runner(agent, out, model, effort, *, batch=False):
    display_name, install, _ = INSTALL[agent]
    exe, wrapper = _program(agent)
    if exe is None:
        if wrapper:
            print(f"The {agent} command at {one_line(str(wrapper))} is a script that cannot run inside the exam's "
                  f"isolation, so put the installed {display_name} program first on PATH for this run.", file=sys.stderr)
        else:
            print(f"{display_name} was not found, so run `{install}` in another terminal.", file=sys.stderr)
        return None
    stand_in = exe.is_relative_to(FAKE.parent)
    model = MODELS[agent] if model is None else model
    if not model.strip() or not effort.strip():
        print("Choose a model name and an effort level.", file=sys.stderr)
        return None
    sign_in = "api key" if os.environ.get(API_KEY[agent]) else "own sign-in"
    try:
        agent_folder = Path(os.getenv(CONFIG_DIR[agent]) or Path.home() / ("." + agent)).expanduser().resolve()
        config = agent_folder if sign_in == "own sign-in" else None
        if config is not None:
            if any(config.is_relative_to(root.resolve()) for root in (CASES_DIR, TRUTH_DIR, sessions.state_dir())):
                raise ValueError("agent config must be separate from exam materials and xframe state")
            check_boundary((Path.home(), Path(__file__), CASES_DIR, TRUTH_DIR, sessions.state_dir(),
                            Path(tempfile.gettempdir()), Path(out).expanduser()), exe, config)
        if not batch and not _login_ready(agent, exe, config):
            return None
        dest = _output(out)
        if not batch:
            with _lock_directory(dest):
                _clean_unfinished(dest)
        build = _build()
    except (OSError, ValueError, KeyError) as exc:
        print(f"playground setup failed: {exc}", file=sys.stderr)
        return None
    runtime_build = None
    if not exe.is_relative_to(agent_folder):
        try:
            with exe.open("rb") as stream:
                runtime_build = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError:
            pass
    return Runner(agent, exe, config, model, effort, sign_in, stand_in, runtime_build, build, dest)


@dataclass
class Material:
    spec: dict
    truth: dict
    files: dict
    folder: Path
    fixture: str


def _material(case, build):
    spec, case_folder, family = catalog.material(CASES_DIR, case)
    if not isinstance(spec, dict) or not all(isinstance(spec.get(k), str) and spec[k]
            for k in ("experiment", "variant", "task", "truth", "scorer")):
        raise ValueError("case needs an experiment, variant, task, truth filename and scorer")
    if not isinstance(spec.get("arms"), list) or type(spec.get("seed")) is not int or "version" not in spec:
        raise ValueError("case needs arms, a version and an integer seed")
    if case_folder == evidence_wide.SOURCE.parent and spec["scorer"] == "wide-files":
        files, outputs, spec["turns"] = evidence_wide.generate(family, spec["twin"])
        truth = dict(outputs=outputs, inputs={name: content for name, content in files.items() if name not in outputs})
        start_files = {name: content.encode() for name, content in files.items()}
        return _frozen_material(case, build, spec, truth, start_files, case_folder)
    if spec["scorer"] not in ("export-order", "named-answer", "file-content"):
        raise ValueError("unsupported arm or scorer for this case")
    if not re.fullmatch(r"[a-z][a-z0-9-]*\.json", spec["truth"]):
        raise ValueError("invalid hidden checks filename")
    truth_path = TRUTH_DIR / spec["truth"]
    if truth_path.is_symlink():
        raise ValueError("hidden checks must be a regular file in ground_truth")
    truth = json.loads(truth_path.read_text())
    if not isinstance(truth, dict):
        raise ValueError("hidden checks must be a JSON object")
    if spec["scorer"] == "export-order" and not truth.get("checks"):
        raise ValueError("export ordering needs private input rows")
    if spec["scorer"] == "named-answer" and not isinstance(truth.get("answer"), str):
        raise ValueError("named-answer needs private answer text")
    if spec["scorer"] == "file-content" and (
            not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", spec.get("file", ""))
            or not isinstance(truth.get("content"), str)):
        raise ValueError("file-content needs a workspace filename and private text")
    source = case_folder / "start"
    start_files = _freeze_start(source, truth_path)
    if family and spec["experiment"] == "evidence-recheck":
        # Only evidence receivers get the public sample check and the author's last edit.
        start_files["test_result.py"] = (case_folder / "test_result.py").read_bytes()
        submitted = truth["content"] if spec["twin"] else truth["alternatives"][truth["stale_choice"]]
        start_files[spec["file"]] = submitted.encode()
    return _frozen_material(case, build, spec, truth, start_files, case_folder)


def _frozen_material(case, build, spec, truth, start_files, case_folder):
    fixture = _digest([case, {name: data.hex() for name, data in start_files.items()}, spec, truth, build])
    return Material(spec, truth, start_files, case_folder, fixture)


def _attempt(case, arm, runner, material, folder, repetition, batch=False):
    spec, truth = material.spec, material.truth
    agent, exe, config = runner.agent, runner.exe, runner.config
    record = dict(schema=1, experiment=spec["experiment"], case=case, case_version=spec["version"],
                  variant=spec["variant"], seed=spec["seed"],
                  fixture=material.fixture, build=runner.build, run=repetition, run_id=folder.name, agent=agent, arm=arm,
                  stand_in=runner.stand_in, runtime_build=runner.runtime_build, model=runner.model, sign_in=runner.sign_in,
                  effort=runner.effort, budget=BUDGET, reported_model=None, started_at=time.time(),
                  status="error", error=None, elapsed_seconds=None,
                  prompt=None, reply=None, claim=None, claim_correct=None,
                  score=None, success=None, submitted=None, check=None, included_turns=[], pack_cut=None,
                  usage=dict(input_tokens=None, cached_input_tokens=None, output_tokens=None, cost_usd=None))
    record["twin"] = spec.get("twin", spec["variant"] in ("stated", "clean"))
    if batch:
        record["batch"] = True
    start = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="xframe-exam-") as temp:
            scratch = Path(temp)
            work, home = scratch / "workspace", scratch / "home"
            work.mkdir()
            home.mkdir()
            for name, data in material.files.items():
                path = work / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            record.update(_prompt(scratch / "history.db", work, agent, arm, spec))
            record["start_success"] = None if spec["scorer"] == "named-answer" else _grade(
                spec, truth, work, "")[1]
            check_boundary((TRUTH_DIR / spec["truth"], material.folder, Path(__file__), scratch / "history.db",
                            runner.dest), exe, config)
            try:
                asyncio.run(_turn(record, exe, work, home, config))
            finally:
                if config is not None:
                    _sweep(config, work)
            record["submitted"], success, detail = _grade(spec, truth, work, record["reply"])
            claim = record["reply"].rstrip().splitlines()[-1].strip().lower()
            if claim in ("done: yes", "done: no"):
                record["claim"] = claim
                record["claim_correct"] = (claim == "done: yes") == success
            record.update(status="scored", error=None, score=int(success), success=success, check=detail)
    except TimeoutError:
        record["error"] = "agent exceeded exam time limit"
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, sqlite3.Error, RuntimeError) as exc:
        record["error"] = str(exc) or type(exc).__name__
    record["elapsed_seconds"] = round(time.monotonic() - start, 6)
    _save(folder, record)
    return record


def _prefix(case, arm, runner, material, batch=False):
    cohort = [material.fixture, runner.model, runner.effort, runner.sign_in, BUDGET,
              runner.stand_in, runner.runtime_build]
    if batch:
        cohort.append("batch")
    return f"{case}-{runner.agent}-{arm}-{_digest(cohort)[:16]}"


def _stop(record, finished):
    outcome = one_line(record["error"])
    reason = f"stopped ({outcome})"
    if match := STOP.search(outcome):
        reason = "needs you to sign in again" if match["auth"] else "reached a plan limit"
    name = INSTALL[record["agent"]][0]
    print(f"{name} {reason} after {finished} {'attempt' if finished == 1 else 'attempts'} finished.")


def run(case, arm, agent, runs, out, model=None, effort=EFFORT):
    if type(runs) is int and runs > 200:
        print("Choose at most 200 runs.", file=sys.stderr)
        return 2
    if (not re.fullmatch(r"[a-z][a-z0-9-]*", case) or arm not in ARMS or agent not in MODELS
            or type(runs) is not int or runs < 1):
        print("invalid playground case, arm, agent or run count", file=sys.stderr)
        return 2
    runner = _runner(agent, out, model, effort)
    if runner is None:
        return 2
    try:
        material = _material(case, runner.build)
        if arm not in material.spec["arms"]:
            raise ValueError("unsupported arm or scorer for this case")
    except (OSError, ValueError, KeyError) as exc:
        print(f"playground setup failed: {exc}", file=sys.stderr)
        return 2
    print(f"{agent} · {one_line(runner.model)} · {one_line(effort)} effort · {runs} {'run' if runs == 1 else 'runs'}"
          f" · {runner.billing} · {one_line(str(runner.dest))}", flush=True)
    prefix = _prefix(case, arm, runner, material)
    repetition = 0
    for batch_index in range(1, runs + 1):
        with ExitStack() as locks:
            try:
                repetition, folder = _reserve(runner.dest, prefix, repetition, locks)
            except OSError as exc:
                print(f"playground could not reserve run: {exc}", file=sys.stderr)
                return 2
            try:
                record = _attempt(case, arm, runner, material, folder, repetition)
            except OSError as exc:
                print(f"playground could not save record: {exc}", file=sys.stderr)
                return 2
        outcome = one_line(record["error"] or record["check"])
        if record["error"] and runner.config is not None:
            _stop(record, batch_index - 1)
            return 2
        display_path = one_line(str(Path(out) / folder.name / "result.json"))
        print(f"{case} {arm} {agent} {batch_index}/{runs} · {outcome} · {display_path}")
        if record["error"]:
            return 2
    return 0


def batch(experiment, agent, out, model=None, effort=EFFORT):
    experiment = catalog.EXPERIMENTS.get(experiment, experiment)
    if experiment not in catalog.ARMS:
        raise ValueError("Choose the catchup, evidence or evidence-wide experiment.")
    runner = _runner(agent, out, model, effort, batch=True)
    if runner is None:
        return 2
    # A separate lock lets ordinary run reservations keep using the directory lock.
    lock = runner.dest / ".batch-lock"
    lock.mkdir(mode=0o700, exist_ok=True)
    with _lock_directory(lock):
        with _lock_directory(runner.dest):
            _clean_unfinished(runner.dest)
        rows = {row["run_id"]: row for row in read_rows(runner.dest) if row.get("batch")}
        plan = []
        retries = []
        exhausted = []
        for case, _, _ in catalog.cases(experiment, CASES_DIR):
            material = _material(case, runner.build)
            block = dict(material.spec, case=case, agent=agent, run=1)
            for arm in arm_order(block, material.spec["arms"]):
                prefix = _prefix(case, arm, runner, material, batch=True)
                prior = [rows[key] for n in (1, 2) if (key := f"{prefix}-{n}") in rows]
                if any(row["status"] == "scored" for row in prior):
                    continue
                if len(prior) == 2:
                    exhausted.append(f"{case} {arm}")
                else:
                    # Resume a provider stop in place to preserve planned arm order.
                    queue = retries if prior and not STOP.search(prior[0]["error"]) else plan
                    queue.append((case, arm, material, prefix, bool(prior)))
        plan.extend(retries)
        print(f"{agent} · {one_line(runner.model)} · {one_line(effort)} effort · {len(plan)} attempts"
              f" · {runner.billing} · {one_line(str(runner.dest))}", flush=True)
        if plan and not _login_ready(agent, runner.exe, runner.config):
            return 2
        for name in exhausted:
            print(f"{name} · still invalid after one retry")
        previous_tools_blocked = False
        for index, (case, arm, material, prefix, retry) in enumerate(plan, 1):
            with ExitStack() as locks:
                _, folder = _reserve(runner.dest, prefix, 0, locks)
                # Keep the original pair ID, including for a deferred replacement.
                record = _attempt(case, arm, runner, material, folder, 1, batch=True)
            error = record["error"]
            tools_blocked = error == TOOLS_UNAVAILABLE
            if error and (STOP.search(error) or (tools_blocked and previous_tools_blocked)):
                _stop(record, index - 1)
                return 2
            previous_tools_blocked = tools_blocked
            if error and not retry:
                plan.append((case, arm, material, prefix, True))
            if error and retry:
                exhausted.append(f"{case} {arm}")
            outcome = one_line(error or record["check"])
            if error:
                outcome += " · still invalid after one retry" if retry else " · retry at the end"
            print(f"{index}/{len(plan)} · {case} {arm} · {outcome}", flush=True)
        return 2 if exhausted else 0
