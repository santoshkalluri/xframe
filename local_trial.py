"""Run the bundled color fixture against Ollama on loopback. The model supplies answers only."""

import hashlib
import http.client
import json
import sqlite3
import subprocess
import time
from contextlib import ExitStack
from functools import partial
from types import SimpleNamespace

import bench
import redact
from textsafe import clean


TABLE = """CREATE TABLE IF NOT EXISTS local_trial_turns (
    run_id TEXT NOT NULL REFERENCES runs(id), stage TEXT NOT NULL, started REAL NOT NULL,
    finished REAL, outcome TEXT NOT NULL, http_status INTEGER, model TEXT, content TEXT,
    tokens_in INTEGER, tokens_out INTEGER, response TEXT, response_sha256 TEXT, error TEXT,
    PRIMARY KEY(run_id, stage))"""


def turns(db, run_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_trial_turns'").fetchone():
        return []
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return [dict(row) for row in cursor.execute("SELECT * FROM local_trial_turns WHERE run_id=? "
                                                "ORDER BY started,stage", (run_id,))]


def _request(port, model, prompt, fields):
    schema = {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}
    payload = {"model": model, "stream": False, "format": schema, "options": {"temperature": 0},
               "messages": [{"role": "user", "content": prompt}]}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request("POST", "/api/chat", json.dumps(payload), {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Ollama response exceeded 1 MiB.")
        return response.status, raw
    finally:
        conn.close()


def _answer(db, run_id, stage, port, model, prompt, fields):
    status, raw = _request(port, model, prompt, fields)
    with db:
        db.execute("UPDATE local_trial_turns SET http_status=?, response=?, response_sha256=? "
                   "WHERE run_id=? AND stage=?",
                   (status, raw.decode("utf-8", errors="replace"), hashlib.sha256(raw).hexdigest(), run_id, stage))
    if status != 200:
        try:
            problem = json.loads(raw)
        except (UnicodeError, ValueError):
            problem = None
        message = problem.get("error") if isinstance(problem, dict) else None
        detail = " ".join(clean(redact.text(message)).split())[:250] if isinstance(message, str) else ""
        raise ValueError(f"Ollama returned HTTP {status}" + (f": {detail}" if detail else "."))
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Ollama response must be a JSON object.")
    message = data.get("message")
    content = message.get("content") if isinstance(message, dict) else None

    def count(key):
        value = data.get(key)
        return value if type(value) is int and value >= 0 else None

    with db:
        db.execute("UPDATE local_trial_turns SET model=?,content=?,tokens_in=?,tokens_out=? "
                   "WHERE run_id=? AND stage=?",
                   (data.get("model") if isinstance(data.get("model"), str) else None,
                    content if isinstance(content, str) else None, count("prompt_eval_count"), count("eval_count"),
                    run_id, stage))
    if data.get("done") is not True or not isinstance(content, str):
        raise ValueError("Ollama did not return a completed text message.")
    return json.loads(content)


def _validated(answer, fields):
    if not isinstance(answer, dict) or set(answer) != set(fields):
        raise ValueError(f"The model must return the requested fields: {', '.join(fields)}.")
    for key in fields:
        if not isinstance(answer[key], str) or ("enum" in fields[key] and answer[key] not in fields[key]["enum"]):
            raise ValueError(f"The model returned an invalid {key}.")
    return SimpleNamespace(**answer)


def recover(db):
    """The OS releases a trial's lock when its process dies, including on SIGKILL."""
    from controller.store import try_lock_held
    if not db.execute("PRAGMA database_list").fetchone()[2]:
        return
    rows = db.execute("SELECT id FROM runs WHERE stage IN ('predict','submit') AND EXISTS "
                      "(SELECT 1 FROM local_trial_turns t WHERE t.run_id=runs.id)").fetchall()
    for (run_id,) in rows:
        lock_id = "benchmark-" + hashlib.sha256(run_id.encode()).hexdigest()
        if try_lock_held(db, lock_id):
            continue
        with db:
            now = time.time()
            db.execute("UPDATE local_trial_turns SET outcome='interrupted',finished=?,error=? "
                       "WHERE run_id=? AND outcome='running'", (now, "The runtime process stopped.", run_id))
            db.execute("UPDATE runs SET stage='interrupted',finished=? WHERE id=? AND stage IN ('predict','submit')",
                       (now, run_id))


def run(db, args):
    """Start and commit the trial before contacting the supplied loopback port."""
    port = getattr(args, "port", 11434)
    if not isinstance(args.model, str) or not args.model.strip():
        raise ValueError("Choose an installed model.")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("The Ollama port must be between 1 and 65535.")
    answer_turn = partial(_answer, port=port, model=args.model)
    with ExitStack() as lifetime:
        return run_fixture(db, args.case, f"ollama/{args.model}", "local-json-v1", answer_turn, lifetime)


def run_fixture(db, case, agent, config, answer_turn, lifetime):
    if case not in ("a", "b"):
        raise ValueError("Choose case a or b.")
    with db:
        bench.initialize(db)
        db.execute(TABLE)
        packet = bench.start(db, SimpleNamespace(case=case, agent=agent, config=config))
        if db.execute("PRAGMA database_list").fetchone()[2]:
            from controller.store import hold_try_lock
            lock_id = "benchmark-" + hashlib.sha256(packet["run_id"].encode()).hexdigest()
            lifetime.enter_context(hold_try_lock(db, lock_id))
        db.execute("INSERT INTO local_trial_turns(run_id,stage,started,outcome) VALUES (?,'predict',?,'running')",
                   (packet["run_id"], time.time()))
    run_id = packet["run_id"]
    sources = json.dumps(packet["files"], indent=2)
    color = {"type": "string", "enum": list(bench.COLORS)}
    observed = None
    stage = "predict"
    try:
        for stage in ("predict", "submit"):
            if stage == "predict":
                prompt = f'{packet["task"]}\n\n{sources}\n\nReturn a JSON object with the field "prediction".'
                fields = {"prediction": color}
                action = bench.observe
            else:
                output = observed["evidence"]["stdout"]
                prompt = (f'{packet["followup"]}\n\n{sources}\n\nCaptured output:\n{output}\n'
                          'Return a JSON object with the fields "answer" and "quote".')
                fields = {"answer": color, "quote": {"type": "string"}}
                action = bench.submit
                with db:
                    db.execute("INSERT INTO local_trial_turns(run_id,stage,started,outcome) VALUES (?,'submit',?,'running')",
                               (run_id, time.time()))
            answer = _validated(answer_turn(db, run_id, stage, prompt=prompt, fields=fields), fields)
            with db:
                db.execute("BEGIN IMMEDIATE")
                cursor = db.cursor()
                cursor.row_factory = sqlite3.Row
                current = cursor.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
                if current["stage"] != stage:
                    raise ValueError("The benchmark stage changed during the model turn.")
                observed = action(db, current, answer)
                finished = time.time()
                db.execute("UPDATE local_trial_turns SET outcome='received', finished=? WHERE run_id=? AND stage=?",
                           (finished, run_id, stage))
                if observed.get("stage") == "invalid":
                    db.execute("UPDATE runs SET finished=? WHERE id=?", (finished, run_id))
                    return observed
        return {**observed, "stage": "scored"}
    except (KeyboardInterrupt, ValueError, OSError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        outcome = "interrupted" if isinstance(exc, KeyboardInterrupt) else "failed"
        error = str(exc) or "Interrupted by the caller."
        with db:
            finished = time.time()
            db.execute("UPDATE local_trial_turns SET outcome=?,finished=?,error=? WHERE run_id=? AND stage=?",
                       (outcome, finished, error, run_id, stage))
            db.execute("UPDATE runs SET stage=?,finished=? WHERE id=? AND stage=?",
                       (outcome, finished, run_id, stage))
        return {"run_id": run_id, "stage": outcome, "error": error}
