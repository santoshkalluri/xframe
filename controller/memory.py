"""Current owner decisions and worker handovers, scoped to a job in the controller's book."""

import time

import redact
from controller.store import Refused, evidence_integrity
from textsafe import stored


DECISIONS = """CREATE TABLE IF NOT EXISTS job_decisions (
    id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES jobs(id),
    text TEXT NOT NULL, stamp REAL NOT NULL, supersedes INTEGER UNIQUE REFERENCES job_decisions(id)
)"""
CURRENT = """SELECT d.id, d.text, d.stamp, d.supersedes FROM job_decisions d
    WHERE d.job_id=? AND NOT EXISTS (SELECT 1 FROM job_decisions newer WHERE newer.supersedes=d.id)"""


def record_decision(store, job_id, text, *, supersedes=None):
    """Append an owner decision. Replacing a decision requires its current ID in this job."""
    text = redact.text(stored(text or "")).strip()
    if not text:
        raise Refused("Enter the decision you want the workers to follow.")
    with store._tx():
        store._open_job(job_id)
        store.db.execute(DECISIONS)
        store.db.execute("CREATE INDEX IF NOT EXISTS decisions_job ON job_decisions(job_id,id)")
        if supersedes is not None and not store._row(CURRENT + " AND d.id=?", (job_id, supersedes)):
            raise Refused(f"Decision #{supersedes} is not a current decision of job #{job_id}.")
        decision_id = store.db.execute("INSERT INTO job_decisions(job_id,text,stamp,supersedes) "
                                       "VALUES (?,?,?,?)", (job_id, text, time.time(), supersedes)).lastrowid
        store._event("decision.recorded", "user", job_id, decision=decision_id, supersedes=supersedes)
    return decision_id


def active_decisions(store, job_id):
    if not store._row("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_decisions'"):
        return []
    return store._rows(CURRENT + " ORDER BY d.id", (job_id,))


def _result(store, task):
    """Only the last finished try. Never copy transcript text or a worker claim into the result."""
    attempt = store._row("SELECT * FROM attempts WHERE task_id=? AND finished IS NOT NULL "
                         "ORDER BY number DESC LIMIT 1", (task["id"],))
    if not attempt:
        return []
    status, reason = store.team_verification(task, attempt)
    line = f"Try #{attempt['id']} {attempt['outcome']}. Check {status}"
    if reason:
        line += f" ({reason})"
    checks = store._rows("SELECT id FROM evidence WHERE attempt_id=? AND kind='check' AND source='xframe_saw' "
                         "ORDER BY id", (attempt["id"],))
    if checks:
        line += " · " + ", ".join(f"evidence #{row['id']}" for row in checks)
    files = store._rows("SELECT * FROM evidence WHERE attempt_id=? AND kind='file' AND source='xframe_saw' "
                        "ORDER BY id LIMIT 5", (attempt["id"],))
    if files:
        paths = ", ".join(f"{row['location']} (evidence #{row['id']})" if evidence_integrity(row) == "matches"
                          else f"unverified evidence #{row['id']}" for row in files[:4])
        line += f"\nObserved file changes: {paths}" + (", …" if len(files) > 4 else "")
    return [line]


def handover(store, job_id, task_id=None):
    """Build current job context from the book at the time of dispatch or inspection."""
    job = store.job(job_id)
    if job is None:
        raise Refused(f"There is no job {job_id}.")
    lines = [f"The job: {job['description']}"]
    if job["constraints"]:
        lines.append(f"Constraints: {job['constraints']}")
    if job["criteria"]:
        lines.append(f"Job acceptance criteria: {job['criteria']}")
    decisions = active_decisions(store, job_id)
    if decisions:
        lines.append("Current owner decisions (these take precedence over earlier decisions in the conversation):")
        for decision in decisions:
            replaces = f" (replaces #{decision['supersedes']})" if decision["supersedes"] is not None else ""
            lines.append(f"  #{decision['id']}{replaces} {decision['text']}")
    if task_id is None:
        tasks = store.tasks(job_id)
    else:
        task = store.task(task_id)
        if task is None or task["job_id"] != job_id:
            raise Refused(f"Task #{task_id} does not belong to job #{job_id}.")
        lines.append(f"Your task: {task['description']}")
        if task["criteria"] or job["criteria"]:
            lines.append(f"It is done when: {task['criteria'] or job['criteria']}")
        lines.extend(_result(store, task))
        tasks = store._rows("SELECT t.* FROM task_needs n JOIN job_tasks t ON t.id=n.needs_id "
                            "WHERE n.task_id=? AND t.job_id=? ORDER BY t.position,t.id", (task_id, job_id))
    for task in tasks:
        role = "Dependency" if task_id is not None else "Task"
        lines.append(f"{role} #{task['id']} ({task['state']}): {task['description']}")
        if task_id is None:
            if task["criteria"]:
                lines.append(f"It is done when: {task['criteria']}")
            needs = store.needs(task["id"])
            if needs:
                lines.append("Depends on: " + ", ".join(f"#{needed}" for needed in needs))
        lines.extend(_result(store, task))
    return "\n".join(lines)
