"""Tracked tasks and their timeline. No printing here."""

from datetime import datetime

from textsafe import path_key, stored
from redact import terminal
import sessions

# Stored states today are 'open' and 'closed'. Later lifecycle states slot in here.
FINISHED = {"closed", "completed", "cancelled"}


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
               stored((task_id, datetime.now().astimezone().isoformat(timespec="seconds"), terminal(message))))


def create(db, objective, workspace, agent):
    with db:
        task_id = db.execute("INSERT INTO tasks(objective, workspace, agent) VALUES (?, ?, ?)",
                             stored((terminal(objective), path_key(workspace), agent))).lastrowid
        record(db, task_id, "Task created")
    return task_id


def get(db, task_id):
    return db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()


def events(db, task_id):
    return db.execute("SELECT stamp, message FROM task_events WHERE task_id=? ORDER BY id",
                      (task_id,)).fetchall()


def last_activity(db, task_id):
    row = db.execute("SELECT max(stamp) FROM task_events WHERE task_id=?", (task_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(row[0]).timestamp()
    except ValueError:
        return None


def listing(db, workspace=None):
    """Open first, then by latest activity."""
    query = """SELECT tasks.*, (SELECT max(id) FROM task_events e WHERE e.task_id=tasks.id) AS last
               FROM tasks"""
    params = ()
    if workspace is not None:
        query += " WHERE workspace=?"
        params = (path_key(workspace),)
    query += f" ORDER BY (state IN ({','.join('?' * len(FINISHED))})), last DESC, id DESC"
    params = (*params, *sorted(FINISHED))
    return db.execute(query, params).fetchall()


def add_note(db, task_id, note):
    with db:
        record(db, task_id, "Note: " + note)


def finish(db, task_id, review):
    with db:
        db.execute("UPDATE tasks SET state='closed' WHERE id=?", (task_id,))
        record(db, task_id, "Review: " + review)


def reopen(db, task_id):
    with db:
        db.execute("UPDATE tasks SET state='open' WHERE id=?", (task_id,))
        record(db, task_id, "Reopened")


def assign(db, task_id, agent):
    with db:
        db.execute("UPDATE tasks SET agent=? WHERE id=?", (agent, task_id))
        import agents
        record(db, task_id, f"Assigned to {agents.name(agent)}")


def linked_session(db, task_id):
    """The session opened for this task, if any (agent_sessions.task_id)."""
    sessions.initialize(db)
    return db.execute("SELECT * FROM agent_sessions WHERE task_id=?", (task_id,)).fetchone()


def prompt(db, task_id):
    """The first message for a task's new session: the objective and the notes so far."""
    task = get(db, task_id)
    notes = [e["message"][6:] for e in events(db, task_id) if e["message"].startswith("Note: ")]
    return "\n\n".join([task["objective"], *notes])


def summary(db, workspace):
    """(open, finished, running): running = unfinished tasks whose session is locked right now."""
    counts = dict(db.execute("SELECT state, count(*) FROM tasks WHERE workspace=? GROUP BY state",
                             (path_key(workspace),)).fetchall())
    finished = sum(n for state, n in counts.items() if state in FINISHED)
    running = 0
    for row in db.execute("""SELECT s.native_id, t.state FROM agent_sessions s JOIN tasks t
                             ON t.id=s.task_id WHERE t.workspace=?""", (path_key(workspace),)).fetchall():
        if row[1] not in FINISHED and sessions.is_locked(row[0]):
            running += 1
    return sum(counts.values()) - finished, finished, running
