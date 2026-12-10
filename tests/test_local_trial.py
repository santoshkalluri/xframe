"""Exercise the Ollama protocol on loopback, the bundled Python fixture and persisted turn evidence."""

import hashlib
import json
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import ROOT

import bench
import local_trial


def reply(content, counts=True):
    body = {"model": "fixture-model:latest", "done": True, "message": {"role": "assistant", "content": content}}
    if counts:
        body.update(prompt_eval_count=81, eval_count=12)
    return 200, body


@contextmanager
def backend(path, replies):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with closing(sqlite3.connect(path)) as db:
                commitment = db.execute("SELECT runs.stage, local_trial_turns.outcome FROM runs "
                                        "JOIN local_trial_turns ON runs.id=run_id AND runs.stage=local_trial_turns.stage"
                                        ).fetchone()
            calls.append((self.path, body, commitment))
            status, data = replies[len(calls)-1]
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield calls, SimpleNamespace(case="a", model="fixture-model", port=server.server_port)
        finally:
            server.shutdown()
            thread.join()


class LocalTrial(unittest.TestCase):
    def test_reopening_a_live_and_then_killed_runtime(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            server.settimeout(8)
            path = Path(folder) / "run.db"
            cmd = [sys.executable, str(ROOT / "cli.py"), "--json", "--db", str(path)]
            with subprocess.Popen([*cmd, "local-trial", "--model", "fixture", "--port", str(server.getsockname()[1])],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
                try:
                    connection, _ = server.accept()
                    with connection, closing(sqlite3.connect(path)) as db:
                        run_id, = db.execute("SELECT id FROM runs").fetchone()
                        current = json.loads(subprocess.check_output([*cmd, "show", run_id], text=True))
                        self.assertEqual(current["stage"], "predict")
                        external = subprocess.run([*cmd, "observe", run_id, "--prediction", "blue"],
                                                  capture_output=True, text=True)
                        self.assertNotEqual(external.returncode, 0)
                        self.assertIn("runtime supplies", external.stderr)
                finally:
                    process.kill()
                    process.wait(timeout=5)
            recovered = json.loads(subprocess.check_output([*cmd, "show", run_id], text=True))
            self.assertEqual(recovered["stage"], "interrupted")
            self.assertEqual(recovered["runtime_turns"][0]["outcome"], "interrupted")
            self.assertIsNone(recovered["scores"])

    def test_two_observed_turns_score_the_real_fixture(self):
        prediction = '{"prediction":"blue"}'
        answer = '{"answer":"green","quote":"worker.after=green"}'
        replies = [reply(prediction), reply(answer, counts=False)]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "runs.db"
            with backend(path, replies) as (calls, args), closing(sqlite3.connect(path)) as db:
                result = local_trial.run(db, args)
            self.assertEqual(result["stage"], "scored")
            self.assertEqual(result["scores"], {"prediction_correct": False, "observed_answer_correct": True,
                                               "citation_supports_answer": True})
            self.assertEqual([c[2] for c in calls], [("predict", "running"), ("submit", "running")])
            for endpoint, body, _ in calls:
                self.assertEqual(endpoint, "/api/chat")
                self.assertEqual(body["stream"], False)
                self.assertEqual(body["options"]["temperature"], 0)
                self.assertNotIn("tools", body)
                self.assertNotIn(folder, str(body))
            self.assertNotIn("worker.after=green", calls[0][1]["messages"][0]["content"])
            self.assertIn("worker.after=green", calls[1][1]["messages"][0]["content"])
            with closing(sqlite3.connect(path)) as db:
                db.row_factory = sqlite3.Row
                stored = bench.report(db.execute("SELECT * FROM runs WHERE id=?", (result["run_id"],)).fetchone())
                self.assertEqual((stored["agent"], stored["config"]), ("ollama/fixture-model", "local-json-v1"))
                self.assertEqual(stored["evidence"]["exit_code"], 0)
                self.assertEqual(stored["evidence"]["stdout"], "worker.before=blue\nsettings.after=green\nworker.after=green\n")
                records = local_trial.turns(db, result["run_id"])
                self.assertEqual([r["content"] for r in records], [prediction, answer])
                self.assertEqual([(r["tokens_in"], r["tokens_out"]) for r in records], [(81, 12), (None, None)])
                for row, (_, body) in zip(records, replies):
                    self.assertEqual((row["outcome"], row["model"]), ("received", "fixture-model:latest"))
                    self.assertEqual(row["response_sha256"], hashlib.sha256(json.dumps(body).encode()).hexdigest())
                    self.assertEqual(json.loads(row["response"]), body)
                    self.assertGreaterEqual(row["finished"], row["started"])

    def test_failed_backend_or_unusable_reply_leaves_no_scores(self):
        for failure in ((503, {"error": "busy"}), reply('{"prediction":"yellow"}')):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "runs.db"
                with backend(path, [failure]) as (_, args), closing(sqlite3.connect(path)) as db:
                    result = local_trial.run(db, args)
                    self.assertEqual(result["stage"], "failed")
                    self.assertEqual(db.execute("SELECT stage,scores,evidence FROM runs").fetchone(), ("failed", None, None))
                    record, = local_trial.turns(db, result["run_id"])
                    self.assertEqual(record["outcome"], "failed")
                    self.assertEqual(record["http_status"], failure[0])
                    self.assertEqual(json.loads(record["response"]), failure[1])
                    self.assertEqual(record["error"], result["error"])

    def test_interruption_is_recorded_separately(self):
        with closing(sqlite3.connect(":memory:")) as db, patch.object(local_trial, "_request", side_effect=KeyboardInterrupt):
            result = local_trial.run(db, SimpleNamespace(case="b", model="fixture-model"))
            self.assertEqual(result["stage"], "interrupted")
            self.assertEqual(db.execute("SELECT stage,scores FROM runs").fetchone(), ("interrupted", None))
            record, = local_trial.turns(db, result["run_id"])
            self.assertEqual((record["outcome"], record["content"], record["tokens_in"]), ("interrupted", None, None))
