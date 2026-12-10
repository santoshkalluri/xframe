#!/usr/bin/env python3
"""Open a Claude Code or Codex conversation, resume a session, or run a local trial."""

import argparse
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent

if __name__ == "__main__" and sys.argv[-1] == "where":
    # The launcher puts --db before our command. Answer it without loading the app.
    probe = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    probe.add_argument("--db")
    probe.add_argument("--json", action="store_true")
    try:
        _, words = probe.parse_known_args()
    except argparse.ArgumentError:
        words = []
    if words == ["where"]:
        print(ROOT)
        sys.exit(0)

import json
import os
import shlex
import sqlite3
from contextlib import closing

import bench
import private_files
import history
import sessions
import tasks
from version import VERSION
from textsafe import clean, one_line, out


def print_result(action, result, db_path):
    if action == "compare":
        out(clean(bench.comparison_text(result)))
        return
    invocation = "xframe"
    if db_path != ROOT / "database/state.db":
        invocation = shlex.join(["xframe", "--db", str(db_path.resolve())])
    if action == "list":
        if not result:
            out(f"No runs yet. Start one with: {invocation} start")
            return
        out(f"{'RUN ID':32}  {'CASE':4}  {'STAGE':8}  AGENT / CONFIG")
        for row in result:
            out(f"{row['id']}  {row['case_id']:4}  {row['stage']:8}  "
                  f"{row['agent']} / {row['config']}")
        return

    if action == "show":
        out(f"Case {result['case_id']}  |  {result['agent']} / {result['config']}")
        out(f"Stage: {result['stage']}")
        for key in ("prediction", "answer", "quote"):
            if result[key] is not None:
                out(f"{key.capitalize()}: {result[key]}")
        for turn in result.get("runtime_turns", []):
            count_in = turn["tokens_in"] if turn["tokens_in"] is not None else "unknown"
            count_out = turn["tokens_out"] if turn["tokens_out"] is not None else "unknown"
            out(f"{turn['stage']} · {turn['outcome']} · tokens in {count_in}, out {count_out}")
            if turn["error"]:
                out(one_line(turn["error"], 300))
    if action == "local-trial":
        out(f"Run {result['run_id']} · {result['stage']}")
        for key, value in result.get("scores", {}).items():
            out(f"{key.replace('_', ' ')}: {'yes' if value else 'no'}")
        if result.get("error"):
            out(clean(result["error"]))
        return

    packet = result.get("packet", result)
    run_id = packet.get("run_id", result.get("id"))
    out(f"Run {run_id}")
    if "files" in packet:
        for name, source in packet["files"].items():
            out(f"\n{name}\n{source.rstrip()}")
    if result.get("evidence"):
        evidence = result["evidence"]
        out(f"\nTool output: scenario.py (exit {evidence['exit_code']})")
        out(evidence["stdout"].rstrip())
        if evidence["stderr"]:
            out(evidence["stderr"].rstrip())
    if result.get("scores"):
        out()
        for key, passed in result["scores"].items():
            out(f"{key.replace('_', ' ').capitalize()}: {'yes' if passed else 'no'}")
    stage = result.get("stage", "predict" if action == "start" else None)
    if stage == "predict":
        out(f"\n{bench.TASK}\n{invocation} observe {run_id} --prediction COLOR")
    elif stage == "submit":
        out(f"\n{bench.FOLLOWUP}\n{invocation} submit {run_id} --answer COLOR --quote 'OUTPUT LINE'")
    elif stage == "invalid":
        out("Fixture output did not match the benchmark. This trial cannot be scored.")


def open_workspace_db(path):
    """The database for the interactive workspace, or a plain message why it cannot be used."""
    previous_umask = os.umask(0o077)      # anything created from here on is private
    try:
        own_folder = path.parent.resolve() == (ROOT / "database").resolve() or not path.parent.exists()
        private_files.directory(path.parent)
        sessions.make_private(path, folder_too=own_folder)
        # A short busy wait: a write blocked by another process must not freeze the screen long.
        db = private_files.connect(path, timeout=3)
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")     # fails now, not mid-turn, if it cannot be written
        db.rollback()
        bench.initialize(db)
        tasks.initialize(db)
        sessions.initialize(db)
        history.initialize(db)
        sessions.migrate_conversations(db)      # backs the file up first when it changes it
        import usage
        usage.initialize(db)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")  # Flush committed drafts and selections before returning.
        # A waiting message is kept as typed until it is delivered; once deleted, its bytes are
        # overwritten in the file instead of staying in a free page.
        db.execute("PRAGMA secure_delete=ON")
        db.commit()
        # A real write, rolled back: BEGIN IMMEDIATE alone passes on a WAL database whose
        # files are read-only, and the first message would fail instead.
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO settings(key, value) VALUES ('write-check', '1') "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        db.rollback()
        sessions.make_private(path)
        return db, None
    except (sqlite3.Error, OSError) as exc:
        reason = str(exc)
        if "readonly" in reason or "read-only" in reason:
            reason += ". XFRAME must write sessions there; use --db PATH for another file"
        elif "locked" in reason:
            reason += " (another process holds it). Try again in a moment"
        return None, f"xframe: cannot use the database {path}: {reason}."
    finally:
        os.umask(previous_umask)


def stop_groups(groups, grace=1.5):
    """Make sure the process groups of turns stopped on the way out are gone: they had
    SIGTERM; whatever is left after `grace` seconds gets SIGKILL (a tool child that ignores
    SIGTERM). Runs before XFRAME exits, so it cannot be skipped."""
    import signal
    import time
    deadline = time.monotonic() + grace
    alive = set(groups)
    while alive and time.monotonic() < deadline:
        for group in list(alive):
            try:
                os.killpg(group, 0)
            except (ProcessLookupError, PermissionError):
                alive.discard(group)
        if alive:
            time.sleep(0.05)
    for group in alive:
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _quiet_closed_loop_notes():
    """asyncio logs "Loop ... that handles pid N is closed" when an agent that ignored
    SIGTERM exits after the screen's loop is gone. That process is still made sure of
    (stop_groups kills it); the note is noise on the user's terminal, so it is dropped."""
    import logging

    class Drop(logging.Filter):
        def filter(self, record):
            return "that handles pid" not in record.getMessage()
    logging.getLogger("asyncio").addFilter(Drop())


def watch_terminal(app, fd, grace=4.0, every=0.25):
    """Leave in bounded time once the terminal is gone. Measured (tmux kill-session): XFRAME
    gets SIGHUP and then SIGCONT, and from then on every read and tcgetattr on the terminal
    fails with EIO. Textual's input threads then spin, and its shutdown can block writing to
    the dead terminal (seen: 150% CPU forever with an agent that ignores SIGTERM). This
    thread notices (tcgetattr fails, or the app got SIGHUP), gives XFRAME `grace` seconds to
    leave by itself, then sends SIGKILL to every agent process group it knows of, as the
    last step, and ends the process."""
    import signal
    import termios
    import threading
    import time

    def gone():
        if getattr(app, "hung_up", False):
            return True
        try:
            termios.tcgetattr(fd)
            return False
        except (termios.error, OSError):
            return True

    def run():
        while not gone():
            time.sleep(every)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            time.sleep(0.1)
        groups = set(getattr(app, "groups_to_stop", ()))
        turn = getattr(getattr(app, "ws", None), "turn", None)
        process = getattr(turn, "process", None)
        if process is not None and process.returncode is None:
            groups.add(process.pid)
        for group in groups:
            try:
                os.killpg(group, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        os._exit(128 + signal.SIGHUP)

    thread = threading.Thread(target=run, name="xframe-terminal-watch", daemon=True)
    thread.start()
    return thread


def interactive(db):
    """The full-screen workspace, or plain line mode where it cannot run. Returns an exit code."""
    from agents import profiles
    from build_update import take_restart
    restart = take_restart()
    profiles.load(db)
    plain = os.environ.get("TERM", "dumb") == "dumb" or os.environ.get("XFRAME_PLAIN")
    if not plain:
        os.environ.setdefault("ESCDELAY", "30")         # Textual reads this at import time
        try:
            import termprobe
            background, typeahead = termprobe.probe_background()
            os.environ["XFRAME_BACKGROUND"] = background      # before ui.theme is imported
            from ui import paste
            paste.install()                                   # pastes containing ESC stay pastes
            from ui.app import XframeApp
        except ModuleNotFoundError as exc:
            if not (exc.name or "").startswith(("textual", "rich")):
                raise
            out("Textual is not installed; using plain line mode. "
                  "Install requirements.txt for the full workspace.")
            plain = True
    if plain:
        import linemode
        linemode.run(db, restart=restart)
        return 0
    app = XframeApp(db, typeahead=typeahead, restart=restart)
    _quiet_closed_loop_notes()
    if sys.stdin.isatty():
        watch_terminal(app, sys.stdin.fileno())
    app.run()
    from agents.base import closed_at_exit
    closed = closed_at_exit()              # the keepers of turns stopped on the way out close what they left
    stop_groups(app.groups_to_stop)
    code = app.return_code or 0
    if code == 0 and app.closing_transcript:
        # Leave this run's conversations in the terminal's own scrollback.
        import scrollback
        colour = sys.stdout.isatty() and "NO_COLOR" not in os.environ
        text = scrollback.render(db, app.closing_transcript, app.started_at, colour)
        if text:
            print(text)  # scrollback cleans each line before adding its own colour
    if closed:
        out(f"xframe {closed}.")
    return code


class ArgumentParser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        super()._print_message(clean(message, tab=None) if message else message, file)


def main():
    parser = ArgumentParser(
        prog="xframe", description=__doc__,
        epilog="Run xframe in a terminal to open the interactive menu.",
    )
    parser.add_argument("--version", action="version", version="xframe " + VERSION)
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--db", type=Path, help="SQLite run history path")
    cmds = parser.add_subparsers(dest="action")
    cmds.add_parser("where", help="Print the folder of the running build")
    playground = cmds.add_parser("playground", help="Replay checks or compare controlled agent runs")
    games = playground.add_subparsers(dest="playground_action", required=True)
    regress = games.add_parser("regress", help="Check pinned cases offline with stand-ins")
    regress.add_argument("--update", metavar="NAME", help="Show and accept one case's changed result")
    run = games.add_parser("run", help="Start a deliberate agent batch")
    run.add_argument("case", metavar="CASE")
    run.add_argument("--arm", required=True, metavar="ARM")
    run.add_argument("--agent", required=True, choices=("claude", "codex"))
    run.add_argument("--model", metavar="NAME")
    run.add_argument("--effort", metavar="LEVEL", default="medium")
    run.add_argument("--runs", required=True, type=int, metavar="N")
    run.add_argument("--out", required=True, type=Path, metavar="FOLDER")
    batch = games.add_parser("batch", help="Run or resume a whole matched experiment")
    batch.add_argument("experiment", metavar="EXPERIMENT", help="catchup, evidence, or evidence-wide")
    batch.add_argument("--agent", required=True, choices=("claude", "codex"))
    batch.add_argument("--out", required=True, type=Path, metavar="FOLDER")
    batch.add_argument("--model", metavar="NAME")
    batch.add_argument("--effort", metavar="LEVEL", default="medium")
    report = games.add_parser("report", help="Compare saved runs")
    report.add_argument("folder", type=Path, metavar="FOLDER")
    from agents import profiles
    profiles.command_args(cmds)
    setup_parser = cmds.add_parser("setup", help="Check agent installation and sign-in")
    setup_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    begin = cmds.add_parser("start", help="Create a run and print the agent's source packet")
    begin.add_argument("--case", default="a", choices=("a", "b"), help="Benchmark case (default: a)")
    begin.add_argument("--agent", default="manual", help="Agent or model label")
    begin.add_argument("--config", default="source-only", help="Experiment configuration label")
    obs = cmds.add_parser("observe", help="Record a prediction and run the saved fixture")
    obs.add_argument("id")
    obs.add_argument("--prediction", required=True, choices=bench.COLORS)
    sub = cmds.add_parser("submit", help="Score a final answer and its evidence citation")
    sub.add_argument("id")
    sub.add_argument("--answer", required=True, choices=bench.COLORS)
    sub.add_argument("--quote", required=True)
    find = cmds.add_parser("find", help="Read saved chat turns in this folder")
    find.add_argument("--turn", nargs="?", const="", metavar="ID", help="Read one saved turn")
    find.add_argument("words", nargs="*", metavar="WORDS")
    knowledge_parser = cmds.add_parser("knowledge", help="List or manage saved knowledge commands")
    knowledge_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                                  help="Show saved retrieval quality by stage")
    knowledge_parser.add_argument("words", nargs=argparse.REMAINDER, metavar="WORDS")
    watch_parser = cmds.add_parser("watch", help="Watch free disk and memory with no window open: prints each warning and sends a desktop notice")
    watch_parser.add_argument("--once", action="store_true", help="Look once and leave (exit 3 when it had something to say)")
    workers_parser = cmds.add_parser("workers", help="Worker runs outside the chats: what each ran, what changed, who looked at whom")
    workers_parser.add_argument("name", nargs="?", default="", help="One worker (unit, folder name or session); 'all' lists every worker")
    workers_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    workers_parser.add_argument("--days", type=int, default=1, metavar="N", help="Days back besides today")
    wake_parser = cmds.add_parser("wake", help="Ask xframe to wake this chat when workers end or a timer runs out")
    wake_parser.add_argument("names", nargs="*", metavar="NAME")
    wake_parser.add_argument("--in", dest="wake_in", metavar="TIME", help="Latest time to wake, like 30m")
    metrics_parser = cmds.add_parser("metrics", help="Summarize saved chat activity")
    metrics_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    metrics_parser.add_argument("--days", type=int, default=7, metavar="N", help="Calendar days including today")
    show = cmds.add_parser("show", help="Read a saved run")
    show.add_argument("id")
    cmds.add_parser("list", help="List runs and their current stage")
    cmds.add_parser("compare", help="Compare scored and unfinished trials on identical saved fixtures")
    local = cmds.add_parser("local-trial", help="Run the bundled benchmark against a local Ollama model")
    local.add_argument("--model", required=True, help="Name of an installed local model")
    local.add_argument("--case", default="a", choices=("a", "b"))
    local.add_argument("--port", type=int, default=11434, help="Ollama port on 127.0.0.1")
    args, extra = parser.parse_known_args()
    if args.action == "where":
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        print(ROOT)
        return
    if args.action == "playground":
        if extra:
            playground.error("unrecognized arguments: " + " ".join(extra))
        if args.db is not None:
            playground.error("the playground creates its own private database")
        try:
            if args.playground_action == "regress":
                from playground.replay import regress
                code = regress(args.update)
            elif args.playground_action == "run":
                from playground.experiments import run
                code = run(args.case, args.arm, args.agent, args.runs, args.out, args.model, args.effort)
            elif args.playground_action == "batch":
                from playground.experiments import batch
                code = batch(args.experiment, args.agent, args.out, args.model, args.effort)
            else:
                from playground.report import report
                code = report(args.folder)
        except (OSError, ValueError) as exc:
            parser.exit(1, clean(str(exc)) + "\n")
        parser.exit(code)
    if args.action == "setup":
        from agents import setup
        import watch_service
        from workspace import Workspace
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            facts = setup.inspect(Workspace(db))
        watch_row = watch_service.setup()
        out(json.dumps(facts) if args.json else setup.text(facts))
        if watch_row and not args.json:
            out(watch_row)
        parser.exit(0 if any(row["state"] == "ready" for row in facts) else 1)
    if args.action == "find":
        import lookup
        if extra:
            parser.exit(2, lookup.USAGE + "\n")
        try:
            path = args.db or Path(os.environ.get("XFRAME_FIND_DB") or ROOT / "database/state.db")
            out(lookup.read(path, Path.cwd(), args.words, args.turn))
        except lookup.TurnNotFound as exc:
            out(str(exc))
            parser.exit(1)
        except ValueError as exc:
            parser.exit(2, one_line(str(exc)) + "\n")
        except (sqlite3.Error, OSError, KeyboardInterrupt, *lookup.BAD_EVENT):
            parser.exit(1, "xframe cannot read the saved record.\n")
        return
    if args.action == "watch":
        # The machine watch without a window (machine_watch.py). It shares the readings file with the
        # windows, so a fall is found once: whoever finds it sends the notice, every window shows the row.
        import time as clock
        import build_update
        import machine_watch
        import worker_book
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        path = args.db or Path(os.environ.get("XFRAME_FIND_DB") or ROOT / "database/state.db")
        fake = os.environ.get("XFRAME_MACHINE_READINGS")
        monitor = machine_watch.Monitor(str(Path.home()), sessions.state_dir() / "machine.json",
                                        probe=machine_watch.FileProbe(fake) if fake else None)
        update = None if args.once else build_update.BuildUpdate()
        said, book_at = False, 0.0
        try:
            while True:
                for alert in monitor.tick():
                    said = True
                    out(clock.strftime("%H:%M ") + alert.text, flush=True)
                    if alert.mine:
                        machine_watch.notice(alert)
                if args.once:
                    parser.exit(3 if said else 0)
                if clock.monotonic() >= book_at:          # the worker book keeps its unit names with no window open
                    book_at = clock.monotonic() + 60
                    worker_book.note_running(path, seconds=2.0)
                if update.changed.wait(10):
                    out(update.headline, flush=True)
                    return
        except KeyboardInterrupt:
            return
        finally:
            if update is not None:
                update.close()
    if args.action == "wake":
        import wake
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        path = args.db or Path(os.environ.get("XFRAME_FIND_DB") or ROOT / "database/state.db")
        code, words = wake.register(path.resolve(), args.names, args.wake_in)
        out(words)
        if code:
            sys.exit(code)
        return
    if args.action == "workers":
        import worker_book
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        path = args.db or Path(os.environ.get("XFRAME_FIND_DB") or ROOT / "database/state.db")
        import shutil
        try:
            if getattr(args, "json", False):
                book = worker_book.open_book(worker_book.book_path(path)) if Path(path).parent.is_dir() else None
                if book is None:
                    parser.exit(1, "There is no xframe database there.\n")
                try:
                    running = worker_book.holders()
                    worker_book.refresh(book, days=max(0, args.days), seconds=120.0, running=running)
                    data = worker_book.summary(book, path, days=max(0, args.days), running=running)
                    if args.name and args.name != "all":      # one worker, with every command it ran
                        data = worker_book.one(book, data, args.name)
                    out(json.dumps(data, indent=2, default=str))
                finally:
                    book.close()
            else:
                width = shutil.get_terminal_size().columns if sys.stdout.isatty() else None
                out(worker_book.show(path, args.name, seconds=120.0, days=max(0, args.days), width=width,
                                     full=not sys.stdout.isatty()))
        except Exception:
            parser.exit(1, "xframe cannot read the worker book.\n")
        return
    if args.action == "metrics":
        import metrics
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        path = args.db or Path(os.environ.get("XFRAME_FIND_DB") or ROOT / "database/state.db")
        try:
            result = metrics.read(path, Path.cwd(), days=args.days)
        except ValueError as exc:
            parser.error(str(exc))
        except (OSError, sqlite3.Error):
            parser.exit(1, "xframe cannot read the saved record.\n")
        out(json.dumps(result, indent=2) if args.json else metrics.render(result))
        return
    if args.action == "knowledge":
        import knowledge
        if extra or args.json and args.words:
            parser.exit(2, "Usage: " + knowledge.USAGE.replace("/knowledge", "xframe knowledge") + "\n")
        path = args.db or Path(os.environ.get("XFRAME_FIND_DB") or ROOT / "database/state.db")
        db, problem = open_workspace_db(path)
        if problem:
            parser.exit(1, problem + "\n")
        with closing(db):
            if args.json:
                out(knowledge.listing(db, Path.cwd(), os.get_exec_path, as_json=True))
                return
            text, ok = knowledge.command(db, Path.cwd(), " ".join(args.words))
        if not ok:
            parser.exit(2, text.replace("Usage: /knowledge", "Usage: xframe knowledge") + "\n")
        out(text)
        return
    args.db = args.db or ROOT / "database/state.db"
    if extra:
        parser.error("unrecognized arguments: " + " ".join(extra))
    if args.action == "provider":
        db, problem = open_workspace_db(args.db)
        if problem:
            parser.exit(1, problem + "\n")
        with closing(db):
            try:
                if args.provider_action == "check-local":
                    import subprocess
                    rows = profiles.manage(db, "list")
                    row = next((p for p in rows if p["name"] == args.name), None)
                    if row is None:
                        parser.error("Unknown provider.")
                    cmd = [sys.executable, "-I", "-B", str(ROOT / "tools/provider_check.py"), row["runtime"], row["model"]]
                    run = subprocess.run(cmd, env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"},
                                         timeout=100, capture_output=True, text=True)
                    if run.returncode:
                        parser.exit(1, clean(run.stderr)[-1200:] or "Local provider check failed.\n")
                    result = json.loads(run.stdout)
                    if args.json:
                        out(json.dumps(result, indent=2))
                    else:
                        out(f"{row['runtime']} local check passed: {result['successful_tool_results']} successful tool results, "
                              f"{result['recorded_turns']} recorded turns, controller verification passed.")
                    return
                elif args.provider_action == "usage":
                    rows = profiles.usage_records(db, args.name)
                else:
                    rows = profiles.manage(db, args.provider_action, getattr(args, "name", None),
                                           new_revision=getattr(args, "new_revision", False),
                                           **{key: getattr(args, key, None) for key in profiles.FIELDS})
            except (ValueError, sqlite3.Error) as exc:
                parser.error(str(exc))
        if args.json:
            out(json.dumps(rows, indent=2))
        elif args.provider_action == "usage":
            for row in rows:
                cost = row["reported_cost_usd"]
                counts = [n if n is not None else "unknown" for n in (row["tokens_in"], row["tokens_out"])]
                out(f"Turn {row['turn']}  {row['configured_model']}  {row['outcome']}  "
                      f"tokens in {counts[0]}, out {counts[1]}  "
                      f"reported cost {f'${cost}' if cost is not None else 'unknown'}")
            if not rows:
                out("No recorded turns.")
        elif rows:
            for row in rows:
                live = "live enabled without an XFrame spending cap" if row.get("live_enabled") else "live disabled"
                out(f"/provider-{row['name']}  {row['runtime']}  {row['model']}  {row['endpoint']}  "
                      f"key env {row['key_env']}  {live}")
        elif args.provider_action == "list":
            out("No provider profiles.")
        else:
            out("Provider removed.")
        return
    if args.action is None and (args.json or not (
            os.environ.get("XFRAME_PLAIN") or (sys.stdin.isatty() and sys.stdout.isatty()))):
        parser.print_help()
        return
    if args.action is None:
        db, problem = open_workspace_db(args.db)
        if problem:
            out(clean(problem), file=sys.stderr)
            sys.exit(1)
        code = 0
        os.environ["XFRAME_FIND_DB"] = str(args.db.resolve())
        try:
            with sessions.checkpoints(db):
                code = interactive(db)
        except (EOFError, KeyboardInterrupt):
            out()
        finally:
            db.close()
        sys.exit(code)
    sessions.make_private(args.db)
    try:
        database = private_files.connect(args.db)
    except (OSError, sqlite3.Error) as exc:
        parser.exit(1, f"xframe: cannot use the database {args.db}: {exc}\n")
    with closing(database) as db, db:
        db.row_factory = sqlite3.Row
        bench.initialize(db)
        if args.action in ("start", "observe", "submit"):
            db.execute("BEGIN IMMEDIATE")
        if args.action == "start":
            result = bench.start(db, args)
        elif args.action == "local-trial":
            import local_trial
            try:
                result = local_trial.run(db, args)
            except ValueError as exc:
                parser.error(str(exc))
        elif args.action == "compare":
            result = bench.comparisons(db)
        elif args.action == "list":
            result = [dict(row) for row in db.execute(
                "SELECT id, case_id, agent, config, stage FROM runs ORDER BY started")]
        else:
            run = db.execute("SELECT * FROM runs WHERE id=?", (args.id,)).fetchone()
            if run is None:
                parser.error("Unknown run ID.")
            if args.action in ("observe", "submit") and bench.runtime_owned(db, args.id):
                parser.error("The runtime supplies this trial’s answers. Use show to inspect the run.")
            try:
                if args.action == "observe":
                    result = bench.observe(db, run, args)
                elif args.action == "submit":
                    result = bench.submit(db, run, args)
                else:
                    result = bench.report(run)
                    import local_trial
                    turns = local_trial.turns(db, run["id"])
                    if turns:
                        result["runtime_turns"] = turns
            except ValueError as exc:
                parser.error(str(exc))
    if args.json:
        out(json.dumps(result, indent=2))
    else:
        print_result(args.action, result, args.db)
    if args.action == "local-trial" and result["stage"] != "scored":
        sys.exit(1)


def write_status(path, **state):
    """The window's state for the XFRAME window that opened it (written whole, then renamed)."""
    temporary = Path(f"{path}.tmp")
    private_files.write_text(temporary, json.dumps(state))
    os.replace(temporary, path)


SHORT_RUN_SECONDS = 10       # an agent's own program that ends sooner keeps its window open


def native_run(job_path):
    """`cli.py native-run JOB`: runs in an agent's own terminal window that XFRAME opened. JOB
    (a private file XFRAME wrote, read once and removed) holds the agent's command line, its
    folder, the environment, the database and the session. This takes the session's lock,
    runs the program, and releases the lock when it exits; the XFRAME window watches the lock
    and the status file. When the program cannot start, the reason stays in the window until
    a key is pressed."""
    import signal
    import time
    import redact

    def hold(prompt="\nPress Enter to close this window."):
        try:
            input(prompt)
        except (EOFError, KeyboardInterrupt):
            pass

    try:
        job = json.loads(Path(job_path).read_text())
    except (OSError, ValueError) as exc:
        out(f"xframe: cannot read what to run ({exc}).")
        hold()
        return 1
    finally:
        try:
            os.unlink(job_path)              # it holds the environment: never left behind
        except OSError:
            pass
    os.environ.clear()
    os.environ.update(job["env"])
    status, name = job["status"], job["name"]
    print(f"\x1b]0;{one_line(name)} (from XFRAME)\x07", end="", flush=True)
    try:
        db = private_files.connect(job["db"])
        lock = sessions.SessionLock(db, job["session"])
        lock.acquire()
    except (sessions.ProtocolError, sqlite3.Error, OSError) as exc:
        write_status(status, state="failed", reason=str(exc))
        out(f"xframe: {name} was not started: {exc}")
        hold()
        return 1
    write_status(status, state="running", pid=os.getpid())
    started = time.monotonic()
    code = ran = None
    error_tail = ""

    class Closed(Exception):
        """XFRAME closed this window (/close, or XFRAME is leaving): TERM or HUP."""

    def closed(number, frame):
        raise Closed()
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, closed)
    try:
        code, tail = sessions.run_native(job["argv"], job["cwd"], tuple(h.fileno() for h in lock.handles))
        ran = time.monotonic() - started
        if ran < SHORT_RUN_SECONDS:
            if code:
                error_tail = sessions.native_error_tail(tail)
            write_status(status, state="ended", code=code, seconds=ran, pid=os.getpid())   # still closable by XFRAME
            # It ended soon after it started, whatever its exit code: keep its own words on
            # screen and say why, instead of the window just vanishing.
            out(f"\n{name} ended after {max(0, round(ran))} s (exit {code}). Press Enter to close this window.",
                  flush=True)
            hold(prompt="")
    except OSError as exc:
        code, ran = 1, time.monotonic() - started
        error_tail = redact.terminal(f"Could not start {name}: {exc.strerror or exc}")
        out(f"xframe: {error_tail}")
        hold()
    except Closed:
        code = None                          # the program got the same signal (its own group)
    finally:
        for number in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)      # the bookkeeping below is not cut short
        write_status(status, state="done", code=code, seconds=ran, closed=sessions.last_closed,
                     error_tail=error_tail)
        lock.release()
    return code or 0


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[1] == "native-run":     # private: see native_run
            sys.exit(native_run(sys.argv[2]))
        main()
    except (OSError, sqlite3.Error) as exc:
        out(f"xframe: {exc}", file=sys.stderr)
        sys.exit(1)
