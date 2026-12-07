"""Which task may start now. A plain function: no agent is asked anything."""

from controller.store import CHARGED_TRY, limit


def worker_wait(db, job_id):
    """The capacity that blocks this job, if any."""
    running = db.execute("SELECT COUNT(*) FROM attempts WHERE outcome='running'").fetchone()[0]
    cap = limit(db, "running")
    if running >= cap:
        return f"the shared worker limit is {cap} and all slots are in use"
    if db.execute("SELECT 1 FROM attempts a JOIN jobs j ON j.workspace=a.workspace "
                  "WHERE j.id=? AND a.outcome='running'", (job_id,)).fetchone():
        return "another task is running in this folder"
    return None


def next_task(db, job_id=None, *, task_id=None):
    """The id of the task to start now, or None: a ready task of an active job (of `job_id`
    when given), with tries left, in a folder where nothing runs, while fewer tries run than
    the limit. Highest priority first, then the lowest position."""
    running = db.execute("SELECT COUNT(*) FROM attempts WHERE outcome='running'").fetchone()[0]
    if running >= limit(db, "running"):
        return None
    row = db.execute(
        "SELECT t.id FROM job_tasks t JOIN jobs j ON j.id = t.job_id "
        "WHERE t.state = 'ready' AND j.state = 'active' AND (? IS NULL OR j.id = ?) "
        "AND (? IS NULL OR t.id = ?) "
        "AND (SELECT COUNT(*) FROM attempts a WHERE a.task_id = t.id AND a.turn_id IS NOT NULL "
        f"AND (a.outcome!='interrupted' OR {CHARGED_TRY})) < t.max_tries "
        "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.workspace = j.workspace AND a.outcome = 'running') "
        "ORDER BY t.priority DESC, j.id, t.position, t.id LIMIT 1", (job_id, job_id, task_id, task_id)).fetchone()
    return row[0] if row else None
