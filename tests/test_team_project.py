"""A two-process Team Mode project. Fake CLI workers, real Python code and verification commands."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import unittest
from contextlib import closing

from helpers import Sandbox
from test_app import until
from test_step16 import run
from test_supervisor import ACCEPT, kind, started


def app_process(stage, path, workspace):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        box = SimpleNamespace(db=db, workspace=Path(workspace))

        async def exercise(pilot, app):
            if stage == "interrupt":
                await started(pilot, app)
                await until(pilot, lambda: app.job_run and app.job_run.task_id == 2 and
                            app.jobs.newest_attempt(2)["native_id"], timeout=40)
                assert app.jobs.accepted_by(1) == "supervisor"
                os._exit(23)  # only this disposable app dies; no Python shutdown handlers
            await until(pilot, lambda: app.jobs and app.jobs.task(2)["state"] == "interrupted")
            await pilot.press("alt+t")
            await until(pilot, lambda: kind(app) == "job-stopped")
            await pilot.press("s")
            await until(pilot, lambda: 3 in app.owner_needs, timeout=40)
            words, facts, _ = app.end_facts(app.jobs.job(1))
            assert "2 of 3 tasks accepted" in words and "2 checks passed, 1 unverified" in words, words
            assert any("interrupted" in f for f in facts)
            assert app.jobs.tries_used(1) == 2
            assert app.jobs.task(3)["state"] == "awaiting_review" and not app.jobs.accepted_by(3)
        run(box, exercise, size=(146, 50))


class TeamProject(unittest.TestCase):
    def test_wrong_claim_restart_and_human_criterion(self):
        core, cli, manual = "Implement slug", "Expose slug CLI", "Review wording"

        def task(name, agent, model, check, after, criteria):
            return dict(task=name, agent=agent, model=model, why="fixture assignment", check=check,
                        after=after, criteria=criteria)

        plan = [task(core, "codex", "gpt-6.2-sol",
                     "python3 -c \"from slug import slug; assert slug('A  B') == 'a-b'\"",
                     [], "Lowercase words joined by one hyphen"),
                task(cli, "claude", "sonnet",
                     "python3 -c \"import subprocess; "
                     "assert subprocess.check_output(['python3','slug_cli.py','Foo Bar']).strip() == b'foo-bar'\"",
                     [1], "Print the slug of the argument"),
                task(manual, "codex", "gpt-6.2-sol", "", [2], "Owner approves the wording")]
        script = {core: {"write": "slug.py", "on_try": 2, "report": "yes,yes,yes",
                         "contents": {"slug.py": "def slug(s):\n    return '-'.join(s.lower().split())\n"}},
                  cli: {"mode": "hang"}, manual: {"report": "yes,yes,yes"}}
        with Sandbox(FAKE_TEAM_PLAN=json.dumps(plan), FAKE_ADVICE=ACCEPT) as box:
            command = [sys.executable, str(Path(__file__).resolve())]
            for stage, expected in (("interrupt", 23), ("resume", 0)):
                if stage == "resume":
                    script[cli] = {"write": "slug_cli.py", "report": "yes,yes,yes", "contents": {
                        "slug_cli.py": "import sys\nfrom slug import slug\nprint(slug(sys.argv[1]))\n"}}
                result = subprocess.run([*command, stage, str(box.db_path), str(box.workspace)],
                                        env={**os.environ, "FAKE_JOB_SCRIPT": json.dumps(script)},
                                        capture_output=True, text=True, timeout=75)
                self.assertEqual(result.returncode, expected, result.stderr[-3000:])
            checks = box.db.execute("SELECT summary FROM evidence WHERE kind='check' ORDER BY id").fetchall()
            self.assertEqual([c[0].splitlines()[0] for c in checks], ["exit 1", "exit 0", "exit 0"])
            actual = subprocess.check_output([sys.executable, "slug_cli.py", "Another   Example"],
                                             cwd=box.workspace, text=True)
            self.assertEqual(actual.strip(), "another-example")


if __name__ == "__main__":
    app_process(*sys.argv[1:])
