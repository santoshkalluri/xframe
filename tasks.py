"""Operator-driven task sessions and review history."""

import sessions
from datetime import datetime
from pathlib import Path

from terminal_ui import choose


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY, objective TEXT NOT NULL, workspace TEXT NOT NULL,
            agent TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open'
        );
        CREATE TABLE IF NOT EXISTS task_events (
            id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
            stamp TEXT NOT NULL, message TEXT NOT NULL
        );
    """)


def record(db, task_id, message):
    db.execute("INSERT INTO task_events(task_id, stamp, message) VALUES (?, ?, ?)",
               (task_id, datetime.now().astimezone().isoformat(timespec="seconds"), message))


def new_task(db, objective, agent=None):
    if agent is None:
        index = choose("Assign task", ["Claude Code", "Codex"])
        if index is None:
            return
        agent = ("claude", "codex")[index]
    with db:
        task_id = db.execute(
            "INSERT INTO tasks(objective, workspace, agent) VALUES (?, ?, ?)",
            (objective, str(Path.cwd()), agent),
        ).lastrowid
        record(db, task_id, "Task created")
    task_view(db, task_id)


def browse(db, *, resume=False):
    if resume:
        rows = db.execute("SELECT * FROM tasks WHERE workspace=? AND state='open' ORDER BY id DESC",
                          (str(Path.cwd()),)).fetchall()
    else:
        rows = db.execute("SELECT * FROM tasks ORDER BY (state='closed'), id DESC").fetchall()
    if not rows:
        print("\n  No open tasks here." if resume else "\n  No saved tasks yet.")
        return
    index = choose("Saved tasks", [f"#{r['id']}  {r['state']}  {r['objective']}" for r in rows])
    if index is not None:
        task_view(db, rows[index]["id"])


def launch(db, task, history):
    notes = [entry["message"] for entry in history if entry["message"].startswith("Note: ")]
    prompt = "\n\n".join([task["objective"], *notes])
    try:
        sessions.initialize(db)
        row = db.execute("SELECT native_id FROM agent_sessions WHERE task_id=?", (task["id"],)).fetchone()
        if row:
            session_id, fresh, prompt = row[0], False, ""
        else:
            session_id = sessions.create_session(db, task["agent"], task["workspace"],
                                                 sessions.title_for(prompt, task["agent"]), task["id"])
            fresh = True
        with sessions.session_lock(db, session_id) as lock_fds:
            code = sessions.run_native(sessions.native_argv(task["agent"], session_id, fresh, prompt),
                                       task["workspace"], lock_fds)
        sessions.finish_session(db, session_id, code)
    except (sessions.ProtocolError, OSError) as exc:
        print(f"  Session error: {exc}")
        session_id = None
    if session_id:
        with db:
            record(db, task["id"], f"Returned from session {session_id}")


def task_view(db, task_id):
    while True:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        history = db.execute("SELECT stamp, message FROM task_events WHERE task_id=? ORDER BY id",
                             (task_id,)).fetchall()
        print(f"\n  Task #{task_id}   {task['state'].upper()}\n  {task['objective']}")
        print(f"  {task['agent']}   {task['workspace']}\n")
        for event in history:
            print(f"  {event['stamp'][:16].replace('T', ' ')}  {event['message']}")
        if task["state"] == "closed":
            return
        pick = choose("Task actions", ["Open assigned agent", "Add progress note",
                                       "Finish after review", "Back to workspace"])
        if pick in (None, 3):
            return
        if pick == 0:
            launch(db, task, history)
            continue
        question = "Review result" if pick == 2 else "Progress or work remaining"
        note = input(f"  {question} (Enter to cancel)\n  > ").strip()
        if note:
            with db:
                if pick == 2:
                    db.execute("UPDATE tasks SET state='closed' WHERE id=?", (task_id,))
                    record(db, task_id, "Review: " + note)
                else:
                    record(db, task_id, "Note: " + note)
