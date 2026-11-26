"""Walk one Phase 2 job by hand, without the screen, on a scratch database.

Meant for the stand-in agents (tests/fakes). Set them up once in your shell, for example:

    S=/tmp/jobdev; mkdir -p $S/bin $S/fake $S/work $S/claude $S/codex
    ln -sf "$PWD/tests/fakes/claude" "$PWD/tests/fakes/codex" $S/bin/
    echo '{"projects": {"'$S'/work": {"hasTrustDialogAccepted": true}}}' > $S/claude/.claude.json
    printf '[projects."%s/work"]\\ntrust_level = "trusted"\\n' $S > $S/codex/config.toml
    export PATH=$S/bin:$PATH FAKE_STATE=$S/fake CLAUDE_CONFIG_DIR=$S/claude CODEX_HOME=$S/codex

Then:
    python3 tools/job_dev.py --db $S/jobs.db new --folder $S/work --text "tidy the notes" plan.json
    python3 tools/job_dev.py --db $S/jobs.db approve 1
    python3 tools/job_dev.py --db $S/jobs.db run 1          # the next task of job 1, one try
    python3 tools/job_dev.py --db $S/jobs.db show 1
    python3 tools/job_dev.py --db $S/jobs.db accept TASK | reject TASK --note "..." | again TASK
    python3 tools/job_dev.py --db $S/jobs.db recover

plan.json is a list like an agent's answer: [{"task": "...", "agent": "claude", "after": [], "check": "..."}]
Session locks go next to the scratch database (XFRAME_STATE_DIR), never to ~/.local/state/xframe.
"""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--db", required=True, help="a scratch database file")
    parser.add_argument("--by", default="owner", help="who approves, reviews, says again")
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("new")
    new.add_argument("--folder", required=True)
    new.add_argument("--text", required=True, help="the job's description")
    new.add_argument("plan", help="a JSON file shaped like an agent's task list")
    commands.add_parser("approve").add_argument("job", type=int)
    commands.add_parser("run").add_argument("job", type=int)
    commands.add_parser("show").add_argument("job", type=int)
    commands.add_parser("accept").add_argument("task", type=int)
    reject = commands.add_parser("reject")
    reject.add_argument("task", type=int)
    reject.add_argument("--note", default="")
    commands.add_parser("again").add_argument("task", type=int)
    commands.add_parser("recover")
    args = parser.parse_args()

    database = Path(args.db).resolve()
    if database.parent == (ROOT / "database").resolve():
        sys.exit("Refused: that is xframe's own database folder. Use a scratch file.")
    os.environ.setdefault("XFRAME_STATE_DIR", str(database.parent / (database.name + ".state")))

    import agents
    from controller import plan, schedule
    from controller.run import TryRun
    from controller.store import Refused, open_store, recover

    db = sqlite3.connect(database)
    db.row_factory = sqlite3.Row
    store = open_store(db)                       # stale tries are interrupted first
    try:
        if args.command == "new":
            tasks = plan.parse_plan(Path(args.plan).read_text(), agents.ids())
            job = store.create_job(args.text, Path(args.folder).resolve(), tasks, by=args.by)
            print(f"job {job} made (draft): {len(tasks)} tasks. Next: approve {job}")
        elif args.command == "approve":
            store.approve_job(args.job, by=args.by)
            print(f"job {args.job} approved (its check commands too)")
            show(store, args.job)
        elif args.command == "run":
            task_id = schedule.next_task(db, args.job)
            if task_id is None:
                print("nothing may start now (no ready task, or something is running)")
                return
            task = store.task(task_id)
            print(f"task {task_id}: {task['description']} ({task['agent']}), try "
                  f"{len(store.attempts(task_id)) + 1} of {task['max_tries']}")
            asyncio.run(run(TryRun(store, task_id)))
            show(store, args.job)
        elif args.command == "show":
            show(store, args.job)
        elif args.command in ("accept", "reject"):
            newest = store.newest_attempt(args.task)
            if newest is None:
                sys.exit(f"task {args.task} has no try")
            if args.command == "accept":
                store.accept(args.task, newest["id"], by=args.by)
            else:
                store.reject(args.task, newest["id"], by=args.by, note=args.note)
            show(store, store.task(args.task)["job_id"])
        elif args.command == "again":
            store.again(args.task, by=args.by)
            show(store, store.task(args.task)["job_id"])
        elif args.command == "recover":
            print("interrupted now:", recover(store) or "nothing (open_store already did it, or none was stale)")
    except (Refused, plan.PlanError) as exc:
        sys.exit(f"Refused: {exc}")


async def run(runner):
    from agents import base as ev
    async for event in runner.events():
        if isinstance(event, ev.Tool) and event.state == "running":
            print(f"  tool  {event.name} {event.summary}")
        elif isinstance(event, ev.Text):
            print(f"  text  {event.text[:200]!r}")
        elif isinstance(event, ev.Error):
            print(f"  error {event.text}")
        elif isinstance(event, ev.Exit):
            print(f"  exit  code {event.code}{' (interrupted)' if event.interrupted else ''}")
    print(f"try {runner.attempt_id}: {runner.outcome}")


def show(store, job_id):
    job = store.job(job_id)
    if job is None:
        print(f"no job {job_id}")
        return
    print(f"\njob {job_id} [{job['state']}] {job['description']}")
    for task in store.tasks(job_id):
        needs = store.needs(task["id"])
        check = task["check_command"] or "-"
        approved = "approved" if store.check_is_approved(task) else "NOT approved" if task["check_command"] else ""
        print(f"  task {task['id']} [{task['state']}] {task['description']} ({task['agent']})"
              f"{'  after ' + ', '.join(map(str, needs)) if needs else ''}  check: {check} {approved}")
        for attempt in store.attempts(task["id"]):
            tokens = "unknown" if attempt["tokens"] is None else attempt["tokens"]
            print(f"    try {attempt['number']} (id {attempt['id']}) {attempt['outcome']}  model {attempt['model']}"
                  f"  tokens {tokens}  turn {attempt['turn_id']}")
            for row in store.evidence(attempt["id"]):
                where = f" [{row['location']}]" if row["location"] else ""
                digest = f" sha256 {row['hash'][:12]}" if row["hash"] else ""
                print(f"      {row['kind']}/{row['source']}{where}{digest}: "
                      f"{' / '.join(row['summary'].splitlines())[:160]}")
        for review in store.reviews(task["id"]):
            print(f"    review of try id {review['attempt_id']}: {review['decision']} by {review['by']}"
                  f"{': ' + review['note'] if review['note'] else ''}")
    print("  events:")
    for event in store.events(job_id):
        payload = json.loads(event["payload"])
        print(f"    {event['id']:>4} {event['kind']:<16} {event['source']:<6} task {event['task_id']} "
              f"try {event['attempt_id']} {json.dumps(payload)[:100]}")


if __name__ == "__main__":
    main()
