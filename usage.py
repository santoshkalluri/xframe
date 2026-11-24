"""Plan usage per agent and window, exactly as the CLIs report it. Never estimated.

Sources (documented or observable CLI output only):
  Claude Code: the `rate_limit_event` lines of its stream-json output. Each
    `rate_limit_info.unifiedWindows[name]` has `utilization` (the CLI's own
    schema: "the fraction of the window used, usually 0-1"), `resetsAt`, `status`
    (allowed, allowed_warning, rejected). So it is seen after a turn, not before.
  Codex: the app server's `account/rateLimits/read` (in the protocol schema that
    `codex app-server generate-json-schema` prints): `usedPercent`,
    `windowDurationMins`, `resetsAt`, `planType`, `rateLimitReachedType`.
    It can be read at startup without spending a turn.

The latest value per agent and window is kept in SQLite with when it was seen.
"""

import json
import os
import selectors
import sqlite3
import subprocess
import tempfile
import time

from version import VERSION

NAMES = {"seven_day": "7d", "five_hour": "5h"}
LIMITED = ("rejected", "limited")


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


def from_claude(info):
    """Observations from one rate_limit_info object. Missing or odd fields are skipped."""
    out = []
    if not isinstance(info, dict):
        return out
    windows = info.get("unifiedWindows")
    if isinstance(windows, dict):
        for key, data in windows.items():
            if not isinstance(data, dict):
                continue
            fraction = number(data.get("utilization"))
            if fraction is None:
                continue
            out.append({"window": window_name(key), "percent": round(fraction * 100, 1),
                        "resets_at": number(data.get("resetsAt")),
                        "status": str(data.get("status") or "") or None, "plan": None})
    if not out and number(info.get("utilization")) is not None and info.get("rateLimitType"):
        out.append({"window": window_name(info["rateLimitType"]),
                    "percent": round(number(info["utilization"]) * 100, 1),
                    "resets_at": number(info.get("resetsAt")), "status": str(info.get("status") or "") or None,
                    "plan": None})
    # A rejection names its window even when no utilization is attached.
    if info.get("status") in LIMITED and info.get("rateLimitType"):
        name = window_name(info["rateLimitType"])
        if not any(o["window"] == name for o in out):
            out.append({"window": name, "percent": 100.0, "resets_at": number(info.get("resetsAt")),
                        "status": "rejected", "plan": None})
        for item in out:
            if item["window"] == name:
                item["status"] = "rejected"
    return out


def from_codex(snapshot):
    """Observations from an app-server RateLimitSnapshot (primary and secondary windows)."""
    out = []
    if not isinstance(snapshot, dict):
        return out
    reached = snapshot.get("rateLimitReachedType")
    for slot in ("primary", "secondary"):
        data = snapshot.get(slot)
        if not isinstance(data, dict):
            continue
        percent = number(data.get("usedPercent"))
        if percent is None:
            continue
        out.append({"window": window_name(minutes=data.get("windowDurationMins")) if data.get(
                    "windowDurationMins") else slot, "percent": percent,
                    "resets_at": number(data.get("resetsAt")),
                    "status": "limited" if reached or percent >= 100 else "allowed",
                    "plan": snapshot.get("planType") if isinstance(snapshot.get("planType"), str) else None})
    return out


def codex_read(workspace=None, timeout=15):
    """Ask `codex app-server` for the account's rate limits. Returns observations, or [] on any failure."""
    try:
        with tempfile.TemporaryFile() as errors, subprocess.Popen(
            ["codex", "app-server"], cwd=workspace or None, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, bufsize=0,
        ) as process, selectors.DefaultSelector() as ready:
            ready.register(process.stdout, selectors.EVENT_READ)
            pending = bytearray()

            def request(number_, method, params):
                process.stdin.write(json.dumps({"id": number_, "method": method, "params": params}).encode() + b"\n")
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    while b"\n" not in pending:
                        if not ready.select(max(0, deadline - time.monotonic())):
                            return None
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            return None
                        pending.extend(chunk)
                    line, _, rest = pending.partition(b"\n")
                    pending[:] = rest
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(message, dict) and message.get("id") == number_:
                        return message.get("result")
                return None
            try:
                if request(1, "initialize", {"clientInfo": {"name": "xframe", "title": "XFRAME",
                                                             "version": VERSION}}) is None:
                    return []
                process.stdin.write(b'{"method": "initialized"}\n')
                result = request(2, "account/rateLimits/read", None)
            finally:
                process.stdin.close()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
        return from_codex(result.get("rateLimits")) if isinstance(result, dict) else []
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


READERS = {"codex": codex_read}     # agents whose usage can be read without a turn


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
                           (agent, o["window"], o["percent"], o["resets_at"], o["status"], o["plan"], now, source))
        return True
    except sqlite3.Error:
        return False


def latest(db, agent):
    """Rows for one agent, the shortest window first (5h before 7d)."""
    try:
        rows = db.execute("SELECT * FROM usage WHERE agent=?", (agent,)).fetchall()
    except sqlite3.Error:
        return []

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
    if row["status"] in LIMITED or row["percent"] >= 95:
        return "limit"
    if row["percent"] >= 80:
        return "warn"
    return "ok"


def limit_message(db, agent, name):
    """A plain sentence when a stored window says the limit is reached, else None."""
    for row in latest(db, agent):
        if row["status"] in LIMITED or row["percent"] >= 100:
            when = when_text(row["resets_at"])
            return f"{name}'s {row['window']} usage limit is reached" + (f"; it resets {when}." if when else ".")
    return None


def when_text(stamp):
    if not stamp:
        return ""
    moment = time.localtime(stamp)
    if abs(stamp - time.time()) < 86400 * 6:
        return time.strftime("%a %H:%M", moment)
    return time.strftime("%b %d %H:%M", moment)
