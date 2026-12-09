"""Local calendar summaries of finished chat turns and the evidence saved with them."""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time
from itertools import groupby
import json
from statistics import median
from textwrap import wrap

import history
from textsafe import one_line, path_key


FIELDS = (
    "replies", "failed", "stopped_by_owner", "tool_calls", "failed_tool_calls",
    "mcp_calls", "hooks_blocked", "checks_passed", "checks_failed", "files_changed",
    "compactions", "hints_offered", "hints_used", "knowledge_offered", "knowledge_used",
    "review_requests", "accepted", "needs_revision", "insufficient_evidence", "incorrect_conclusion",
    "blocked", "human_judgment_required", "no_verdict", "unrecognized_verdict",
    "review_failed", "review_interrupted", "review_outcome_missing",
)

# Leave text, tool output and other bulky stream events out of the result set.
ROWS = """
    SELECT t.id, t.agent, s.workspace, t.started, t.finished, t.outcome, e.kind, e.payload
      FROM turns t JOIN agent_sessions s ON s.native_id=t.native_id
      LEFT JOIN turn_events e ON e.turn_id=t.id AND e.kind IN
          ('user','tool_start','tool_end','exit','result','notice','chat_evidence','hook','owner_stop','recovered')
     WHERE t.finished>=? AND t.finished<=? AND t.task_id IS NULL AND s.task_id IS NULL
       AND t.outcome IN ('completed','failed','crashed','interrupted')
       {attempt_filter}
     ORDER BY t.id, e.seq
"""


def _object(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _failed(item):
    return item.get("state") == "error" or item.get("exit_code") not in (None, 0)


def _guidance(users, modern):
    offered = used = lines = ran = 0
    hint_known = knowledge_known = modern
    use_known = knowledge_use_known = True
    for user in users:
        hint = user.get("skill_hint")
        hint_known |= any(key in user for key in ("skill_hint", "skill_why", "skill_ordinary"))
        if isinstance(hint, dict) and hint.get("kind") != "reminder" and hint.get("skill_cue", True):
            offered += 1
            use_known &= user.get("skill_used") is not None
            used += bool(user.get("skill_used"))
        receipt = user.get("knowledge")
        if isinstance(receipt, dict) and isinstance(receipt.get("offered"), list):
            knowledge_known = True
            names = receipt["offered"]
            runs = receipt.get("runs")
            knowledge_use_known &= not names or isinstance(runs, dict)
            runs = runs if isinstance(runs, dict) else {}
            lines += len(names)
            # The unit is an offered line. Re-running its command does not use two lines.
            ran += sum(bool(runs.get(name)) for name in names if isinstance(name, str))
    return dict(hints_offered=offered if hint_known else None,
                hints_used=used if hint_known and use_known else None,
                knowledge_offered=lines if knowledge_known else None,
                knowledge_used=ran if knowledge_known and knowledge_use_known else None)


def _review(db, cache, turn, source, outcome):
    if outcome in ("failed", "crashed"):
        return "review_failed"
    if outcome == "interrupted":
        return "review_interrupted"
    if source not in cache:
        # Verdicts live on the reviewed reply, which may predate the report.
        verdicts = {}
        for (raw,) in db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='chat_review' "
                                 "ORDER BY seq", (source,)):
            data = _object(raw)
            if type(data.get("reviewer_turn")) is int:
                verdicts[data["reviewer_turn"]] = data.get("reviewer_verdict", data.get("verdict"))
        cache[source] = verdicts
    verdict = cache[source].get(turn)
    if not isinstance(verdict, str):
        return "review_outcome_missing"
    if verdict in ("insufficient evidence", "incorrect conclusion", "blocked", "human judgment required"):
        return verdict.replace(" ", "_")
    return {"accepted": "accepted", "needs revision": "needs_revision",
            "none given": "no_verdict"}.get(verdict, "unrecognized_verdict")


def _turn(db, rows, review_cache):
    users, tools, boundaries = [], {}, set()
    book, result, exit_event = {}, {}, {}
    mcp_ids, hooks = set(), {}
    owner_stop = recovered = False
    for turn, agent, folder, started, finished, outcome, kind, raw in rows:
        data = _object(raw) if raw is not None else {}
        if kind == "user":
            if data.get("plan") or data.get("advice"):
                return None
            users.append(data)
        elif kind in ("tool_start", "tool_end") and isinstance(data.get("id"), (str, int)):
            key = data["id"]
            if isinstance(data.get("mcp"), dict):
                mcp_ids.add(key)
            tools.setdefault(key, {})
            if kind == "tool_end":
                tools[key] = data
        elif kind == "hook":
            history.merge_hook(hooks, data)
        elif kind == "notice":
            compact = data.get("compaction")
            if isinstance(compact, dict) and isinstance(compact.get("boundary_id"), str):
                if compact["boundary_id"] and not compact.get("warning"):
                    boundaries.add(compact["boundary_id"])
        elif kind == "result":
            result = data
        elif kind == "recovered":
            recovered = True
        elif kind == "owner_stop":
            owner_stop = True
        elif kind == "exit":
            exit_event = data
        elif kind == "chat_evidence":
            book = data

    modern = isinstance(book.get("mcp_calls"), list)
    partial = set()
    # A hard close can leave live receipts without the end-of-reply book.
    if not modern and mcp_ids:
        partial.add("mcp_calls")
    hook_rows = book.get("hooks")
    if not isinstance(hook_rows, list):
        hook_rows = list(hooks.values()) if hooks else None
        if hooks:
            partial.add("hooks_blocked")
    if any(hook.get("blocked") is None for hook in hook_rows or () if isinstance(hook, dict)):
        partial.add("hooks_blocked")
    stop = 0
    if outcome == "interrupted":
        stop = 1 if owner_stop else exit_event.get("interrupted")
        if stop is not None:
            stop = int(bool(stop))
    values = dict.fromkeys(FIELDS, 0)
    values.update(replies=1, failed=int(outcome in ("failed", "crashed")),
                  stopped_by_owner=stop,
                  mcp_calls=len(book["mcp_calls"]) if modern else len(mcp_ids) or None,
                  hooks_blocked=(sum(hook.get("blocked") is True for hook in hook_rows if isinstance(hook, dict))
                                 if isinstance(hook_rows, list) else None),
                  compactions=len(boundaries) if boundaries or modern else None)
    values.update(_guidance(users, modern))

    streamed = _count(exit_event.get("tools"))
    calls = len(tools) if tools else streamed
    values["tool_calls"] = 0 if modern and calls is None else calls
    blocked = {key for key, end in tools.items() if end.get("hook_blocked") is True}
    if agent == "claude" and not modern:
        # Earlier Claude streams saved a PreToolUse block as an ordinary error result.
        blocked.update(key for key, end in tools.items() if history.legacy_hook_block(end))
    failed = sum(_failed(end) for key, end in tools.items() if key not in blocked)
    if (not tools and streamed) or not all(tools.values()):
        partial.add("failed_tool_calls")
    values["failed_tool_calls"] = failed if values["tool_calls"] is not None else None

    commands = book.get("commands")
    if isinstance(commands, list):
        checks = [cmd for cmd in commands if isinstance(cmd, dict) and cmd.get("check")
                  and cmd.get("id") not in blocked]
        values["checks_failed"] = sum(_failed(cmd) for cmd in checks)
        values["checks_passed"] = sum(not _failed(cmd) and (cmd.get("exit_code") == 0 or cmd.get("state") == "ok")
                                      for cmd in checks)
    else:
        values.update(checks_passed=None, checks_failed=None)
    files = book.get("files")
    if isinstance(files, list):
        if book.get("files_note") or book.get("files_checked") is False:
            partial.add("files_changed")
        values["files_changed"] = sum(isinstance(item, dict) and item.get("kind") not in (None, "reported")
                                      for item in files)
    else:
        values["files_changed"] = None

    source = next((u["review_turn"] for u in users if type(u.get("review_turn")) is int), None)
    if source is not None:
        values["review_requests"] = 1
        values[_review(db, review_cache, turn, source, outcome)] = 1
    elif not users and not modern:
        for field in FIELDS[FIELDS.index("review_requests"):]:
            values[field] = None

    duration = finished - started if finished >= started else None
    if not recovered and outcome == "interrupted" and not exit_event:
        # Before the recovery receipt, the stored end was copied from the last event or the start.
        recovered = finished == started or bool(db.execute(
            "SELECT 1 FROM turn_events WHERE turn_id=? AND stamp=? LIMIT 1", (turn, finished)).fetchone())
    if recovered:
        duration = None
        finished = started
        partial.add("replies")
    tokens = {key: _count(result.get(key)) for key in ("tokens_in", "tokens_out")}
    return folder, finished, agent, duration, values, tokens, partial


class _Bucket:
    def __init__(self):
        self.total = Counter()
        self.missing = Counter()
        self.durations = []
        self.agents = defaultdict(Counter)

    def add(self, agent, duration, values, tokens, partial):
        if partial:
            self.missing.update(partial)
        for key, value in values.items():
            if value is None:
                self.missing[key] += 1
            elif value:
                self.total[key] += value
        if duration is not None:
            self.durations.append(duration)
        else:
            self.missing["duration"] += 1
        counts = self.agents[agent]
        counts["replies"] += 1
        for key, value in tokens.items():
            if value is None:
                counts[key + "_missing"] += 1
            else:
                counts[key] += value

    def combine(self, other):
        """Fold disjoint folder/date buckets after reading the history once."""
        self.total.update(other.total)
        self.missing.update(other.missing)
        self.durations.extend(other.durations)
        for agent, counts in other.agents.items():
            self.agents[agent].update(counts)

    def summary(self):
        values = {key: (None if not self.total[key] and self.missing[key] and self.missing[key] == self.total["replies"]
                        else self.total[key]) for key in FIELDS}
        values.update(median_seconds=median(self.durations) if self.durations else None,
                      longest_seconds=max(self.durations, default=None), not_recorded=dict(self.missing))
        agents = {}
        for name, counts in sorted(self.agents.items()):
            agents[name] = {key: (None if counts[key + "_missing"] == counts["replies"] else counts[key])
                            for key in ("tokens_in", "tokens_out")}
            agents[name]["not_recorded"] = {key: counts[key + "_missing"] for key in ("tokens_in", "tokens_out")
                                           if counts[key + "_missing"]}
        values["agents"] = agents
        return values


def report(db, folder, days=7, *, now=None):
    """The current folder and all folders, through now, using local midnight boundaries."""
    if type(days) is not int or days < 1:
        raise ValueError("--days must be a positive whole number")
    end = datetime.now() if now is None else datetime.fromtimestamp(now)
    today = end.date()
    first = date.fromordinal(max(1, today.toordinal() - days + 1))
    midnight = datetime.combine(today, time.min).timestamp()
    # Epoch zero precedes the application's earliest possible saved turn.
    start = datetime.combine(first, time.min).timestamp() if first.year >= 1970 else 0
    here = path_key(folder)
    here_today, here_earlier, away_today, away_earlier = (_Bucket() for _ in range(4))
    if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='turns'").fetchone():
        has_attempts = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone()
        attempt_filter = ("AND t.id NOT IN (SELECT turn_id FROM attempts WHERE turn_id IS NOT NULL)"
                          if has_attempts else "")
        rows = db.execute(ROWS.format(attempt_filter=attempt_filter), (start, end.timestamp()))
        review_cache = {}
        for _, events in groupby(rows, key=lambda row: row[0]):
            saved = _turn(db, events, review_cache)
            if saved is None:
                continue
            workspace, finished, *facts = saved
            if finished < start:
                continue
            if workspace == here:
                bucket = here_today if finished >= midnight else here_earlier
            else:
                bucket = away_today if finished >= midnight else away_earlier
            bucket.add(*facts)

    all_today, all_period = _Bucket(), _Bucket()
    all_today.combine(here_today)
    all_today.combine(away_today)
    all_period.combine(all_today)
    all_period.combine(here_earlier)
    all_period.combine(away_earlier)
    here_earlier.combine(here_today)
    return {"days": days, "from": first.isoformat(), "through": today.isoformat(),
            "folder": {"today": here_today.summary(), "period": here_earlier.summary()},
            "all": {"today": all_today.summary(), "period": all_period.summary()},
            "agent_names": _agent_names(db, all_period.agents)}


def _agent_names(db, ids):
    """What the owner calls each agent: a provider's own name, not its long saved id."""
    names = {"claude": "Claude Code", "codex": "Codex"}
    if db is not None and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provider_profiles'").fetchone():
        names.update((key, name) for key, name in db.execute("SELECT id, name FROM provider_profiles")
                     if isinstance(key, str) and isinstance(name, str) and name)
    return {key: names[key] for key in ids if key in names}


def read(path, folder, *, days=7):
    """Read a consistent snapshot without creating the database or sidecars."""
    from lookup import _connect
    if not path.exists():
        return report(None, folder, days)
    with closing(_connect(path)) as db:
        db.execute("BEGIN")
        return report(db, folder, days)


def _number(value):
    if value is None:
        return "—"
    if value < 10000:
        return str(value)
    for scale, unit in ((10**12, "T"), (10**9, "B"), (10**6, "M"), (10**3, "k")):
        if value >= scale:
            scaled = value / scale
            return f"{scaled:.1f}".removesuffix(".0") + unit


def render(data):
    """One fixed-width table, also used in plain mode and by the shell."""
    columns = [data[scope][window] for scope in ("folder", "all") for window in ("today", "period")]
    span = f'{data["days"]}d'
    rows = [("", "Today", span, "Today", span)]

    def cell(column, key):
        value = column[key]
        if key.endswith("_seconds"):
            label = "—" if value is None else f"{value:.0f}s" if value < 60 else f"{value / 60:.1f}m"
            missing = column["not_recorded"].get("duration")
        else:
            label = _number(value)
            missing = column["not_recorded"].get(key)
        return label + ("*" if missing and value is not None else "")

    def row(label, *keys):
        rows.append((label, *("/".join(cell(col, key) for key in keys) for col in columns)))

    for label, *keys in (
            ("Replies", "replies"), ("Failed / owner stopped", "failed", "stopped_by_owner"),
            ("Time median / longest", "median_seconds", "longest_seconds"),
            ("Tool calls / failed", "tool_calls", "failed_tool_calls"),
            ("MCP calls / hooks blocked", "mcp_calls", "hooks_blocked"),
            ("Checks passed / failed", "checks_passed", "checks_failed"),
            ("Files changed", "files_changed"), ("Compactions", "compactions"),
            ("Hints offered / used", "hints_offered", "hints_used"),
            ("Knowledge offered / used", "knowledge_offered", "knowledge_used")):
        row(label, *keys)
    row("Reviews requested", "review_requests")
    if columns[-1]["review_requests"]:
        row("Accepted / revise", "accepted", "needs_revision")
        for label, *keys in (
                ("Insufficient evidence", "insufficient_evidence"), ("Incorrect conclusion", "incorrect_conclusion"),
                ("Blocked", "blocked"), ("Human judgment required", "human_judgment_required"),
                ("No verdict / other", "no_verdict", "unrecognized_verdict"),
                ("Review failed / stopped", "review_failed", "review_interrupted"),
                ("Outcome not recorded", "review_outcome_missing")):
            if any(columns[-1][key] for key in keys):
                row(label, *keys)
    for name in sorted(data["all"]["period"]["agents"]):
        numbers = []
        for col in columns:
            agent = col["agents"].get(name)
            if agent is None:
                numbers.append("0/0")
            else:
                numbers.append("/".join(_number(agent[key]) + ("*" if key in agent["not_recorded"]
                                                               and agent[key] is not None else "")
                                        for key in ("tokens_in", "tokens_out")))
        shown = data.get("agent_names", {}).get(name, name)
        labels = wrap(f"{one_line(shown)} tokens in/out", width=25)
        rows.extend((label, "", "", "", "") for label in labels[:-1])
        rows.append((labels[-1], *numbers))
    label_width = max(len(row[0]) for row in rows)
    widths = [max(5, *(len(row[i]) for row in rows)) for i in range(1, 5)]
    left, right = sum(widths[:2]) + 1, sum(widths[2:]) + 1
    lines = [" " * (label_width + 1) + "This folder".rjust(left) + "  " + "All folders".rjust(right)]
    for label, *values in rows:
        cells = [value.rjust(width) for value, width in zip(values, widths)]
        lines.append(f"{label:<{label_width}} " + " ".join(cells[:2]) + "  " + " ".join(cells[2:]))
    lines.append("— not recorded or no duration   * some replies lack this record")
    return "\n".join(lines)
