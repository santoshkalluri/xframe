"""Plan usage per agent and window, exactly as the agent CLIs report it. Never estimated.

Where the numbers come from is each adapter's business (agents/*.py: from a turn's
stream, or read without a turn). This module stores the latest value per agent and
window in SQLite with when it was seen, and judges the level from those numbers only.
"""

import sqlite3
import time

from textsafe import one_line, stored


NAMES = {"seven_day": "7d", "five_hour": "5h"}
LIMITED = ("rejected", "limited")
WINDOW_WORDS = {"7d": "week", "5h": "5 hours"}


class Observations(list):
    """Window readings plus a plan credits update. An empty balance clears it."""

    def __init__(self, windows, credits):
        super().__init__(windows)
        self.credits = credits

    def __bool__(self):
        return True                       # a credits update on its own still gets stored


def tokens_short(count):
    """27k, 258k, 1M, 1.2M: no decimals under a million."""
    if count >= 1_000_000:
        value = count / 1_000_000
        return f"{value:.0f}M" if abs(value - round(value)) < 0.05 else f"{value:.1f}M"
    if count >= 1000:
        return f"{round(count / 1000)}k"
    return str(count)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS usage (
        agent TEXT NOT NULL, window TEXT NOT NULL, percent REAL NOT NULL, resets_at REAL,
        status TEXT, plan TEXT, observed REAL NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY (agent, window))""")


def window_name(key=None, minutes=None):
    if minutes:
        minutes = int(minutes)
        if minutes % 1440 == 0:
            return f"{minutes // 1440}d"
        if minutes % 60 == 0:
            return f"{minutes // 60}h"
        return f"{minutes}m"
    return NAMES.get(str(key), str(key).replace("_", " "))


def number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def store(db, agent, observations, source):
    """Keep the latest per agent and window. Never raises."""
    now = time.time()
    try:
        with db:
            for o in observations:
                db.execute("""INSERT INTO usage(agent, window, percent, resets_at, status, plan, observed, source)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                              ON CONFLICT(agent, window) DO UPDATE SET percent=excluded.percent,
                              resets_at=excluded.resets_at, status=excluded.status,
                              plan=coalesce(excluded.plan, usage.plan), observed=excluded.observed,
                              source=excluded.source""",
                           stored((agent, o["window"], o["percent"], o["resets_at"], o["status"], o["plan"],
                                   now, source)))
            if isinstance(observations, Observations):
                db.execute("""INSERT INTO settings(key, value) VALUES (?, ?)
                              ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                           (f"plan-credits:{agent}", observations.credits))
        return True
    except sqlite3.Error:
        return False


def latest(db, agent):
    """Rows for one agent, the shortest window first (5h before 7d)."""
    try:
        rows = db.execute("SELECT * FROM usage WHERE agent=?", (agent,)).fetchall()
    except sqlite3.Error:
        return []
    # Text read back is shown: an old database may still hold escape sequences.
    rows = [{key: one_line(row[key]) if isinstance(row[key], str) else row[key] for key in row.keys()}
            for row in rows]
    now = time.time()
    for row in rows:
        # A reading from before its window reset says nothing about now: it is kept only as
        # history ("reset" rows are never shown as the current percent, never as a limit).
        row["reset"] = bool(row["resets_at"] and row["resets_at"] <= now)

    def span(row):
        name = row["window"]
        unit = {"m": 1, "h": 60, "d": 1440}.get(name[-1:], 10 ** 6)
        try:
            return int(name[:-1]) * unit
        except ValueError:
            return 10 ** 7
    return sorted(rows, key=span)


def level(row):
    """'limit' (red), 'warn' (amber) or 'ok' — from the reported numbers only."""
    if row.get("reset"):
        return "ok"
    if row["status"] in LIMITED or row["percent"] >= 95:
        return "limit"
    if row["percent"] >= 80:
        return "warn"
    return "ok"


def shows_left(agent):
    import agents
    return agents.known(agent) and agents.get(agent).shows_usage_left


def percent_left(used):
    return min(100, max(0, 100 - used))


def percent_text(used, left, *, compact=False):
    if left:
        return f"{percent_left(used):.0f}% left"
    return f"{used:.0f}%" + ("" if compact else " used")


def reached(row):
    return row["status"] in LIMITED or row["percent"] >= 100


def window_word(window):
    if window in WINDOW_WORDS:
        return WINDOW_WORDS[window]
    return f"other limit ({str(window).replace(' ', '_')})"


def report_rows(rows):
    """The usual windows and any other active warnings, with the week first."""
    return sorted((r for r in (rows or ()) if r["window"] in WINDOW_WORDS or (
        not r.get("reset") and (r["status"] in LIMITED or r["percent"] >= 80))),
        key=lambda r: (r["window"] != "7d", r["window"]))


def plan_credits(db, status):
    if status.folder_login or (status.account or {}).get("billed") is True:
        return ""
    try:
        row = db.execute("SELECT value FROM settings WHERE key=?", (f"plan-credits:{status.id}",)).fetchone()
    except sqlite3.Error:
        return ""
    return one_line(row[0]) if row else ""


def limit_message(db, agent, name):
    """A plain sentence when a stored window says the limit is reached, else None."""
    for row in latest(db, agent):
        if row["reset"]:
            continue
        if row["status"] in LIMITED or row["percent"] >= 100:
            when = when_text(row["resets_at"])
            window = {"7d": "weekly", "5h": "5-hour"}.get(row["window"], row["window"])
            return f"{name}'s {window} usage limit is reached" + (f"; it resets {when}." if when else ".")
    return None


def when_day(stamp):
    """The reset day without its clock time: 'Mon' within six days, else 'Dec 02'."""
    if not stamp:
        return ""
    moment = time.localtime(stamp)
    return time.strftime("%a" if abs(stamp - time.time()) < 86400 * 6 else "%b %d", moment)


def when_text(stamp):
    if not stamp:
        return ""
    moment = time.localtime(stamp)
    if abs(stamp - time.time()) < 86400 * 6:
        return time.strftime("%a %H:%M", moment)
    return time.strftime("%b %d %H:%M", moment)
