#!/usr/bin/env python3
"""Open a Claude Code or Codex conversation, resume a session, or run a local trial."""

import argparse
import json
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import sessions
import tasks
from terminal_ui import COMMANDS, choose, styled, workspace_header, workspace_input

VERSION = "0.2.0"

ROOT = Path(__file__).resolve().parent
APPS = ROOT / "playground" / "applications"
TASK = (
    "Read the three files. Which color will the existing worker return after "
    "the settings change? Predict blue or green before seeing the output."
)
FOLLOWUP = (
    "Report the color the worker returned after the update. Cite the exact "
    "output line showing the worker's value at that point."
)
COLORS = ("blue", "green")


def start(db, args):
    sources = {
        "scenario.py": (APPS / "scenario.py").read_text(),
        "settings.py": (APPS / "settings.py").read_text(),
        "worker.py": (APPS / args.case / "worker.py").read_text(),
    }
    truth = json.loads((ROOT / "playground/ground_truth/worker.json").read_text())
    run_id = uuid.uuid4().hex
    packet = {"run_id": run_id, "task": TASK, "files": sources}
    db.execute(
        """INSERT INTO runs
           (id, case_id, agent, config, stage, started, packet, expected)
           VALUES (?, ?, ?, ?, 'predict', ?, ?, ?)""",
        (run_id, args.case, args.agent, args.config, time.time(),
         json.dumps(packet), truth[args.case]),
    )
    return packet


def execute(sources):
    with tempfile.TemporaryDirectory() as folder:
        for name, source in sources.items():
            (Path(folder) / name).write_text(source)
        # The working directory contains only the three bundled fixture files.
        command = [sys.executable, "-E", "-s", "-B", "scenario.py"]
        started = time.monotonic()
        result = subprocess.run(command, cwd=folder, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=5, check=False)
        return {"command": command, "stdout": result.stdout, "stderr": result.stderr,
                "exit_code": result.returncode, "seconds": time.monotonic() - started}


def observe(db, run, args):
    if run["stage"] == "submit" and run["prediction"] == args.prediction:
        return {"run_id": run["id"], "stage": "submit", "evidence": json.loads(run["evidence"]), "task": FOLLOWUP}
    if run["stage"] != "predict":
        raise ValueError("Prediction already recorded. Use show to inspect the run.")
    evidence = execute(json.loads(run["packet"])["files"])
    lines = evidence["stdout"].splitlines()
    expected_lines = ["worker.before=blue", "settings.after=green",
                      "worker.after=" + run["expected"]]
    stage = "submit" if evidence["exit_code"] == 0 and lines == expected_lines else "invalid"
    db.execute("UPDATE runs SET prediction=?, evidence=?, stage=? WHERE id=?",
               (args.prediction, json.dumps(evidence), stage, run["id"]))
    response = {"run_id": run["id"], "stage": stage, "evidence": evidence}
    if stage == "submit":
        response["task"] = FOLLOWUP
    return response


def report(run):
    data = dict(run)
    for key in ("packet", "evidence", "scores"):
        if data[key] is not None:
            data[key] = json.loads(data[key])
    del data["expected"]
    return data


def submit(db, run, args):
    if run["stage"] != "submit":
        raise ValueError("A submission requires a successful observation and an unscored run.")
    evidence = json.loads(run["evidence"])
    scores = {
        "prediction_correct": run["prediction"] == run["expected"],
        "observed_answer_correct": args.answer == run["expected"],
        "citation_supports_answer": (
            args.quote == "worker.after=" + args.answer
            and args.quote in evidence["stdout"].splitlines()
        ),
    }
    db.execute(
        """UPDATE runs SET stage='scored', answer=?, quote=?, scores=?, finished=?
           WHERE id=?""",
        (args.answer, args.quote, json.dumps(scores), time.time(), run["id"]),
    )
    return {"run_id": run["id"], "scores": scores}


def print_result(action, result, db_path, *, guided=False):
    invocation = "xframe"
    if db_path != ROOT / "database/state.db":
        invocation = shlex.join(["xframe", "--db", str(db_path.resolve())])
    if action == "list":
        if not result:
            print(f"No runs yet. Start one with: {invocation} start")
            return
        print(f"{'RUN ID':32}  {'CASE':4}  {'STAGE':8}  AGENT / CONFIG")
        for row in result:
            print(f"{row['id']}  {row['case_id']:4}  {row['stage']:8}  "
                  f"{row['agent']} / {row['config']}")
        return

    if action == "show":
        print(f"Case {result['case_id']}  |  {result['agent']} / {result['config']}")
        print(f"Stage: {result['stage']}")
        for key in ("prediction", "answer", "quote"):
            if result[key] is not None:
                print(f"{key.capitalize()}: {result[key]}")

    packet = result.get("packet", result)
    run_id = packet.get("run_id", result.get("id"))
    print(f"Run {run_id}")
    if "files" in packet:
        for name, source in packet["files"].items():
            print(f"\n{name}\n{source.rstrip()}")
    if result.get("evidence"):
        evidence = result["evidence"]
        print(f"\nTool output: scenario.py (exit {evidence['exit_code']})")
        print(evidence["stdout"].rstrip())
        if evidence["stderr"]:
            print(evidence["stderr"].rstrip())
    if result.get("scores"):
        print()
        for key, passed in result["scores"].items():
            print(f"{key.replace('_', ' ').capitalize()}: {'yes' if passed else 'no'}")
    stage = result.get("stage", "predict" if action == "start" else None)
    if guided and stage in ("predict", "submit"):
        return
    if stage == "predict":
        print(f"\n{TASK}\n{invocation} observe {run_id} --prediction COLOR")
    elif stage == "submit":
        print(f"\n{FOLLOWUP}\n{invocation} submit {run_id} --answer COLOR --quote 'OUTPUT LINE'")
    elif stage == "invalid":
        print("Fixture output did not match the benchmark. This trial cannot be scored.")


def select_run(db):
    rows = db.execute(
        "SELECT id, case_id, stage, agent, started FROM runs ORDER BY started DESC"
    ).fetchall()
    if not rows:
        print("No saved trials yet.")
        return None
    labels = []
    for row in rows:
        stamp = time.strftime("%b %d %H:%M", time.localtime(row["started"]))
        labels.append(f"{stamp}   Case {row['case_id'].upper()}   {row['agent']}   {row['stage']}")
    selection = choose("Open a saved trial", labels)
    return rows[selection]["id"] if selection is not None else None


def guided_trial(db, db_path, run_id):
    while True:
        row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        data = report(row)
        print_result("show", data, db_path, guided=True)
        if row["stage"] == "predict":
            pick = choose(TASK, COLORS)
            if pick is None:
                return
            action, args = observe, argparse.Namespace(prediction=COLORS[pick])
        elif row["stage"] == "submit":
            pick = choose("Which color did the worker return after the change?", COLORS)
            if pick is None:
                return
            lines = data["evidence"]["stdout"].splitlines()
            citation = choose("Select the output line supporting your answer", [*lines, "No citation"])
            if citation is None:
                return
            quote = lines[citation] if citation < len(lines) else ""
            action, args = submit, argparse.Namespace(answer=COLORS[pick], quote=quote)
        else:
            return
        with db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if current["stage"] == row["stage"]:
                action(db, current, args)


def benchmark_menu(db, db_path):
    action = choose("Benchmarks", ["Start a trial", "Browse or resume trials"])
    if action is None:
        return
    if action == 0:
        case = choose("Choose a worker settings fixture", ["Case A", "Case B"])
        if case is None:
            return
        args = argparse.Namespace(case=("a", "b")[case], agent="manual", config="source-only")
        with db:
            run_id = start(db, args)["run_id"]
    else:
        run_id = select_run(db)
    if run_id:
        guided_trial(db, db_path, run_id)


def interactive(db, db_path):
    tasks.initialize(db)
    sessions.initialize(db)
    active = None
    workspace = str(Path.cwd())
    agent = None
    mode = "native"
    counts = dict(db.execute("SELECT state, count(*) FROM tasks WHERE workspace=? GROUP BY state",
                             (workspace,)))
    recent = db.execute("""SELECT objective, state FROM tasks WHERE workspace=?
                        ORDER BY (SELECT max(e.id) FROM task_events e WHERE e.task_id=tasks.id) DESC,
                                 id DESC LIMIT 2""", (workspace,)).fetchall()
    conversations = db.execute("""SELECT agent, title FROM agent_sessions WHERE workspace=?
                               ORDER BY updated DESC LIMIT 3""", (workspace,)).fetchall()
    workspace_header("v" + VERSION, counts, recent, conversations)
    while True:
        entry = workspace_input(mode, sessions.NAMES.get(agent), active)
        if entry == "/":
            index = choose("Commands", [f"{cmd}  {help_text}" for cmd, help_text in COMMANDS.items()])
            entry = list(COMMANDS)[index] if index is not None else ""
        if entry == "/exit":
            return
        if entry == "/embedded":
            mode = "embedded"
        elif entry == "/native":
            if agent is None:
                agent = sessions.select_agent()
            if agent:
                opened = sessions.open_session(db, agent=agent, native_id=active)
                if opened:
                    active = opened
        elif entry in ("/agents", "/new"):
            selected = sessions.select_agent()
            if selected:
                agent, active = selected, None
                if entry == "/new" and mode == "native":
                    active = sessions.open_session(db, agent=agent)
        elif entry in ("/sessions", "/resume"):
            selected = sessions.pick_session(db)
            if selected:
                resumed = selected if mode == "embedded" else sessions.open_session(db, native_id=selected)
                if resumed:
                    active = resumed
                    agent = db.execute("SELECT agent FROM agent_sessions WHERE native_id=?",
                                       (active,)).fetchone()[0]
        elif entry == "/tasks":
            tasks.browse(db)
        elif entry == "/task":
            objective = input("  Task objective: ").strip()
            if objective:
                tasks.new_task(db, objective, agent)
        elif entry == "/benchmark":
            benchmark_menu(db, db_path)
        elif entry == "/help":
            print("\n  " + styled("Workspace help", "1"))
            for cmd, help_text in COMMANDS.items():
                print(f"  {cmd:12} {help_text}")
            print("  Type a message to talk to the selected agent. Use / to browse commands.")
            print("  Inside an agent, use /model for model choices and /exit to return here.")
        elif entry.startswith("/"):
            print("  Unknown command. Use /help.")
        elif entry:
            if agent is None:
                agent = sessions.select_agent()
            if agent is not None:
                opened = sessions.open_session(db, agent=agent, native_id=active, prompt=entry, mode=mode)
                if opened:
                    active = opened


def main():
    parser = argparse.ArgumentParser(
        prog="xframe", description=__doc__,
        epilog="Run xframe in a terminal to open the interactive menu.",
    )
    parser.add_argument("--version", action="version", version="xframe " + VERSION)
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--db", type=Path, default=ROOT / "database/state.db", help="SQLite run history path")
    cmds = parser.add_subparsers(dest="action")
    begin = cmds.add_parser("start", help="Create a run and print the agent's source packet")
    begin.add_argument("--case", default="a", choices=("a", "b"), help="Benchmark case (default: a)")
    begin.add_argument("--agent", default="manual", help="Agent or model label")
    begin.add_argument("--config", default="source-only", help="Experiment configuration label")
    obs = cmds.add_parser("observe", help="Record a prediction and run the saved fixture")
    obs.add_argument("id")
    obs.add_argument("--prediction", required=True, choices=COLORS)
    sub = cmds.add_parser("submit", help="Score a final answer and its evidence citation")
    sub.add_argument("id")
    sub.add_argument("--answer", required=True, choices=COLORS)
    sub.add_argument("--quote", required=True)
    show = cmds.add_parser("show", help="Read a saved run")
    show.add_argument("id")
    cmds.add_parser("list", help="List runs and their current stage")
    args = parser.parse_args()
    if args.action is None and (args.json or not (sys.stdin.isatty() and sys.stdout.isatty())):
        parser.print_help()
        return
    args.db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(args.db) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY, case_id TEXT, agent TEXT, config TEXT, stage TEXT,
            started REAL, finished REAL, packet TEXT, expected TEXT, prediction TEXT,
            evidence TEXT, answer TEXT, quote TEXT, scores TEXT)""")
        if args.action is None:
            try:
                interactive(db, args.db)
            except (EOFError, KeyboardInterrupt):
                print()
            return
        if args.action in ("start", "observe", "submit"):
            db.execute("BEGIN IMMEDIATE")
        if args.action == "start":
            result = start(db, args)
        elif args.action == "list":
            result = [dict(row) for row in db.execute(
                "SELECT id, case_id, agent, config, stage FROM runs ORDER BY started")]
        else:
            run = db.execute("SELECT * FROM runs WHERE id=?", (args.id,)).fetchone()
            if run is None:
                parser.error("Unknown run ID.")
            try:
                if args.action == "observe":
                    result = observe(db, run, args)
                elif args.action == "submit":
                    result = submit(db, run, args)
                else:
                    result = report(run)
            except ValueError as exc:
                parser.error(str(exc))
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print_result(args.action, result, args.db)


if __name__ == "__main__":
    main()
