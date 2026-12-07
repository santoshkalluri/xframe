"""The worker-settings benchmark: data and rules shared by the CLI subcommands and the UI."""

import private_files
import hashlib
import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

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
    packet = {"run_id": run_id, "task": TASK, "files": sources, "protocol": 1, "followup": FOLLOWUP}
    db.execute(
        """INSERT INTO runs
           (id, case_id, agent, config, stage, started, packet, expected)
           VALUES (?, ?, ?, ?, 'predict', ?, ?, ?)""",
        (run_id, args.case, args.agent, args.config, time.time(),
         json.dumps(packet), truth[args.case]),
    )
    return packet


def execute(sources):
    with private_files.temporary_directory() as folder:
        for name, source in sources.items():
            private_files.write_text(Path(folder) / name, source)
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


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, case_id TEXT, agent TEXT, config TEXT, stage TEXT,
        started REAL, finished REAL, packet TEXT, expected TEXT, prediction TEXT,
        evidence TEXT, answer TEXT, quote TEXT, scores TEXT)""")
    if not db.in_transaction and db.execute("SELECT 1 FROM sqlite_master WHERE name='local_trial_turns' "
                                            "AND type='table'").fetchone():
        import local_trial
        local_trial.recover(db)


def runs(db):
    return db.execute("SELECT id, case_id, stage, agent, config, started FROM runs "
                      "ORDER BY started DESC").fetchall()


def runtime_owned(db, run_id):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_trial_turns'").fetchone()
    return bool(exists and db.execute("SELECT 1 FROM local_trial_turns WHERE run_id=? LIMIT 1", (run_id,)).fetchone())


def comparisons(db):
    """Counts for the same saved exercise. Incomplete and invalid trials stay in the denominator of starts."""
    groups = {}
    for row in db.execute("SELECT id,case_id,agent,config,stage,packet,expected,scores FROM runs ORDER BY started,id"):
        run_id, case, agent, config, stage, packet, expected, scores = row
        exercise = json.loads(packet)
        exercise.pop("run_id", None)
        payload = json.dumps([exercise, expected], sort_keys=True, separators=(",", ":"))
        fingerprint = hashlib.sha256(payload.encode()).hexdigest()
        key = (case, fingerprint, agent, config)
        counts = groups.setdefault(key, dict(case=case, fixture=fingerprint, agent=agent, config=config,
                                             started=0, scored=0, invalid=0, pending=0, failed=0, interrupted=0,
                                             prediction=0, answer=0, citation=0, run_ids=[]))
        counts["started"] += 1
        counts["run_ids"].append(run_id)
        if stage == "scored":
            counts["scored"] += 1
            saved = json.loads(scores)
            for label, score in (("prediction", "prediction_correct"), ("answer", "observed_answer_correct"),
                                 ("citation", "citation_supports_answer")):
                counts[label] += saved[score] is True
        elif stage in ("invalid", "failed", "interrupted"):
            counts[stage] += 1
        else:
            counts["pending"] += 1
    return [groups[key] for key in sorted(groups)]


def comparison_text(groups):
    if not groups:
        return "No benchmark trials recorded."
    lines = ["Benchmark comparison · agent and configuration labels from each trial"]
    previous = None
    for row in groups:
        group = (row["case"], row["fixture"])
        if group != previous:
            lines.append(f"Case {group[0].upper()} · fixture {group[1][:12]}")
            previous = group
        lines.append(f"  {row['agent']} / {row['config']} · {row['scored']} scored · "
                     f"{row['pending']} pending · {row['invalid']} invalid"
                     + (f" · {row['failed']} failed" if row['failed'] else "")
                     + (f" · {row['interrupted']} interrupted" if row['interrupted'] else ""))
        if row["scored"]:
            lines.append(f"    Of {row['scored']} scored: {row['prediction']} correct predictions, "
                         f"{row['answer']} correct answers, {row['citation']} supported citations")
    return "\n".join(lines)


def step(db, run_id, stage, action, args):
    """Apply observe/submit only if the run is still at the stage the caller saw."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if current["stage"] != stage or runtime_owned(db, run_id):
            return None
        return action(db, current, args)
