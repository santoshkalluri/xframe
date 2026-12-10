"""The XFRAME workspace: transcript / input / status line, top to bottom."""

import private_files
import asyncio
from collections import deque
from contextlib import closing
from contextvars import ContextVar
import json
import logging
import os
import re
from pathlib import Path
from dataclasses import dataclass
import functools
from hashlib import sha256
import shutil
import signal
import sqlite3
import threading
import time
import traceback

from rich.cells import cell_len
from rich.text import Text
from textual import events as tevents, work
from textual.app import App, SuspendNotSupported
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Horizontal
from textual.widget import Widget
from textual.widgets import Static
from textual.worker import WorkerFailed, get_current_worker

import agents
from agents import setup
from agents import base as events
from agents.profiles import Provider
import aware
import build_update
import skills
import knowledge
import catchup
import fresh
import edit
import chat_memory
import chat_evidence
import reply_structure
import history
import redact
import reply_pack
import review
import saved_find
import sessions
import wake
import waiting
from waiting import Outgoing, relay_prompt
import tasks
import usage as usage_mod
from usage import tokens_short
from sessions import ProtocolError
import textsafe
from textsafe import clean, one_line
from ui import intro
from ui import safe_output
from ui.chooser import Choice, Chooser, Picker
from ui.composer import Composer
from ui.actions import Actions
from ui.find import Find
from ui.jobs import JobPanel, Jobs
from ui.team import Team
from ui.items import (STOPPING, OutsideSelection, columns, cut, footer_usage, left_cut, usage_bar, usage_entries, usage_reading, AsciiScrollBar, CompactionFooter, Gutter, Line, QuietScrollBar, Rule, ToolRow, Transcript,
                      ReplyBlock, ReplyText, ToolState, UserMessage, Welcome, block_row, item_row, agent_error, config_line, cut, error_line, footer_line,
                      info_line, machine_line, warn_line)
from ui.transcript_window import Row, Rows
from ui.transcript_screen import TranscriptScreen
from ui.theme import (ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, LINE, PLAIN, THEME, WARN, Glyphs, agent_style,
                      unicode_ok)
from workspace import FinishedContext, SIMPLE_LINE, SessionStarted, Workspace, relative_time, simple_on, tilde

COMMANDS = [
    ("/new", "Start a new chat", "clear fresh reset conversation"),
    ("/sessions", "Open a saved chat", "resume history conversation"),
    ("/find", saved_find.HELP[0], "saved turns search history"),
    ("/evidence", "Show what xframe saw. Use /evidence earlier to pick a reply or /evidence all to expand its rows.",
     "files commands observed"),
    ("/evidence structure", reply_structure.HELP, "files structure callers tests check timing"),
    ("/review", "Ask another agent to review the selected entry's last completed ordinary reply. "
                "/review show previews it. /review revise sends the points back. /review done closes it.", "verdict second opinion"),
    ("/constraints", "List chat rules, add WORDS, drop ID or use answered TURN", "owner decisions memory"),
    ("/aware", "Show or set automatic chat awareness (on/off)", "history automatic lookup"),
    ("/wake", "Show this chat's pending worker wakes", "worker timer pending"),
    ("/wake off", "Cancel this chat's pending wakes", "worker timer cancel"),
    ("/skills", "List skills, named and used counts, and cue totals", "guidance instructions"),
    ("/knowledge", "List knowledge commands and how often they were offered and run", "retrieval rag"),
    ("/catchup", "Use /catchup show to see turns xframe has not sent this agent. Send with /catchup send [message].",
     "missed turns preview"),
    ("/fresh", "Start a fresh session with /fresh [message]. Preview its hand-over with /fresh show.", "fresh session"),
    ("/edit", "Edit your last sent message to the selected entry", "replace typo message"),
    ("/providers", "API providers (F2)", "endpoint key model silk"),
    ("/model", "Which model the agent uses", "models alias"),
    ("/effort", "How much effort the agent puts in (thinking level)", "reasoning thinking"),
    ("/tasks", "Jobs: /tasks <what to do> makes a task list; /tasks alone lists the jobs", "task todo job new"),
    ("/team", "A supervisor plans and picks a worker per task; /team record, /team notes", "supervisor workers team"),
    ("/benchmark", "Run or reopen a benchmark trial", "trial bench"),
    ("/native", "Open the chosen agent in its own window when that entry is idle", "open terminal handoff tui window"),
    ("/close", "Close this agent's session here and its window", "end remove entry session window"),
    ("/terminal", "Run shell commands in this folder; the agents do not see them", "shell command bash cd"),
    ("/voice", "Hold Space to talk (uses Claude Code's voice); /voice turns it on or off", "speech dictate microphone talk"),
    ("/compact-at", "Set when agents summarize the chat (150k, claude 150k, codex off)", "tokens compact limit"),
    ("/tool-cap", "Limit Codex tool results (500 to 10,000 tokens, or off)", "tokens output limit"),
    ("/metrics", "Show saved chat metrics for this folder and all folders", "replies calls checks reviews tokens"),
    ("/usage", "Plan usage and provider balances", "limits quota weekly credits"),
    ("/machine", "Free disk and memory, and which program is using them", "disk memory ram space full swap watch"),
    ("/workers", "Worker runs outside the chats: what each ran, what changed, who looked at whom", "jobs units exec lanes checked evidence"),
    ("/trust", "What this folder would load and whether each agent trusts it; it changes nothing",
     "hooks mcp project trusted"),
    ("/simple", "A line asking the agents for short, plain answers (ctrl+s: on/off)", "style plain short words"),
    ("/shortcuts", "Every key, one per line", "keys hotkeys"),
    ("/auto", "How many passes alt+r makes between the agents; /auto <1-50> sets it", "relay passes limit"),
    ("/setup", "Check agent installation and sign-in", "install ready"),
    ("/help", "Keys and commands", "keys shortcuts"),
    ("/restart", "Reload xframe and keep this chat", "update installed build"),
    ("/exit", "Leave XFRAME", "quit close"),
]
ALIASES = {"/resume": "/sessions", "/quit": "/exit", "/clear": "/new",
           "/bench": "/benchmark", "/models": "/model", "/open": "/native", "/keys": "/shortcuts"}
RETIRED = ("/agents", "/agent")           # replaced by one command per agent (/claude, /codex)
HIDDEN = ("/task", "/autosend")           # accepted when typed, absent from the command list


def agent_commands():
    """{"/claude": "claude", ...} from the adapter registry (agents.commands): never hardcoded.
    A clash with an XFRAME command or alias gets "-agent" added."""
    return agents.commands({name for name, _, _ in COMMANDS} | set(ALIASES) | set(RETIRED) | set(HIDDEN))


def retired_hint(word):
    """The one line for a command that no longer exists, naming the new ones."""
    return (f"{word} is gone: switch agents with " + " or ".join(agent_commands()) +
            " (the palette shows each with its state).")

safe_output.install()      # every character drawn passes ui/safe_output.py


def plain_model(model, effort):
    """ "fable · high effort", "gpt-6.2-astra", "high effort", or "" when nothing is known."""
    parts = [model] if model else []
    if effort:
        parts.append(f"{effort} effort")
    return " · ".join(parts)


def duration(seconds):
    seconds = max(0, seconds)
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes, rest = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def quiet_minutes(pane, now):
    last = pane.ws.last_event_at
    if last is None or pane.busy_since is None or last < pane.busy_since or now - last < 120:
        return 0
    return int((now - last) // 60)


def working_elapsed(seconds):
    return duration(seconds) if seconds >= 60 else f"{int(seconds)}s"


def tokens(count):
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def guarded(handler):
    """Database trouble (locked, read-only, full) in a UI action becomes one error line."""
    @functools.wraps(handler)
    async def wrapper(self, *args, **kwargs):
        try:
            return await handler(self, *args, **kwargs)
        except sqlite3.Error as exc:
            await self.add(error_line(self.glyphs, f"The database refused this: {exc}"))
    return wrapper


_local_command = ContextVar("local_command", default=False)


def local_output(handler):
    @functools.wraps(handler)
    async def wrapper(self, *args, **kwargs):
        token = _local_command.set(True)
        try:
            return await handler(self, *args, **kwargs)
        finally:
            _local_command.reset(token)
    return wrapper


from ui.theme import META_COLOURS, fill_style, meta_style  # noqa: E402  (the colours of the meta line)


COMPACTING = "compacting the chat…"


def meta_line(g, agent, name, state, model="", seconds=0.0, tool_count=0, context=None, extra="", cost="",
              compaction_point=None, width=None, silent_minutes=0, effort=""):
    """The parts of a reply's last line, two spaces apart: (circle Text, the rest as Text).
    state: working (green circle, "working Ns" green), ok (grey circle, the time dim), failed
    (red circle, "failed Ns" red), stopped (grey circle, "interrupted Ns" dim)."""
    from rich.style import Style
    from ui import theme
    # The time, tools and "context" are quiet (where the terminal reported no colours the quiet
    # colour is not known: then, as everywhere, the normal text colour).
    quiet = DIM
    if model and agent and agents.known(agent):
        model = agents.get(agent).display_model(model)          # "claude-opus-4-8" -> "opus 4.8"
    circle = Text(g.dot_on, style=meta_style({"working": "green", "compacting": "green", "stopping": "green",
                                             "failed": "red"}.get(state, "grey")))
    text = Text()
    text.append("  " + name, style=agent_style(agent, bold=True) if agent else BOLD)   # two: wide circles
    if model:
        text.append("  " + model, style=meta_style("violet"))
    if effort:
        text.append(" " + effort, style=quiet)
    if state == "working":
        text.append(f"  working {working_elapsed(seconds)}", style=meta_style("green"))
        if silent_minutes:
            text.append(f" · quiet {silent_minutes}m", style=quiet)
    elif state in ("compacting", "stopping"):
        text.append(f"  {STOPPING if state == 'stopping' else COMPACTING}", style=meta_style("green"))
    elif state == "failed":
        text.append(f"  failed {duration(seconds)}", style=meta_style("red"))
    elif state == "stopped":
        text.append(f"  interrupted {duration(seconds)}{extra}", style=quiet)
    else:
        text.append("  " + duration(seconds), style=quiet)
    if tool_count:
        text.append(f"  {tool_count} tool{'s' if tool_count != 1 else ''}", style=quiet)
    if cost:
        text.append("  " + cost, style=quiet)
    if context and compaction_point:
        footer = CompactionFooter(text, g, context[0], compaction_point)
        if not width or 2 + footer.full.cell_len <= width:
            text = footer.full
        elif 2 + footer.short.cell_len <= width:
            text = footer.short
    elif context:
        text.append("  context ", style=quiet)
        used, size = context
        if size:
            text.append(f"{tokens_short(used)} / {tokens_short(size)}", style=fill_style(used, size))
        else:
            text.append(tokens_short(used), style=quiet)
    return circle, text


def turn_end(g, name, seconds, tool_count, interrupted, done, show_cost=False, partial_dropped=False,
             agent=None, model="", context=None, failed=False, compaction_point=None):
    """The line under a reply, on its bar: "● Claude Code  opus  8.4s  2 tools  context 57k / 1M"
    (see meta_line): the model that answered, the time, tools, cost when the account pays per
    token, and that reply's own context reading (left out when there is none)."""
    if interrupted:
        state, tool_count, cost = "stopped", 0, ""
        extra = f"  the partial reply above was not kept by {name}" if partial_dropped else ""
    else:
        # No result from the agent is a failure too: every reply ends with its line.
        state = "failed" if failed or done is None or not done.ok else "ok"
        cost = f"${done.cost:.4f}" if show_cost and done is not None and done.cost else ""
        extra = ""
    circle, text = meta_line(g, agent, name, state, model, seconds or 0, tool_count,
                             None if compaction_point else context, extra=extra, cost=cost)
    body = CompactionFooter(text, g, context[0], compaction_point) if context and compaction_point else None
    return Line(" " + circle.plain, body.full if body else text, glyph_style=circle.style, body=body, meta=True)


@dataclass
class Ask:
    """The input temporarily collects a value (task objective, note, model name...)."""
    kind: str
    placeholder: str
    context: object = None
    review_lock: object = None


def closest_command(word):
    """The command a typo most likely meant (/modle -> /model, /exti -> /exit), or None.
    Edit distance with swaps of neighbours counted as one step; at most two steps, and
    fewer for short words."""
    names = [name for name, _, _ in COMMANDS] + list(ALIASES) + list(agent_commands())
    best, best_cost = None, None
    for name in names:
        cost = _distance(word.lower(), name)
        limit = 1 if len(name) <= 5 else 2
        if cost <= limit and (best_cost is None or cost < best_cost):
            best, best_cost = ALIASES.get(name, name), cost
    return best


def _distance(a, b):
    """Damerau-Levenshtein (optimal string alignment) distance."""
    rows = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        rows[i][0] = i
    for j in range(len(b) + 1):
        rows[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            rows[i][j] = min(rows[i - 1][j] + 1, rows[i][j - 1] + 1, rows[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                rows[i][j] = min(rows[i][j], rows[i - 2][j - 2] + 1)
    return rows[-1][-1]


def _flat(sections):
    """The plain-text version of columns(sections) (for search and line-oriented output)."""
    text = Text()
    for heading, rows in sections:
        if heading is not None:
            text.append_text(heading)
            text.append("\n")
        for label, value in rows:
            text.append(f"  {str(label):<13}")
            text.append_text(value)
            text.append("\n")
    text.rstrip()
    return text


def evidence_sections(db, turn_id, show_all, structure_folder=None, cancelled=None, group=None):
    if structure_folder is not None:
        details = reply_structure.for_reply(db, turn_id, structure_folder, cancelled=cancelled)
    else:
        details = chat_evidence.saved_details(db, turn_id, row_limit=None if show_all else 60,
                                              group=group, expand=show_all)
        if not group:
            details.extend((line, []) for line in review.lines(db, turn_id, history.evidence_review_events(db, turn_id)))
    parts = ([[(title if start == 0 else None, rows[start:start + 24])]
              for title, rows in details for start in range(0, max(len(rows), 1), 24)]
             if show_all or group or structure_folder is not None else [details])

    def heading(title):
        if title is None:
            return None
        text = Text(title, style=DIM)
        if not show_all and not group:
            for prefix, name in (("MCP:", "mcp"), ("hooks:", "hooks")):
                if title.startswith(prefix) and title.endswith("/evidence " + name):
                    text.on(click=f"app.open_evidence_group({turn_id:d},'{name}')")
        return text

    prepared = []
    for part in parts:
        statuses = {"failed": ERROR, "blocked": WARN}
        sections = [(heading(title),
                     [(Text(label, style=statuses[label]) if label in statuses else label,
                       Text(value, style=DIM)) for label, value in rows]) for title, rows in part]
        height = sum(len(rows) + (title is not None) for title, rows in part)
        prepared.append((_flat(sections), columns(sections, label_width=7), height))
    return prepared


def evidence_from_database(path, turn_id, show_all, structure_folder=None, cancelled=None, group=None):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return evidence_sections(db, turn_id, show_all, structure_folder, cancelled, group)


def window_closed(name, model="", ran=None, grew=None):
    """The note after an agent's own window: "Claude Code (opus) window closed." and, when the
    program ended within 10 s, "... window closed after 5 s." """
    who = f"{name} ({model})" if model else name
    elapsed = f" after {max(0, round(ran))} s" if isinstance(ran, (int, float)) and ran < 10 else ""
    unsent = " Nothing was sent." if grew is False else ""
    return f"{who} window closed{elapsed}.{unsent}"


def jobs_here(db, folder):
    """This folder's jobs for the welcome, open ones first, newest first: [{state, description,
    accepted, total, running, needs}] ([] before the jobs' tables exist)."""
    try:
        rows = db.execute("SELECT j.id, j.state, j.description, (SELECT COUNT(*) FROM job_tasks t WHERE "
                          "t.job_id=j.id), (SELECT COUNT(*) FROM job_tasks t WHERE t.job_id=j.id AND "
                          "t.state='completed'), j.team, EXISTS (SELECT 1 FROM job_tasks t JOIN attempts a "
                          "ON a.task_id=t.id WHERE t.job_id=j.id AND a.outcome='running') "
                          "FROM jobs j WHERE j.workspace=? AND j.state IN "
                          "('active', 'done') ORDER BY j.state != 'active', j.id DESC",
                          (textsafe.path_key(folder),)).fetchall()
        return [{"state": r[1], "description": r[2], "total": r[3], "accepted": r[4],
                 "running": bool(r[6]), "needs": r[1] == "active" and not r[6]
                 and job_needs_you(db, r[0], bool(r[5]))} for r in rows]
    except sqlite3.Error:
        return []


def job_needs_you(db, job_id, team):
    """An open job waits for the owner (from the store alone, as at start-up): a task cut off or
    failed (start it again or close the job); a task that waits for his review (in a team job only
    when the supervisor's advice already hands it to him: unreadable, or tries used up without an
    accept); or a team job whose tasks are all accepted (its end message waits for his accept)."""
    import json
    tasks = db.execute("SELECT id, state, max_tries FROM job_tasks WHERE job_id=?", (job_id,)).fetchall()
    if any(state in ("interrupted", "failed") for _, state, _ in tasks):
        return True
    if team and tasks and all(state == "completed" for _, state, _ in tasks):
        return True
    for task_id, state, max_tries in tasks:
        if state != "awaiting_review":
            continue
        if not team:
            return True
        row = db.execute("SELECT advice FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1",
                         (task_id,)).fetchone()
        try:
            advice = json.loads(row[0]) if row and row[0] else {}
        except ValueError:
            advice = {"none": "unreadable"}
        used = db.execute("SELECT COUNT(*) FROM attempts WHERE task_id=? AND (turn_id IS NOT NULL OR "
                          "outcome='running')", (task_id,)).fetchone()[0]
        if "none" in advice or (advice.get("verdict") == "reject" and used >= max_tries):
            return True
    return False


def plan_said(text):
    """What a reopened /tasks turn shows instead of the agent's raw list."""
    from controller import plan as planning
    try:
        count = len(planning.parse_plan(text, agents.ids()))
    except planning.PlanError:
        return "No usable task list was proposed (nothing was created)."
    return f"Task list proposed: {count} task{'s' if count != 1 else ''} (its jobs are in /tasks)."


def render_turn(g, row, logged, show_cost=False, seen=None, label=None):
    """Transcript items for one logged turn (history replay). seen: the agent notices already
    shown in this conversation (one repeated word for word is shown once). label: the entry's
    name on the band when it is more than the agent's ("Codex gpt-6.2-sol")."""
    seen = set() if seen is None else seen
    if any(kind == "replaced" for kind, _ in logged):
        rows = [Line("", edit.fold_text(logged), style=DIM, single=True)]
        if changes := edit.replaced_changes_row(logged):
            rows.append(Line("", changes, style=DIM, single=True))
        return rows
    name = agents.name(row["agent"])
    if row["outcome"] == "native":
        visit = next((data for kind, data in logged if kind == "native"), {})
        model = visit.get("model") or one_line(row["model"] or "", 60).partition(" · ")[0]
        if model and agents.known(row["agent"]):
            model = agents.get(row["agent"]).display_model(model)
        return [info_line(g, window_closed(name, model, visit.get("ran"), visit.get("grew")))]
    items, tools, done, end, reading = [], {}, None, None, None
    compaction_point = None
    evidence_line = ""
    plan, proposed, refreshing, has_reply = False, False, False, False
    for kind, data in logged:
        if kind == "text" and plan:
            if not proposed:                 # a /tasks list or team advice: a short line, never the raw answer
                proposed = True
                from ui.team import advice_said
                said = advice_said if plan == "advice" else plan_said
                items.append(info_line(g, said(data.get("text", ""))))
            continue
        if kind == "user" and data.get("mid"):
            # Sent while it worked (alt+s): where it was read, in the reply, as it was shown live.
            read = Text(one_line(redact.terminal(data.get("text", "")), 300))
            read.append("  read", style=DIM)
            if row_text := aware.saved_row(data):
                read.append("\n  " + row_text, style=DIM)
            items.append(Line("›", read))
            continue
        if kind == "user":
            if details := data.get("wake"):
                items.append(UserMessage(wake.quiet(label or name, details), g, quiet=True))
                continue
            plan = "advice" if data.get("advice") else bool(data.get("plan"))
            divider = redact.terminal(data.get("fresh_divider", ""))
            refreshing = refreshing or bool(divider)
            if divider and row["outcome"] not in ("completed", "running"):
                divider = fresh.rolled_back_divider(divider)
            single = bool(divider or "catchup_turns" in data)
            compact = data.get("review_turn") or single
            shown = catchup.saved_line(data, logged) if single else data.get("text", "")
            items.append(UserMessage(data.get("shown", shown) if data.get("relay") else shown,
                                     g, row["agent"] if not compact and agents.known(row["agent"]) else None,
                                     relay=data.get("relay"), label=label, single=single, divider=divider,
                                     earlier_turn=reply_pack.attachment_note(data) if data.get("earlier_turn") else "",
                                     awareness=aware.saved_row(data), skill_hint=skills.saved_row(data)))
        elif kind == "text":
            has_reply = True
            source = redact.terminal(data.get("text", ""))
            body, separator, tail = source.rpartition("\n")
            if data.get("truncated") and separator and tail.startswith("cut here: "):
                items.append(ReplyText(source=body).row)
                items.append(Line("", tail, style=DIM, single=True, tight=True))
            else:
                items.append(ReplyText(source=source).row)
        elif kind in ("tool_start", "tool_end"):
            shell = data.get("shell")
            summary = (one_line(redact.command(shell), 400) if shell
                       else redact.terminal(data.get("summary", "")))
            tool = events.Tool(data.get("id", ""), redact.terminal(data.get("name", "")), summary,
                               data.get("state", "running"), redact.terminal(data.get("output", "")),
                               hook_blocked=data.get("hook_blocked", False) or history.legacy_hook_block(data))
            if tool.id not in tools:
                model = tools[tool.id] = ToolState(tool, g)
                if items and isinstance(getattr(items[-1], "data", None), ToolState):
                    model.row.top = 0
                items.append(model.row)
            tools[tool.id].apply(tool)
        elif kind == "notice":
            level = data.get("level")
            if level != "xframe" and data.get("text", "") in seen:
                continue
            seen.add(data.get("text", ""))
            make = config_line if level == "config" else warn_line if level == "warn" else info_line
            items.append(make(g, redact.terminal(data.get("text", ""))))
        elif kind == "error":
            items.append(agent_error(g, redact.terminal(data.get("text", "")), redact.terminal(data.get("detail", "")), row["agent"]))
        elif kind == "chat_evidence":
            evidence_line = redact.terminal(data.get("text", ""))
        elif kind == "result":
            done = events.Done(bool(data.get("ok")), data.get("seconds"), data.get("cost"),
                                 data.get("tokens_in"), data.get("tokens_out"))
        elif kind == "exit":
            end = data
        elif kind == "context" and data.get("used") and data.get("size"):
            reading = (data["used"], data["size"])            # that reply's own reading
            point = data.get("compaction_point")
            compaction_point = point if type(point) is int and point > 0 else None
    for tool in tools.values():
        tool.seal()
    seconds = (row["finished"] or row["started"]) - row["started"]
    if end is not None:
        agent = row["agent"] if agents.known(row["agent"]) else None
        dropped = (has_reply and done is None and end.get("interrupted")
                   and agent is not None and agents.get(agent).keeps_partial_reply is False)
        if end.get("seconds") is not None:
            seconds = end["seconds"]
        line = turn_end(g, name, seconds, len(tools), end.get("interrupted"), done, show_cost,
                        partial_dropped=dropped, agent=agent,
                        model=one_line(row["model"] or "", 60).partition(" · ")[0], context=reading,
                        failed=end.get("code") not in (0, None), compaction_point=compaction_point)
        if line is not None:
            items.append(line)
    elif row["outcome"] == "interrupted":
        items.append(warn_line(g, history.TURN_NEVER_FINISHED))
    if evidence_line:
        items.append(Line("", evidence_line, style=DIM, single=True, tight=True))
    if refreshing and row["outcome"] != "completed":
        items.append(info_line(g, fresh.previous(name)))
    return items


class ReviewLine(Line):
    """A verdict checked again while its transcript row is visible."""

    def __init__(self, result):
        self.result = result
        super().__init__("", review.display_line(result), style=DIM, tight=True)

    def on_mount(self):
        if self.result.get("reviewed_files"):
            self.set_interval(1.0, self.check_files)

    async def check_files(self):
        words = await asyncio.to_thread(review.display_line, self.result)
        if self.is_attached and words != self.text.plain:
            self.text = Text(words, style=DIM)
            try:
                self.query_one(".main", Static).update(self.text)
            except NoMatches:
                return
            self.refresh(layout=True)


def review_row(result):
    return Row(make=functools.partial(ReviewLine, result), top=0, tight_first=True,
               data=("verdict", result["reviewer_turn"]))


def review_hint(text, tag):
    row = item_row(Line("", text, style=DIM, tight=True))
    row.data = tag
    return row


class StatusLine(OutsideSelection, Static):
    """Two lines at the bottom. First: the selected agent · model · effort · chat title · state on the left,
    the keys that matter on the right (when space is short whole items are dropped by
    priority; a word is never cut). Second: plan usage of every agent, each with its name
    (items.footer_usage)."""
    DEFAULT_CSS = "StatusLine { height: 2; width: 1fr; }"

    def parts(self):
        app = self.app
        g = app.glyphs
        running = [p for p in app.replying_panes if p.busy_since is not None]
        busy = len(running) == 1
        ws = running[0].ws if busy else app.ws          # the running reply's agent, else the selected one
        state = Text()
        agent = ws.turn_agent if busy and ws.turn_agent else ws.agent   # a running turn keeps its agent
        status = ws.status(agent)
        saving = Text("reply not saved", style=WARN) if app.failed_saves else None
        now = time.monotonic()
        waiting = next((p for p in (app.pane, *app.panes.values()) if p.needs), None)
        warning = None
        if waiting is not None:
            reason = {"trust": "needs your OK", "login": "needs you to log in",
                      "start": "needs help starting"}[waiting.needs]
            warning = Text(f"{app.entry_name(waiting.key)} {reason}", style=WARN)
        if len(running) > 1:
            state.append(g.spin(app.frame) + " ", style=ACCENT)
            state.append(f"{len(running)} replying", style=ACCENT)
            for pane in running:
                quiet = quiet_minutes(pane, now)
                if quiet and not pane.stopping:
                    state.append(f" · {app.entry_name(pane.key)} working {duration(now - pane.busy_since)}"
                                 f" · quiet {quiet}m", style=DIM)
        elif busy:
            state.append(g.spin(app.frame) + " ", style=ACCENT)
            state.append(app.entry_name(running[0].key), style=agent_style(agent))
            state.append(" ")
            # Slow folder work before the agent starts says so (Esc still stops it).
            pane = running[0]
            activity = STOPPING if pane.stopping else COMPACTING if pane.compacting else pane.activity
            quiet = quiet_minutes(pane, now) if not pane.stopping else 0
            if quiet:
                activity = "working"
            state.append(ws.phase if ws.phase and activity == "starting" else activity, style=ACCENT)
            state.append(" " + duration(now - pane.busy_since), style=DIM)
            if quiet:
                state.append(f" · quiet {quiet}m", style=DIM)
        elif ws.phase:
            state.append(g.spin(app.frame) + " " + ws.phase, style=ACCENT)
        elif app.current in app.windows:
            state.append(f"{app.entry_name(app.current)} in its own window", style=DIM)
        elif warning is None and saving is None:
            if ws.session and sessions.is_locked(ws.session):
                state.append("in use in another window", style=WARN)
            else:
                tone = {"ready": DIMMER, "checking": DIMMER, "limit reached": ERROR}.get(status.state, WARN)
                state.append(status.state + ("" if status.state != "checking" else g.ellipsis), style=tone)
                if status.state == "limit reached" and status.reason:
                    state.append(f" {g.dot} " + status.reason.split(", ", 1)[-1], style=DIMMER)
        if app.terminal_mode:
            where = Text("terminal", style=meta_style("green", bold=True))
            where.append(f" {g.dot} " + tilde(app.terminal_folder), style=DIM)
            copied = time.monotonic() - app.copied_at < app.COPIED_SECONDS
            return ([(0, where)] + ([(2, Text(app.copy_status, style=DIM))] if copied else [])
                    + ([(0, warning)] if warning is not None else [])
                    + ([(0, saving)] if saving is not None else [])
                    + ([(1, state)] if len(running) else []))
        title = app.conversation_title()
        chat = (Text(cut(title, 32, g.ellipsis), style=DIM) if title else Text("new chat", style=DIMMER))
        if app.unseen_reply:
            transcript = app.transcript
            if transcript.scroll_y >= transcript.max_scroll_y - 1:
                app.unseen_reply = None              # the user reached the bottom
            else:
                chat = Text(f"{'↓' if g.fancy else 'v'} {app.unseen_reply} replied", style=ACCENT)
        # The agents, their models and efforts are on the agents line above the input.
        if time.monotonic() - app.copied_at < app.COPIED_SECONDS:
            chat = Text(app.copy_status, style=DIM)                 # quiet, for a moment
        auto = app.auto
        auto_label = ""
        if auto:
            source, target = (app.entry_name(key) for key in auto["keys"])
            auto_label = f"auto: {source} {'⇄' if g.fancy else '<->'} {target} {g.dot} "
            auto_label += f"{auto['done']} of {auto['max']}"
            if not app.queue:
                auto_label += f" {g.dot} esc stops"
        items = [  # in display order; (priority: lower is kept longer, text)
            (0, Text(auto_label, style=ACCENT_BOLD) if auto else None),
            (5, chat),                                              # the chat's title, never its id
            (4, Text(f"task #{ws.task}", style=DIM) if ws.task else None),
            (0, warning),
            (0, saving),
            (1, state),
            (1, Text("building the evidence list…", style=DIM) if app.evidence_building else None),
        ]
        return [(p, t) for p, t in items if t is not None and t.plain]

    def render(self):
        g = self.app.glyphs
        width = self.size.width
        sep = Text(f" {g.dot} ", style=DIMMER)
        left_items = self.parts()
        hints = [(1.5 if index == 0 else 6 + index, Text(h, style=DIMMER))
                 for index, h in enumerate(self.app.hints())]
        # An item is one text, or variants from longest to shortest [(priority, text), ...]: a
        # variant is shortened (next one, with its own priority) before it is dropped.
        everything = [["L", p, t] for p, t in left_items] + [["R", p, t] for p, t in hints]
        for entry in everything:
            if isinstance(entry[2], list):
                entry.append(entry[2])
                entry[1], entry[2] = entry[2][0]
        keep = set(range(len(everything)))

        def size(chosen):
            left = [everything[i][2] for i in sorted(chosen) if everything[i][0] == "L"]
            right = [everything[i][2] for i in sorted(chosen) if everything[i][0] == "R"]
            total = 2 + sum(t.cell_len for t in left) + 3 * max(0, len(left) - 1)
            if right:
                total += 4 + sum(t.cell_len for t in right) + 3 * (len(right) - 1) + 1
            return total

        while size(keep) > width and keep:
            index = max(keep, key=lambda i: everything[i][1])
            entry = everything[index]
            variants = entry[3] if len(entry) > 3 else []
            position = next((n for n, v in enumerate(variants) if v[1] is entry[2]), -1)
            if 0 <= position < len(variants) - 1:
                entry[1], entry[2] = variants[position + 1]
            else:
                keep.discard(index)
        left = Text("  ")
        for count, index in enumerate(i for i in sorted(keep) if everything[i][0] == "L"):
            if count:
                left.append_text(sep)
            left.append_text(everything[index][2])
        right = Text()
        for count, index in enumerate(i for i in sorted(keep) if everything[i][0] == "R"):
            if count:
                right.append_text(sep)
            right.append_text(everything[index][2])
        if right:
            left.append(" " * max(4, width - left.cell_len - right.cell_len - 1))   # a clear gap
            left.append_text(right)
        statuses = [self.app.status_with_balance(self.app.ws.status(key)) for key in agents.ids()]
        self.app.usage_reset_at = min((row["resets_at"] for status in statuses for row in status.usage or ()
                                       if row["resets_at"] and not row.get("reset")), default=None)
        left.append("\n")
        left.append_text(footer_usage(statuses, g, width, getattr(self.app, "disk", None),
                                      simple=None if os.environ.get("XFRAME_NO_SIMPLE") else
                                      simple_on(self.app.ws.db)))
        return left


class QueuedLine(OutsideSelection, Static):
    """The pane's waiting messages, oldest first, right above the input."""
    DEFAULT_CSS = "QueuedLine { height: auto; width: 1fr; display: none; }"

    def get_content_height(self, container, viewport, width):
        return min(4, len(self.app.queue)) + bool(self.app.recovered) + bool(self.app.waiting_elsewhere)

    def render(self):
        return self.app.queue_text(self.size.width or self.app.size.width)


QUEUE_CAP = 20


class RelayLine(OutsideSelection, Static):
    """Above the agents line while a reply is attached to the next message."""
    DEFAULT_CSS = "RelayLine { height: auto; width: 1fr; display: none; }"


def tab_order():
    """The agents in order (each adapter's tab_position): Codex first, then Claude Code."""
    ids = agents.ids()
    return sorted(ids, key=lambda key: (agents.get(key).tab_position, ids.index(key)))


def native_tab_order():
    return [key for key in tab_order() if not isinstance(agents.get(key), Provider)]


class Pane:
    """One ENTRY of the window's conversation: an agent + a model + its own workspace, which
    holds the entry's own session (made the first time the entry gets a message here). The
    first entry of an agent has the agent's id as its key ("codex"); more entries of it get
    "codex~2", "codex~3"... The window has one transcript, one input and one queue."""

    def __init__(self, key, ws, agent=None):
        self.key = key
        self.agent = agent or key
        self.ws = ws
        self.pending = False          # shown on the agents line, not used yet (no message sent)
        self.browsed_model = False     # a pending entry added by the owner's model browsing
        self.needs = None             # "trust" / "login" / "start": its agent needs the owner first
        self.closing = None           # /close is ending it: [messages given back meanwhile]
        self.last_used = 0.0          # when a message last went to it
        # Its running reply (agents reply at the same time, one reply at a time each).
        self.busy_since = None
        self.activity = ""
        self.compacting = False
        self.stopping = False
        self.turn_reported_model = ""
        self.live_context = None
        self.turn_over = True
        self.job_turn = False         # its running turn is xframe's (a plan or the supervisor's advice)
        self.mid_sent = []            # (text, message, line, automatic) sent mid-run, not read yet
        self.manual_send_workers = set()
        self.auto_send_started = False
        self.auto_send_refused = False
        self.auto_send_worker = None
        self.auto_send_unread = []
        self.auto_send_esc_until = 0.0
        self.tool_rows = {}
        self.running_tools = {}
        self.band_label = None
        self.look_steps = set()       # a team plan turn's tool steps (counted, not drawn)
        self.shown_seconds = None     # the whole seconds its running line / fold show now
        self.turn_prompt = None       # the message its running (or last) reply answers (alt+r: the ball?)
        self.he_chatted = False       # he sent his own chat message to this entry
        self.block = None             # the ReplyBlock of its running reply
        self.running_line = None      # that block's last line while it runs
        self.turn_model = None        # (model, effort) the running reply started with
        self.turn_user = None         # the band of the message it is answering
        self.exchange = None          # that band and block as one Exchange
        self.paused = False           # its last reply did not end cleanly: its queue waits

    @property
    def replying(self):
        return self.busy_since is not None


class AgentsLine(OutsideSelection, Static):
    """The rule above the input, carrying one chip per agent session of this chat: a circle
    (green while its reply runs, red when not, a dim "⧉" while its own window is open), its name
    in its colour (bold for the selected one), its model in violet and, while working, the
    seconds. One chip per ENTRY (an agent + a model + its own session); always one line."""
    DEFAULT_CSS = "AgentsLine { height: auto; width: 1fr; }"
    shown = None                                  # what it showed last (see refresh_agents_line)

    def chips(self, level=0, names=None, window_words=False):
        """One chip per entry, in line order. level 1: no effort; 2: model names shortened
        (still told apart); 3: the agents' short names ("Claude"); 4: "working" without the word."""
        app = self.app
        g = app.glyphs
        plain_look = "NO_COLOR" in os.environ
        names = names or app.short_models() if level >= 2 else {}
        out = []
        for key, pane in app.panes.items():
            agent = pane.agent
            working = pane.replying or pane.stopping
            chip = Text(no_wrap=True)
            if key in app.windows:
                chip.append("⧉" if g.fancy else "#", style=DIM)
            elif plain_look:
                chip.append(g.dot_on if working else g.dot_off)
            else:
                chip.append(g.dot_on, style=meta_style("green" if working else "red"))
            name = agents.get(agent).short_name if level >= 3 else agents.name(agent)
            chip.append("  " + name, style=agent_style(agent, bold=key == app.input_target))   # wide circles
            _, effort = app.next_model(key)
            shown = names.get(key) if level >= 2 else app.display_model(key)
            if shown and shown != "default":
                chip.append(" " + shown, style=meta_style("violet"))
            elif pane.ws.agent_info(agent).model:
                chip.append(" default", style=DIM)              # until the agent says which model
            if effort and level < 1:
                chip.append(" " + effort, style=DIM)            # the first thing to go when short
            if window_words and key in app.windows:
                chip.append(" in its own window", style=DIM)
            if pane.pending:
                chip.append(" new", style=DIM)                  # not used yet: a message makes it real
            if pane.needs:
                chip.append(" needs you", style=PLAIN if plain_look else meta_style("yellow", bold=True))
            new = app.unread_count(key)
            if new:
                chip.append(f"  {new} new", style=PLAIN if plain_look else meta_style("yellow", bold=True))
            if pane.stopping:
                chip.append(f" {STOPPING}", style=meta_style("green"))
            elif working:
                seconds = int(time.monotonic() - pane.busy_since)
                activity = f" {COMPACTING}" if pane.compacting and level < 2 else (
                    f" working {seconds}s" if not pane.compacting and level < 4 else f" {seconds}s")
                chip.append(activity, style=meta_style("green"))
            out.append((key, chip))
        return out

    def extras(self):
        """Chips that always stay: terminal mode and the voice chip."""
        app = self.app
        g = app.glyphs
        out = []
        if app.terminal_mode:
            out.append(Text("terminal mode", style=meta_style("green", bold=True)))
        if app.voice_chip:
            since = int(time.monotonic() - app.voice_since)
            level = app.voice.meter() if app.voice is not None else ""
            word = {"listening": f"{g.dot_on} listening {since}s" + (f" {level}" if level else ""),
                    "transcribing": f"{g.ellipsis} transcribing"}
            out.append(Text(word.get(app.voice_chip, app.voice_chip), style=meta_style("red", bold=True)))
        return out

    @staticmethod
    def needed(chips):
        return sum(c.cell_len for c in chips) + 4 * len(chips) + 4      # "── " leads and the rule's end

    def lines(self, width):
        """Always one line: when the chips do not fit, the effort words go, then the model names
        are shortened, then the entries at the end (never the selected one) become "+N". The
        terminal-mode and voice chips always stay."""
        g = self.app.glyphs
        rule = g.rule
        width = max(10, width)
        extras = self.extras()
        for level in range(5):                       # never fewer words than the model names
            chips = self.chips(level)
            if self.needed([c for _, c in chips] + extras) <= width:
                break
        if self.app.windows:
            # Keep the icon on every open entry. Add each label while it fits.
            labelled = dict(self.chips(level, window_words=True))
            spare = width - self.needed([c for _, c in chips] + extras)
            for i, (key, chip) in enumerate(chips):
                extra = labelled[key].cell_len - chip.cell_len
                if 0 < extra <= spare:
                    chips[i] = key, labelled[key]
                    spare -= extra
        hidden = 0
        while chips and self.needed([c for _, c in chips] + extras + ([Text(f"+{hidden}")] if hidden else [])) > width:
            drop = next((i for i in range(len(chips) - 1, -1, -1) if chips[i][0] != self.app.input_target), None)
            if drop is None:
                break
            chips.pop(drop)
            hidden += 1
        shown = [c for _, c in chips] + ([Text(f"+{hidden}", style=DIM)] if hidden else []) + extras
        row = Text(no_wrap=True, overflow="crop")
        for index, chip in enumerate(shown):
            row.append(f"{rule * 2} " if index == 0 else f" {rule * 2} ", style=DIMMER)
            row.append_text(chip)
        row.append(" " + rule * max(0, width - row.cell_len - 1), style=DIMMER)   # the rule runs on
        row.truncate(width)
        return [row]

    def render(self):
        return self.lines(self.size.width or self.app.size.width)[0]

    def get_content_height(self, container, viewport, width):
        return 1


class RunningLine(OutsideSelection, Static):
    """The last line of a reply while it runs, on its bar: "● Codex  gpt-6.2-astra  working 12s
    context 27k / 258k" (the circle and "working" green, seconds live, context from this reply).
    It becomes the reply's last line when it ends."""
    DEFAULT_CSS = "RunningLine { height: 1; width: 1fr; margin-top: 1; }"

    def __init__(self, pane):
        super().__init__()
        self.pane = pane

    def render(self):
        app = self.app
        g = app.glyphs
        key = self.pane.key
        agent = self.pane.agent
        model, effort = self.pane.turn_model or app.next_model(key)
        model = model.partition(" · ")[0]
        ws = self.pane.ws
        now = time.monotonic()
        seconds = now - self.pane.busy_since if self.pane.busy_since is not None else 0
        reported_model = self.pane.turn_reported_model.partition(" · ")[0] or model
        point = history.compaction_point(ws.db, agent, reported_model)
        quiet = quiet_minutes(self.pane, now)
        state = "stopping" if self.pane.stopping else "compacting" if self.pane.compacting and not quiet else "working"
        circle, rest = meta_line(g, agent, agents.name(agent), state,
                                 model, seconds, context=self.pane.live_context, compaction_point=point,
                                 width=self.size.width, silent_minutes=quiet, effort=effort)
        text = Text(" ", no_wrap=True, overflow="ellipsis")
        text.append_text(circle)
        text.append_text(rest)
        return text


class LookLine(RunningLine):
    """A team plan turn while it runs: "◐ the supervisor is looking at the folder first … · 9 steps
    · 14 s". Its tool rows are not drawn; this one line counts them."""

    def render(self):
        pane = self.pane
        if not pane.stopping and (pane.compacting or quiet_minutes(pane, time.monotonic())):
            return super().render()
        seconds = int(time.monotonic() - pane.busy_since) if pane.busy_since is not None else 0
        steps = len(pane.look_steps)
        text = Text(" ", no_wrap=True, overflow="ellipsis")
        text.append("◐ ", style=agent_style(pane.agent))
        doing = ("the supervisor is writing the plan …" if pane.activity == "making the list" else
                 "the supervisor is looking at the folder first …")
        text.append(f"{STOPPING if pane.stopping else doing} · {steps} step{'s' if steps != 1 else ''} · {seconds} s",
                    style=DIM)
        return text


class EntryLabel:
    """Live bands share an entry name. Closing the entry freezes its old bands."""

    def __init__(self, app, key):
        self.app = app
        self.key = key
        self.closed_name = None

    def __call__(self):
        return self.closed_name or self.app.entry_name(self.key)


class Exchange:
    """One message and its agent's reply as this window shows them (the band and the block).
    While another agent is selected it can be folded to one line (its Fold)."""

    quiet = False                     # a team plan turn: one line, never folded or moved

    def __init__(self, agent, band, block, pane):
        self.agent = agent
        self.band = band
        self.block = block
        self.pane = pane
        self.fold = None              # its one line while running and folded
        self.fold_row = None
        self.saved_parts = ()
        self.finished_text = ""
        self.running = True
        self.state = ""               # replied / failed / stopped, once finished
        self.finished = 0.0

    def parts(self):
        return [w for w in (self.band, self.block) if w is not None and w.is_attached]

    def reply_text(self):
        """What the reply said, in full (what the folded line quotes and counts)."""
        return self.block.reply_text() if self.block is not None else self.finished_text


def plain_words(text):
    """Text without markdown marks, for a one-line quote: no backticks, ** or __, no list
    dashes or heading hashes at the start of a line."""
    import re
    lines = []
    for line in text.splitlines():
        line = re.sub(r"^\s*(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s*)", "", line)
        lines.append(line)
    return re.sub(r"`+|\*\*|__", "", "\n".join(lines))


class Fold(OutsideSelection, Static):
    """An exchange of an agent that is not selected, as one line. Finished:
    "▸ ●  Codex replied  "Found it. The test…"  14 lines   tab to read"; running:
    "▸ ●  Codex working 48s  "find the bug in the tests"" (the seconds live)."""
    DEFAULT_CSS = "Fold { height: 1; width: 1fr; margin-top: 1; }"
    join_previous = "fold"

    def __init__(self, exchange):
        super().__init__()
        self.exchange = exchange

    def line(self, width):
        ex = self.exchange
        app = self.app
        g = app.glyphs
        plain_look = "NO_COLOR" in os.environ
        look = (lambda name, bold=False: PLAIN) if plain_look else meta_style
        text = Text(no_wrap=True, overflow="crop")
        text.append("▸ " if g.fancy else "> ", style=look("yellow"))
        name = app.entry_name(ex.agent)
        agent = app.agent_of(ex.agent)
        if ex.running:
            pane = ex.pane
            now = time.monotonic()
            seconds = now - pane.busy_since if pane.busy_since is not None else 0
            quiet = quiet_minutes(pane, now) if not pane.stopping else 0
            text.append(g.dot_on, style=look("green"))
            text.append("  " + name, style=agent_style(agent, bold=True))
            activity = (STOPPING if pane.stopping else COMPACTING if pane.compacting and not quiet
                        else f"working {working_elapsed(seconds)}")
            text.append(f" {activity}", style=look("green"))
            if quiet:
                text.append(f" · quiet {quiet}m", style=DIM)
            quote, tail = (ex.band.text if ex.band is not None else ""), []
        else:
            failed = ex.state == "failed"
            text.append(g.dot_on if not plain_look or not failed else g.dot_off, style=look("red" if failed else "grey"))
            text.append("  " + name, style=agent_style(agent, bold=True))
            text.append(" " + ("failed" if failed else ex.state or "replied"),
                        style=look("red") if failed else agent_style(agent))
            said = ex.reply_text()
            count = len(said.splitlines())
            said = plain_words(said)                     # the quote without markdown marks
            tail = [(f"  {count} line{'s' if count != 1 else ''}", DIM)] if count else []
            tail.append(("   tab to read", look("yellow")))
            quote = said
        # Measured in screen columns (an emoji or a CJK letter takes two): "tab to read" always fits;
        # the line count goes first, then the quote gets shorter.
        quote = " ".join(clean(quote).split())
        if tail and text.cell_len + sum(cell_len(piece) for piece, _ in tail) > width:
            tail = tail[-1:]                             # no room for "N lines"
        room = width - text.cell_len - sum(cell_len(piece) for piece, _ in tail) - 4
        if quote and room >= 6:
            shown = Text(quote)
            if shown.cell_len > room:
                shown.truncate(room - cell_len(g.ellipsis))
                shown = Text(shown.plain.rstrip() + g.ellipsis)
            text.append(f'  "{shown.plain}"', style=DIM)
        for piece, style in tail:
            text.append(piece, style=style)
        text.truncate(width)
        return text

    def render(self):
        return self.line(self.size.width or self.app.size.width)


class XframeApp(Team, Jobs, Actions, Find, App):
    WAKE_SECONDS = wake.SECONDS
    ENABLE_COMMAND_PALETTE = False
    TITLE = "XFRAME"
    CSS = """
    Screen { background: ansi_default; layout: vertical; overflow: hidden hidden; }
    .transcript {
        height: 1fr; width: 1fr; padding: 0 1 1 0;
        scrollbar-size-vertical: 1; scrollbar-gutter: stable;
        scrollbar-color: $xf-muted; scrollbar-color-hover: ansi_default;
        scrollbar-color-active: $xf-accent; scrollbar-background: ansi_default;
        scrollbar-background-hover: ansi_default; scrollbar-background-active: ansi_default;
        background: ansi_default;
    }
    #chooser { display: none; }
    #open-questions { height: auto; overflow-y: hidden; display: none; }
    #input-row { height: auto; width: 1fr; }
    #prompt { width: 2; }
    """
    BINDINGS = [
        Binding("f2", "providers", "API providers", priority=True, show=False),
        Binding("ctrl+t", "native", "native", priority=True, show=False),
        Binding("ctrl+c", "ctrl_c", priority=True, show=False),
        Binding("ctrl+d", "ctrl_d", priority=True, show=False),
        Binding("ctrl+r", "relay", priority=True, show=False),
        Binding("alt+r", "auto_relay", priority=True, show=False),
        Binding("alt+t", "open_waiting", priority=True, show=False),
        Binding("alt+x", "stop_and_hear", priority=True, show=False),
        Binding("alt+s", "send_now", priority=True, show=False),
        Binding("ctrl+s", "simple", priority=True, show=False),
        Binding("escape", "escape", show=False, priority=True),
        Binding("pageup", "page(-1)", show=False, priority=True),
        Binding("pagedown", "page(1)", show=False, priority=True),
        Binding("ctrl+end", "to_bottom", show=False, priority=True),
    ]

    def __init__(self, db, path=None, typeahead="", restart=None):
        super().__init__(ansi_color=True)
        self.typeahead = typeahead          # keys typed before the app could read them
        self.restart_state = restart
        self.build_update = None
        self.update_rows = None
        self.input_action_done = None
        self.input_action_allows_typing = False
        self.started_at = time.time()
        self.wake_opened = self.started_at
        self.wake_checked = None
        self.wake_polling = False
        self.wake_tags = set()
        self.register_theme(THEME)
        self.theme = "xframe"
        first = Workspace(db, path)
        self.first_ws = first
        self.entry_db, self.entry_path = db, path
        self.panes = {}
        self.current = first.agent
        entries = self.start_entries()
        self.reset_entries(entries)
        selected = sessions.setting(db, self.START_ENTRY)
        for entry in entries:
            key, agent, _, _ = entry
            if agent == first.agent and json.dumps(entry) == selected:
                self.current = key
                break
        # The window's one running reply (only one at a time) and its one queue.
        self.last_item = None
        self.advice_pending, self.advice_waiting = {}, {}   # team mode: advice on its way; turns asked
        self.job_lines = {}                  # team mode: job id -> its one line in the chat
        self.supervisor_waits = set()        # job ids whose supervisor turn waits for his chat with it
        self.end_writing = set()             # job ids whose supervisor writes the job's summary
        self.closing_jobs = set()
        self.supervisor_turns = {}           # job id -> supervisor workspaces doing that job's turns
        self.job_closed = {}                 # job id -> the keeper's "closed N leftover programs" words
        self.owner_needs = {}                # task id -> (words, by xframe): "one thing needs you", in full
        self.owner_typed_at = self.owner_sent_at = 0.0       # when he last typed / sent a chat message
        self.idle_state = "ready"
        self.failed_saves = set()
        self.queue = []
        self.waiting = waiting.Window(db)
        self.recovered = set()
        self.waiting_elsewhere = 0
        self.returned_waiting = set()
        self.unsent = deque()            # returned messages waiting for an empty input
        self.unsent_recall_revision = None
        self.draft_timer = None
        self.draft_slot = None
        self.draft_value = None
        self.draft_snapshot = None
        self.exact_draft = False
        self.draft_revision = None
        self.draft_recipient = None
        self.selection_writes = {}
        self.chooser_draft = None
        self.usage_reset_at = None
        self.find_drafts = {}       # drafts kept in this window during read-only chat opens
        self.order = []                  # agents in the order they joined this conversation
        self.windows = {}                # agent -> its own terminal window, while open (OwnWindow)
        self.takeback_hinted = False     # "Clear the input to take back..." said once
        self.terminal_takeback_hinted = False
        self.evidence_building = False
        self.evidence_request = None
        self.structure_cancel = None
        self.unseen_reply = None         # an answer finished below the view: "↓ Codex replied"
        self.exchanges = []              # currently running exchanges
        self.unread_exchanges = {}       # entry key -> finished exchanges waiting to be read
        self.exchange_agents = set()     # entries that have sent a message in this sitting
        self.closed_names = {}           # entry key -> the name it had when /close ended it
        self.copied_at = 0.0             # a selection was copied: "copied" on the footer a moment
        self.copy_status = "copied"
        self.voice = None                # the hidden Claude Code session for voice (voice.Hidden)
        self.dictation = None            # holding Space in the input (voice.Dictation)
        self.voice_chip = ""             # "listening" / "transcribing" at the end of the agents line
        self.voice_restarted = False     # a session that died is started again once
        self.voice_since = 0.0
        self.attachment = None           # Ctrl+R: another agent's finished reply for the next message
        self.editing = None              # (entry key, edit.Target, stopped reply), while words are in the input
        self.review_build = None
        self.voice_failed_said = False
        self.setup_card = None
        self.setup_ready_agent = None
        self.setup_waiting = False
        self.setup_started = False
        self.setup_polling = set()
        self._welcome = None
        self.welcome_models = None       # the models the welcome last named (refresh_status)
        self.busy_seconds = ()           # the running replies' whole seconds the agents line shows
        self.glyphs = Glyphs(unicode_ok())
        self.frame = 0
        self.exit_armed = 0.0
        self.exit_armed_key = ""
        self._phase_shown = False
        self.opened_with = ""
        self.hung_up = False
        self.unbindable_shown = set()
        self.turns_finished = 0
        self.seen_notices = set()
        self.ask = None
        self.flow = None
        self.leave_armed = 0.0
        self.unknown_once = None     # (entry, text) for an unknown /word submitted once
        self.terminal_mode = False   # /terminal: Enter runs the line as a shell command
        self.terminal_cwd = None     # its folder (cd); the conversation's folder until changed
        self.terminal_previous = None
        self.terminal_run = None     # the command running now (ui.terminal.Run)
        self.groups_to_stop = set()  # process groups of turns stopped on the way out
        self.leaving = False
        self.closing_transcript = []     # sessions this run touched, printed after exit
        self.switch_mode = False         # Tab held or tapped: arrows open a program or change the model
        self.switch_browsed = False      # an arrow already stepped the model in this hold
        self.switch_timer = None
        self.switch_target = None       # where ordinary input will go if this turns out to be a tap
        self.switch_refusal = ""
        self.switch_held = False
        self.switch_last_tab = 0.0
        self.switch_last_event = 0.0
        self.switch_previous = ""

    # -- layout ---------------------------------------------------------------
    @property
    def pane(self):
        return self.panes[self.current]

    @property
    def input_target(self):
        """The entry shown in the input, including a tap that has yet to settle."""
        return self.switch_target if self.switch_target in self.panes else self.current

    @property
    def ws(self):
        return self.pane.ws

    def welcome_only(self):
        """Nothing in the chat yet but the welcome."""
        try:
            transcript = self.transcript
        except NoMatches:
            return False
        shown = [w for w in transcript.children if w.display]
        return bool(shown) and all(isinstance(w, Welcome) for w in shown)

    def on_resize(self, event):
        """Any new size: the welcome lays itself out again for it (logo, lists) from the top."""
        welcome = self._welcome
        if welcome is not None and welcome.is_attached:
            welcome.refresh(layout=True)
        try:
            self.transcript.call_after_refresh(self.transcript.follow)
            if self.query_one("#open-questions").display:
                self.show_open_questions()
        except NoMatches:
            pass

    # -- entries (an agent + a model + its own session) ---------------------------
    MAX_ENTRIES = 8
    START_ENTRIES = "chat.entries"
    START_ENTRY = "chat.start-entry"

    def make_pane(self, key, agent, ws=None, model=None, effort=None, pending=False):
        """A new entry at the end of the line (its workspace shares the window's conversation)."""
        first = self.first_ws
        ws = ws or Workspace(self.entry_db, self.entry_path)
        ws.observe_replies = True
        ws.agent = agent
        ws._views = first._views              # what folders change is known once, for every entry
        ws.switch_pane = self.select
        ws.thread = first.thread              # one conversation for the whole window
        ws.entry_model = (ws.starting_model(agent) or "") if model is None else model
        ws.entry_effort = (sessions.setting(ws.db, f"effort:{agent}") or "") if effort is None else effort
        pane = Pane(key, ws, agent)
        pane.pending = pending
        self.panes[key] = pane
        return pane

    def new_entry_key(self, agent):
        number = 2
        while f"{agent}~{number}" in self.panes:
            number += 1
        return f"{agent}~{number}"

    def agent_of(self, key):
        pane = self.panes.get(key)
        return pane.agent if pane is not None else key

    def entries_of(self, agent):
        return [k for k, p in self.panes.items() if p.agent == agent]

    def entry_model_name(self, key):
        return self.display_model(key) or "default"

    def entry_name(self, key):
        """"Codex" while that agent has one entry; "Codex gpt-6.2-sol" when it has several."""
        if key not in self.panes:
            gone = self.closed_names.get(key)
            if gone:
                return gone                          # a closed entry keeps the name it had
            key = key.split("~")[0]                  # never an internal key on screen
        agent = self.agent_of(key)
        name = agents.name(agent) if agents.known(agent) else agent
        if key in self.panes and len(self.entries_of(agent)) > 1:
            return f"{name} {self.entry_model_name(key)}"
        return name

    SHORT_MODEL = 10                 # a model name longer than this on a crowded line is shortened

    def display_model(self, key):
        """The model name an entry shows: what its next turn uses; "default" for an entry that
        follows the agent's own default when another entry of the agent chose that same model
        by name (so the two are told apart)."""
        pane = self.panes.get(key)
        model = self.next_model(key)[0].partition(" · ")[0]
        adapter = agents.get(pane.agent) if pane is not None else None
        if adapter is not None and adapter.shows_default and not (pane.ws.entry_model or ""):
            # The Default entry is told apart from the alias it maps to: "default · opus 5.5".
            return "default" + (f" · {adapter.model_label(model)}" if model else "")
        if pane is not None and not (pane.ws.entry_model or "") and model and any(
                (other.ws.entry_model or "") == model for k, other in self.panes.items()
                if k != key and other.agent == pane.agent):
            return "default"
        if adapter is not None and model:
            return adapter.model_label(model)        # "opus 4.8", an alias with its version
        return model

    def short_models(self):
        """Model names for a crowded agents line, never cut in the middle: the agent's own
        short form ("claude-haiku-5-5" -> "haiku", "gpt-6.2-astra" -> "6.2-astra"); still long:
        without what all of the agent's entries share at the start. Two entries that would
        then read the same keep their full names."""
        import os.path as osp
        out = {}
        for agent in dict.fromkeys(p.agent for p in self.panes.values()):
            adapter = agents.get(agent)
            keys = self.entries_of(agent)
            full = {k: self.display_model(k) for k in keys}
            short = {k: (adapter.short_model(n) if n and n != "default" else n) for k, n in full.items()}
            known = [n for n in set(short.values()) if n and n != "default"]
            if len(known) > 1 and any(len(n) > self.SHORT_MODEL for n in known):
                common = osp.commonprefix(known)
                head = max(common.rfind("-"), common.rfind("."), common.rfind(" ")) + 1
                short = {k: (n[head:] if n and n != "default" and len(n) > self.SHORT_MODEL and head < len(n)
                             else n) for k, n in short.items()}
            for key in keys:
                same = [k for k in keys if short[k] == short[key]]
                if len(same) > 1:              # read the same: the names as the agent gives them
                    out[key] = self.next_model(key)[0].partition(" · ")[0] or full[key]
                else:
                    out[key] = short[key]
        return out

    def entry_for(self, agent, model):
        """The open entry of that agent with that model, or None: the same choice, or the
        same model under another name (the alias "opus" for an entry that reports
        "claude-opus-5-5"), so there are never two entries for one model."""
        adapter = agents.get(agent)
        for key, pane in self.panes.items():
            if pane.agent != agent or pane.pending:
                continue
            if (pane.ws.entry_model or "") == (model or ""):
                return key
            if model and (pane.ws.session or pane.ws.entry_model) and adapter.same_model(
                    model, self.next_model(key)[0].partition(" · ")[0]):
                return key
        return None

    def latest_entry(self, agent):
        """That agent's most recently used entry (else its first)."""
        keys = self.entries_of(agent)
        return max(keys, key=lambda k: (self.panes[k].last_used, -keys.index(k))) if keys else None

    def default_entries(self):
        """Start with the native adapters. A chosen model takes precedence over a remembered default."""
        db = self.entry_db
        return [(agent, agent, sessions.setting(db, f"model:{agent}", self.first_ws.starting_model(agent)) or "",
                 sessions.setting(db, f"effort:{agent}") or "")
                for agent in native_tab_order()]

    def start_entries(self):
        try:
            entries = json.loads(sessions.setting(self.entry_db, self.START_ENTRIES) or "[]")
        except ValueError:
            entries = []
        if not isinstance(entries, list):
            return self.default_entries()
        return [row for row in entries if isinstance(row, list) and len(row) == 4
                and all(isinstance(value, str) for value in row) and agents.known(row[1])
                and not getattr(agents.get(row[1]), "retired", False)] or self.default_entries()

    def remember_entries(self):
        entries = [(key, p.agent, p.ws.entry_model, p.ws.entry_effort) for key, p in self.panes.items()]
        sessions.set_setting(self.entry_db, self.START_ENTRIES, json.dumps(entries))

    def entry_target(self, key=None):
        ws = self.panes[key].ws if key in self.panes else self.ws
        return [ws.session, ws.entry_choice, ws.agent, ws.entry_model, ws.entry_effort]

    def remember_target(self, key=None, *, retarget_draft=False):
        """Commit the chat target in the same write that used to save just last_agent. With a key:
        the entry a Tab tap shows before it settles, so that a hard end in that second keeps it.
        A selection saved here ends a read-only find preview."""
        self.find_preview = False
        key = key if key in self.panes else self.current
        ws = self.panes[key].ws if key in self.panes else self.ws
        selected = json.dumps([key, ws.agent, ws.entry_model, ws.entry_effort]) if not ws.session else ""
        self.selection_writes.update({"last_agent": ws.agent, self.START_ENTRY: selected})
        if self.thread.id:
            self.selection_writes[f"chat.target:{self.thread.id}"] = json.dumps(self.entry_target(key))
        if retarget_draft and self.is_mounted_input():
            draft = self.current_draft()
            item = draft["attachment"]
            # An earlier turn attached to an empty input keeps the recipient it was attached for.
            if draft["text"].strip() or not (item and item.get("quote")):
                self.draft_recipient = self.entry_target(key)
                self.draft_revision = self.composer.revision
        self.save_draft()

    def target_entry(self, target):
        """Find the session or saved model choice, even if its pane key changed."""
        # A session that /fresh replaced stands for the entry's newer session.
        aliases = sessions.fresh_sessions(self.entry_db, self.thread.id) if self.thread.id else {}
        if isinstance(target, str):
            target = aliases.get(target, target)
        elif isinstance(target, list) and len(target) == 5:
            target = [aliases.get(target[0], target[0]), *target[1:]]
        if isinstance(target, str):  # Targets saved by older versions.
            if target.startswith("entry:") and target[6:] in self.panes:
                return target[6:]
            return next((key for key, pane in self.panes.items()
                         if target in (pane.ws.session, pane.ws.entry_choice)), None)
        if not isinstance(target, list) or len(target) != 5:
            return None
        session, choice, agent, model, effort = target
        keys = self.entries_of(agent)
        exact = next((key for key in keys if (session and self.panes[key].ws.session == session)
                      or (choice and self.panes[key].ws.entry_choice == choice)), None)
        if exact is None:
            exact = next((key for key in keys if self.panes[key].ws.entry_model == model), None)
        if exact is None and not session:
            exact = next((key for key in keys if not self.panes[key].ws.session
                          and not self.panes[key].ws.entry_choice), None)
            if exact is None and choice and keys and len(self.panes) < self.MAX_ENTRIES:
                # The selection or draft can still have the model if saving the unused entry failed.
                exact = self.new_entry_key(agent)
                self.make_pane(exact, agent, model=model, effort=effort).ws.entry_choice = choice
        if exact is not None:
            self.panes[exact].ws.entry_model, self.panes[exact].ws.entry_effort = model, effort
        return exact

    def reset_entries(self, entries):
        old, self.panes = self.panes, {}
        self.previous_entry = None
        for key, agent, model, effort in entries:
            pane = old.get(key)
            if pane is None:
                ws = self.first_ws if not old and key == self.current else None
                pane = self.make_pane(key, agent, ws=ws, model=model, effort=effort)
            else:
                self.panes[key] = pane
                pane.ws.entry_model, pane.ws.entry_effort = model, effort
            pane.pending = False
            pane.browsed_model = False
            pane.last_used = 0.0
            pane.ws.entry_choice = None
        if self.current not in self.panes:
            self.current = next(iter(self.panes))

    def restore_entries(self, conversation, entries):
        """A saved chat's entries on their own sessions, with the usual fresh native entries
        for agents absent from the chat. Put first entries in tab order, then the rest as used.
        Returns {session: entry key}."""
        open_entries = [entry for entry in entries
                        if not sessions.setting(self.entry_db, f"closed:{entry['session']}")]
        unused = [row for row in sessions.unused_entries(self.entry_db, conversation) if row[1] in tab_order()]
        saved_agents = {entry["agent"] for entry in open_entries}
        closed_agents = ({entry["agent"] for entry in entries}
                         | {agent for agent in tab_order() if sessions.setting(
                             self.entry_db, f"closed-unused:{conversation}:{agent}")}) - saved_agents
        closed_agents.difference_update(agent for _, agent, _, _ in unused)
        base = [entry for entry in self.default_entries() if entry[1] not in closed_agents]
        base += [(agent, agent, self.first_ws.starting_model(agent) or "",
                  sessions.setting(self.entry_db, f"effort:{agent}") or "") for agent in tab_order()
                 if agent in saved_agents and isinstance(agents.get(agent), Provider)]
        if not base:
            base = [entry for entry in self.start_entries() if entry[1] not in closed_agents]
        if not base:
            raise ProtocolError("This chat has no open agent entries.")
        self.reset_entries(base)
        firsts = {key: pane for key, pane in self.panes.items()}
        for pane in firsts.values():
            pane.ws.session, pane.ws.fresh, pane.ws.task = None, False, None
        placed, order = {}, []
        for entry in open_entries:
            agent = entry["agent"]
            if agent not in firsts or len(order) >= self.MAX_ENTRIES:
                continue
            if agent not in order:
                key = agent
            else:
                key = self.new_entry_key(agent)
                self.make_pane(key, agent, model=entry["model"], effort=entry["effort"])
            self.panes[key].ws.resume(entry["session"], remember=False)
            self.panes[key].last_used = len(order) + 1.0      # the order they were used in
            placed[entry["session"]] = key
            order.append(key)
        for choice, agent, model, effort in unused:
            pane = self.panes.get(agent)
            if pane is None or pane.ws.session or pane.ws.entry_choice:
                if len(self.panes) >= self.MAX_ENTRIES:
                    break
                key = self.new_entry_key(agent) if pane else agent
                pane = self.make_pane(key, agent)
            pane.ws.entry_model, pane.ws.entry_effort = model, effort
            pane.ws.entry_choice = choice
        # The line (and Tab) always starts with each agent's first entry in its own place (Codex,
        # then Claude Code: Tab+Left / Tab+Right never flip), then the others as first used.
        firsts_order = [key for key in tab_order() if key in self.panes]
        order = firsts_order + [key for key in order if key not in firsts_order]
        order += [key for key in self.panes if key not in order]
        self.panes = {key: self.panes[key] for key in order}
        return placed

    def drop_unused(self, keep=None, discard=None):
        """Drop unused previews, keeping choices unless model browsing replaced them."""
        remember = False
        for key, pane in list(self.panes.items()):
            if pane.pending and key != keep and not pane.replying and not pane.ws.busy \
                    and (pane.ws.entry_choice is None or key == discard) \
                    and key not in self.windows and not any(a == key for a, _ in self.queue):
                pane.ws.discard_entry_choice()
                del self.panes[key]
                remember |= pane.browsed_model
        if remember:
            self.remember_entries()

    @property
    def welcome(self):
        return self._welcome

    @property
    def replying_panes(self):
        """The agents whose reply runs now, in the order they started."""
        return sorted((p for p in self.panes.values() if p.replying or p.ws.busy),
                      key=lambda p: p.busy_since if p.busy_since is not None else 0.0)

    @property
    def running(self):
        """Some reply runs in this window."""
        return bool(self.replying_panes)

    @property
    def busy_since(self):
        """When the earliest running reply started, or None."""
        times = [p.busy_since for p in self.panes.values() if p.busy_since is not None]
        return min(times) if times else None

    @property
    def activity(self):
        running = [p for p in self.replying_panes if p.busy_since is not None]
        return running[0].activity if running else ""

    @property
    def turn_pane(self):
        """The first running reply's agent (one of them when two run), or None."""
        running = [p for p in self.replying_panes if p.busy_since is not None]
        return running[0] if running else None

    @property
    def paused(self):
        return any(p.paused for p in self.panes.values())

    @property
    def turn_ws(self):
        """The workspace of a running reply (the first), or None."""
        running = self.replying_panes
        return running[0].ws if running else None

    def conversation_title(self):
        """This window's shown chat name, or an empty string for a new chat."""
        conversation = getattr(self.first_ws.thread, "id", None)
        try:
            if not conversation:
                conversation = next((sessions.conversation_of(p.ws.db, p.ws.session)
                                     for p in self.panes.values() if p.ws.session), None)
            if conversation:
                return one_line(sessions.conversation_name(self.first_ws.db, conversation), 200)
        except sqlite3.Error:
            pass
        return ""

    def compose(self):
        from ui import banners
        self.tip = banners.tip()
        facts = self.facts(probe=False)
        self._welcome = Welcome(self.glyphs, self.ws.path, facts, tip=self.tip)
        with Transcript(id="transcript", classes="transcript"):
            yield self._welcome
        yield JobPanel(id="job-panel")
        yield Chooser(self.glyphs, id="chooser")
        yield QueuedLine(id="queued")
        yield RelayLine(id="relay")
        yield Static(id="open-questions", markup=False)
        yield AgentsLine(id="agents-line")
        with Horizontal(id="input-row"):
            yield Gutter(Text(self.glyphs.prompt, style=ACCENT_BOLD), id="prompt")
            yield Composer(id="composer")
        yield Rule(self.glyphs.rule, id="rule-bottom")
        yield StatusLine(id="status")

    @property
    def transcript(self):
        return self.query_one("#transcript", Transcript)

    def get_default_screen(self):
        return TranscriptScreen(id="_default")

    @property
    def composer(self):
        return self.query_one("#composer", Composer)

    @property
    def chooser(self):
        return self.query_one("#chooser", Chooser)

    def on_mount(self):
        loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGHUP):
            try:
                loop.add_signal_handler(number, self.terminate, number)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        self.transcript.vertical_scrollbar.renderer = QuietScrollBar if self.glyphs.fancy else AsciiScrollBar
        self.update_prompt()
        self.composer.set_history(self.ws.history())
        self.composer.cursor_blink = False
        self.load_draft()
        self.update_placeholder()
        self.composer.focus()
        if self.typeahead:
            self.composer.insert(self.typeahead)
        self.set_interval(0.08, self.tick)
        self.set_interval(self.WAKE_SECONDS, self.next_wake)
        if not self.typeahead and self.restart_state is None:
            self.start_intro()           # someone already typing does not get an animation
        self.check_agents()
        self.set_interval(4, self.poll_setup)
        self.start_model_versions()
        self.start_disk()
        self.start_machine()
        self.start_jobs()
        self.start_provider_balance()
        self.build_update = build_update.BuildUpdate()
        if self.build_update.program:
            self.set_interval(0.5, self.show_build_update)
        if self.restart_state is not None and "entries" in self.restart_state:
            self.call_later(self.reopen_after_restart)
        elif not self.typeahead and (chat := self.waiting.latest(self.ws.path)):
            self.call_later(self.resume_conversation, chat)

    async def show_build_update(self):
        if (not self.leaving and self.build_update.notice
                and self.update_rows is not self.transcript.rows):
            self.update_rows = self.transcript.rows
            await self.note(self.build_update.notice, local=True)

    async def reopen_after_restart(self):
        state, self.restart_state = self.restart_state, None
        try:
            if any(row[3] not in agents.ids() for row in state["entries"]):
                raise ValueError("an entry of an agent this build does not have")
            await self.resume_conversation(state.get("chat"), restart=state)
        except Exception:
            # What the build before us handed over does not fit this build: a plain start, never a crash.
            await self.clear_transcript(welcome=True)
            await self.note("restarted · the chat could not be reopened here, /sessions has it")
            return
        await self.note(build_update.RESTARTED)

    def restart_entries(self, entries):
        self.reset_entries([(key, agent, model, effort)
                            for key, _, _, agent, model, effort in entries])
        placed = {}
        for key, session, choice, _, model, effort in entries:
            ws = self.panes[key].ws
            if session:
                ws.resume(session, remember=False)
                placed[ws.session] = key
            ws.entry_choice, ws.entry_model, ws.entry_effort = choice, model, effort
        return placed

    def restart_busy(self):
        return (self.running or self.queue or self.job_run is not None or self.terminal_run is not None
                or self.supervisor_turns or self.end_writing or self.jobs.check_processes)

    async def restart_window(self):
        if not self.restart_busy() and not self.build_update.ready.is_set():
            await asyncio.to_thread(self.build_update.ready.wait)
        if self.restart_busy():
            await self.note(build_update.BUSY)
            return
        state = {"chat": self.thread.id, "selected": self.input_target,
                 "entries": [[key, *self.entry_target(key)] for key in self.panes]}
        self.save_draft()
        self.stop_voice()
        self.close_windows_now()
        try:
            with self.suspend():
                try:
                    self.build_update.restart(state)
                except OSError:
                    pass  # Let Textual resume application mode before writing the row.
        except SuspendNotSupported:
            pass
        self.start_voice()
        await self.note(build_update.FAILED)


    def _handle_exception(self, error):
        cause = error.error if isinstance(error, WorkerFailed) else error
        logging.getLogger(__name__).debug("Unhandled full-screen error", exc_info=cause)
        if self._exception is not None:
            return
        self._return_code = 1
        self._exception = error
        self._exception_event.set()
        self.leaving = True
        try:
            self.stop_turn_group()
        except Exception:
            logging.getLogger(__name__).debug("Error stopping the active turns", exc_info=True)
        self.panic(Text("XFrame stopped after an unexpected error." + self.crash_record(cause)))

    @staticmethod
    def crash_record(cause):
        """The traceback goes to one private file, without local values and with secrets masked.
        Returns the sentence that names the file, or nothing when it could not be written."""
        try:
            folder = sessions.state_dir()
            private_files.directory(folder)
            lines = traceback.format_exception(type(cause), cause, cause.__traceback__)
            private_files.write_text(folder / "last-crash.txt",
                                     time.strftime("%Y-%m-%d %H:%M:%S\n") + redact.text("".join(lines)))
            return f" Details: {folder / 'last-crash.txt'}"
        except Exception:
            return ""

    # -- disk space on the usage line ---------------------------------------------------
    DISK_SECONDS = 10

    def start_disk(self):
        """The free space of the disk that holds this folder, read now and about every 10 s on
        a thread of its own (a slow disk never holds the screen). No reading: no disk item."""
        self.disk = None
        self.disk_start = None
        self.disk_reading = False
        if os.environ.get("XFRAME_NO_DISK"):
            return
        self.disk_folder = self.ws.path
        self.next_disk()
        self.set_interval(self.DISK_SECONDS, self.next_disk)

    # -- the machine watch: free disk and memory in words, and who uses them (machine_watch.py) --
    MACHINE_SECONDS = 10

    def start_machine(self):
        """Looked at now and about every 10 s on a thread of its own. Where nothing can be read
        there is no watch and nothing is ever said."""
        import machine_watch
        import watch_service
        watch_service.start_in_background()
        self.machine = machine_watch.monitor(self.ws.path)
        self.machine_looking = False
        self.book_database = self.ws.db.execute("PRAGMA database_list").fetchone()[2]   # worker_book.py, kept by the same look
        self.next_worker_look = 0.0
        if self.machine is not None:
            self.next_machine()
            self.set_interval(self.MACHINE_SECONDS, self.next_machine)

    def next_machine(self):
        if self.machine_looking or self.leaving:  # the last look has not come back: no pile-up
            return
        self.machine_looking = True
        self.look_at_machine()

    @work(thread=True, group="machine")
    def look_at_machine(self):
        try:
            alerts = self.machine.tick()
        except Exception:
            logging.getLogger(__name__).debug("The machine watch failed", exc_info=True)
            alerts = []
        if time.monotonic() >= self.next_worker_look and self.book_database:
            self.next_worker_look = time.monotonic() + 60
            try:
                import worker_book
                worker_book.note_running(self.book_database, seconds=1.0)
            except Exception:
                logging.getLogger(__name__).debug("The worker book failed", exc_info=True)
        try:
            self.call_from_thread(self.got_machine, alerts)
        except Exception:
            pass                                 # XFRAME is closing

    def got_machine(self, alerts):
        self.machine_looking = False
        if alerts and not self.leaving:
            self.run_worker(self.show_machine_alerts(alerts), group="machine-rows")

    async def show_machine_alerts(self, alerts):
        import machine_watch
        for alert in alerts:
            await self.add(machine_line(self.glyphs, alert.text, alert.critical))
            if alert.mine:                       # one desktop notice, from the window that found it
                machine_watch.notice(alert)
        self.bell()

    async def show_machine(self):
        if getattr(self, "machine", None) is None:
            await self.note("No machine readings here.")
            return
        text = await asyncio.to_thread(self.machine.report)
        if not self.leaving:
            await self.add(Line("", Text(text)))

    async def show_workers(self, argument):
        """The worker book (worker_book.py), brought up to date off the screen's thread."""
        import worker_book
        database = self.ws.db.execute("PRAGMA database_list").fetchone()[2]
        reading = asyncio.create_task(asyncio.to_thread(worker_book.show, database, argument, seconds=8.0,
                                                           width=max(40, self.size.width - 4)))
        done, _ = await asyncio.wait({reading}, timeout=1.0)
        if not done:
            await self.note("Reading the worker records…")
        try:
            text = await reading
        except Exception:
            text = "xframe cannot read the worker book."
        if not self.leaving:
            await self.add(Line("", Text(text)))

    def next_disk(self):
        if self.disk_reading:                    # the last reading has not come back: no pile-up
            return
        self.disk_reading = True
        self.read_disk()

    @work(thread=True, group="disk")
    def read_disk(self):
        try:
            usage = shutil.disk_usage(self.disk_folder)
            reading = (usage.free, usage.used)
        except Exception:
            reading = None
        try:
            self.call_from_thread(self.got_disk, reading)
        except Exception:
            pass                                 # XFRAME is closing

    def got_disk(self, reading):
        self.disk_reading = False
        before = self.disk
        if reading is None:
            self.disk = None
        else:
            free, used = reading
            if self.disk_start is None:
                self.disk_start = free           # the change is counted from here
            # The share used as df shows it: used of what can be used (reserved blocks left out).
            seen = used + free
            self.disk = {"used": used * 100 / seen if seen else 0.0, "free": free,
                         "change": self.disk_start - free}
        if self.disk != before:
            try:
                self.query_one(StatusLine).refresh()
            except NoMatches:
                pass

    # -- the model versions an agent uses (Claude: from its own records) -------------
    VERSIONS_MAX_AGE = 86400          # the records are read again at most once a day

    def start_model_versions(self):
        """What each alias stood for (stored when its replies said so), then, off the screen's
        thread, the versions found in the agent's own records (cached in XFRAME's state folder).
        Until that is done the model list has the aliases only."""
        try:
            rows = self.first_ws.db.execute("SELECT key, value FROM settings WHERE key LIKE 'alias-model:%'").fetchall()
        except sqlite3.Error:
            rows = []
        for key in agents.ids():
            adapter = agents.get(key)
            if hasattr(adapter, "alias_seen"):
                adapter.alias_seen = {k.split(":", 2)[2]: v for k, v in rows if k.startswith(f"alias-model:{key}:")}
            if hasattr(adapter, "known_versions"):
                adapter.known_versions = []
        self.load_model_versions()

    @work(thread=True, group="versions", exclusive=True)
    def load_model_versions(self):
        import json
        for key in agents.ids():
            adapter = agents.get(key)
            if not hasattr(adapter, "scan_versions"):
                continue
            cache = sessions.state_dir() / f"{key}-models.json"
            try:
                data = json.loads(cache.read_text())
                models = [str(m) for m in data["models"]]
                fresh = time.time() - float(data["scanned"]) < self.VERSIONS_MAX_AGE
            except (OSError, ValueError, KeyError, TypeError):
                models, fresh = [], False
            if not fresh:
                models = adapter.scan_versions()
                try:
                    private_files.directory(cache.parent)
                    private_files.write_text(cache, json.dumps({"scanned": time.time(), "models": models}))
                except OSError:
                    pass
            adapter.known_versions = models
        try:
            self.call_from_thread(self.refresh_status)
        except RuntimeError:
            pass

    # -- opening animation (once per launch) ----------------------------------
    def start_intro(self):
        frames = self.welcome.logo()
        if not intro.wanted(self.glyphs) or frames is None:
            return
        self.welcome.intro = intro.Intro(frames)
        if frames.texts is None:
            # Built after the first paint, in a thread: opening XFRAME does not wait for it.
            threading.Thread(target=frames.build, name="xframe-opening", daemon=True).start()
        self.intro_timer = self.set_interval(1 / frames.fps, self.intro_tick)

    def intro_tick(self):
        current = self.welcome.intro
        if current is None or current.done:
            self.finish_intro()
        else:
            self.welcome.refresh()

    def finish_intro(self):
        """End the animation now and show the final frame. Safe to call any time."""
        if self.welcome.intro is None:
            return
        self.welcome.intro.finish()
        self.welcome.intro = None
        self.intro_timer.stop()
        self.welcome.refresh()

    async def on_event(self, event):
        """A printable key that arrives while the input has no focus yet (the first moments) goes
        into the input right here, in arrival order. Sent on to the transcript (focused first at
        start), it bubbles back to on_key and could land after a later key the input took directly
        (seen in tmux as "abdc" for "abcd")."""
        if isinstance(event, tevents.MouseEvent) and self._exit:
            return
        if isinstance(event, (tevents.MouseDown, tevents.MouseUp, tevents.Click)) and event.button not in (0, 1):
            # Right and middle buttons do nothing in xframe: never part of a double click (that
            # would select the whole line), never a new selection. What is highlighted stays, and
            # it was copied when it was highlighted.
            return
        if isinstance(event, tevents.MouseDown) and self.switch_mode:
            self.end_switch_mode()                   # a click ends the Tab gesture at once
        if (isinstance(event, (tevents.Key, tevents.Paste)) and not event.is_forwarded
                and len(self.screen_stack) == 1):
            composer = self.focused
            if self.input_action_done is not None and not isinstance(composer, Composer):
                composer = self.composer
                composer.focus()
            if isinstance(composer, Composer):
                # Keep bindings and text in the same queue while a list or chat opens.
                if isinstance(event, tevents.Key):
                    self.app_focus = True
                    self.screen._clear_tooltip()
                composer._forward_event(event)
                return
        line_break = isinstance(event, tevents.Key) and event.key in ("enter", "ctrl+j", "alt+enter")
        if (isinstance(event, tevents.Key) and not event.is_forwarded
                and (line_break or (event.is_printable and event.character))
                and len(self.screen_stack) == 1 and self.is_mounted_input()
                and (self.focused is None or isinstance(self.focused, Transcript))):
            # A line break here is what on_key makes of it too: a new line, never a send (an
            # unbracketed paste's line break must stay between its lines).
            self.app_focus = True
            self.finish_intro()
            self.end_switch_mode()
            self.composer.focus()
            self.composer.insert("\n" if line_break else event.character)
            return
        await super().on_event(event)

    def on_key(self, event):
        """A printable key no widget took (e.g. typed while focus is still settling at start)
        belongs in the input, never on the floor."""
        if event.key in ("enter", "ctrl+j", "alt+enter"):
            # ctrl+j is what a line break becomes when the terminal was briefly in cooked mode
            # (between the start-up probe and the full screen). An Enter no widget took (an unmarked paste's line break while the input is not
            # there or not focused yet): a new line in the input, never a send.
            event.stop()
            if not self.is_mounted_input():
                self.typeahead += "\n"
            else:
                self.composer.focus()
                self.composer.insert("\n")
            return
        if event.is_printable and event.character:
            try:
                composer = self.composer
            except Exception:                  # no screen yet, or no input on it yet
                self.typeahead += event.character
                return
            event.stop()
            self.finish_intro()
            composer.focus()
            composer.insert(event.character)

    def is_mounted_input(self):
        try:
            self.composer
        except Exception:                  # no screen yet, or no input on it yet
            return False
        return True

    def on_paste(self, event):
        """A paste that reached no input (e.g. during the first moments) still lands in it."""
        from textsafe import clean
        from ui.paste import PLACEHOLDER
        try:
            composer = self.composer
        except NoMatches:
            self.typeahead += clean(event.text.replace(PLACEHOLDER, "\x1b"), tab=None)
            return
        event.stop()
        self.finish_intro()
        self.end_switch_mode()
        composer.focus()
        composer.insert(clean(event.text.replace(PLACEHOLDER, "\x1b"), tab=None))

    def stop_terminal(self):
        if self.terminal_run is not None:
            self.terminal_run.kill_now()

    def stop_turn_group(self):
        """Leaving while a turn runs: SIGTERM its process group now and remember it, so the
        caller (cli.py, after the screen is gone) can make sure it is gone, with SIGKILL after
        1.5 s if needed. A timer thread here would die with XFRAME before it fired."""
        self.stop_terminal()                         # a terminal command does not outlive XFRAME
        self.stop_voice()                            # nor the hidden voice session
        self.close_windows_now()                     # nor a window it opened
        for pane in self.panes.values():
            pane.ws.save_growing_reply()
            turn = pane.ws.turn
            if turn is not None and turn.process is not None and turn.process.returncode is None:
                events.kill_group(turn.process.pid, signal.SIGTERM)
                self.groups_to_stop.add(turn.process.pid)
            pane.ws.interrupt()
        turn = self.job_stop_now()                   # a task's try too
        if turn is not None and turn.process is not None and turn.process.returncode is None:
            events.kill_group(turn.process.pid, signal.SIGTERM)
            self.groups_to_stop.add(turn.process.pid)

    def terminate(self, number):
        """SIGTERM/SIGHUP: stop the agent's process group now, then leave cleanly. After a
        SIGHUP the terminal is gone: cli.watch_terminal ends the process if leaving hangs."""
        if number == signal.SIGHUP:
            self.hung_up = True
        asyncio.ensure_future(self.leave_now(128 + number))

    async def leave_now(self, code=0):
        """Leave while a turn may run: SIGTERM its process group, give it up to 1.5 s, then
        SIGKILL what is left, all before the screen's loop closes (a process still running
        when the loop is gone makes asyncio print errors on the way out)."""
        turns = [pane.ws.turn for pane in self.panes.values()]
        if self.job_run is not None and self.job_run.ws is not None:
            turns.append(self.job_run.ws.turn)    # a task's try stops the same way
        self.leaving = True                       # nothing more is drawn from here on
        self.cancel_structure()
        self.stop_turn_group()
        self.save_draft()
        for turn in turns:
            process = getattr(turn, "process", None)
            if process is None:
                continue
            deadline = time.monotonic() + 1.5
            while process.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if process.returncode is None:
                events.kill_group(process.pid, signal.SIGKILL)
                deadline = time.monotonic() + 1.0
                while process.returncode is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
        for key in self.panes:                    # last events must not draw on a closing screen
            self.workers.cancel_group(self, f"turn-{key}")
        self.workers.cancel_group(self, "job-try")        # its try is ended (cut off) on the way out
        self.exit(return_code=code)

    def exit(self, result=None, return_code=0, message=None):
        self.cancel_structure()
        self.cancel_find()
        if self.screen_stack and isinstance(self.screen, TranscriptScreen):
            self.screen._stop_auto_scroll()
        for pane in self.panes.values():
            pane.ws.save_growing_reply()
        self.save_draft()
        super().exit(result, return_code, message)

    def facts(self, probe=True):
        """What the welcome block shows; per agent, so one slow or broken agent hides nothing."""
        recent_tasks = tasks.listing(self.ws.db, self.ws.path)[:3]
        recent = self.ws.recent()
        for row in recent:
            row["title"] = sessions.conversation_name(self.ws.db, row["id"], row["title"])
        return {"agents": [self.ws.status(key) for key in agents.ids()], "recent": recent,
                "jobs": jobs_here(self.ws.db, self.ws.path),
                "usage": {key: self.ws.usage(key) for key in agents.ids()},
                "tasks": tasks.summary(self.ws.db, self.ws.path), "recent_tasks": recent_tasks,
                "chats": len([c for c in sessions.list_conversations(self.ws.db, self.ws.path)
                              if any(agents.known(a) for a in c["agents"])])}

    def refresh_job_facts(self):
        welcome = self.welcome
        if welcome.is_attached:
            jobs = jobs_here(self.ws.db, self.ws.path)
            if jobs != welcome.facts.get("jobs"):
                welcome.set_facts({**welcome.facts, "jobs": jobs})

    @work(group="probe")
    async def check_agents(self, keys=None, again=False):
        """Every launch: probe each CLI, its login and what it reports without a turn (in
        threads, during the intro), then usage. Results replace anything cached. again=True
        checks anew (back from the agent's own terminal, after a turn that failed): the
        agent shows "checking" until the new answer is in."""
        startup = keys is None
        keys = keys or agents.ids()

        async def one(key):
            # Each agent shows its own result as soon as it has one: a slow one holds up nobody.
            if again:
                agents.get(key).mark_checking()              # "checking" from this moment on
                self.refresh_facts()
            self.set_timer(0.1, self.refresh_facts)
            # In XFRAME's neutral folder, never the one in use; then what an approved folder changes.
            await self.ws.ensure_checked(key, again)
            self.refresh_facts()
        await asyncio.gather(*(one(key) for key in keys))
        self.start_voice()
        if startup and not self.setup_started:
            self.setup_started = True
            self.setup_waiting = not any(s.usable for s in self.welcome.agents)
            if self.setup_waiting:
                await self.show_setup()
            else:
                self.select_ready_agent(self.welcome.agents)
        self.update_placeholder()
        self.refresh_usage()

    def refresh_facts(self):
        """New agent facts and usage; the recent and task lists stay as they were at launch."""
        if self._closing or self._closed:
            return
        facts = dict(self.welcome.facts)
        facts["agents"] = [self.ws.status(key) for key in agents.ids()]
        facts["usage"] = {key: self.ws.usage(key) for key in agents.ids()}
        if self.welcome.is_attached:
            self.welcome.set_facts(facts)
        else:
            self.welcome.facts = facts          # gone with the first message; facts still read
        if self.setup_started:
            statuses = facts["agents"]
            ready = [s for s in statuses if s.usable]
            if self.setup_ready_agent not in {s.id for s in ready}:
                self.setup_ready_agent = None
            if self.setup_waiting and ready:
                self.setup_waiting = False
                self.setup_ready_agent = ready[0].id
                self.select_ready_agent(ready)
            elif not ready and all(s.state != "checking" for s in statuses):
                self.setup_waiting = True
            if self.setup_card and self.setup_card.is_attached:
                self.update_setup_card(self.setup_text(statuses))
        self.update_placeholder()
        self.refresh_status()

    def select_ready_agent(self, statuses):
        ready = next((s.id for s in statuses if s.usable and s.id in setup.INSTALL), None)
        mine = self.ws.status()
        # An agent that is only being checked again keeps the selection (back from its own window).
        # Nor is the owner moved away from an agent that holds his waiting messages.
        held = self.pane.needs or any(key == self.current for key, _ in self.queue)
        if ready and self.pane.agent in setup.INSTALL and not mine.usable and mine.state != "checking" \
                and not self.running and not held:
            self.select(self.bring_back(ready), remember=False)

    @work(group="view", exclusive=True)
    async def update_view(self):
        """What the run folder's approved config changes (model, login), read off the loop."""
        await self.ws.refresh_views()
        self.refresh_facts()

    @work(group="usage", exclusive=True)
    async def refresh_usage(self, keys=None):
        """Read usage for agents that can report it without a turn (in the background)."""
        changed = False
        for key in keys or agents.ids():
            changed = await self.ws.refresh_usage(key) or changed
        if changed:
            self.refresh_facts()

    def setup_text(self, statuses=None):
        styles = {"heading": BOLD, "ready": ACCENT, "waiting": WARN, "missing": DIM, "error": ERROR, "plain": PLAIN}
        facts = [setup.fact(s) for s in (statuses or self.welcome.agents)]
        text = Text()
        for words, role in setup.lines(facts, width=max(20, self.size.width - 5)):
            text.append(words + "\n", style=styles[role])
        if self.setup_ready_agent:
            text.append(f"{agents.name(self.setup_ready_agent)} is ready.", style=ACCENT)
        text.rstrip()
        return text

    async def show_setup(self):
        text = self.setup_text()
        if self.setup_card and self.setup_card.is_attached and self.last_item is self.setup_card:
            self.update_setup_card(text)
        else:
            if self.setup_card and self.setup_card.is_attached:
                await self.transcript.discard(self.setup_card)     # one card: an older one would contradict it
            self.setup_card = Line("", text)
            await self.add(self.setup_card, mutable=True)

    def update_setup_card(self, text):
        if text != self.setup_card.text:
            self.setup_card.text = text
            if self.setup_card.is_mounted:
                self.setup_card.query_one(".main", Static).update(text)

    FOCUS_ACCOUNT_WAIT = 4     # seconds between sign-in checks when the user comes back to the window

    def on_app_focus(self):
        self.poll_setup(focus=True)

    def poll_setup(self, focus=False):
        if self.welcome is not None and (self.setup_started or self.welcome.is_mounted) and not self.leaving:
            for key in setup.INSTALL:
                if agents.known(key) and key not in self.setup_polling:
                    self.setup_polling.add(key)
                    self.poll_program(key, focus)

    @work(group="setup")
    async def poll_program(self, key, focus=False):
        try:
            await self.refresh_program(key, focus=focus)
        finally:
            self.setup_polling.discard(key)

    async def refresh_program(self, key, manual=False, focus=False):
        adapter = agents.get(key)
        state = next((s.state for s in self.welcome.agents if s.id == key), "checking")
        # A message that waits for this agent's sign-in keeps the check going, like an empty first start.
        held = [p for p in self.panes.values() if p.agent == key and p.needs in ("login", "start")]
        changed = await asyncio.to_thread(adapter.refresh_installation, self.ws.run_folder(), state, manual,
                                          self.setup_waiting or bool(held),
                                          self.FOCUS_ACCOUNT_WAIT if focus else None)
        if self.leaving:
            return
        # The same file put back counts as no change for the check, but what is shown must follow.
        if changed or self.ws.status(key).state != state:
            self.refresh_facts()
            if adapter.program and self.ws.status(key).usable:
                await self.ws.refresh_view(key)
                self.refresh_facts()
        if held and self.ws.status(key).usable:
            for pane in held:
                pane.needs = None                  # signed in (or it starts now): its waiting messages go
            self.show_queue()
            self.refresh_agents_line()
            if self.queue:
                await self.send_next()

    # -- ticking --------------------------------------------------------------
    def tick(self):
        if self._closing or self._closed:
            return                                     # the widgets may already be gone
        try:
            self._tick()
        except NoMatches:
            pass                                       # torn down between two ticks: nothing to draw

    def _tick(self):
        self.frame += 1
        if self.frame % 12 == 0 and self.thread.id:
            elsewhere = self.waiting.elsewhere(self.thread.id)
            if elsewhere != self.waiting_elsewhere:
                self.waiting_elsewhere = elsewhere
                self.show_queue()
        if self.usage_reset_at is not None and time.time() >= self.usage_reset_at:
            self.usage_reset_at = None
            self.refresh_status()
        if self.queued_retries and self.frame % 4 == 0:
            self.poll_queued_retries()
        if self.job_run is not None or self.supervisor_turns or self.jobs.check_processes:
            self.poll_job_stops()
        if self.job_run is not None and self.frame % 12 == 0:
            self.refresh_panel()                       # its "working 2m 10s"
            self.job_lines_update()                    # a team job's one line too
        if self.voice_chip == "listening" and self.frame % 6 == 0:
            self.refresh_agents_line()                 # its seconds
        if self.busy_since is not None:
            if self.frame % 2 == 0:
                for pane in self.panes.values():
                    if not pane.replying:
                        continue
                    for row in pane.running_tools.values():
                        row.tick(self.frame)
                    # The running line and a fold show whole seconds: redrawn once a second.
                    seconds = int(time.monotonic() - pane.busy_since)
                    if seconds != pane.shown_seconds:
                        pane.shown_seconds = seconds
                        if pane.running_line is not None and pane.running_line.is_attached:
                            pane.running_line.refresh()
                        if pane.exchange is not None and pane.exchange.fold is not None:
                            pane.exchange.fold.refresh()
            # A streaming reply grows without new widgets: start following once it overflows.
            # (If the user scrolled up, Textual has released the anchor and this leaves it alone.)
            self.transcript.follow()
            # The spinner turns every tick; the agents line (and the welcome) only when a reply's
            # whole seconds change: anything else that changes them calls refresh_status itself.
            seconds = tuple(int(time.monotonic() - p.busy_since) for p in self.panes.values() if p.replying)
            if seconds != self.busy_seconds:
                self.busy_seconds = seconds
                self.refresh_status()
            else:
                self.query_one(StatusLine).refresh()
        elif self.exit_armed and time.monotonic() - self.exit_armed > 2:
            self.exit_armed = 0.0
            self.refresh_status()
        elif self.ws.phase or self._phase_shown:
            self._phase_shown = bool(self.ws.phase)        # one more refresh once it is over
            self.refresh_status()

    def refresh_status(self):
        try:
            self.query_one(StatusLine).refresh()
            self.refresh_agents_line()
            if self.welcome is not None and self.welcome.is_attached:
                # Its agents line names the next message's model: redrawn when that changes.
                models = tuple(self.shown_model(key) for key in self.panes)
                if models != self.welcome_models:
                    self.welcome_models = models
                    self.welcome.refresh()
        except NoMatches:
            pass            # the screen is gone (leaving while a late check finished): nothing to draw

    def shown_model(self, agent=None):
        """The next turn's model and effort in plain words, for example "fable · high effort"."""
        model, effort = self.next_model(agent)
        key = agent or self.current
        has_models = self.panes[key].ws.agent_info(self.agent_of(key)).model if key in self.panes else True
        if model and agents.known(self.agent_of(key)):
            model = agents.get(self.agent_of(key)).model_label(model)
        return plain_model(model or ("default" if has_models else ""), effort)

    def next_model(self, agent=None):
        """(model, effort) for the next send, each "" when unknown."""
        key = agent or self.current
        if key not in self.panes and self.entries_of(key):
            key = self.latest_entry(key)         # an agent id whose first entry was closed
        if key not in self.panes:
            return "", ""                        # that agent has no entry here now
        return self.panes[key].ws.turn_settings().shown

    def hints(self):
        g = self.glyphs
        if self.escape_stop_pending():
            esc = None                   # a stop is under way: Esc does nothing more until it ends
        elif self.queue:
            esc = ("esc needs empty input to take back waiting" if self.composer.text else
                   "esc take back last waiting")
        else:                            # with the automatic relay on, its own label says "esc stops"
            esc = "esc interrupt" if self.auto is None and self.escape_target() is not None else None
        if self.exit_armed and not self.switch_mode:
            return [f"{self.exit_armed_key} again to exit"]
        if self.terminal_mode and not self.chooser.is_open and self.ask is None and not self.switch_mode:
            # The input is a shell prompt here: Esc never puts a waiting message into it.
            return [f"{g.enter} run", "esc stop a running command", "/terminal back to messages"]
        if self.chooser.is_open:
            if self.chooser.picker.kind == "palette":
                return [f"{g.up_down} move", "tab complete", f"{g.enter} run", "esc close"]
            if self.chooser.picker.kind == "find":
                return [f"{g.enter} open", "ctrl+r attach", "esc close"]
            return [f"{g.up_down} move", f"{g.enter} select", "esc close"]
        if self.find_scan is not None:
            return ["Searching saved turns", "esc cancel"]
        if self.ask is not None:
            return [f"{g.enter} save", "esc cancel"]
        if self.switch_mode:
            order = native_tab_order()
            left, right = ("←", "→") if g.fancy else ("left", "right")
            model = f"{g.up_down} {self.entry_name(self.current)} model"
            return [model, f"{left} {agents.name(order[0])} window", f"{right} {agents.name(order[-1])} window",
                    "esc done"]
        switch = (["tab agent", f"tab+{g.left_right} open in its own window"] if len(agents.ids()) > 1
                  else [f"tab+{g.left_right} open in its own window"])
        stop = ["esc stop the task"] if self.esc_stops_task() else []
        target = self.stop_target() if self.running else None
        hear = [] if target is None or target.job_turn or target.stopping else [
            "alt+x stop it and send yours" if any(a == target.key for a, _ in self.queue) else "alt+x stop it"]
        now = self.send_now_target() if self.running else None
        send = ["alt+s send now"] if now is not None and now[1] is not None and not now[0].job_turn else []
        if self.running:
            if self.composer.text.strip():
                return [f"{g.enter} queues", *filter(None, [esc]), *send, *hear]
            return [*filter(None, [esc]), *send, *hear, *switch, f"tab+{g.up_down} model"]
        if self.recovered:
            return switch
        if self.queue:
            sendable = any(agent not in self.windows and not getattr(self.panes.get(agent), "needs", None)
                           for agent, _ in self.queue)     # not held by a window or by the owner
            return [*([f"{g.enter} sends the next"] if sendable else []),
                    *filter(None, [esc]), *stop, *switch]
        if self.composer.text.strip():
            return [f"{g.enter} send", *switch, "ctrl+j newline"]
        return [*stop, "F2 API providers", *switch, f"tab+{g.up_down} model", "/ commands"]

    def update_placeholder(self):
        try:
            chooser = self.chooser
        except NoMatches:                       # the screen is not built yet, or is being taken down
            return
        if chooser.is_open and chooser.picker.kind != "palette":
            text = "type to filter"
        elif getattr(self, "voice_chip", "") == "listening":
            text = f"Speak now{self.glyphs.ellipsis} let go of Space when you are done"
        elif self.ask is not None:
            text = self.ask.placeholder
        elif self.terminal_mode:
            text = "Type a command"
        elif self.welcome.agents and not any(a.usable or a.state == "checking" for a in self.welcome.agents):
            text = "no agent ready" if any(a.installed for a in self.welcome.agents) else "no agent installed"
        else:
            text = f"Message {self.entry_name(self.input_target)}"
        self.composer.placeholder = text
        self.update_prompt()

    def update_prompt(self):
        """The input's marker in the selected agent's colour."""
        try:
            marker = (Text("$", style=meta_style("green", bold=True)) if self.terminal_mode
                      else Text(self.glyphs.prompt, style=agent_style(self.agent_of(self.input_target), True)))
            self.query_one("#prompt", Gutter).update(marker)
        except NoMatches:
            pass

    def show_queue(self):
        line = self.query_one("#queued", QueuedLine)
        line.display = bool(self.queue or self.waiting_elsewhere)
        line.refresh(layout=True)
        self.update_placeholder()
        self.refresh_status()

    def queue_text(self, width):
        """The oldest waiting messages, with each entry's place and reason for waiting."""
        queue = self.queue
        shown = queue if len(queue) <= 4 else queue[:3]
        text = Text(no_wrap=True, overflow="crop")
        if self.recovered:
            text.append(waiting.banner(len(self.recovered)) + "\n", style=WARN)
        if self.waiting_elsewhere:
            text.append(f"{self.waiting_elsewhere} waiting in another window\n", style=DIM)
        if not shown:
            text.rstrip()
            return text
        arrow = "→" if self.glyphs.fancy else "->"
        told = set()
        places = {}
        labels = []
        for agent, _ in shown:
            places[agent] = places.get(agent, 0) + 1
            labels.append(f"{self.entry_name(agent)} {places[agent]}")
        wide = max(cell_len(label) for label in labels)
        for number, ((agent, message), label) in enumerate(zip(shown, labels)):
            said = getattr(message, "shown", message)
            masked = redact.terminal(said).strip()
            first = masked.splitlines()[0] if masked else ""
            if getattr(message, "uncertain", False):
                first = "delivery unconfirmed · " + first
            if isinstance(message, saved_find.Quote):
                first = (first + "  " if first else "") + "with an earlier turn"
            elif getattr(message, "relay", None):
                first = (first + "  " if first else "") + f"{'↪' if self.glyphs.fancy else '->'} with {message.relay}'s reply"
            missing = getattr(message, "missing_recipient", "")
            tag = f"  {arrow} {missing or self.entry_name(agent)}"
            if missing:
                first = "entry closed · " + first
            why = short = ""
            needs = getattr(self.panes.get(agent), "needs", None)
            if agent in self.windows and agent not in told:
                told.add(agent)
                why = f"goes out when {self.entry_name(agent)}'s own window is closed"
                short = "waits for its window to close"
            elif needs and agent not in told:
                told.add(agent)
                who = agents.name(self.agent_of(agent))
                why, short = {
                    "trust": (f"waits until {who} is allowed in this folder", "waits for folder approval"),
                    "login": (f"waits until you log in to {who}", "waits for login"),
                    "start": (f"waits until {who} can start", "waits for it to start"),
                }[needs]
            room = width - 13 - wide - cell_len(tag)
            suffix = ""
            if why:
                if cell_len(why) + 3 > room - 16:
                    why = short
                if cell_len(why) + 3 <= room - 4:
                    suffix = "   " + why
            text.append("  waiting  " if number == 0 else " " * 11, style=DIMMER)
            text.append(label + " " * (wide - cell_len(label) + 2), style=DIM)
            room -= cell_len(suffix)
            if room >= cell_len(self.glyphs.ellipsis):
                text.append(cut(first, room, self.glyphs.ellipsis), style=DIMMER)
            text.append(tag, style=agent_style(self.agent_of(agent)))
            text.append(suffix, style=DIMMER)
            text.append("\n")
        if len(queue) > len(shown):
            text.append(" " * 11 + f"+{len(queue) - len(shown)} more waiting", style=DIM)
        text.rstrip()
        return text

    # -- transcript -----------------------------------------------------------
    async def add(self, widget, in_turn=None, *, mutable=False, local=False):
        """Into the window's transcript. Only a running reply's own output (in_turn: its agent's
        Pane) goes into its block. Local chat commands put their output above live exchanges."""
        if self.leaving:
            raise asyncio.CancelledError()        # leaving: the turn's last events are not drawn
        transcript = self.transcript
        pane = in_turn if isinstance(in_turn, Pane) else None
        inside = pane is not None and pane.block is not None and pane.block.is_attached
        target = pane.block if inside else transcript
        if getattr(widget, "note", False) and getattr(self.last_item, "note", False) and target.rows.entries:
            previous = target.rows.entries[-1]
            if previous.widget is self.last_item or previous.data is self.last_item.text:
                widget.add_class("tight")         # notes in a row sit on consecutive lines
        if inside:
            line = pane.running_line
            before = line if line is not None and line.parent is pane.block else None
            await pane.block.add_item(widget, before=before, mutable=mutable)
        else:
            local = (local or _local_command.get()) and isinstance(widget, Line) and not mutable
            before = self.first_live_band() if local else None
            await transcript.mount(widget, before=before)
            if not mutable:
                transcript.archive(widget, item_row(widget))
        self.last_item = widget
        transcript.call_after_refresh(transcript.follow)
        return widget

    def first_live_band(self):
        live = {widget for ex in self.exchanges if ex.running for widget in (ex.fold, *ex.parts()) if widget is not None}
        return next((row.widget for row in self.transcript.rows.entries if row.widget in live), None)

    def settle_exchange(self, pane, state="replied"):
        """An exchange (the band and its agent's reply) that finishes moves to the bottom when
        anything was added below it meanwhile: the chat reads in the order answers finished,
        and an exchange never moves again after that. At the bottom the view stays at the
        bottom; scrolled up, the view stays put and the footer says "↓ Codex replied".
        The reply of an agent that is not selected (two or more in use) goes to the bottom as
        one line, unread, until that agent is selected."""
        transcript = self.transcript
        ex, pane.exchange = pane.exchange, None
        if ex is not None:
            ex.running = False
            ex.state = state
            ex.finished = time.monotonic()
            if ex.quiet:                             # a team plan turn: its one line stays where it is
                self.archive_exchange(ex)
                return
        parts = [w for w in (pane.turn_user, pane.block)
                 if w is not None and w.is_attached and w.parent is transcript]
        shown = [w for w in parts if w is not pane.block or bool(w.rows.entries)]
        if ex is not None and (not shown or ex not in self.exchanges):
            self.drop_fold(ex)                       # nothing of it is left to show
            if ex in self.exchanges:
                self.exchanges.remove(ex)
            ex = None
        if not parts:
            return
        at_bottom = transcript.scroll_y >= transcript.max_scroll_y - 1
        if (ex is not None and self.collapsing() and ex.agent != self.current
                and not isinstance(pane.turn_prompt, review.Request)):
            self.drop_fold(ex)
            ex.finished_text = ex.reply_text()
            ex.saved_parts = self.archive_exchange(ex)
            for row in ex.saved_parts:
                row.hidden = True
                row.widget.display = False
                transcript.move_to_end(row)
            ex.band = ex.block = ex.pane = None
            self.unread_exchanges.setdefault(ex.agent, []).append(ex)
            ex.fold_row = Row(make=functools.partial(Fold, ex), join_previous=Fold.join_previous)
            transcript.append_rows([ex.fold_row])
            if at_bottom:
                transcript.call_after_refresh(transcript.to_end)
            self.refresh_agents_line()
            self.keep_waiting_last()
            return
        if transcript.rows.entries[-1].widget is not parts[-1]:
            for widget in parts:
                transcript.move_to_end(transcript.rows.mounted[widget])
            if at_bottom:
                transcript.call_after_refresh(transcript.to_end)
            else:
                self.unseen_reply = self.entry_name(pane.key)
                self.refresh_status()
            self.keep_waiting_last()
        if ex is not None:
            self.archive_exchange(ex)

    def archive_exchange(self, ex):
        records = []
        for widget in ex.parts():
            row = widget.archive_row() if isinstance(widget, ReplyBlock) else item_row(widget)
            if isinstance(widget, ReplyBlock):
                row.data = ex.pane.ws.turn_id
            records.append(self.transcript.archive(widget, row))
        if ex in self.exchanges:
            self.exchanges.remove(ex)
        return records

    def open_exchange(self, ex, *, move):
        transcript = self.transcript
        transcript.remove_row(ex.fold_row)
        for row in ex.saved_parts:
            row.hidden = False
            if row.widget is not None:
                row.widget.display = True
            if move:
                transcript.move_to_end(row)
        transcript.refresh(layout=True)

    def collapsing(self):
        """Other agents' exchanges fold only while two or more agents are in use here."""
        return len(self.exchange_agents) >= 2

    def drop_fold(self, ex):
        fold, ex.fold = ex.fold, None
        if fold is not None and fold.is_attached:
            self.transcript.discard(fold)

    def refold(self):
        """The selected agent's exchanges show in full (its unread replies open at the bottom, in
        the order they finished, and the view goes there). Its running exchange unfolds below them.
        Another agent's running exchange is one line in place. Finished replies once read never fold again."""
        try:
            transcript = self.transcript
        except NoMatches:
            return
        active = self.collapsing()
        at_bottom = transcript.scroll_y >= transcript.max_scroll_y - 1
        live_parts = ()
        for ex in self.exchanges:
            if ex.quiet:
                continue                             # the team plan's quiet line stays open
            mine = ex.agent == self.current or not active or isinstance(ex.pane.turn_prompt, review.Request)
            if mine and ex.fold is not None:
                self.drop_fold(ex)
                for widget in ex.parts():
                    widget.display = True
                if ex.running and ex.agent == self.current:
                    live_parts = ex.parts()
            elif not mine and ex.fold is None and ex.parts():
                ex.fold = Fold(ex)
                transcript.mount(ex.fold, before=ex.parts()[0])
                for widget in ex.parts():
                    widget.display = False
        if active:
            opened = self.unread_exchanges.pop(self.current, ())
        else:
            opened = [ex for group in self.unread_exchanges.values() for ex in group]
            self.unread_exchanges.clear()
        for ex in sorted(opened, key=lambda e: e.finished):
            self.open_exchange(ex, move=True)
        for widget in live_parts:
            transcript.move_to_end(transcript.rows.mounted[widget])
        if opened or (live_parts and at_bottom):
            transcript.call_after_refresh(transcript.to_end)
        self.refresh_agents_line()

    def unread_count(self, key):
        return len(self.unread_exchanges.get(key, ()))

    def refresh_agents_line(self):
        """Redrawn only when what it shows changed (it is always one line high: no layout)."""
        try:
            line = self.query_one(AgentsLine)
        except NoMatches:
            return
        shown = line.lines(line.size.width or self.size.width)[0]
        key = (shown.plain, tuple(shown.spans))
        if key != line.shown:
            line.shown = key
            line.refresh()

    async def note(self, text, tight=False, in_turn=None, *, local=False):
        await self.add(info_line(self.glyphs, text, tight), in_turn=in_turn, local=local)

    async def chat_header(self, title, detail=""):
        """A chat starts on a clean area with a header saying which chat it is."""
        await self.clear_transcript()
        text = Text(title, style=BOLD)
        if detail:
            text.append("\n" + detail, style=DIMMER)
        await self.add(Line(self.glyphs.bar, text, glyph_style=ACCENT))

    async def clear_transcript(self, welcome=False):
        """Empty the window (another conversation). welcome=True: a new, empty conversation,
        so the welcome comes back; otherwise it is gone too."""
        self.thread.shown_reviews.clear()
        self.wake_tags.clear()
        self.cancel_structure()
        self.cancel_find()
        self.evidence_request = None
        self.evidence_building = False
        await self.drop_welcome()
        transcript = self.transcript
        transcript.rows = Rows()
        transcript.initial_row = None
        transcript.paint_y = None
        await transcript.remove_children()
        self.last_item = None
        self.exchanges.clear()
        self.unread_exchanges.clear()
        self.exchange_agents.clear()
        for pane in self.panes.values():
            pane.block = pane.running_line = None
        if welcome:
            facts = self.facts(probe=False)               # now: chats and tasks may have changed
            self._welcome = Welcome(self.glyphs, self.ws.path, facts, tip=self.tip)
            await self.transcript.mount(self._welcome)

    async def drop_welcome(self):
        """The welcome leaves the window only when another, saved chat is opened in it."""
        self.finish_intro()
        if self.welcome is not None and self.welcome.is_attached:
            await self.welcome.remove()

    # -- keys -----------------------------------------------------------------
    async def wait_input_action(self, *, typing=False):
        while self.input_action_done is not None and not (typing and self.input_action_allows_typing):
            await self.input_action_done.wait()

    def run_input_action(self, action, *args, allows_typing=False, **kwargs):
        """Leave later keys and pastes in the composer queue until this action settles."""
        previous = self.input_action_done
        done = self.input_action_done = asyncio.Event()
        self.input_action_allows_typing = allows_typing and (previous is None or self.input_action_allows_typing)

        async def run():
            try:
                if previous is not None:
                    await previous.wait()
                await action(*args, **kwargs)
            finally:
                if self.input_action_done is done:
                    self.input_action_done = None
                done.set()

        # A message submitted before this command gets to route on the app queue first.
        self.call_later(lambda: self.run_worker(run()))

    def composer_key(self, event):
        """Keys the chooser takes before the text area. Returns True when handled."""
        key = event.key
        self.finish_intro()       # any key ends the opening animation; the key still counts
        chooser = self.chooser
        if not chooser.is_open and self.ask is None:
            self.owner_typed_at = time.time()    # typing in the input (a card's own keys do not count)
        if self.switch_mode and not self.switch_active_at(event.time):
            self.end_switch_mode()
        if self.switch_mode:
            if key == "tab":
                self.switch_tab_again(event.time)    # a held Tab's key repeat, or another tap
                return True
            if key in ("left", "right", "up", "down"):
                if key in ("left", "right"):
                    self.switch_open_program(key)
                else:
                    self.switch_step_model(-1 if key == "up" else 1, event.time)
                return True
            # Resolve the tap before the input handles the key.
            self.end_switch_mode()
        if key == "space" and time.monotonic() - getattr(self, "swallow_spaces_at", -1e9) < 0.3:
            self.swallow_spaces_at = time.monotonic()      # the rest of a hold that found voice stale
            return True
        if self.dictation is not None:
            if key == "space" and not chooser.is_open:     # a message or a one-line question
                return self.voice_space()
            self.dictation.other_key()               # a piece not final yet is final now
        if not chooser.is_open:
            if key == "tab" and self.ask is None:
                self.start_switch_mode(event.time)   # Tab (held or tapped) + arrows: agent and model
                return True
            if key == "tab":
                return True                          # in a question Tab does nothing
            continuing_recall = (self.composer.revision == self.unsent_recall_revision
                                  and self.attachment is None and self.ask is None and not self.terminal_mode)
            if key == "up" and self.unsent and (self.input_free_for_return() or continuing_recall):
                message = self.unsent.popleft()
                text, item = message[:2]
                self.restore_unsent(*message)
                if item is None and self.composer.recall_history_position(text):
                    self.unsent_recall_revision = self.composer.revision
                return True
            return False
        shortcut = chooser.picker.keys.get(key, None) if not self.composer.text else None
        if shortcut is not None:                     # a card's one-letter keys (a, r, v, s, l, e)
            choice = next((c for c in chooser.picker.choices if c.value == shortcut), None)
            if choice is not None:
                self.on_chooser_picked(Chooser.Picked(chooser.picker, choice))
                return True
        if key in ("up", "ctrl+p"):
            chooser.move(-1)
            return True
        if key in ("down", "ctrl+n"):
            chooser.move(1)
            return True
        if key in ("pageup", "pagedown"):
            self.action_page(-1 if key == "pageup" else 1)
            return True
        if key == "tab":
            choice = chooser.current()
            if choice and chooser.picker.kind == "palette":
                self.composer.set_value(choice.value)
            return True
        if key == "enter":
            picker = chooser.picker
            typed = self.composer.text.strip()
            if picker.kind == "find" and (search := saved_find.command(typed)) is not None:
                self.run_input_action(self.start_find, search[0])
                return True
            if picker.kind == "palette" and self.chooser_draft is not None:
                word, _, argument = typed.partition(" ")
                if self.is_command(word):
                    self.close_chooser(resume_auto=word != "/find")
                    self.run_input_action(self.command, word, argument.strip(),
                                          recipient=self.current, typed=typed)
                    return True
                if " " in typed or self.looks_like_path(word) or chooser.current() is None:
                    return True                       # the command filter cannot replace the held draft
            if picker.kind == "palette" and " " in typed:
                self.close_chooser()          # a command with words after it: Enter submits it
                return False
            choice = chooser.current()
            if picker.kind == "palette" and self.looks_like_path(typed.partition(" ")[0]):
                self.close_chooser()          # a path, not a command: Enter sends it as text
                return False
            if picker.kind == "palette" and (typed in ALIASES or typed in [c[0] for c in COMMANDS]
                                             or typed in agent_commands() or typed in RETIRED
                                             or typed in HIDDEN):
                self.close_chooser(resume_auto=typed != "/find")
                self.composer.set_value("")
                self.run_input_action(self.command, typed, "", allows_typing=typed in agent_commands())
                return True
            if choice is None:
                if not chooser.matches and picker.kind == "palette":
                    # Not a command: close the list and let Enter submit the text as typed
                    # (submit_composer decides: a path is sent, a typo is kept).
                    self.close_chooser()
                    return False
                return True
            self.on_chooser_picked(Chooser.Picked(picker, choice))
            return True
        return False

    def on_chooser_picked(self, message):
        held_draft = self.chooser_draft is not None or self.find_draft is not None
        self.close_chooser(resume_auto=not (message.picker.kind == "palette" and message.choice.value == "/find"))
        if message.picker.kind == "didyoumean":
            action, command, argument = message.choice.value
            if action == "send":
                self.send_composed(self.composer.text)
            elif action == "run":
                self.composer.set_value("")
                self.run_input_action(self.command, command, argument, allows_typing=command in agent_commands())
            return
        if not message.picker.keeps_input and not held_draft:
            self.composer.set_value("")
        kind, value = message.picker.kind, message.choice.value
        if (kind in ("sessions", "find", "palette", "agents", "model", "effort", "newconv")
                or kind.startswith("provider")):
            self.run_input_action(self.picked, kind, value, message.picker,
                                  allows_typing=kind == "palette" and value in agent_commands())
        else:
            self.run_worker(self.picked(kind, value, message.picker))

    def is_command_text(self, text):
        return (self.ask is None and text.startswith("/") and not text.startswith("//")
                and "\n" not in text)

    def follow_input(self):
        """Make the open list match the input's text, whatever arrived since: called on every
        change and again on Enter. With any list open, input that starts with "/" is the
        command list with that text, at once (a question about a draft only when its draft
        was empty: a kept draft that starts with "/" stays a draft)."""
        text = self.composer.text
        chooser = self.chooser
        picker = chooser.picker if chooser.is_open else None
        if (picker is not None and picker.kind == "find" and self.find_draft is not None
                and not chooser.query and self.is_command_text(text)):
            draft = self.find_draft[0]
            self.close_chooser(resume_auto=False)
            self.composer.set_value(text)
            self.open_chooser(self.palette())
            self.chooser_draft = draft
            picker = chooser.picker
        if (picker is not None and picker.separate_filter and self.is_command_text(text)
                and not chooser.query and (self.chooser_draft is None
                                           or not Composer.snapshot_text(self.chooser_draft).strip())):
            # "/" on this list's empty filter is the command list, as on every other list. Only
            # with no chat draft held: the commands use the input, and a held draft is never lost.
            self.close_chooser(restore_draft=False)
            picker = None
        if picker is not None and (picker.separate_filter or picker.kind == "find"):
            if chooser.query != text:
                chooser.filter(text)
            return
        if self.find_scan is not None and saved_find.command(text) is not None:
            self.cancel_find()
        slash = self.is_command_text(text)
        if picker is not None and picker.kind != "palette" and slash and (
                not picker.keeps_input or not self.opened_with.strip()):
            self.close_chooser(restore_draft=False)  # the slash text is taking over as a command
            picker = None
        if picker is not None and picker.keeps_input:
            return                                   # a question about the draft: the draft stays
        if picker is not None and picker.kind == "palette" and self.chooser_draft is not None:
            if not slash:
                self.close_chooser()
            else:
                query = text[1:].partition(" ")[0]
                if chooser.query != query:
                    chooser.filter(query)
            return
        if picker is not None and picker.kind != "palette":
            if chooser.query != text:                # unchanged: keep the row the arrows chose
                chooser.filter(text)
        elif slash and " " not in text:
            if picker is None:
                self.open_chooser(self.palette())
            if self.chooser.query != text[1:]:
                self.chooser.filter(text[1:])
        elif picker is not None:
            self.close_chooser(resume_auto=saved_find.command(text) is None)

    def on_text_area_changed(self, event):
        self.follow_input()
        if (self.find_preview and self.composer.revision != self.draft_revision
                and not self.chooser.is_open and self.ask is None):
            text = self.composer.text.lstrip()
            if text and (not text.startswith("/") or self.looks_like_path(text.split()[0])):
                self.stamp_draft()
                self.remember_target()
        # A local command can open a read-only view and clear the editor in the same turn.
        text = self.composer.text
        if text.startswith("/") and self.is_command(text.partition(" ")[0]):
            self.save_draft_later()
        else:
            self.save_draft()
        self.refresh_status()

    def open_chooser(self, picker):
        if self.chooser_draft is not None or (self.chooser.is_open and self.chooser.picker.kind == "find"):
            self.close_chooser()
        self.opened_with = self.composer.text       # what the input held when this list opened
        if not picker.choices:
            # Nothing to pick: no list at all, one line saying what to do; the input stays free.
            self.run_worker(self.note(picker.empty))
            return
        self.end_switch_mode()
        if picker.separate_filter or (not picker.keeps_input and picker.kind not in ("palette", "find")):
            self.stamp_draft()
            self.chooser_draft = self.composer.snapshot()
        if picker.separate_filter:
            self.composer.set_value("")
        self.chooser.open(picker)
        self.update_placeholder()
        self.refresh_status()

    def close_chooser(self, *, resume_auto=True, restore_draft=True):
        if self.chooser.is_open:
            kind = self.chooser.picker.kind
            self.chooser.close()
            if kind == "find" and self.find_draft is not None:
                draft, self.find_draft = self.find_draft[0], None
                self.composer.restore(draft)
                self.draft_revision = self.composer.revision
            elif self.chooser_draft is not None:
                draft, self.chooser_draft = self.chooser_draft, None
                if restore_draft:
                    self.composer.restore(draft)
                    self.draft_revision = self.composer.revision
            if kind != "find" and resume_auto:
                self.call_later(self.resume_auto_send)
        self.update_placeholder()
        self.refresh_status()

    def cancel_ask(self):
        ask, self.ask = self.ask, None
        self.composer.set_value("")
        self.update_placeholder()
        self.refresh_status()
        if ask is not None and ask.kind == "provider-field":
            self.composer.restore(ask.context["draft"])
        elif ask is not None and ask.kind == "job-reject":
            if ask.review_lock is not None:
                ask.review_lock.close()
            self.review_again(ask.context[0])       # Esc on "Why?": the card's choices are back
        elif ask is not None and ask.kind == "job-edit" and self.plan_wait is not None:
            self.open_plan_chooser()                # Esc on "What should change?": the plan's menu, plan kept
        elif ask is not None and ask.kind == "job-end-reject":
            self.open_end_menu(ask.context)         # Esc on "What is wrong?" (the whole job): its menu again
        self.call_later(self.resume_auto_send)

    def action_escape(self):
        self.finish_intro()
        if self.editing is not None:
            self.editing = None
            self.composer.set_value("")
            self.show_relay()
            self.update_placeholder()
            return
        if self.switch_mode:
            self.end_switch_mode()                  # Esc finishes the Tab gesture
            return
        if self.chooser.is_open and self.chooser.picker.kind == "find":
            self.close_chooser()
            return
        if self.ask is None and (search := saved_find.command(self.composer.text)) is not None:
            self.cancel_find()
            self.composer.set_value(search[1])
            self.draft_revision = self.composer.revision
            return
        if self.cancel_find():
            self.refresh_status()
            return
        if not self.queue and self.cancel_review():
            return
        if self.recovered and not (self.chooser.is_open or self.ask or self.terminal_mode):
            self.recovered_to_draft()
            return
        if self.attachment is not None and self.chooser_draft is None:
            self.set_attachment(None, now=True)     # before any other meaning of Esc
            return
        if self.chooser.is_open:
            kind = self.chooser.picker.kind
            keeps = self.chooser.picker.keeps_input or self.chooser_draft is not None
            on_escape = self.chooser.picker.on_escape
            self.close_chooser()
            if on_escape is not None:
                self.run_worker(self.picked(kind, on_escape))     # a card's own meaning of Esc
            if not keeps and (kind != "palette" or self.composer.text.startswith("/")):
                self.composer.set_value("")
            self.flow = None
        elif self.ask is not None:
            self.cancel_ask()
        elif self.cancel_structure():
            return
        elif self.auto is not None and not self.queue:
            self.stop_auto("you pressed esc")
        elif self.escape_stop_pending():
            return
        elif self.composer.text:
            self.escape_tapped()                    # two quick taps clear the input; one acts after the window
        else:
            self.escape_now()

    ESC_DOUBLE = 0.3          # two Esc taps within this many seconds: the input is cleared

    def escape_tapped(self):
        """Text in the input: a second Esc within ESC_DOUBLE clears it (it goes into the input
        history: Up brings it back). One Esc keeps its meaning, acted on once the window is over,
        so a double tap never stops a reply or takes a message back by accident."""
        now = time.monotonic()
        timer = getattr(self, "esc_timer", None)
        if timer is not None and now - self.esc_at <= self.ESC_DOUBLE:
            timer.stop()
            self.esc_timer = None
            text = self.composer.text
            self.composer.remember(text)
            self.ws.remember(text)
            self.composer.set_value("")
            self.update_placeholder()
            return
        self.esc_at = now
        self.esc_timer = self.set_timer(self.ESC_DOUBLE, self.escape_later)

    def escape_later(self):
        self.esc_timer = None
        self.escape_now(pressed_at=self.esc_at)

    def escape_now(self, pressed_at=None):
        """What one Esc does when no list, question or mode takes it."""
        if self.escape_stop_pending():
            return                                  # a stop is already under way: a second Esc takes nothing back
        if self.terminal_mode and (self.terminal_run is not None or self.queue):
            # /terminal: the input is a shell prompt, so a waiting message is never put into it
            # (Enter would run it as a command). Esc stops the running command, nothing else.
            run = self.terminal_run
            if run is not None:
                run.stop()
                if run.stopped:
                    run.output.show_end("stopping")
            elif not self.terminal_takeback_hinted:
                self.terminal_takeback_hinted = True
                self.run_worker(self.note("Messages are waiting: leave /terminal first, then esc takes one back."))
            return
        target = self.escape_target()
        if target is not None and isinstance(target.turn_prompt, fresh.Send):
            self.stop_reply(target)
            return
        if self.queue and self.composer.document.text:
            # Text in the input: nothing is taken back (it would have nowhere to go); said once.
            if not self.takeback_hinted:
                self.takeback_hinted = True
                self.run_worker(self.note("Clear the input to take back a waiting message."))
        elif self.queue:
            agent, text = self.queue.pop()
            self.select(agent)
            self.composer.set_value(getattr(text, "typed", getattr(text, "shown", text)))
            if getattr(text, "item", None):
                self.set_attachment(text.item)
            self.save_returned([text])
            if not any(a == agent for a, _ in self.queue):
                self.panes[agent].paused = False
            self.show_queue()
        elif not self.composer.text and self.cancel_waiting_wake():
            return
        elif self.terminal_run is not None:
            run = self.terminal_run
            run.stop()
            if run.stopped:
                run.output.show_end("stopping")
        else:
            if pressed_at is None:
                pressed_at = time.monotonic()
            if pressed_at < self.pane.auto_send_esc_until:
                self.pane.auto_send_esc_until = 0.0
                self.run_worker(self.note(f"Already sent to {self.entry_name(self.current)}. "
                                          "Esc again to stop the reply."))
                return
            # Stop the chosen agent's reply; if it is not replying and exactly one other is, that one.
            if target is not None:
                self.stop_reply(target)
            elif self.job_run is not None:
                self.job_stop_now(show_stopping=True)

    def escape_stop_pending(self):
        if self.terminal_run is not None:
            return self.terminal_run.output.stopping
        target = self.escape_target()
        if target is not None:
            return target.stopping
        return self.job_stopping is not None

    def esc_stops_task(self):
        """One Esc now stops the running task's try (action_escape, then escape_now's last case):
        no list, question, mode, attachment or Alt+R run, an empty input, no waiting message,
        no command and no reply running."""
        return (self.job_run is not None and self.terminal_run is None and not self.replying_panes
                and not self.chooser.is_open and self.ask is None and not self.switch_mode
                and self.attachment is None and self.auto is None and not self.composer.text
                and not self.queue)

    def action_ctrl_c(self):
        self.exit_key("ctrl+c")

    def action_ctrl_d(self):
        self.exit_key("ctrl+d")

    def disarm_exit(self):
        """Another key or a paste disarms exit. A reply can return a draft on its own."""
        if self.exit_armed:
            self.exit_armed = 0.0
            self.refresh_status()

    def exit_key(self, key):
        self.finish_intro()
        self.end_switch_mode()
        now = time.monotonic()
        if key == self.exit_armed_key and now - self.exit_armed <= 2:
            self.run_input_action(self.leave_now)
            return
        listed = self.chooser.is_open or self.ask is not None or self.find_scan is not None
        if key == "ctrl+c":
            if listed:
                self.action_escape()                      # the first press closes the list
            elif self.terminal_run is not None:
                self.terminal_run.stop()
            elif self.turn_ws is not None:
                for pane in self.replying_panes:
                    pane.ws.owner_interrupt()
            elif self.composer.text:
                self.composer.set_value("")
        elif not listed and self.composer.text:
            self.composer.action_delete_right()           # while typing, ctrl+d is the delete key
            return
        self.exit_armed = now
        self.exit_armed_key = key
        self.refresh_status()

    def action_page(self, step):
        self.finish_intro()
        if self.chooser.is_open and self.chooser.picker.kind in ("find", "sessions"):
            self.chooser.page(step)
        else:
            self.transcript.keyboard_page(step)

    def action_to_bottom(self):
        self.finish_intro()
        self.transcript.to_end()

    # -- commands and pickers -------------------------------------------------
    def palette(self):
        caps = self.ws.agent_info()
        needs = {"/effort": "effort", "/model": "model", "/native": "native", "/usage": "usage"}
        rows = []
        for name, text, extra in COMMANDS:
            if name in needs and not getattr(caps, needs[name]):
                continue          # only offer what this agent supports
            if name == "/find":
                phrase, path = saved_find.HELP[1:3]
                text = f"Ctrl+R attaches an earlier turn. Try {phrase} or {path}"
            rows.append(Choice(name, [(name, PLAIN), (text, DIM)], search=extra))
            if name == "/sessions":
                rows.extend(self.agent_rows())       # /claude, /codex: right after the conversations
        return Picker("palette", "commands", rows)

    def agent_rows(self):
        """One palette row per agent command, with the agent's real state."""
        rows = []
        for command, key in agent_commands().items():
            status = self.ws.status(key)
            current = " (current)" if key == self.ws.agent else ""
            rows.append(Choice(command, [(command, PLAIN),
                                         (f"switch to {agents.name(key)} {self.glyphs.dot} {status.state}{current}",
                                          DIM)], search=f"agent switch {agents.name(key)}"))
        return rows

    # -- switch mode: Tab held (its key repeat) or tapped, then arrows -----------
    # A terminal sees no key-up, only key events, so the gesture is read from their timing
    # (measured with real key events in Tilix: repeat after 500-660 ms, then every 30 ms; a held
    # key stops repeating for good once another key is pressed).
    REPEAT_GAP = 0.07             # between 30–40 ms repeats and taps at least 80 ms apart
    COMBO_SECONDS = 1.0           # a lone Tab may still be followed by an arrow: longer than a keyboard's
                                  # repeat delay (660 ms on X by default), so a held Tab has repeated by then
    ARROW_KEEP = 1.2              # a hold or a gesture arrow keeps arrows in the gesture this long

    def start_switch_mode(self, now):
        """Show where a tap will go. Keep the selection intact for a possible chord."""
        self.switch_mode = True
        self.switch_browsed = False          # no arrow yet in this gesture
        self.switch_held = False
        self.switch_last_tab = now
        self.switch_last_event = now
        self.switch_previous = "tab"
        self.switch_tap()
        self.keep_switch_mode()

    def switch_tab_again(self, now):
        """A close pair establishes a hold. A spaced Tab may be another tap."""
        gap, self.switch_last_tab = now - self.switch_last_tab, now
        self.switch_last_event = now
        if gap < self.REPEAT_GAP:
            self.switch_held = True
            had_tap = self.switch_target is not None
            self.switch_target = None
            self.switch_refusal = ""
            if had_tap:
                self.remember_target(retarget_draft=True)
        elif self.switch_held or self.switch_previous == "arrow":
            self.start_switch_mode(now)     # new press after a hold or an arrow
            return
        else:
            self.switch_tap()
        self.switch_previous = "tab"
        self.keep_switch_mode()

    def switch_active_at(self, stamp):
        """Check the deadline even when the timer has not had a turn yet."""
        return self.switch_mode and stamp - self.switch_last_event <= self.switch_seconds

    def switch_tap(self):
        """Show and save the next recipient before opening its folded replies."""
        order = list(self.panes)
        if len(order) > 1:
            target = order[(order.index(self.input_target) + 1) % len(order)]
            self.switch_refusal = self.refusal(target)
            if not self.switch_refusal:
                self.switch_target = target
                self.remember_target(target, retarget_draft=True)
        if self.find_preview:
            self.remember_target()

    def refusal(self, key):
        """Why that agent is not selected (it cannot be used here), or ""."""
        agent = self.agent_of(key)
        status = self.panes[key].ws.status(agent)
        if status.state in ("not installed", "not logged in", "cannot start"):
            return (f"Not switched: {agents.name(agent)} is {status.state}"
                    + (f" ({status.reason})" if status.reason else "") + ".")
        return ""

    def switch_open_program(self, key):
        """Tab + Left/Right: the own program of the leftmost / rightmost agent on the bar (Codex /
        Claude Code) on its session of this conversation, in a NEW terminal window; this window
        stays as it is. The selection does not change."""
        self.switch_target = None
        self.switch_refusal = ""
        order = native_tab_order()
        agent = order[0] if key == "left" else order[-1]
        # The selected entry when it is that agent's, else that agent's most recently used one.
        target = self.current if self.pane.agent == agent else self.bring_back(agent)
        self.end_switch_mode()
        # A signed-out agent's own window is where the owner logs in: only a missing program is refused.
        if self.panes[target].ws.status(self.agent_of(target)).state == "not installed":
            self.run_worker(self.note(self.refusal(target).replace("Not switched", "Not opened")))
            return
        self.open_window(target)

    def switch_step_model(self, step, stamp):
        """Tab + Up/Down (or the wheel): one step through the model list of the agent selected
        before the gesture. Each further arrow goes on from where the previous one landed."""
        had_tap = self.switch_target is not None
        self.switch_target = None
        self.switch_refusal = ""
        self.switch_browsed = True
        self.switch_last_event = stamp
        self.switch_previous = "arrow"
        change = self.step_model(step)
        if had_tap and change not in ("selected", "changed", "new"):
            self.remember_target(retarget_draft=True)
        self.keep_switch_mode()

    @property
    def switch_seconds(self):
        return self.ARROW_KEEP if self.switch_held or self.switch_browsed else self.COMBO_SECONDS

    def keep_switch_mode(self):
        if self.switch_timer is not None:
            self.switch_timer.stop()
        remaining = self.switch_last_event + self.switch_seconds - time.monotonic()
        self.switch_timer = self.set_timer(max(0.001, remaining), self.end_switch_mode)
        self.update_placeholder()
        if self.attachment is not None:
            self.show_relay()
        self.refresh_status()

    def end_switch_mode(self):
        if self.switch_timer is not None:
            self.switch_timer.stop()
            self.switch_timer = None
        if self.switch_mode:
            self.switch_mode = False
            target, self.switch_target = self.input_target, None
            refusal, self.switch_refusal = self.switch_refusal, ""
            if refusal:
                self.run_worker(self.note(refusal))
            if target != self.current:
                self.select(target)
                return
            self.drop_unused(keep=self.current)
            self.update_placeholder()            # an unused entry left behind is gone: its name too
            self.refold()          # where the Tab left the selection
            self.update_attachment_target()
            self.remember_target(retarget_draft=True)
            self.refresh_status()

    def select(self, key, *, remember=True):
        """Select the recipient of the next message, even while a reply runs."""
        if key == self.current or key not in self.panes:
            return
        self.cancel_review()
        self.cancel_structure()
        self.previous_entry, self.current = self.current, key
        if remember and not self.switch_mode:
            self.drop_unused(keep=key)       # a model browse can still return to an unused entry
        self.transcript.refresh_band_labels()
        if remember and not self.switch_mode:
            self.update_attachment_target()
        elif self.attachment is not None:
            self.show_relay()
        if remember:
            self.remember_target(retarget_draft=True)
        if not self.switch_mode:
            self.refold()          # its folded exchanges open; another's running one folds
        self.update_placeholder()
        self.refresh_status()

    def model_choices(self):
        """The current agent's model list, as /model shows it: Default ("") first."""
        info = self.ws.agent_info()
        current = self.ws.model() or ""
        values = ["", *self.ws.adapter.model_rows(info.model_aliases)]   # its versions too
        if current and not any(value == current or self.ws.adapter.same_model(value, current) for value in values):
            values.append(current)
        return values, current

    def step_model(self, step):
        """Tab + Up/Down (or the mouse wheel in switch mode): the previous or next model of the
        selected agent, round the list; an entry that would show the same name as now is
        skipped, so every press visibly changes it (in the footer at once). It applies from the
        next message."""
        if not self.ws.agent_info().model:
            self.bell()
            return
        values, current = self.model_choices()
        configured, _, _ = self.ws.model_defaults()
        default = (sessions.setting(self.ws.db, f"default-model:{self.pane.agent}") or configured
                   or "default")

        def shown(value):
            return value or default
        adapter = self.ws.adapter
        selected_model = self.next_model(self.current)[0].partition(" · ")[0]
        index = values.index(current) if current in values else 0
        landed = getattr(self, "browse_value", None)
        if self.switch_mode and self.switch_browsed and landed in values and landed != current \
                and adapter.same_model(landed, selected_model):
            index = values.index(landed)     # went on from "haiku", landed on the entry running it
        for _ in range(len(values)):
            index = (index + step) % len(values)
            value = values[index]
            # A step always changes the model: the same name, or the same model under another
            # name ("opus" for an entry running "claude-opus-5-5"), is passed over.
            if shown(value) != shown(current) and not adapter.same_model(value, selected_model):
                break
        else:
            self.bell()                      # only one model to choose from
            return
        self.browse_value = values[index]
        # No note: the agents line shows the new model at once, and a note while a reply runs
        # would be drawn inside that reply's block.
        return self.apply_model(values[index])

    def apply_model(self, value):
        """Tab+Up/Down and /model choose the ENTRY for that model: a used entry of this agent
        with that model is selected; an entry not used yet takes the model in place; otherwise a
        new entry (not used yet, "new" on the agents line) is selected, and the one you came
        from keeps its own session and model."""
        pane = self.pane
        agent = pane.agent
        value = value or ""
        if (pane.ws.entry_model or "") == value:
            return "same"
        existing = self.entry_for(agent, value)
        if existing == self.current:
            return "same"                            # this entry already runs that model
        if existing is not None:
            self.select(existing)
            discard = pane.key if self.switch_mode and pane.browsed_model else None
            self.drop_unused(keep=existing, discard=discard)
            return "selected"
        unused = (not pane.ws.session and not pane.replying and not pane.ws.busy
                  and not any(a == self.current for a, _ in self.queue) and self.current not in self.windows)
        if unused:
            pane.ws.set_model(value)                   # nothing said yet: the same entry, another model
            self.remember_entries()
            self.update_attachment_target()
            self.remember_target(retarget_draft=True)
            self.update_placeholder()                  # "Message Claude Code opus": every step
            self.refresh_status()
            return "changed"
        if len(self.panes) >= self.MAX_ENTRIES:
            self.bell()
            self.run_worker(self.note(f"At most {self.MAX_ENTRIES} models in one chat: no new one is added."))
            return "refused"
        key = self.new_entry_key(agent)
        added = self.make_pane(key, agent, model=value, effort=pane.ws.entry_effort, pending=True)
        added.browsed_model = True
        added.ws.save_entry_choice(extra=True)
        self.select(key)
        self.remember_entries()
        self.refresh_status()
        return "new"

    async def switch_agent(self, key):
        """/claude, /codex: select that agent (its most recently used entry)."""
        if self.agent_of(self.current) == key:
            key = self.current
        else:
            key = self.bring_back(key) or key
        if key == self.current:
            if self.find_preview:
                self.remember_target()
            await self.note(f"{self.entry_name(key)} is already selected.")
            return
        if self.refusal(key):
            await self.note(self.refusal(key))
            return
        self.select(key)

    def agents_picker(self):
        choices = []
        for caps in self.ws.agents():
            if not caps.installed:
                detail, enabled = "not installed", False
            elif caps.sessions.reason == events.NOT_CHECKED:
                detail, enabled = "still being checked", True     # unknown is not "unsupported"
            elif not caps.sessions:
                detail, enabled = caps.sessions.reason, False
            else:
                detail = caps.version + ("" if caps.interactive else "   native only")
                enabled = True
            current = "current" if caps.id == self.ws.agent else ""
            choices.append(Choice(caps.id, [(caps.name, PLAIN), (detail, DIM), (current, DIMMER)],
                                  enabled=enabled))
        return Picker("agents", "agents", choices)

    def sessions_picker(self):
        """/sessions: latest chats first, with agent dots, name, age and folder or task."""
        from ui.items import agent_dots
        choices = []
        counts = review.open_counts(self.ws.db)
        turn_models = sessions.turn_models_by_conversation(self.ws.db)
        for row in sessions.list_conversations(self.ws.db):
            folder = textsafe.path_from_key(row["workspace"])
            where = "" if folder == self.ws.path else left_cut(tilde(folder), 40, self.glyphs.ellipsis)
            task = f"task #{row['task_id']}" if row["task_id"] else ""
            known = any(agents.known(a) for a in row["agents"])
            if not known:
                # From another XFRAME with an agent this one does not have: listed, not offered.
                task = f"{one_line(row['agents'][0], 30)} is not an agent of this XFRAME"
            names = " ".join(agents.name(a) for a in row["agents"] if agents.known(a))
            ids = " ".join(entry["session"] for entry in row["entries"])
            models = turn_models.get(row["id"], set()) | {entry["model"] for entry in row["entries"] if entry["model"]}
            display_name = one_line(sessions.conversation_name(self.ws.db, row["id"], row["title"]), 200)
            titles = [one_line(redact.text(clean(entry["title"])), 200) for entry in row["entries"]]
            original, *entry_titles = titles or [display_name]
            search = " ".join((names, ids, row["workspace"], original if original != display_name else "",
                               *sorted(models),
                               *(title for title in entry_titles if title and title not in (original, display_name))))
            choices.append(Choice(row["id"], [
                agent_dots(self.glyphs, row["agents"]),
                (display_name, PLAIN),
                (relative_time(row["updated"]), DIMMER),
                (task or review.open_label(counts.get(row["id"])), DIM),
                (where, DIMMER)], search=search, name_column=1, enabled=known))
        return Picker("sessions", "saved chats", choices,
                      empty="No saved chats yet. Send a message to start one.")

    @guarded
    async def picked(self, kind, value, picker=None):
        if kind == "palette":
            await self.command(value, "")
        elif kind == "agents":
            self.select(value)
        elif kind == "sessions":
            await self.resume_conversation(value)
        elif kind == "find":
            await self.resume_conversation(value.conversation, hit=value)
        elif kind == "relay-partner":
            target, source = value
            if target == self.current:
                await self.start_auto(source)
        elif kind in ("evidence", "evidence-structure"):
            self.start_evidence(value, structure=kind == "evidence-structure")
        elif kind == "newconv":
            if value == "yes":
                await self.new_conversation(carry=self.composer.text)
                await self.note(f"New chat {self.glyphs.dot} the previous chat is in /sessions "
                                f"{self.glyphs.dot} enter sends your message")
        else:
            await self.extra_picked(kind, value, picker)
        self.refresh_status()

    async def resume_session(self, native_id, announce=True):
        """Open the conversation a saved session belongs to."""
        conversation = sessions.conversation_of(self.ws.db, native_id)
        if conversation is None:
            await self.add(error_line(self.glyphs, "Unknown XFRAME session."))
            return
        await self.resume_conversation(conversation)

    def cancel_structure(self):
        if self.structure_cancel is not None and not self.structure_cancel.is_set():
            self.structure_cancel.set()
            return True
        return False

    def action_open_evidence_group(self, turn_id, group):
        self.start_evidence(turn_id, group=group)

    def start_evidence(self, turn_id, *, show_all=False, structure=False, group=None):
        self.cancel_structure()
        self.run_worker(self.show_reply_evidence(turn_id, show_all=show_all, structure=structure, group=group),
                        group="evidence", exclusive=True)

    @local_output
    @guarded
    async def show_reply_evidence(self, turn_id, *, show_all=False, structure=False, group=None):
        conversation = self.thread.id
        entry = self.current
        structure_folder = self.ws.run_folder() if structure else None
        cancelled = self.structure_cancel = threading.Event() if structure else None
        request = self.evidence_request = object()
        self.evidence_building = False

        def still_here():
            return (self.evidence_request is request and self.thread.id == conversation and not self.leaving
                    and self.current == entry and (not structure or not cancelled.is_set()))

        def show_progress():
            if still_here():
                self.evidence_building = True
                self.refresh_status()

        db = self.ws.db
        path = db.execute("PRAGMA database_list").fetchone()[2]
        timer = self.set_timer(0.2, show_progress)
        try:
            if not path:  # An in-memory database must be copied from its owning thread.
                path = ":memory:"
                copy = sqlite3.connect(path, check_same_thread=False)
                copy.row_factory = sqlite3.Row
                db.backup(copy)

                def from_copy():
                    with closing(copy):
                        return evidence_sections(copy, turn_id, show_all, structure_folder, cancelled, group)

                parts = await asyncio.to_thread(from_copy)
            else:
                parts = await asyncio.to_thread(evidence_from_database, path, turn_id, show_all, structure_folder,
                                                cancelled, group)
            if not still_here():
                return
            if len(parts) == 1:
                text, body, _ = parts[0]
                await self.add(Line("", text, body=body))
            else:
                rows = [Row(make=functools.partial(Line, "", text, body=body, tight=True), top=0, height=height)
                        for text, body, height in parts]
                transcript = self.transcript
                before = self.first_live_band()
                transcript.rows.register(rows, before=transcript.rows.mounted.get(before))
                transcript.refresh(layout=True)
                transcript.call_after_refresh(transcript.follow)
            self.action_to_bottom()
        finally:
            timer.stop()
            if cancelled is not None:
                cancelled.set()
                if self.structure_cancel is cancelled:
                    self.structure_cancel = None
            if self.evidence_request is request:
                self.evidence_building = False
                self.refresh_status()

    async def evidence_command(self, argument):
        command, _, position = argument.partition(" ")
        structure = command == "structure"
        mode = position.strip() if structure else argument
        if structure and mode not in ("", "earlier"):
            await self.note("Use /evidence structure or /evidence structure earlier.")
            return
        session = self.ws.session
        replies = (history.evidence_replies(self.ws.db, self.thread.id, limit=-1 if mode == "earlier" else 1,
                                            native_id=session, finished_only=structure, entry_history=not structure)
                   if session else [])
        if not replies:
            await self.note("No finished replies in this entry." if structure else "No replies in this chat yet.")
            return
        default_id = replies[0]["id"] if structure else review.latest_id(
            self.ws.db, self.thread.id, session, include_unfinished=True)
        if mode in ("", "all", "mcp", "hooks"):
            if default_id is None:
                # Replies exist, but each answers a catch-up, a hand-over or a review request.
                await self.note(f"{self.entry_name(self.current)} has no ordinary reply here yet. "
                                "/evidence earlier lists its other replies.")
            else:
                self.start_evidence(default_id, show_all=mode == "all", structure=structure,
                                    group=mode if mode in ("mcp", "hooks") else None)
        elif mode == "earlier":
            choices = [Choice(row["id"], [(one_line(redact.terminal(row["prompt"] or ""), 100), PLAIN),
                                          (" · ".join(filter(None, (agents.name(row["agent"]),
                                                                     chat_evidence.outcome_label(row["outcome"])))), DIM),
                                          (relative_time(row["started"]), DIM)])
                       for row in replies if row["id"] != default_id]
            kind = "evidence-structure" if structure else "evidence"
            title, empty = (("Choose an earlier reply", "No earlier replies.") if structure
                            else ("Choose a reply", "No other replies."))
            self.open_chooser(Picker(kind, title, choices, empty=empty))
        else:
            await self.note("Use /evidence, /evidence all or /evidence earlier.")

    def show_open_questions(self):
        names, _ = self.catchup_context()
        if names and self.thread.id:
            for old, current in sessions.fresh_sessions(self.ws.db, self.thread.id).items():
                if current in names:
                    names[old] = names[current]
        lines = chat_memory.question_lines(self.ws.db, self.thread.id, names, width=self.size.width,
                                           actions=True) if self.thread.id else []
        widget = self.query_one("#open-questions", Static)
        widget.update(Text("\n".join(lines), style=WARN))
        widget.display = bool(lines)

    async def resume_conversation(self, conversation, *, hit=None, restart=None):
        """Open a saved conversation in this window: its stream in time order, each agent back
        on its own session of it, with the saved recipient or the last speaker selected."""
        if self.running:
            if hit is not None:
                self.action_to_bottom()
            await self.note("A reply is running. Press esc to stop it first.")
            return
        if restart is not None:
            found = {}
        elif hit is not None:
            if self.queue:
                await self.find_note("Messages are waiting. Send them or take them back before opening a chat.")
                return
            found, _ = saved_find.saved_turn(self.ws.db, hit)
            if found is None:
                await self.find_note(saved_find.UNAVAILABLE)
                return
        else:
            found = next((c for c in sessions.list_conversations(self.ws.db) if c["id"] == conversation), None)
            if found is None:
                await self.add(error_line(self.glyphs, "Unknown XFRAME conversation."))
                return
            self.save_draft()
        same_chat = self.thread.id == conversation
        if hit is not None and not same_chat and self.draft_slot is not None:
            self.find_drafts[self.draft_slot] = (self.draft_value, self.current_draft())
        try:
            if restart is None:
                placed = self.restore_entries(conversation, found["entries"])
            else:
                placed = self.restart_entries(restart["entries"])
        except ProtocolError as exc:
            await self.add(error_line(self.glyphs, str(exc)))
            return
        if not same_chat:
            self.waiting.leave()
            self.wake_opened = time.time()
        self.thread.id = conversation
        self.find_preview = hit is not None
        if not self.find_preview:
            self.waiting.show_chat(conversation, self.wake_opened)
        if hit is None or not same_chat:
            self.attachment = None
        self.order = list(placed.values())
        target = sessions.setting(self.entry_db, f"chat.target:{conversation}") or ""
        try:
            target = json.loads(target)
        except ValueError:
            pass  # Older databases stored a plain session or choice key.
        fallback = placed.get(found.get("last_session"))
        if hit is not None and same_chat:
            recipient = self.current_draft().get("recipient")
            key = self.target_entry(recipient) or self.target_entry(target) or fallback
            if key is not None:
                self.select(key, remember=False)
            self.show_relay()
        else:
            self.load_draft(target, fallback=fallback)
        if restart is not None and restart["selected"] in self.panes:
            self.select(restart["selected"], remember=False)
        if hit is None:
            self.remember_target()
        self.previous_entry = None
        self.queue.clear()
        self.recovered.clear()
        for pane in self.panes.values():
            pane.paused = False
        for target, message in self.waiting.open(self.thread.id, self.catchup_context):
            session, choice, agent, model, _ = target
            key = self.target_entry(session or choice or target)
            if key is None:
                message.missing_recipient = " ".join(filter(None, (agents.name(agent), model)))
                key = self.current
            self.queue.append((key, message))
            self.recovered.add(message.waiting_id)
        self.waiting_elsewhere = self.waiting.elsewhere(self.thread.id)
        self.show_queue()
        self.seen_notices = set()
        await self.clear_transcript(welcome=conversation is None)
        if conversation is not None:
            await self.replay(conversation, hit=hit)
            if hit is None:
                self.refresh_review_count(show=True)
        self.show_open_questions()
        self.update_placeholder()
        self.refresh_status()                     # the line must show this conversation now
        if hit is None:
            self.update_view()                    # its folder may be another one
            self.next_wake()

    @property
    def thread(self):
        return self.ws.thread

    async def replay(self, conversation, *, hit=None):
        turns = history.conversation_turns(self.ws.db, conversation)
        commands = sessions.terminal_runs(self.ws.db, conversation)
        g = self.glyphs
        if not turns and not commands:
            row = next((c for c in sessions.list_conversations(self.ws.db) if c["id"] == conversation), None)
            since = float(sessions.setting(self.ws.db, "history-since") or 0)
            if row is not None and row["updated"] < since:
                await self.note("This conversation is from an older XFRAME that kept no history, so "
                                "there is nothing to show here. It continues normally.")
            else:
                await self.note("No turns recorded by XFRAME for this conversation yet.")
            return
        pieces = [(run["finished"], [item_row(w) for w in self.stored_terminal_widgets(run)])
                  for run in commands]
        billed = {}
        try:
            rows = self.first_ws.db.execute("SELECT native_id, agent, model FROM agent_sessions WHERE conversation=?",
                                            (conversation,)).fetchall()
        except sqlite3.Error:
            rows = []
        aliases = sessions.fresh_sessions(self.ws.db, conversation)
        chat_sessions = [(r[1], r[2]) for r in rows if aliases.get(r[0], r[0]) == r[0]]
        sessions_models = {r[0]: r[2] for r in rows}
        mark = None
        show_offers = not review.job_active(self.ws.db, conversation)
        pending_steps = review.pending_steps(self.ws.db, conversation)
        wakes = {request["turn_id"]: request for request in wake.pending(self.entry_db, conversation)}
        for row in turns:
            logged = history.turn_events(self.ws.db, row["id"])
            if hit is not None:
                logged = [(kind, saved_find.masked_event(kind, data)) for kind, data in logged]
            if row["agent"] not in billed:
                status = self.ws.status(row["agent"]) if agents.known(row["agent"]) else None
                billed[row["agent"]] = bool(status and (status.account or {}).get("billed") is True)
            native_id = aliases.get(row["native_id"], row["native_id"])
            entry = next((k for k, p in self.panes.items() if p.ws.session == native_id), None)
            label = (self.entry_name(entry) if entry is not None and len(self.entries_of(row["agent"])) > 1
                     else None)
            if entry is None and agents.known(row["agent"]):
                # A session that is no entry now (closed): the agent's name, and its model when
                # the chat had several sessions of that agent; never an internal key.
                mine = [m for a, m in chat_sessions if a == row["agent"]]
                if len(mine) > 1:
                    model = sessions_models.get(row["native_id"]) or (row["model"] or "").partition(" · ")[0]
                    adapter = agents.get(row["agent"])
                    label = f"{agents.name(row['agent'])} {adapter.display_model(model) if model else 'default'}"
            items = render_turn(g, row, logged, billed[row["agent"]],
                                seen=self.seen_notices, label=label)
            results = list(review.results(self.ws.db, row["id"], logged))
            for result in results:
                source = next((data["review_turn"] for kind, data in logged
                    if kind == "user" and data.get("review_turn")), row["id"])
                self.thread.shown_reviews[source] = review.KeyRow(source, result).version
                items.append(review_row(result))
                if row["id"] in pending_steps and row["id"] == result["reviewer_turn"]:
                    if step := review.next_step(result):
                        root = result.get("root") or next(data["review_turn"] for kind, data in logged
                                                          if kind == "user" and data.get("review_turn"))
                        items.append(review_hint(step, ("review-step", root)))
            if (show_offers and not results and entry is not None
                    and row["task_id"] is None and row["outcome"] == "completed"):
                offer = review.saved_offer(self.ws.db, row["id"], logged)
                if offer is not None:
                    hint = self.review_offer_row(entry, offer.get("root", row["id"]), offer.get("revision"))
                    if hint:
                        self.thread.shown_reviews[row["id"]] = review.KeyRow(row["id"]).version
                        items.append(hint)
            if request := wakes.get(row["id"]):
                items.append(self.wake_row(request, label or agents.name(row["agent"])))
            asked = [item_row(w) for w in items if isinstance(w, UserMessage)]
            said = [item_row(w) if isinstance(w, Widget) else w for w in items
                    if not isinstance(w, UserMessage)]
            if said and row["outcome"] == "native":
                asked += said                       # a window visit has no reply bar
            elif said:
                rows = Rows(first_tight=True)
                rows.register(said)
                block = block_row(row["agent"], g, rows)
                block.data = row["id"]
                asked.append(block)
            if hit is not None and row["id"] == hit.turn_id:
                text = Text("Find match", style=ACCENT_BOLD)
                text.append(f" · {hit.speaker} · {hit.snippet}", style=PLAIN)
                if hit.replaced:
                    text.append(" · replaced by an edit", style=DIM)
                mark = item_row(Line(g.select, text, glyph_style=ACCENT_BOLD, single=True))
                asked.insert(0, mark)
            pieces.append((row["finished"] or row["started"], asked))
        transcript = self.transcript
        if mark is None:
            transcript.initial_end = True
        else:
            transcript.reveal_on_layout(mark)
        transcript.append_rows([row for _, group in sorted(pieces, key=lambda piece: piece[0])
                                for row in group])

    def is_command(self, word):
        """Only an exact known command (or one of the agent's own, which gets a hint) is
        a command. Anything else starting with / is text the user means to send."""
        word = ALIASES.get(word, word)
        return (word in {name for name, _, _ in COMMANDS} or word in agent_commands() or word in RETIRED
                or word in HIDDEN or word in self.ws.adapter.native_commands)

    def is_own_command(self, word):
        """One of xframe's own commands (coloured in the input): not an agent's own, not retired,
        not while the input answers a question."""
        word = ALIASES.get(word, word)
        return self.ask is None and (word in {name for name, _, _ in COMMANDS} or word in agent_commands()
                                     or word in HIDDEN)

    @staticmethod
    def looks_like_path(word):
        return word.count("/") > 1 or "." in word or "~" in word

    # One rule while a turn runs: anything that would change which conversation the turn
    # belongs to is refused with one plain line; reading things (help, usage, tasks list,
    # benchmark) is fine. The running turn keeps its own agent. Selecting an agent (/claude,
    # /codex), /model and /effort are fine: they act on the next message only.
    BUSY_REFUSED = {"/new", "/sessions", "/trust"}
    WAITING_REFUSED = {"/new", "/sessions"}      # waiting messages belong to this conversation

    @local_output
    @guarded
    async def command(self, name, argument, *, recipient=None, typed=None):
        if name == "/wake off":
            name, argument = "/wake", "off"
        if name == "/evidence structure":     # the command picker can pass the whole name
            name, argument = "/evidence", "structure"
        name = ALIASES.get(name, name)
        if name == "/find":
            await self.start_find(argument)
            return
        self.cancel_find()
        if name != "/evidence":
            self.action_to_bottom()
        if name in RETIRED:
            await self.note(retired_hint(name))
            return
        switch = agent_commands().get(name)
        if (self.running and name in self.BUSY_REFUSED) or (
                name in self.WAITING_REFUSED and any(not getattr(msg, "waiting_id", None) for _, msg in self.queue)):
            if self.running:
                stop = ("Press esc" if not self.queue else "Press alt+x" if self.stop_target() is not None
                        else "Select its entry and press alt+x")
                await self.note(f"A reply is running: {name} waits until it ends. {stop} to stop it first.")
            else:
                await self.note(f"Messages are waiting: {name} waits until they are sent (enter) or "
                                f"taken back (esc).")
            if not self.composer.text:
                self.composer.set_value(f"{name} {argument}".rstrip() + " ")     # kept for when it ends
            return
        if name == "/exit" and self.leaving_needs_asking():
            await self.leave_during_turn("/exit")
            return
        if name == "/new":
            await self.new_conversation()
        elif name == "/sessions":
            self.open_chooser(self.sessions_picker())
        elif name == "/evidence":
            await self.evidence_command(argument)
        elif name == "/constraints":
            await self.note(await self.ws.constraints(argument))
            self.show_open_questions()
        elif name == "/aware":
            await self.note(aware.command(self.ws.db, argument))
        elif name == "/wake":
            for words in wake.command(self.entry_db, self.thread.id, argument, self.wake_name):
                await self.note(words, tight=True)
            self.refresh_wake_rows()
        elif name == "/skills":
            await self.note(await skills.command(self.ws.db, self.ws.run_folder(), argument))
        elif name == "/knowledge":
            text, _ = knowledge.command(self.ws.db, self.ws.run_folder(), argument, self.ws.adapter.process_path)
            await self.note(text)
        elif name == "/fresh":
            await self.fresh_command(argument, recipient or self.current, typed=typed)
        elif name == "/edit":
            await self.start_edit(recipient or self.current)
        elif switch:
            await self.switch_agent(switch)
        elif name == "/native":
            self.action_native()
        elif name == "/close":
            await self.close_entry()
        elif name == "/voice":
            await self.toggle_voice(argument)
        elif name == "/terminal":
            self.set_terminal_mode(argument.strip().lower() != "off" and
                                   (argument.strip().lower() == "on" or not self.terminal_mode))
        elif name == "/compact-at":
            await self.note(await self.ws.compact_at(argument))
        elif name == "/tool-cap":
            await self.note(self.ws.tool_cap(argument))
        elif name == "/metrics":
            self.run_worker(self.show_metrics(), group="metrics", exclusive=True)
        elif name == "/machine":
            self.run_worker(self.show_machine(), group="machine-report", exclusive=True)
        elif name == "/workers":
            self.run_worker(self.show_workers(argument), group="workers", exclusive=True)
        elif name == "/usage":
            text, body = self.usage_report()
            await self.add(Line("", text, body=body))
        elif name == "/setup":
            await asyncio.gather(*(self.refresh_program(key, manual=True) for key in setup.INSTALL if agents.known(key)))
            await self.show_setup()
        elif name == "/help":
            text, body = self.help_text()
            await self.add(Line("", text, body=body))
        elif name == "/shortcuts":
            text, body = self.shortcuts_text()
            await self.add(Line("", text, body=body))
        elif name == "/simple":
            await self.simple_command(argument)
        elif name == "/autosend":
            await self.note("Send now is always on: a second message sends the waiting ones (alt+s sends one right away).")
        elif name == "/team":
            await self.team_command(argument)
        elif name == "/auto":
            await self.auto_command(argument)
        elif name == "/restart":
            await self.restart_window()
        elif name == "/exit":
            self.exit()
        elif name == "/trust":
            self.open_trust()
        elif not await self.extra_command(name, argument):
            if name in self.ws.adapter.native_commands:
                await self.note(f"{name} belongs to {self.ws.name}'s own terminal: press ctrl+t, then "
                                f"type {name} there.")
                if not self.composer.text:
                    self.composer.set_value(f"{name} {argument}".rstrip() + " ")
            else:
                await self.note(f"Unknown command {name}. Type / to see the list, "
                                "or start with // to send a message that begins with /.")
        self.update_placeholder()
        self.refresh_status()

    async def new_conversation(self, *, carry=""):
        """/new: the window is cleared and starts a fresh conversation; each agent gets a new
        session the first time it is sent a message."""
        self.save_draft()
        self.find_preview = False
        self.waiting.leave()
        self.wake_opened = time.time()
        self.reset_entries(self.start_entries())
        for pane in self.panes.values():
            pane.ws.new_conversation()
        self.load_draft()
        self.remember_target()
        if carry:
            if self.composer.text:
                self.unsent.appendleft((self.composer.text, self.attachment))
            self.set_attachment(None)
            self.composer.set_value(carry)
        self.order = []
        self.seen_notices = set()
        self.recovered.clear()
        self.waiting_elsewhere = 0
        self.queue.clear()
        for pane in self.panes.values():
            pane.paused = False
        self.show_queue()
        await self.clear_transcript(welcome=True)
        self.show_open_questions()

    def leaving_needs_asking(self):
        """A reply that is really running (not only its bookkeeping) or a waiting message."""
        return bool(self.queue) or any(pane.ws.busy and not pane.turn_over for pane in self.panes.values()) \
            or self.job_run is not None

    async def leave_during_turn(self, how):
        """Leaving while replies run or messages wait: say which, once; the same key again
        stops them and leaves."""
        if not self.leaving_needs_asking():  # only the bookkeeping is left: nothing to stop
            self.exit()
            return
        if self.leave_armed and time.monotonic() - self.leave_armed <= 3:
            await self.leave_now()
            return
        self.leave_armed = time.monotonic()
        running = [self.entry_name(p.key) for p in self.panes.values() if p.ws.busy and not p.turn_over]
        if self.job_run is not None:
            task = self.jobs.task(self.job_run.task_id)
            running.append(f"task {self.position(task)} ({agents.name(task['agent'])})")
        parts = []
        if running:
            parts.append(f"{' and '.join(running)} {'is' if len(running) == 1 else 'are'} replying")
        if self.queue:
            count = len(self.queue)
            parts.append(f"{count} message{'s' if count != 1 else ''} still waiting")
        said = '; '.join(parts)
        await self.note(f"{said[:1].upper() + said[1:]}. {how} again within 3 seconds stops "
                        f"{'them' if len(parts) > 1 or len(running) > 1 else 'it'} and leaves.")

    def ask_new_conversation(self):
        self.open_chooser(Picker("newconv", "start a new chat for this message?", keeps_input=True,
                                 choices=[Choice("no", [("no", PLAIN), ("keep it in the input", DIM)]),
                                          Choice("yes", [("yes, new chat", PLAIN),
                                                         ("then Enter sends the message there", DIM)])]))

    @work(group="trust", exclusive=True)
    async def open_trust(self, folder=None):
        """/trust, in a worker (reading a hostile folder must not hold up the screen): what this
        folder would load for each agent and whether the agent's own record trusts it. It
        asks nothing and changes nothing; each agent asks in its own window."""
        await self.show_trust(folder)

    async def show_trust(self, folder=None):
        import trust
        g = self.glyphs
        conversation = self.thread.id
        folder = trust.real(folder or self.ws.run_folder())

        found = await self.ws._off_loop(self.ws.trust_facts, folder)
        if self.thread.id != conversation and conversation is not None:
            return
        order = {key: index for index, key in enumerate(tab_order())}
        rows = []
        for key, asks, names in sorted(found, key=lambda f: order.get(f[0], 99)):
            name = agents.name(key)
            said = {False: "trusts this folder", True: f"will ask in its own window ({self.window_key_name(key)})",
                    None: "not known"}[asks]
            loads = (f"loads {', '.join(names[:4])}" + (f" and {len(names) - 4} more" if len(names) > 4 else "")
                     if names else "loads nothing from here")
            rows.append(f"{name}: {said} {g.dot} {loads}")
        rows.append(f"{tilde(folder)} {g.dot} nothing was changed")
        await self.add(Line("", Text("\n".join(rows), style=DIM)))

    @local_output
    @guarded
    async def show_metrics(self):
        import metrics
        db, folder, conversation = self.ws.db, self.ws.run_folder(), self.thread.id
        path = db.execute("PRAGMA database_list").fetchone()[2]
        report = await asyncio.to_thread(metrics.read, Path(path), folder) if path else metrics.report(db, folder)
        if not self.leaving and self.thread.id == conversation and self.ws.run_folder() == folder:
            await self.add(Line("", Text(metrics.render(report))))

    def usage_report(self):
        """(plain text, laid-out body), as help_text."""
        g = self.glyphs
        rows = []
        # One label column for every agent, wide enough for the longest label.
        width = max([len(entry[0]) for key in agents.ids()
                     for entry in usage_entries(self.ws.status(key), g)] + [7]) + 2
        for caps in self.ws.agents():
            key = caps.id
            status = self.status_with_balance(self.ws.status(key))
            if status.credit_balance:
                rows.append((caps.name, Text(status.usage_note, style=DIM)))
                continue
            if not caps.usage:
                rows.append((caps.name, Text(caps.refusal("usage"), style=DIMMER)))
                continue
            shown = usage_mod.report_rows(status.usage)
            entries = usage_entries(status, g)
            left = usage_mod.shows_left(key)
            for index, (word, percent, level, words) in enumerate(entries):
                row = shown[index] if index < len(shown) else None
                value = Text(f"{word:<{width}}", style=DIM)
                value.append_text(usage_bar(g, percent, level, 20, small=True, left=left))
                value.append("  ")
                value.append_text(usage_reading(words, percent, level, left=left))
                if row is not None:
                    if row.get("reset"):
                        previous = usage_mod.percent_text(row["percent"], left, compact=True)
                        value.append(f" (reset {usage_mod.when_text(row['resets_at'])}; it was "
                                     f"{previous} before)", style=DIMMER)
                    if not row.get("reset") and words.count(f" {g.dot} seen ") == 0:
                        value.append(f"  seen {relative_time(row['observed'])}", style=DIMMER)
                    if row["plan"]:
                        value.append(f"  plan {row['plan']}", style=DIMMER)
                    origin = {"stream": "from its replies", "app-server": f"from {caps.name} itself"}.get(
                        row["source"], f"from {row['source']}")
                    value.append(f"  {origin}", style=DIMMER)
                rows.append((caps.name if index == 0 else "", value))
            if credits := usage_mod.plan_credits(self.ws.db, status):
                rows.append(("" if entries else caps.name, Text(f"credits {credits}", style=DIM)))
        if limits := self.ws.compact_values():
            rows.append(("compact at", Text(limits, style=DIM)))
        if cap := self.ws.tool_cap_label():
            rows.append(("tool cap", Text(f"Codex {cap}", style=DIM)))
        heading = Text("usage", style=BOLD)
        heading.append("  as each agent reports it", style=DIMMER)
        sections = [(heading, rows)]
        return _flat(sections), columns(sections, label_width=13)

    def key_rows(self):
        """Every key xframe has, with what it does (/help and /shortcuts)."""
        g = self.glyphs
        return [
            ("enter", "send to the selected entry. It waits if its entry is busy; a second message sends both "
                      "(up to 20 can wait). Each entry can run its own reply at the same time."),
            ("ctrl+j", "new line (also alt+enter, or \\ then enter)"),
            (g.up_down, "previous and next input"),
            ("esc", "close a list; take back the last waiting message; stop the reply (or a task's try)"),
            ("esc esc", "two quick taps clear the input (up brings it back)"),
            ("tab", "step to the next entry on the agents line (each one is an agent and a model)"),
            (f"tab+{'←' if g.fancy else 'left'}", "open Codex in its own window"),
            (f"tab+{'→' if g.fancy else 'right'}", "open Claude Code in its own window"),
            (f"tab+{g.up_down}", "change the chosen agent's model"),
            ("F2", "choose or manage API providers"),
            ("ctrl+t", "open the chosen agent in its own window"),
            ("ctrl+r", "attach another agent's last reply to your next message (again: an older one)"),
            ("ctrl+r", "with empty input, follow the selected reply's review row when shown"),
            ("ctrl+r", "in /find, attach the highlighted earlier turn. Try /find pane."),
            ("alt+r", f"auto: replies pass between the two agents by themselves (at most {self.auto_limit()}; "
                      f"esc stops)"),
            ("ctrl+s", "/simple on or off: a line asking the agents for short, plain answers"),
            ("space", "hold to talk; your words land in the input (/voice turns it off)"),
            ("pgup pgdn", "scroll the chat or move a page in /sessions and /find"),
            ("ctrl+c", "interrupt, clear the input, twice to exit"),
            ("ctrl+d", "press twice to exit when the input is empty"),
            ("//text", "send a message that starts with /"),
            ("alt+t", "open the task card (or plan) that waits for you, as /tasks does; a card that arrives "
                      "while you type never takes your keys"),
            ("alt+x", "stop the selected entry's reply and send its waiting message. "
                      "If the selected entry is idle and another entry is replying, nothing stops. "
                      "If no reply is running anywhere, stop the running team task."),
            ("alt+s", "The first follow-up waits. A second sends both in order into the running reply. "
                      "Alt+S sends one waiting message right away."),
            ("a  r  v", "on a task's review card: accept, reject and try again, view the work"),
            ("s  l", "on a cut-off or failed task: start it again, leave it"),
            ("e", "on a plan's menu: change the list (enter starts it, d drops it; esc only closes the menu)"),
        ]

    def shortcuts_text(self):
        """/shortcuts: the keys, one per line."""
        sections = [(Text("keys", style=BOLD), [(key, Text(about, style=DIM)) for key, about in self.key_rows()])]
        return _flat(sections), columns(sections, label_width=12)

    def help_text(self):
        """(plain text, laid-out body): the body keeps every value in its column at any width."""
        g = self.glyphs
        aliases = {}
        for alias, target in ALIASES.items():
            aliases.setdefault(target, []).append(alias)
        sections = []
        rows = []
        for name, about, _ in COMMANDS:
            value = Text(about, style=DIM)
            if aliases.get(name):
                value.append(f"  (also {', '.join(aliases[name])})", style=DIMMER)
            rows.append((name, value))
            if name == "/new":
                rows.append(("", Text("New chats reuse your open entries, models and effort. F2 adds an API entry. /close removes an entry.",
                                      style=DIM)))
            if name == "/terminal":
                rows.append(("", Text("each command starts fresh (cd is kept, variables are not); "
                                      "full-screen programs need a real terminal window", style=DIM)))
            if name == "/evidence structure":
                rows.append(("", Text("Use /evidence structure earlier to pick an earlier reply in this entry.",
                                      style=DIM)))
            if name == "/skills":
                rows.append(("", Text("Use on, off or why. Use block, unblock, pin or unpin with a skill name. "
                                      "Each folder can have three pins.", style=DIM)))
                rows.append(("", Text("Name a skill with /skill-name or “use the NAME skill”. "
                                      "Task messages can get a skill cue or an instruction reminder.", style=DIM)))
            if name == "/knowledge":
                rows.append(("", Text("Add with add NAME | COMMAND | WHEN [| CATEGORY]. Put QUERY in the command. "
                                      "Categories: methodology, technical, historical, session, source. Open recent queries with queries NAME.",
                                      style=DIM)))
            if name == "/find":
                rows.extend(("", Text(line, style=DIM)) for line in saved_find.HELP[1:])
            if name == "/sessions":
                for command, key in agent_commands().items():
                    rows.append((command, Text(f"Select {agents.name(key)}", style=DIM)))
        sections.append((Text("commands", style=BOLD), rows))
        keys = self.key_rows()
        sections.append((Text("\nkeys", style=BOLD), [(key, Text(about, style=DIM)) for key, about in keys]))
        jobs = [
            ("/tasks <text>", "the selected agent makes a task list; enter starts it (and allows its check "
                              "commands), e changes it, d drops it; esc only closes its menu (alt+t opens it again)"),
            ("/tasks", "the jobs, and the card that waits for you"),
            ("", "Agents run with your own settings and permissions; xframe adds none and removes none."),
            ("", "xframe sees the agent's event stream and which files changed, not what happens inside "
                 "commands or in an agent's own window."),
            ("", "A passed check is a hint, not a verdict: you decide."),
            ("/simple", "a line asking for short, plain answers, added under every message xframe sends; "
                        "nothing is added in an agent's own window"),
            ("", "Programs an agent leaves running (helpers such as MCP servers, things it started in the "
                 "background) are closed when that agent's process ends: after each reply, each task try, "
                 "its own window, and when you leave xframe; one line says what was closed. Only what that "
                 "agent started is closed. Not covered: xframe itself killed hard (kill -9, a crash)."),
        ]
        sections.append((Text("\njobs", style=BOLD), [(key, Text(about, style=DIM)) for key, about in jobs]))
        rows = []
        for key, pane in self.panes.items():
            status = pane.ws.status(pane.agent)
            state = self.help_agent_state(pane, status)
            value = Text(state, style=DIM)
            model, effort = self.next_model(key)
            shown = self.display_model(key)
            if not shown and pane.ws.agent_info(pane.agent).model:
                shown = "default"
            if shown or effort:
                value.append(f"  model {plain_model(shown, effort)}", style=DIMMER)
                if pane.ws.model() and pane.ws.model() == model:
                    value.append(" (from your choice)", style=DIMMER)
                elif not pane.replying and model and model == status.model and status.model_source:
                    value.append(f" (from {status.model_source})", style=DIMMER)
            if status.folder_login:
                value.append(f"  {status.folder_login}", style=DIMMER)
            rows.append((status.name, value))
        sections.append((Text("\nagents", style=BOLD), rows))
        return _flat(sections), columns(sections, label_width=12)

    def help_agent_state(self, pane, status):
        if pane.needs:
            return "needs you"
        if pane.stopping:
            return STOPPING
        if pane.replying:
            return "working"
        if any(key == pane.key for key, _ in self.queue):
            return "waiting"
        if pane.key in self.windows:
            return "in its own window"
        return status.state + (f" {self.glyphs.dash} {status.reason}" if status.reason else "")

    # -- sending --------------------------------------------------------------
    async def start_edit(self, key):
        pane = self.panes.get(key)
        if pane is None or pane.ws.task is not None:
            await self.note("/edit is only available in an open chat.")
            return
        stopped = False
        previous = self.editing
        if pane.replying:
            stopped = True
            self.stop_reply(pane)
            deadline = time.monotonic() + 8
            while pane.replying and time.monotonic() < deadline:
                await asyncio.sleep(.05)
            if pane.replying:
                await self.note(f"Could not stop {self.entry_name(key)}. Nothing was sent.")
                return
        try:
            target = edit.latest(pane.ws.db, pane.ws.thread.id, pane.ws.session)
        except edit.CannotGoBack as exc:
            await self.note(str(exc))
            return
        if previous is not None and previous[0] == key and previous[1].turn_id == target.turn_id:
            stopped = stopped or previous[2]
        self.editing = key, target, stopped
        self.composer.set_value(target.words)
        self.show_relay()
        self.update_placeholder()

    def submit_composer(self):
        """Decide what Enter took before the composer can handle another key."""
        timer = getattr(self, "esc_timer", None)
        if timer is not None:
            # One Esc with text in the input acts after its double-tap window. An Enter inside that
            # window ends it: that Esc was pressed before this message and never stops or takes it back.
            timer.stop()
            self.esc_timer = None
        text = self.composer.text
        stripped = text.strip()
        if self.ask is None and (search := saved_find.command(text)) is not None:
            self.composer.set_value(search[1])
            self.draft_revision = self.composer.revision
            if self.draft_recipient is None:
                self.draft_recipient = self.entry_target()
            if search[1] or self.attachment is not None:
                self.save_draft()
            self.close_chooser(resume_auto=False)
            self.run_input_action(self.start_find, search[0])
            return
        self.cancel_find()
        if stripped or self.attachment is not None or (self.queue and self.paused):
            self.cancel_review()
        if self.ask is not None:
            ask, self.ask = self.ask, None
            if ask.kind == "provider-field":
                self.composer.restore(ask.context["draft"])
            else:
                self.composer.set_value("")
            self.update_placeholder()
            self.call_later(self.submit_answer, ask, stripped)
            return
        if self.editing is not None:
            key, target, _ = self.editing
            if text == target.words:
                self.editing = None
                self.composer.set_value("")
                self.show_relay()
                self.run_worker(self.note("Your message is unchanged. Nothing was sent."))
                return
            self.editing = None
            self.composer.set_value("")
            self.show_relay()
            self.call_later(self.route, edit.Send(text, target), key)
            return
        if self.recovered and not self.terminal_mode and not stripped.startswith("/"):
            self.call_later(self.send_recovered)
            return
        if not stripped and self.attachment is not None and not self.terminal_mode:
            self.send_composed(text)
            return
        if not stripped:
            if self.queue and self.paused:
                for pane in self.panes.values():        # a paused queue: Enter sends the next
                    pane.paused = False
                self.call_later(self.send_next)
            return
        if stripped.startswith("/") and not stripped.startswith("//"):
            word, _, argument = stripped.partition(" ")
            if self.is_command(word):
                if word == "/catchup" and not self.terminal_mode and self.ws.task is None:
                    words = catchup.send_words(argument)
                    if words is not None and not catchup.team_active(self.ws.db, self.thread.id):
                        self.send_composed(text, catchup_words=words)
                        return
                self.composer.set_value("")
                self.close_chooser()
                if word == "/catchup":
                    self.run_worker(self.command(word, argument.strip()))
                elif word == "/fresh":
                    self.run_worker(self.command(word, argument.strip(), recipient=self.current, typed=text))
                elif word == "/close":
                    self.call_later(self.command, word, argument.strip())
                else:
                    self.run_input_action(self.command, word, argument.strip(), allows_typing=word in agent_commands())
                return
            if not self.looks_like_path(word):
                self.run_input_action(self.submit_unknown_slash, text, word, argument)
                return
        self.unknown_once = None
        self.send_composed(text, escape_slash=stripped.startswith("//"))

    async def submit_unknown_slash(self, text, word, argument):
        target = self.current
        if not self.terminal_mode and await skills.known_slash(self.ws.run_folder(), word):
            if self.current == target and self.composer.text == text:
                self.unknown_once = None
                self.send_composed(text)
            return
        if self.current != target or self.composer.text != text:
            return
        near = closest_command(word)
        if near:
            # A near-miss of a real command defaults to the command.
            self.close_chooser()
            self.open_chooser(Picker("didyoumean", f"{word} is not a command. Did you mean {near}?",
                                     keeps_input=True, choices=[
                Choice(("run", near, argument.strip()), [(f"run {near}", PLAIN), ("enter", DIMMER)]),
                Choice(("send", None, None), [("send it as a message", PLAIN), (word, DIMMER)]),
                Choice(("edit", None, None), [("keep editing", PLAIN), ("esc", DIMMER)])]))
            return
        if self.unknown_once != (target, text.strip()):
            self.unknown_once = target, text.strip()
            self.close_chooser()
            await self.note(f"{word} is not a command. Enter again sends it as a message; / lists the commands.")
            return
        self.unknown_once = None
        self.send_composed(text)

    @guarded
    async def submit_answer(self, ask, text):
        try:
            await self.ask_answered(ask, text)
        finally:
            if ask.review_lock is not None:
                ask.review_lock.close()
        self.refresh_status()
        self.call_later(self.resume_auto_send)

    def send_composed(self, typed, *, escape_slash=False, catchup_words=None):
        """Take the editor and stamp its recipient in the same key handler."""
        if self.find_preview:
            self.remember_target()
        agent = self.current
        text = typed.lstrip()[1:] if escape_slash else typed
        if not self.terminal_mode:
            if catchup_words is not None:
                text = catchup.Send(catchup_words, self.entry_name(agent), self.catchup_context, typed=typed)
            else:
                text = self.attached_prompt(text, typed if escape_slash else text)
            if self.needs_queue(agent) and len(self.queue) < QUEUE_CAP:
                try:
                    text = self.save_waiting(agent, text, clear=True, remember=typed if typed.strip() else None)
                except (sqlite3.Error, ProtocolError) as exc:
                    self.run_worker(self.note(f"Could not save your waiting message. Your draft is still here. {exc}"))
                    return
        self.composer.set_value("")
        if typed.strip():
            self.composer.remember(typed)
            if not getattr(text, "waiting_id", None):
                self.ws.remember(typed)
        self.close_chooser()
        if self.terminal_mode:
            self.call_later(self.run_command, text)
            return
        self.pane.pending = False
        if catchup_words is None and self.attachment is not None:
            self.set_attachment(None)
        self.save_draft()
        self.call_later(self.route, text, agent)

    def needs_queue(self, key):
        pane = self.panes[key]
        return (pane.replying or pane.ws.busy or pane.paused or key in self.windows or pane.needs
                or pane.closing is not None or any(a == key for a, _ in self.queue))

    def save_waiting(self, key, text, *, now=False, first=False, clear=False, remember=None):
        ws = self.panes[key].ws
        if getattr(text, "waiting_id", None) and not now:
            return text
        db = ws.db
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        # Other windows write to the same database while their agents reply. Wait a quarter of a second
        # for them before telling the owner the message could not be saved (15 ms refused real sends).
        db.execute("PRAGMA busy_timeout=250")
        try:
            if ws.task is None and not ws.session and not ws.entry_choice:
                ws.save_entry_choice(extra=key != ws.agent)
            return self.waiting.put(ws, self.entry_target(key), text, now=now, first=first, remember=remember,
                                    clear_draft=(self.draft_slot, self.draft_value) if clear else None)
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")

    async def send_recovered(self):
        if not self.queue:
            return
        key, text = self.queue[0]
        if getattr(text, "missing_recipient", None):
            await self.note("This waiting message belongs to a closed entry. Esc returns it to your draft.")
            return
        self.panes[key].paused = False
        if not self.free_for_next(key) or await self.check_needs(key):
            return
        if not self.queue or self.queue[0][1] is not text or not self.free_for_next(key):
            return
        self.recovered.discard(getattr(text, "waiting_id", None))
        self.queue.pop(0)
        self.show_queue()
        await self.start_turn(text, key)

    def recovered_to_draft(self):
        rows = [(self.entry_target(k), m) for k, m in self.queue if getattr(m, "waiting_id", None) in self.recovered]
        if not rows:
            return
        if self.waiting.to_draft(self.draft_key(), self.current_draft(), rows) is None:
            self.run_worker(self.note("Could not save your draft. Your messages are still waiting."))
            return
        self.queue = [(k, m) for k, m in self.queue if getattr(m, "waiting_id", None) not in self.recovered]
        self.recovered.clear()
        self.load_draft()
        self.show_queue()

    def save_returned(self, messages):
        self.returned_waiting.update(m.waiting_id for m in messages if getattr(m, "waiting_id", None))
        if self.returned_waiting:
            self.save_draft()

    def take_attachment(self, text, shown):
        prompt = self.attached_prompt(text, shown)
        if self.attachment is not None:
            self.set_attachment(None)
        return prompt

    def attached_prompt(self, text, shown):
        item = self.attachment
        if item is not None:
            if item.get("quote"):
                return saved_find.Quote(text, shown, item)
            return Outgoing(relay_prompt(text, item), shown, self.relay_name(item), item)
        return Outgoing(text, shown, None, None) if shown != text else text

    @guarded
    async def route(self, text, agent=None):
        """Route to the entry that took the message. The agents reply at
        the same time, each one reply at a time: while its agent replies (or has messages
        waiting, or its own window is open, or its queue is paused) it waits in the queue,
        in typing order. Nothing is cut off or replaced."""
        from_composer = agent is not None
        agent = agent or self.current
        pane = self.panes.get(agent)
        if pane is None or await self.provider_blocked(pane):
            self.give_back(text, agent)
            return
        if getattr(text, "plan", None) is None:
            self.owner_sent_at = time.time()     # he is chatting: a card that arrives does not take the keys
            pane.he_chatted = True               # his own entry now: a team job's end never closes it
        pane.pending = False                     # a message makes a not-yet-used entry real
        pane.last_used = time.monotonic()
        # Generated prompts can use this route too. Only the editor takes an earlier turn.
        if not from_composer and not (self.attachment or {}).get("quote"):
            text = self.take_attachment(text, text)
        self.action_to_bottom()                 # what you send is never out of sight
        if not (pane.replying or pane.ws.busy or pane.paused or agent in self.windows):
            await self.check_needs(agent)            # the agent needs the owner first: it waits
        if self.panes.get(agent) is not pane:
            self.give_back(text, agent)
            return
        # An edit has already stopped the old reply. Its fork must run before the entry's
        # existing line, while that line keeps its order and paused state.
        if (isinstance(text, edit.Send) and not (pane.replying or pane.ws.busy or agent in self.windows
                                                 or pane.needs or pane.closing is not None)):
            await self.start_turn(text, agent)
            return
        if self.needs_queue(agent):
            # A queued or steered message must not interrupt a still-running process
            # whose executable has just been removed.
            adapter = pane.ws.adapter
            if pane.agent in setup.INSTALL and not adapter.still_installed() and not await asyncio.to_thread(adapter.detect):
                self.give_back(text, agent)
                await self.note(pane.ws.agent_info().refusal("installed"))
                self.refresh_facts()
                return
            if len(self.queue) >= QUEUE_CAP:
                self.give_back(text, agent)
                self.bell()
                await self.note(f"{QUEUE_CAP} messages are already waiting.")
                return
            try:
                queued = self.save_waiting(agent, text)
            except (ProtocolError, sqlite3.Error) as exc:
                self.give_back(text, agent)
                await self.note(f"Could not save your waiting message. {exc}")
                return
            self.queue.append((agent, queued))
            self.show_queue()                    # row says it goes out when that window is closed
            await self.maybe_auto_send_now(pane)
            await self.send_next()               # an agent that is free starts at once
            return
        await self.start_turn(text, agent)

    async def start_turn(self, text, agent=None):
        agent = agent or self.current
        pane = self.panes[agent]
        if self.leaving or self._closing or self._closed:
            # The window is closing (a /quit, a hang-up): nothing can be drawn or started any more.
            # Keep the message for the next start instead of losing it or crashing on the closed screen.
            try:
                self.save_waiting(agent, text)
            except (sqlite3.Error, OSError):
                pass
            return
        if pane.replying or pane.ws.busy:
            # Never over a running reply (that would cancel it): first in its line instead.
            self.queue.insert(next((i for i, (a, _) in enumerate(self.queue) if a == agent), len(self.queue)),
                              (agent, self.save_waiting(agent, text, first=True)))
            self.show_queue()
            return
        if self.auto is not None and text is self.auto.get("ball") and pane.ws.session:
            item = getattr(text, "item", None)
            if item and history.received(pane.ws.db, pane.ws.session, item):
                self.stop_auto(f"{self.entry_name(agent)} already got that reply")
                return
        if agent not in self.order:
            self.order.append(agent)
        self.finish_intro()                          # the welcome stays; it scrolls up as the chat grows
        self.transcript.follow(force=True)
        pane.block = None
        # A new exchange goes at the very bottom, under the ones still running.
        if pane.band_label is None:
            pane.band_label = EntryLabel(self, agent)
        compact = isinstance(text, (catchup.Send, fresh.Send))
        waking = isinstance(text, wake.Message)
        shown = wake.quiet(self.entry_name(agent), text.reason) if waking else getattr(text, "shown", text)
        pane.turn_user = UserMessage(shown, self.glyphs,
                                     None if compact or isinstance(text, review.Request) else pane.agent,
                                     relay=getattr(text, "relay", None), label=pane.band_label, single=compact,
                                     earlier_turn=getattr(text, "earlier_turn", ""), quiet=waking)
        # Textual registers the widgets immediately. Keep the pane reserved
        # before yielding, including when a message just left the queue.
        self.transcript.mount(pane.turn_user)
        self.last_item = pane.turn_user
        # Everything the agent shows for this turn goes in one block with its colour bar.
        pane.block = ReplyBlock(agent, self.glyphs)
        self.transcript.mount(pane.block)
        plan = getattr(text, "plan", None)
        looking = bool(plan and plan.get("team") and plan.get("advice") is None)
        pane.look_steps = set()
        pane.running_line = LookLine(pane) if looking else RunningLine(pane)
        pane.block.mount(pane.running_line)
        pane.exchange = Exchange(agent, pane.turn_user, pane.block, pane)
        pane.exchange.quiet = looking
        pane.turn_prompt = text
        if self.auto is not None and text is self.auto.get("ball"):
            self.auto["done"] += 1                   # a pass counts when it is sent, never while it waits
        self.exchanges.append(pane.exchange)
        self.exchange_agents.add(agent)
        self.run_turn(text, pane)
        self.refold()                                # not the selected agent's: one line at once
        self.keep_waiting_last()                     # a new turn (an Alt+R pass) never sits between a card and its menu

    def run_turn(self, prompt, pane):
        """This agent's reply; each agent's runs in a worker of its own, at the same time."""
        settings = pane.ws.turn_settings()
        pane.turn_model = settings.shown      # shown for this reply until it ends
        pane.busy_since = time.monotonic()      # busy from now (the worker starts a moment later)
        pane.activity = "starting"
        pane.compacting = False
        pane.turn_reported_model = ""
        pane.live_context = None
        pane.turn_over = False               # set when the agent's process has ended
        pane.job_turn = getattr(prompt, "plan", None) is not None
        pane.mid_sent = []
        pane.auto_send_started = pane.auto_send_refused = False
        self.run_worker(self._run_turn(prompt, pane, settings), group=f"turn-{pane.key}", exclusive=True)

    async def _run_turn(self, prompt, pane, settings):
        ws = pane.ws
        previous_session = ws.session if isinstance(prompt, fresh.Send) else None
        pane.busy_since = time.monotonic()
        turn_agent = ws.agent                    # the turn keeps its own agent
        pane.activity = "starting"           # until the agent says anything
        pane.tool_rows = {}
        pane.running_tools = {}
        self.update_placeholder()
        self.refresh_status()
        reply = None
        done = None
        ended_turn = None
        clean_end = False
        empty_catchup = False
        edited = False
        stopped = False
        stop_notice = None
        turn_model, turn_context = "", None      # what this reply's own stream said
        add = functools.partial(self.add, in_turn=pane)
        block = pane.block
        plan = getattr(prompt, "plan", None)     # /tasks: the answer is a list, shown as the plan card
        looking = pane.exchange is not None and pane.exchange.quiet     # a team plan turn: one line

        def save_status(log, error, notice):
            if error is None:
                self.failed_saves.discard(log)
            else:
                self.failed_saves.add(log)
            if self.leaving or self._closing or self._closed:
                return
            if notice is not None and block is not None:
                make = warn_line if error is not None else info_line
                line = pane.running_line if pane.block is block else None
                block.insert_row(item_row(make(self.glyphs, notice.text)), line)
                self.transcript.call_after_refresh(self.transcript.follow)
            self.refresh_status()

        try:
            permission_handler = self.prompt_provider_permission if plan is None else None
            last_event = pane.busy_since
            question_visible = self.query_one("#open-questions").display
            async for event in ws.send(prompt, permission_handler=permission_handler, save_status=save_status,
                                       settings=settings):
                if question_visible and ws.turn is not None:
                    self.show_open_questions()
                    question_visible = False
                if isinstance(event, (catchup.Request, fresh.Request)):
                    pane.turn_user.text = event.shown
                    if isinstance(event, fresh.Request):
                        pane.turn_user.divider = event.divider
                    pane.turn_user.refresh(layout=True)
                    continue
                if isinstance(event, aware.Added):
                    pane.turn_user.awareness = event.shown
                    pane.turn_user.refresh(layout=True)
                    continue
                if isinstance(event, skills.Added):
                    pane.turn_user.skill_hint = event.shown
                    pane.turn_user.refresh(layout=True)
                    continue
                if isinstance(event, catchup.Delivery):
                    pane.turn_user.awareness = event.memory_row
                    pane.turn_user.text = event.line
                    pane.turn_user.refresh(layout=True)
                    continue
                if isinstance(event, fresh.Finished):
                    clean_end = event.active
                    if not clean_end:
                        await self.note(fresh.previous(prompt.name), in_turn=pane)
                    continue
                if isinstance(event, edit.Finished):
                    edited = event.active
                    clean_end = event.active
                    if event.ordinary:
                        self.drop_user_band(pane)
                        self.return_to_input(str(prompt))
                        await self.note(event.reason, in_turn=pane)
                    elif not event.active:
                        await self.note("The edited session was not kept. Your old message is unchanged.", in_turn=pane)
                    continue
                if isinstance(event, catchup.NothingToSend):
                    self.drop_user_band(pane)
                    message = event.text
                    if prompt.words:
                        where = self.return_to_input(prompt.words)
                        if message != catchup.CHAT_ONLY:
                            message = f"{catchup.EMPTY_WITH_WORDS} and your message is {where}."
                    self.save_returned([prompt])
                    await self.note(message)
                    clean_end = empty_catchup = True
                    continue
                if ws.last_event_at is not None:
                    if ws.last_event_at - last_event >= 120:
                        self.refresh_status()
                        if pane.running_line is not None:
                            pane.running_line.refresh()
                        if pane.exchange is not None and pane.exchange.fold is not None:
                            pane.exchange.fold.refresh()
                    last_event = ws.last_event_at
                if plan is not None and isinstance(event, (events.TextDelta, events.Text)):
                    if isinstance(event, events.TextDelta):
                        plan["stream"] += event.text
                    else:
                        plan["answer"], plan["stream"] = event.text, ""
                    pane.activity = "advising" if plan.get("advice") is not None else "making the list"
                    continue
                if pane.activity == "starting" and not isinstance(event, SessionStarted):
                    pane.activity = "working"        # the agent has answered
                if isinstance(event, SessionStarted):
                    self.remember_target()
                    self.save_draft()
                    if event.native_id not in self.closing_transcript:
                        self.closing_transcript.append(event.native_id)
                elif isinstance(event, events.Model):
                    if event.name != pane.turn_reported_model:
                        pane.live_context = None
                    pane.turn_reported_model = one_line(event.name, 80)
                    turn_model = one_line(event.name, 60)
                    said, _, said_effort = turn_model.partition(" · ")
                    pane.turn_model = (said, said_effort or (pane.turn_model or ("", ""))[1])
                    if not settings.model:                 # the default: now we know its name
                        sessions.set_setting(ws.db, f"default-model:{pane.agent}", said)
                    elif hasattr(ws.adapter, "alias_seen") and not settings.model.startswith("claude-"):
                        # What an alias stands for, as Claude Code itself said it ("opus 5.5").
                        ws.adapter.alias_seen[settings.model] = said
                        sessions.set_setting(ws.db, f"alias-model:{pane.agent}:{settings.model}", said)
                elif isinstance(event, events.Context):
                    if event.size is not None:
                        turn_context = (event.used, event.size)
                    if not isinstance(event, FinishedContext):
                        model = (pane.turn_model or settings.shown)[0]
                        size = event.size or history.reported_context_window(ws.db, pane.agent, model)
                        pane.live_context = (event.used, size)
                        if pane.running_line is not None:
                            pane.running_line.refresh()
                elif isinstance(event, (events.Compacting, events.Done)):
                    active = isinstance(event, events.Compacting) and event.active
                    if isinstance(event, events.Done):
                        done = event
                    if pane.compacting != active:
                        pane.compacting = active
                        if pane.running_line is not None:
                            pane.running_line.refresh()
                        if pane.exchange is not None and pane.exchange.fold is not None:
                            pane.exchange.fold.refresh()
                elif isinstance(event, events.TextDelta):
                    if reply is None or not reply.streaming:
                        reply = ReplyText(streaming=True)
                        pane.block.insert_row(reply.row, pane.running_line)
                        self.last_item = reply
                    pane.activity = "writing"
                    await reply.write(event.text)
                elif isinstance(event, events.Text):
                    raw = event.text
                    if self.auto is not None and pane.key in self.auto["keys"]:
                        event = events.Text(self.auto_shown(event.text))      # tags in plain words
                    if reply is not None and reply.streaming and raw.startswith(reply.source[:40]):
                        await reply.finish(event.text, block=pane.block)
                    else:
                        if reply is not None and reply.streaming:
                            await reply.finish(block=pane.block)
                        reply = ReplyText(source=event.text)
                        pane.block.insert_row(reply.row, pane.running_line)
                        self.last_item = reply
                    pane.activity = "working"
                elif isinstance(event, events.Tool) and looking:
                    pane.look_steps.add(event.id)            # counted on its one line, not drawn
                    pane.activity = "looking at the folder"
                elif isinstance(event, events.Tool):
                    if reply is not None and reply.streaming:
                        await reply.finish(block=pane.block)
                    row = pane.tool_rows.get(event.id)
                    if row is None:
                        row = ToolState(event, self.glyphs)
                        if isinstance(self.last_item, (ToolRow, ToolState)):
                            row.row.top = 0
                        pane.tool_rows[event.id] = row
                        pane.block.insert_row(row.row, pane.running_line)
                        self.last_item = row
                    previous_height = row.state == "error" and row.output
                    row.apply(event)
                    if row.row.widget is None and previous_height != (row.state == "error" and row.output):
                        pane.block.refresh(layout=True)
                    if row.state == "running":
                        pane.running_tools[event.id] = row
                    else:
                        pane.running_tools.pop(event.id, None)
                    pane.activity = next(reversed(pane.running_tools.values())).tool_name if pane.running_tools else "working"
                elif isinstance(event, events.Notice):
                    if (event.level == "xframe"
                            and event.text == f"Stopped before {ws.name} had your message: nothing was sent."):
                        stop_notice = event.text
                        continue  # Show it with the actual destination when Exit returns the message.
                    if event.compaction and event.compaction.get("boundary_id"):
                        pane.live_context = None
                        if pane.running_line is not None:
                            pane.running_line.refresh()
                    if event.compaction and not event.compaction.get("warning") and reply is not None and reply.streaming:
                        await reply.finish(block=pane.block)
                    # An agent notice repeated word for word is shown once per conversation
                    # (XFRAME's own notes about this turn are always shown).
                    if event.level != "xframe" and event.text in self.seen_notices:
                        continue
                    self.seen_notices.add(event.text)
                    if event.level == "config":
                        await add(config_line(self.glyphs, event.text))
                    elif event.level == "warn":
                        await add(warn_line(self.glyphs, event.text))
                    else:
                        await self.note(event.text, in_turn=pane)
                elif isinstance(event, events.Error):
                    await add(agent_error(self.glyphs, event.text, event.detail, turn_agent))
                elif isinstance(event, events.Steered):
                    if event.state == "read" and self.query_one("#open-questions").display:
                        self.show_open_questions()
                    await self.mid_message(pane, event)
                elif isinstance(event, chat_evidence.Recorded):
                    await add(Line("", event.text, style=DIM, single=True, tight=True))
                elif isinstance(event, review.Offer):
                    if event.revision:
                        self.drop_tagged_rows(("review-step", prompt.root))
                    if hint := self.review_offer_row(pane.key, event.root, event.revision):
                        self.thread.shown_reviews[ws.turn_id] = review.KeyRow(ws.turn_id).version
                        pane.block.insert_row(hint, pane.running_line)
                elif isinstance(event, review.Recorded):
                    self.refresh_review_count()
                    self.thread.shown_reviews[event.source_id] = review.KeyRow(event.source_id, event.result).version
                    root = event.result["root"]
                    self.drop_tagged_rows(("review-offer", root), ("review-step", root))
                    original = next((row for row in self.transcript.rows.entries if row.data == event.source_id), None)
                    if original is not None and original.nested is not None:
                        original.nested.register([review_row(event.result)])
                        original.invalid = True
                        self.transcript.refresh(layout=True)
                    pane.block.insert_row(review_row(event.result), pane.running_line)
                    if step := review.next_step(event.result):
                        pane.block.insert_row(review_hint(step, ("review-step", root)), pane.running_line)
                elif isinstance(event, events.Exit):
                    ended_turn = ws.turn
                    pane.turn_over = True
                    pane.compacting = False
                    if ws.session and ws.session not in self.closing_transcript:
                        self.closing_transcript.append(ws.session)     # resumed ones too
                    if reply is not None and reply.streaming:
                        auto = self.auto is not None and pane.key in self.auto["keys"]
                        await reply.finish(self.auto_shown(reply.source) if auto else None, block=pane.block)
                    for row in pane.tool_rows.values():
                        row.seal()
                    pane.running_tools.clear()
                    await self.drop_running_line(pane)
                    if looking:
                        await add(self.looked_line(pane, event))
                    else:
                        await self.turn_footer(event, done, partial=reply is not None and done is None, pane=pane,
                                               model=turn_model.partition(" · ")[0], context=turn_context)
                    clean_end = (event.code == 0 and not event.interrupted
                                 and done is not None and done.ok)
                    stopped = bool(event.interrupted)
                    if event.delivered is False:
                        self.give_back(prompt, pane.key, stop_notice=stop_notice)
                        if not isinstance(prompt, (catchup.Send, fresh.Send)):
                            self.drop_user_band(pane)
                if not isinstance(event, events.TextDelta):
                    self.refresh_status()        # (a delta changes nothing there: the tick redraws it)
        except ProtocolError as exc:
            # Nothing ran: say why, and give the message back so it is not lost. It was not
            # sent, so its band goes: it is shown when the message really goes out.
            self.drop_user_band(pane)
            from workspace import NeedsTrust, StoppedBeforeStart
            from sessions import StaleSession
            if isinstance(exc, wake.Skipped):
                pass
            elif isinstance(prompt, fresh.Send):
                if not isinstance(exc, StoppedBeforeStart):
                    await self.note(str(exc), in_turn=pane)
                if str(exc) != fresh.TEAM_ONLY:
                    await self.note(fresh.previous(prompt.name), in_turn=pane)
            elif isinstance(prompt, edit.Send) and isinstance(exc, edit.CannotGoBack):
                await self.note(str(exc), in_turn=pane)
            elif isinstance(prompt, (review.Request, review.Revision)):
                name = "Revision" if isinstance(prompt, review.Revision) else "Review"
                message = f"{name} stopped before it was sent." if isinstance(exc, StoppedBeforeStart) else str(exc)
                if isinstance(exc, review.RowChanged):
                    row = review.KeyRow(prompt.source_id, review.last_result(ws.db, prompt.source_id))
                    await self.refresh_changed_review(row)
                else:
                    await self.note(message, in_turn=pane)
            elif isinstance(exc, NeedsTrust):
                # It waits at the front of its entry's line until the owner answered the agent.
                if not isinstance(prompt, wake.Message):
                    self.queue.insert(next((i for i, (a, _) in enumerate(self.queue) if a == pane.key),
                                           len(self.queue)), (pane.key, self.save_waiting(pane.key, prompt, first=True)))
                pane.paused = False
                await self.mark_needs(pane.key, "trust")
            elif isinstance(exc, StoppedBeforeStart):
                stop_notice = str(exc).removesuffix(" Your message is back in the input.")
            else:
                await add(error_line(self.glyphs, str(exc)))
            if isinstance(exc, StoppedBeforeStart) or (
                    not isinstance(exc, NeedsTrust) and not isinstance(prompt, fresh.Send)):
                self.give_back(prompt, pane.key, stop_notice=stop_notice)
            if isinstance(exc, StaleSession) and not isinstance(prompt, (review.Request, review.Revision, fresh.Send)):
                self.ask_new_conversation()
        except Exception as exc:  # keep the app alive; show what broke
            await add(error_line(self.glyphs, f"Turn failed inside XFRAME: {exc.__class__.__name__}",
                                 one_line(exc, 300)))
            if isinstance(prompt, fresh.Send):
                clean_end = False
                await self.note(fresh.previous(prompt.name), in_turn=pane)
            elif not pane.turn_over:
                self.give_back(prompt, pane.key)   # it may never have reached the agent: keep the text
        finally:
            if previous_session and ws.session == previous_session and pane.turn_user and pane.turn_user.divider:
                pane.turn_user.divider = fresh.rolled_back_divider(pane.turn_user.divider)
                pane.turn_user.refresh(layout=True)
            # The reply can end while a steer is waiting for an answer. Return any unread
            # messages before releasing the pane for its next reply.
            if not (self._closing or self._closed):
                if ended_turn is not None:
                    ended_turn.finish_steering()
                for worker in tuple(pane.manual_send_workers):
                    await worker.wait()
                if pane.auto_send_worker is not None:
                    await pane.auto_send_worker.wait()
                if pane.auto_send_unread:
                    self.queue_first(pane.key, *pane.auto_send_unread)
                    pane.auto_send_unread.clear()
            await self.drop_running_line(pane)
            if not (self._closing or self._closed):
                try:
                    for request in self.refresh_wake_rows():
                        if request["turn_id"] == ws.turn_id and ("wake", request["token"]) not in self.wake_tags:
                            pane.block.insert_row(self.wake_row(request, self.entry_name(pane.key)))
                    self.settle_exchange(pane, "replied" if clean_end else "stopped" if stopped else "failed")
                except Exception:            # a widget already gone: nothing to move
                    pass
            block, pane.block = pane.block, None
            if block is not None and block.is_attached and not block.rows.entries:
                block.remove()                     # nothing was shown for this turn
            pane.busy_since = None
            pane.stopping = False
            pane.turn_user = None
            pane.tool_rows.clear()
            pane.running_tools.clear()
            pane.turn_model = None
            self.turns_finished += 1
            self.idle_state = "ready"
            closing = self._closing or self._closed      # the widgets may already be gone
            if not closing:
                try:
                    if reply is not None and reply.streaming:
                        await reply.finish(block=block)
                    self.show_open_questions()
                    self.update_placeholder()
                    self.refresh_status()
                except NoMatches:
                    closing = True
        if closing:
            return
        if not clean_end:
            if pane.turn_over:
                # It ran and failed: the login or the agent may have changed under it. Ask again.
                self.check_agents([turn_agent], again=True)
        elif not empty_catchup and ws.entry_model is not None:
            # It worked: a new chat starts this agent with this model and effort.
            sessions.set_setting(ws.db, f"model:{pane.agent}", ws.entry_model or "")
            sessions.set_setting(ws.db, f"effort:{pane.agent}", ws.entry_effort or "")
        self.refresh_facts()              # the welcome block too: a turn may have reported usage
        self.refresh_usage([ws.agent])
        if plan is not None:
            plan["done"] = done                          # its tokens (team advice shows them)
            await self.plan_answered(pane, plan, clean_end)
        await self.after_turn(clean_end, pane)
        if edited and self.thread.id:
            await self.resume_conversation(self.thread.id)

    def looked_line(self, pane, exit_event):
        """The end of a team plan turn: "● the supervisor looked at the folder for 14 s · 9 steps"."""
        seconds = int(exit_event.seconds or (time.monotonic() - (pane.busy_since or time.monotonic())))
        steps = len(pane.look_steps)
        took = f"{seconds} s" if seconds < 120 else f"{seconds // 60} min"
        line = Text()
        line.append("● ", style=agent_style(pane.agent))
        ok = exit_event.code == 0 and not exit_event.interrupted
        line.append((f"the supervisor looked at the folder for {took}" if ok else
                     f"the supervisor stopped after {took}") + f" · {steps} step{'s' if steps != 1 else ''}", style=DIM)
        return Line("", line)

    def drop_user_band(self, pane):
        band, pane.turn_user = pane.turn_user, None
        if band is not None and band.is_attached:
            band.remove()

    def input_free_for_return(self):
        return (not self.composer.text and self.attachment is None and self.ask is None
                and not self.chooser.is_open and not self.terminal_mode)

    def draft_key(self):
        conversation = self.thread.id
        # A reserved session can be forgotten if its native window never sent anything.
        if conversation is not None and self.entry_db.execute(
                "SELECT 1 FROM agent_sessions WHERE conversation=? UNION ALL "
                "SELECT 1 FROM waiting_messages WHERE conversation=? LIMIT 1", (conversation, conversation)).fetchone():
            return f"draft:chat:{conversation}"
        folder = sha256(os.fsencode(self.first_ws.path)).hexdigest()
        return f"draft:folder:{folder}"

    def current_draft(self):
        saved = self.chooser_draft
        if self.ask is not None and self.ask.kind == "provider-field":
            saved = self.ask.context["draft"]
        text = self.composer.text if saved is None else self.composer.snapshot_text(saved)
        if self.find_draft is not None:
            text = self.find_draft[1]
        draft = {"text": text, "attachment": self.attachment,
                 "parked": [list(message[:2]) for message in self.unsent]}
        if any(len(message) > 2 for message in self.unsent):
            draft["parked_targets"] = [message[2] if len(message) > 2 else None for message in self.unsent]
        if any(draft.values()) and self.draft_recipient is not None:
            draft["recipient"] = self.draft_recipient
        return draft

    def stamp_draft(self):
        """An edit belongs to the entry selected before the next switch."""
        if not self.is_mounted_input():
            return
        text = self.composer.text
        if (self.composer.revision != self.draft_revision
                and self.chooser_draft is None and self.find_draft is None
                and not (self.ask is not None and self.ask.kind == "provider-field")
                and saved_find.command(text) is None):
            self.draft_revision = self.composer.revision
            if not (self.attachment and self.attachment.get("quote")
                    and (not text or self.is_command_text(text))):
                self.draft_recipient = self.entry_target()

    def load_draft(self, target=None, *, fallback=None):
        self.draft_slot = self.draft_key()
        self.draft_value = sessions.setting(self.entry_db, self.draft_slot)
        empty = {"text": "", "attachment": None, "parked": []}
        try:
            raw = sessions.draft_original(self.entry_db, self.draft_slot, self.draft_value)
            self.exact_draft = raw != self.draft_value
            saved = json.loads(raw) if raw else empty
        except ValueError:
            saved = empty
        disk_value, draft = self.find_drafts.pop(self.draft_slot, (None, None))
        if draft is None or disk_value != self.draft_value:
            draft = saved
        key = self.target_entry(draft.get("recipient")) or self.target_entry(target) or fallback
        if key is not None:
            self.select(key, remember=False)
        self.draft_snapshot = saved
        targets = draft.get("parked_targets", [])
        self.unsent = deque((*pair, targets[i]) if i < len(targets) and targets[i] else pair
                            for i, pair in enumerate(draft["parked"]))
        self.composer.position = None
        self.composer.set_value(draft["text"])
        self.set_attachment(draft["attachment"])
        if not draft["text"] and draft["attachment"] is None and self.unsent:
            self.restore_unsent(*self.unsent.popleft())
        self.draft_recipient = self.entry_target()
        self.draft_revision = self.composer.revision

    def save_draft_later(self):
        if self.draft_timer is not None:
            self.draft_timer.stop()
        self.draft_timer = self.set_timer(0.25, self.save_draft)

    def save_draft(self):
        if self.draft_timer is not None:
            self.draft_timer.stop()
            self.draft_timer = None
        draft = None
        if self.draft_slot is not None and not self.find_preview:
            slot = self.draft_key()
            self.stamp_draft()
            draft = self.current_draft() if self.is_mounted_input() else self.draft_snapshot
            if draft is not None and (saved_find.command(draft["text"]) is not None
                                      or (slot == self.draft_slot and draft == self.draft_snapshot and not self.returned_waiting)):
                draft = None
        if draft is None and not self.selection_writes:
            return
        db = self.entry_db
        settings = self.selection_writes.items()
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        db.execute("PRAGMA busy_timeout=0")
        try:
            if draft is None:
                saved = sessions.set_settings(db, settings)
            else:
                value = json.dumps(textsafe.stored(redact.deep(draft))) if any(draft.values()) else None
                # A new chat gets its id on the first send. Leave another window's folder draft alone.
                previous = (self.draft_slot, self.draft_value) if slot != self.draft_slot and self.draft_value else None
                saved = sessions.write_draft(db, slot, value, previous, settings=settings,
                                             returned=self.returned_waiting,
                                             original=json.dumps(draft) if self.exact_draft or self.returned_waiting else None)
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")
        if saved:
            self.selection_writes.clear()
            if draft is not None:
                self.exact_draft = bool(value and (self.exact_draft or self.returned_waiting))
                self.returned_waiting.clear()
                self.draft_slot, self.draft_value, self.draft_snapshot = slot, value, draft
        elif not (self.leaving or self._closing or self._closed):
            self.save_draft_later()

    def restore_unsent(self, text, item, target=None):
        if target and (key := self.target_entry(target)) is not None:
            self.select(key, remember=False)
        self.composer.position = None
        self.composer.set_value(text)
        if item is not None:
            self.set_attachment(item)

    def return_to_input(self, text):
        if self.input_free_for_return():
            self.restore_unsent(text, None)
            self.save_draft()
            return "back in the input"
        self.composer.remember(text)
        self.ws.remember(text)
        return "in the input history (press Up)"

    def give_back(self, prompt, agent=None, *, stop_notice=None):
        """Put an unsent message in the shared input or park it until Up."""
        if isinstance(prompt, (review.Request, review.Revision, wake.Message)) or self.leaving and getattr(prompt, "waiting_id", None):
            return
        agent = agent or self.current
        pane = self.panes.get(agent)
        if pane is not None and pane.closing is not None:
            pane.closing.append(prompt)              # /close puts it back with the others
            return
        if isinstance(prompt, (catchup.Send, fresh.Send)):
            where = self.return_to_input(prompt.typed)
            self.save_returned([prompt])
            self.run_worker(self.note(f"Nothing was sent and your message is {where}.", local=True))
            return
        if waiting_id := getattr(prompt, "waiting_id", None):
            self.returned_waiting.add(waiting_id)
        quote = isinstance(prompt, saved_find.Quote)
        item = getattr(prompt, "item", None)
        prompt = getattr(prompt, "typed", getattr(prompt, "shown", prompt))
        if not prompt and item is None:
            return
        if self.input_free_for_return():
            if quote and agent in self.panes:
                self.select(agent)
            self.restore_unsent(prompt, item)
            if quote or waiting_id:
                self.save_draft()
            if stop_notice is not None:
                self.run_worker(self.note(f"{stop_notice} Your message is back in the input."))
                return
            if agent == self.current:
                return
            where = "it is back in the input"
        else:
            if stop_notice is None:
                self.unsent.append((prompt, item))
            else:
                self.unsent.appendleft((prompt, item))
            self.save_draft_later()
            where = "press Up on an empty input to get it back"
        self.run_worker(self.note(f"your message to {self.entry_name(agent)} was not sent; {where}"))

    async def after_turn(self, clean_end, pane):
        """After a clean reply each free agent starts its oldest waiting message by itself;
        after one that did not end cleanly only THAT agent's queue waits (Enter sends the next,
        Esc takes them back); the other agent goes on."""
        self.build_update.check_soon()
        await self.auto_after(pane, clean_end)
        waiting = [text for agent, text in self.queue if agent == pane.key]
        heard = pane.key in self.stop_and_hear           # stopped with alt+x: its next message goes now
        self.stop_and_hear = self.stop_and_hear - {pane.key}
        if waiting and not clean_end and not pane.needs and not heard:
            # (A message that waits for the owner's OK was never sent: nothing to pause for.)
            pane.paused = True
            count = len(waiting)
            await self.note(f"{count} message{'s' if count != 1 else ''} for {self.entry_name(pane.key)} waiting "
                            f"{self.glyphs.dot} enter sends the next {self.glyphs.dot} esc takes them back")
        await self.send_next()

    def wake_name(self, request):
        key = self.target_entry(request["native_id"])
        return self.entry_name(key) if key is not None else agents.name(request["agent"])

    def wake_row(self, request, name):
        tag = ("wake", request["token"])
        self.wake_tags.add(tag)
        row = item_row(Line("", wake.pending_line(request, name), style=DIM, single=True, tight=True))
        row.data = tag
        return row

    def refresh_wake_rows(self):
        requests = wake.pending(self.entry_db, self.thread.id)
        stale = self.wake_tags - {("wake", request["token"]) for request in requests}
        if stale:
            self.drop_tagged_rows(*stale)
            self.wake_tags.difference_update(stale)
        return requests

    def cancel_waiting_wake(self):
        if request := wake.cancel_due(self.entry_db, self.thread.id):
            self.refresh_wake_rows()
            self.run_worker(self.note(f"Wake for {self.wake_name(request)} canceled."))
            return True
        return False

    def wake_input_free(self, conversation):
        return (not (self.leaving or self._closing or self._closed or self.find_preview or self.editing
                     or self.job_run is not None or self.input_action_done is not None)
                and self.thread.id == conversation and self.input_free_for_return()
                and not any(p.job_turn or isinstance(p.turn_prompt, (review.Request, review.Revision))
                            for p in self.replying_panes))

    def next_wake(self):
        if self.wake_polling or self.leaving or self.find_preview or not self.thread.id:
            return
        self.waiting.show_chat(self.thread.id, self.wake_opened)
        self.wake_polling = True
        self.run_worker(self.deliver_wakes(self.thread.id, self.wake_opened), group="wakes")

    async def deliver_wakes(self, conversation, opened):
        try:
            first = self.wake_checked != opened
            self.wake_checked = opened
            messages = await asyncio.to_thread(wake.scan, wake.database_path(self.entry_db), conversation, opened,
                                               first=first)
            if self.thread.id != conversation or self.wake_opened != opened or self.leaving:
                return
            if self.wake_tags:
                self.refresh_wake_rows()
            for message in messages:
                key = self.target_entry(message.native_id)
                if (key is None or not self.wake_input_free(conversation) or not self.free_for_next(key)
                        or any(entry == key for entry, _ in self.queue)):
                    continue
                message.can_send = lambda: self.wake_input_free(conversation)
                await self.start_turn(message, key)
        finally:
            self.wake_polling = False

    async def send_next(self):
        """Every free agent (not replying, not paused, its own window not open) starts its
        oldest waiting message; the others keep their place in the line."""
        # One at a time: two runs at once (a reply ending while a message is queued) must never
        # both take the same entry's next message across the await below.
        if self.leaving:
            return
        lock = self.__dict__.setdefault("send_lock", asyncio.Lock())
        async with lock:
            for key, pane in list(self.panes.items()):
                if not self.free_for_next(key):
                    continue
                if not any(agent == key for agent, _ in self.queue):
                    continue
                if await self.check_needs(key):
                    continue                         # still needs the owner: it keeps waiting
                # Looked up again after the await: the line may have changed meanwhile.
                index = next((i for i, (agent, _) in enumerate(self.queue) if agent == key), None)
                if index is None or not self.free_for_next(key):
                    continue
                if getattr(self.queue[index][1], "waiting_id", None) in self.recovered:
                    continue
                agent, text = self.queue.pop(index)
                self.show_queue()
                await self.start_turn(text, agent)

    def free_for_next(self, key):
        pane = self.panes.get(key)
        return pane is not None and not (pane.replying or pane.ws.busy or pane.paused or key in self.windows
                                         or pane.needs or pane.closing is not None)

    async def drop_running_line(self, pane):
        line, pane.running_line = pane.running_line, None
        if line is not None and line.is_attached:
            await pane.block.discard(line)

    async def turn_footer(self, exit_event, done, partial=False, pane=None, model="", context=None):
        pane = pane or self.pane
        agent = pane.ws.turn_agent or pane.ws.agent
        shown = pane.ws.status(agent)
        account = dict(shown.account or {})
        if shown.folder_login:
            account["billed"] = True        # an approved folder's own key: its cost is real
        dropped = partial and exit_event.interrupted and agents.get(agent).keeps_partial_reply is False
        line = turn_end(self.glyphs, agents.name(agent), exit_event.seconds, exit_event.tools,
                        exit_event.interrupted, done, show_cost=account.get("billed") is True,
                        partial_dropped=dropped, agent=agent, model=model, context=context,
                        failed=exit_event.code not in (0, None),
                        compaction_point=history.compaction_point(pane.ws.db, agent, pane.turn_reported_model))
        if line is not None:
            await self.add(line, in_turn=pane)

    # -- terminal mode ---------------------------------------------------------
    @property
    def terminal_folder(self):
        """Where the next terminal command runs: the conversation's folder until `cd` moves it."""
        return self.terminal_cwd or self.ws.run_folder()

    def set_terminal_mode(self, on):
        self.terminal_mode = bool(on)
        self.update_placeholder()
        self.refresh_status()

    # -- copying ---------------------------------------------------------------
    COPIED_SECONDS = 1.5

    def selected_text(self):
        """What the mouse selection copies: plain text, line breaks kept, no padding."""
        from ui.clipboard import plain_selection
        raw = self.screen.get_selected_text()
        return plain_selection(raw) if raw else ""

    async def on_text_selected(self, event):
        """Mouse released after a drag: the selection goes to the clipboard at once (the first of
        wl-copy / xclip / xsel / pbcopy, and OSC 52 as well); "copied" shows for a moment."""
        complete = True
        try:
            if isinstance(self.screen, TranscriptScreen):
                complete = await self.screen.complete_selection()
            text = self.selected_text()
        finally:
            if isinstance(self.screen, TranscriptScreen):
                self.screen.finish_selection_copy()
        if not text.strip() and complete:
            return
        if text.strip():
            from ui import clipboard
            self.copy_to_clipboard(text)                   # OSC 52 (and Textual's own copy)
            self.run_worker(functools.partial(clipboard.copy, text), thread=True, group="clipboard")
        count = len(text.splitlines())
        self.copy_status = "copied" if complete else f"copied only {count} {'row' if count == 1 else 'rows'}"
        self.copied_at = time.monotonic()
        self.refresh_status()
        self.set_timer(self.COPIED_SECONDS + 0.05, self.refresh_status)

    def on_unmount(self):
        try:
            if self.build_update is not None:
                self.build_update.close()
            self.cancel_structure()
            self.cancel_find()
            if self.ask is not None and self.ask.review_lock is not None:
                self.ask.review_lock.close()
            self.job_stop_now()                          # a task's try is cut off, not left running
            self.stop_terminal()                         # also when XFRAME ends some other way
            self.stop_voice()
            self.close_windows_now()                     # and every window it opened
            self.save_draft()
        finally:
            self.waiting.close()

    # -- "needs you": the agent cannot go on without the owner -------------------------
    async def provider_blocked(self, pane):
        from agents.profiles import is_profile_id, launch_reason
        if not is_profile_id(pane.agent):
            return False
        reason = launch_reason(pane.ws.db, pane.agent)
        if not reason:
            return False
        line = f"{pane.ws.name}: {reason}"
        if not (isinstance(self.last_item, Line) and self.last_item.text.plain == line):
            await self.note(line)
        return True

    def window_key_name(self, agent):
        g = self.glyphs
        left = agent == tab_order()[0]
        return f"Tab+{'←' if g.fancy else 'Left'}" if left else f"Tab+{'→' if g.fancy else 'Right'}"

    async def check_needs(self, key):
        """Whether this entry's agent needs the owner before a message can go out: not logged
        in, it cannot start, or its own terminal would ask about this folder. Marks it and says
        so (one line) when it does."""
        pane = self.panes.get(key)
        if pane is None:
            return False
        status = pane.ws.status(pane.agent)
        need = {"not logged in": "login", "cannot start": "start"}.get(status.state)
        if need is None and status.installed:
            try:
                # Quick, or left to the check right before the agent starts (in the turn's own
                # worker): the screen never waits long for it.
                trusted = await asyncio.wait_for(pane.ws.trusted_by_agent(), timeout=0.3)
                need = None if trusted else "trust"
            except Exception:                   # slow or unreadable records: the late check decides
                need = None
        if need:
            await self.mark_needs(key, need, status.reason)
        elif pane.needs:
            pane.needs = None                    # answered (in its window or elsewhere): it goes on
            self.show_queue()
            self.refresh_agents_line()
        return bool(need)

    async def mark_needs(self, key, need, reason=""):
        pane = self.panes.get(key)
        if pane is None:
            return
        first = pane.needs is None
        pane.needs = need
        if self.auto is not None and key in self.auto["keys"]:
            self.stop_auto(f"{self.entry_name(key)} needs you")
        self.show_queue()
        self.refresh_agents_line()
        if not first:
            return                                 # said once until the window was visited
        name = agents.name(pane.agent)
        keys = self.window_key_name(pane.agent)
        if need == "trust":
            from agents.profiles import Provider
            adapter = pane.ws.adapter
            if isinstance(adapter, Provider) and adapter.live_enabled:
                runtime = agents.name(adapter.runtime)
                line = f"{name} needs folder approval. Open {runtime} for this folder and approve it there."
            else:
                line = f"{name} needs your OK for this folder. Press {keys} to open its window and answer it there."
        elif need == "login":
            line = f"{name} needs you to log in. Press {keys} to open its window."
        else:
            why = f" ({one_line(reason, 120)})" if reason else ""
            line = f"{name} cannot start{why}. Press {keys} to open its window and see what it needs."
        await self.add(warn_line(self.glyphs, line))

    # -- /close: the selected entry leaves the line -----------------------------------
    CLOSE_AGAIN_SECONDS = 10

    async def close_entry(self, key=None, why=None):
        """/close: the selected entry's unsent messages come back, its own window closes,
        it leaves the agents line; what it said stays in the
        chat and its session stays saved. While its reply runs, the first /close only says so;
        a second one within 10 s stops it first. key/why: xframe closes that entry itself (a team
        job's supervisor when the job is done); why goes in the one line that says so."""
        was_current = key is None or key == self.current
        key = self.current if key is None else key
        pane = self.panes[key]
        name = self.entry_name(key)
        if len(self.panes) <= 1:
            await self.note("This is the only one. /new starts a fresh chat.")
            return
        waiting = [text for agent, text in self.queue if agent == key]
        if pane.replying or pane.ws.busy:
            armed = getattr(self, "close_armed", {})
            self.close_armed = armed
            if time.monotonic() - armed.get(key, 0.0) > self.CLOSE_AGAIN_SECONDS:
                armed[key] = time.monotonic()
                also = (f" Its {len(waiting)} waiting message{'s come' if len(waiting) != 1 else ' comes'} back."
                        if waiting else "")
                await self.note(f"{name} is still working. /close again to stop it and close.{also}")
                return
            armed.pop(key, None)
        # From here on nothing of it is sent or paused, and nothing it says goes elsewhere.
        if was_current:
            self.cancel_structure()
        if self.auto is not None and key in self.auto["keys"]:
            self.stop_auto("one of the two was closed")
        pane.closing = []
        self.queue = [(agent, text) for agent, text in self.queue if agent != key]
        pane.paused = False
        self.show_queue()
        if pane.replying or pane.ws.busy:
            pane.ws.interrupt()
            deadline = time.monotonic() + 5
            while (pane.replying or pane.ws.busy) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.1)                 # the stopped reply's last steps
        window = ""
        if key in self.windows:
            await self.close_window(key)
            window = " (its window too)"
        # The stopped send comes back first. Unread steers go back to the queue
        # during the stop, before the messages that were already waiting.
        back = pane.closing + [text for agent, text in self.queue if agent == key] + waiting
        self.queue = [(agent, text) for agent, text in self.queue if agent != key]
        self.show_queue()
        self.unfold_entry(key)
        if pane.ws.session:
            sessions.set_setting(pane.ws.db, f"closed:{pane.ws.session}", "1")   # not an entry again
        elif self.thread.id:
            sessions.set_setting(pane.ws.db, f"closed-unused:{self.thread.id}:{pane.agent}", "1")
            pane.ws.discard_entry_choice()
        # Its bands keep the name it had ("→ Claude Code custom-1"), never its key.
        self.closed_names[key] = name
        if pane.band_label is not None:
            pane.band_label.closed_name = name
        # Next: another entry of the same agent, else the first entry on the line.
        others = [k for k in self.panes if k != key]
        same = [k for k in others if self.panes[k].agent == pane.agent]
        target = (same[0] if same else others[0]) if was_current else self.current
        del self.panes[key]
        if self.previous_entry == key or was_current:
            self.previous_entry = None
        self.order = [k for k in self.order if k != key]
        self.reorder()
        self.current = target
        if was_current:
            self.draft_recipient = self.entry_target()
            self.save_draft_later()
        self.drop_unused(keep=target)
        if why is None:
            self.remember_entries()
        self.select_refresh()
        for prompt in back:
            self.give_back(prompt, key)
        self.save_returned(back)
        if why and not back:
            await self.note(f"{name} closed here{window}: {why}. Its chat is kept (/sessions).")
        else:
            await self.note(f"{name} closed here{window}. Its chat is kept (/sessions). "
                            f"Next message goes to {self.entry_name(self.current)}.")

    def unfold_entry(self, key):
        """A closed entry's exchanges stay in the chat as they are, in full."""
        for ex in self.unread_exchanges.pop(key, ()):
            self.open_exchange(ex, move=False)
        for ex in [e for e in self.exchanges if e.agent == key]:
            self.drop_fold(ex)
            for widget in ex.parts():
                widget.display = True
            self.archive_exchange(ex)
        self.exchange_agents.discard(key)

    def select_refresh(self):
        """After the selection changed without select(): the same refreshes."""
        self.remember_target()
        self.update_attachment_target()
        self.transcript.refresh_band_labels()
        self.refold()
        self.update_placeholder()
        self.refresh_status()

    def reorder(self):
        """The line's order: each agent's first remaining entry in its usual place (Codex, then
        Claude Code: Tab+Left and Tab+Right never flip), then the others as they were."""
        keys = list(self.panes)
        firsts = [next(k for k in keys if self.panes[k].agent == agent)
                  for agent in tab_order() if any(self.panes[k].agent == agent for k in keys)]
        self.panes = {k: self.panes[k] for k in firsts + [k for k in keys if k not in firsts]}

    def bring_back(self, agent):
        """An agent whose entries were all closed comes back with a fresh first entry (a new
        session) in its usual place on the line."""
        if self.entries_of(agent) or agent not in agents.ids():
            return self.latest_entry(agent)
        self.make_pane(agent, agent)
        self.reorder()
        self.remember_entries()
        return agent

    # -- Ctrl+R: another agent's reply with the next message -----------------------
    RELAY_LIMIT = 20

    def relay_replies(self):
        conversation = getattr(getattr(self, "thread", None), "id", None)
        return (history.finished_replies(self.ws.db, conversation, self.RELAY_LIMIT, chat_only=True)
                if conversation else [])

    def relay_partners(self, replies, *, current=None):
        """Other open entries with a chat reply, including one still answering."""
        conversation = self.thread.id
        finished = {reply["session"] for reply in replies}
        current = self.current if current is None else current
        return [key for key, pane in self.panes.items() if key != current and (
            (pane.replying and not pane.job_turn) or pane.ws.session in finished
            or (conversation and pane.ws.session and history.has_chat_reply(
                self.ws.db, conversation, pane.ws.session)))]

    def relay_partner(self, candidates):
        if self.previous_entry in candidates:
            return self.previous_entry
        if len(candidates) <= 1:
            return candidates[0] if candidates else None
        sessions_to_keys = {self.panes[key].ws.session: key for key in candidates if self.panes[key].ws.session}
        return sessions_to_keys.get(history.last_owner_recipient(self.ws.db, tuple(sessions_to_keys)))

    def relay_candidates(self):
        """The partner's replies first, then the rest. Each group is newest first."""
        replies = self.relay_replies()
        partner = self.relay_partner(self.relay_partners(replies))
        other = [reply for reply in replies if reply["session"] != self.ws.session]
        if partner is not None:
            session = self.panes[partner].ws.session
            other.sort(key=lambda reply: reply["session"] != session)
        return other

    def review_partner_for(self, writer, *, offer=False):
        agent = self.agent_of(writer)
        available = [key for key, pane in self.panes.items()
                     if pane.agent != agent and review.available(pane.ws, pane.agent)]
        if available:
            other = review.reviewer_for(agent, [self.agent_of(key) for key in available])
            return next(key for key in available if self.agent_of(key) == other)
        # A key press on an explicit offer may open a fresh entry. Manual /review
        # keeps its existing rule that a closed entry stays closed.
        others = [key for key in agents.ids() if key != agent and review.available(self.ws, key)]
        if others:
            return review.reviewer_for(agent, others) if offer else None
        return writer  # the key press creates a fresh independent session

    def review_offer_row(self, writer, root, revised):
        target = self.review_partner_for(writer, offer=True)
        if target is not None:
            text = review.offer_text(self.agent_of(writer), self.agent_of(target), revised)
            return review_hint(text, ("review-offer", root))

    async def mark_review_closed(self, source, result):
        self.thread.shown_reviews[source] = review.KeyRow(source, result).version
        for block in self.transcript.rows.entries:
            if block.nested is None:
                continue
            for row in block.nested.entries:
                if row.data == ("verdict", result["reviewer_turn"]):
                    row.make = functools.partial(ReviewLine, result)
                    row.invalid = block.invalid = True
                    if row.widget is not None:
                        row.widget.result = result
                        await row.widget.check_files()
        self.transcript.refresh(layout=True)

    def refresh_review_count(self, *, show=False):
        transcript = self.transcript
        previous = next((row for row in transcript.rows.entries if row.data == "review-count"), None)
        if previous:
            transcript.remove_row(previous)
        if show or previous:
            if label := review.open_label(review.open_counts(self.ws.db, self.thread.id).get(self.thread.id)):
                transcript.append_rows([review_hint(label, "review-count")])

    def drop_tagged_rows(self, *tags):
        for block in list(self.transcript.rows.entries):
            if block.data in tags:
                self.transcript.remove_row(block)
                continue
            if block.nested is None:
                continue
            for row in list(block.nested.entries):
                if row.data in tags:
                    if block.widget is not None:
                        block.widget.remove_row(row)
                    else:
                        block.nested.entries.remove(row)
                    block.invalid = True
        self.transcript.refresh(layout=True)

    async def refresh_changed_review(self, row):
        if not self.running:
            conversation = self.thread.id
            await self.clear_transcript()
            await self.replay(conversation)
            self.refresh_review_count(show=True)
            self.show_open_questions()
            await self.note(review.ROW_CHANGED, tight=True)
            return
        if row.result:
            root = row.result.get("root", row.turn)
            self.drop_tagged_rows(("review-offer", root), ("review-step", root))
            if row.result.get("closed"):
                await self.mark_review_closed(row.turn, row.result)
            self.transcript.append_rows([review_row(row.result)])
            if step := review.next_step(row.result):
                self.transcript.append_rows([review_hint(step, ("review-step", root))])
        elif hint := self.review_offer_row(self.current, row.offer.get("root", row.turn), row.offer.get("revision")):
            self.transcript.append_rows([hint])
        self.thread.shown_reviews[row.turn] = row.version
        self.refresh_review_count()
        self.show_open_questions()
        await self.note(review.ROW_CHANGED, tight=True)

    def action_relay(self):
        """Ctrl+R: attach a finished reply; again: cycle to the next one, then detach."""
        self.finish_intro()
        self.end_switch_mode()
        if self.chooser.is_open and self.chooser.picker.kind == "find":
            self.attach_find_result()
            return
        if self.terminal_mode:
            self.run_worker(self.note("Ctrl+R attaches a reply to a message: /terminal goes back to messages."))
            return
        if (self.input_free_for_return() and self.ws.task is None and self.ws.session and not self.pane.replying
                and not review.job_active(self.ws.db, self.thread.id)):
            row = review.key_row(self.ws.db, self.thread.id, self.ws.session)
            if row and self.thread.shown_reviews.get(row.turn) != row.version:
                self.run_worker(self.refresh_changed_review(row))
                return
            if row and row.action is not None:
                partner = None if row.action else self.review_partner_for(self.current, offer=True)
                self.start_review(row.action, choice=partner, expected=row.turn, key_version=row.version)
                return
        found = self.relay_candidates()
        if not found:
            self.run_worker(self.note("No finished reply from another agent to attach yet."))
            return
        if self.attachment is None or self.attachment.get("quote"):
            self.set_attachment(found[0], now=True)
            return
        ids = [r["id"] for r in found]
        index = ids.index(self.attachment["id"]) if self.attachment["id"] in ids else -1
        self.set_attachment(found[index + 1] if index + 1 < len(found) else None, now=True)

    # -- Alt+R: replies pass between the two agents by themselves ------------------------
    auto = None                    # {"keys": (one entry, the other), "done": passes so far, "max": the limit}

    stop_and_hear = frozenset()    # entries stopped with alt+x: their waiting message goes at once

    def stop_target(self):
        """Alt+X only stops the selected entry's reply."""
        pane = self.pane
        return pane if pane.replying or pane.ws.busy else None

    def escape_target(self):
        """Esc can also stop the only running reply from another entry."""
        selected = self.stop_target()
        running = self.replying_panes
        return selected or (running[0] if len(running) == 1 else None)

    def stop_reply(self, pane):
        if pane.ws.owner_interrupt():
            pane.stopping = True
            if pane.running_line is not None:
                pane.running_line.refresh()
            if pane.exchange is not None and pane.exchange.fold is not None:
                pane.exchange.fold.refresh()
            if not pane.replying:              # a quiet supervisor turn uses the job's line
                self.job_lines_update()
                self.refresh_panel()
            self.refresh_status()

    def action_stop_and_hear(self):
        """Alt+X stops the selected entry's chat reply and sends its waiting message.
        Menus and questions keep their keys. Alt+T handles team supervisor turns."""
        self.finish_intro()
        self.end_switch_mode()
        if self.chooser.is_open or self.ask is not None:
            return
        target = self.stop_target()
        if target is not None and target.job_turn:
            self.run_worker(self.note("The supervisor is working for the team job; Alt+T has its stop rows."))
        elif target is not None:
            self.stop_and_hear = self.stop_and_hear | {target.key}
            self.stop_reply(target)
        elif self.job_run is not None and not self.replying_panes:
            self.job_stop_now(show_stopping=True)      # no reply anywhere: a task's try stops, as Esc stops it
        else:
            # Also with a task running while another entry replies: Alt+X never reaches past the
            # selected entry to stop something the owner is not looking at.
            self.run_worker(self.note(f"{self.entry_name(self.current)} has no running reply.", local=True))

    MID_SENT = "sent while it works · it reads it at its next step"
    SEND_NOW_CHAT_ONLY = "Alt+S works on a chat reply only."
    AUTO_SEND_ESC_WINDOW = 2.0

    async def resume_auto_send(self):
        for pane in self.panes.values():
            if pane.auto_send_started:
                await self.maybe_auto_send_now(pane)

    async def maybe_auto_send_now(self, pane):
        if (self.leaving or self.recovered or not (pane.replying or pane.ws.busy)
                or isinstance(pane.turn_prompt, fresh.Send) or pane.auto_send_refused
                or pane.auto_send_worker is not None or pane.manual_send_workers):
            return
        waiting = [text for key, text in self.queue if key == pane.key]
        menu_or_question = self.chooser.is_open or self.ask is not None or self.find_scan is not None
        if pane.job_turn or not pane.replying:     # a quiet supervisor turn uses the workspace directly
            if len(waiting) == 2 and not menu_or_question:
                pane.auto_send_refused = True
                await self.note(self.SEND_NOW_CHAT_ONLY)
            return
        if pane.turn_over or not waiting or not (pane.auto_send_started or len(waiting) >= 2):
            return
        pane.auto_send_started = True
        if not menu_or_question:
            pane.auto_send_worker = self.run_worker(self.send_waiting_now(pane))

    async def send_waiting_now(self, pane):
        """Use Alt+S for this entry's oldest messages, one at a time."""
        try:
            while not (self.leaving or pane.turn_over or pane.auto_send_refused or self.chooser.is_open or self.ask):
                index = next((i for i, (key, _) in enumerate(self.queue) if key == pane.key), None)
                if index is None:
                    break
                text = self.queue[index][1]
                # Catch-up, earlier turns, plans and Alt+R passes start their own turn.
                if isinstance(text, (catchup.Send, saved_find.Quote)) or getattr(text, "plan", None) is not None or (
                        self.auto is not None and text is self.auto.get("ball")):
                    break
                try:
                    self.save_waiting(pane.key, text, now=True)
                except (ProtocolError, sqlite3.Error) as exc:
                    pane.auto_send_refused = True
                    await self.note(f"Your message is still waiting. {exc}")
                    break
                self.queue.pop(index)
                if not any(key == pane.key for key, _ in self.queue):
                    pane.auto_send_esc_until = time.monotonic() + self.AUTO_SEND_ESC_WINDOW
                self.show_queue()
                if not await self.send_now(pane, text, automatic=True):
                    break
        finally:
            pane.auto_send_worker = None

    def send_now_target(self):
        """(pane, what Alt+S sends, its place in the line or None) for the selected entry's
        running chat reply; (pane, None, None) when nothing is there to send; None when no chat
        reply of the selected entry runs."""
        pane = self.panes.get(self.current)
        if pane is None or not (pane.replying or pane.ws.busy) or isinstance(pane.turn_prompt, fresh.Send):
            return None
        index = next((i for i, (a, t) in enumerate(self.queue) if a == pane.key
                      and getattr(t, "plan", None) is None), None)
        if index is not None:
            text = self.queue[index][1]
            return (pane, None, None) if isinstance(text, (catchup.Send, saved_find.Quote)) else (pane, text, index)
        text = self.composer.text
        return pane, (text if text.strip() else None), None

    def action_send_now(self):
        """alt+s: his message goes to the selected agent now, while its reply runs: the first
        that waits for it, else what is in the input. The agent keeps working and reads it at its
        next step. A menu or a question has his keys: nothing. Only a chat reply takes it."""
        self.finish_intro()
        self.end_switch_mode()
        if self.chooser.is_open or self.ask is not None or self.recovered:
            return
        found = self.send_now_target()
        if found is None or found[0].job_turn:
            if found is not None or self.job_run is not None:
                if found is not None:
                    pane = found[0]
                    if pane.auto_send_refused:
                        return
                    pane.auto_send_refused = True
                self.run_worker(self.note(self.SEND_NOW_CHAT_ONLY))
            return
        pane, text, index = found
        if (text is None or pane.auto_send_worker is not None or pane.manual_send_workers
                or (pane.replying and pane.turn_over)):
            return
        if index is None:
            if (self.attachment or {}).get("quote"):
                return
            text = self.attached_prompt(text, text)
        try:
            text = self.save_waiting(pane.key, text, now=True, clear=index is None)
        except (ProtocolError, sqlite3.Error) as exc:
            self.run_worker(self.note(f"Could not save your send-now message. {exc}"))
            return
        if index is not None:
            self.queue.pop(index)
            self.show_queue()
        else:
            self.composer.set_value("")
            if self.attachment is not None:
                self.set_attachment(None)
            self.save_draft()
        pane.manual_send_workers.add(self.run_worker(self.send_manually_now(pane, text)))

    async def send_manually_now(self, pane, text):
        try:
            sent = await self.send_now(pane, text)
        finally:
            pane.manual_send_workers.discard(get_current_worker())
        if sent:
            await self.maybe_auto_send_now(pane)
        else:
            pane.auto_send_refused = True  # the oldest goes after the reply, ahead of the rest

    async def send_now(self, pane, text, *, automatic=False):
        said = Text(one_line(redact.terminal(getattr(text, "shown", str(text))), 300))
        said.append(f"  {self.MID_SENT}", style=DIM)
        line = Line("›", said)
        entry = (str(text), text, line, automatic)
        pane.mid_sent.append(entry)      # the agent can echo the message before steer returns
        ok, _ = await pane.ws.steer(text)
        if not ok and entry in pane.mid_sent:
            pane.mid_sent.remove(entry)
            self.queue_first(pane.key, text)
            await self.send_now_refused(pane, automatic)
            return False
        # An early read updates the line before it is mounted. An unread message goes back
        # to the queue, and the line is dropped if it was already mounted.
        if entry in pane.mid_sent or line.text is not said:
            await self.add(line, in_turn=pane, mutable=entry in pane.mid_sent)
        return ok

    async def send_now_refused(self, pane, automatic):
        if automatic:
            if pane.auto_send_refused:
                return
            pane.auto_send_refused = True
        await self.note(f"{self.entry_name(pane.key)} could not take it mid-run; it goes after this reply.")

    def queue_first(self, key, *messages):
        """Back into the line, first of this entry's: it goes after the reply, as before."""
        index = next((i for i, (a, _) in enumerate(self.queue) if a == key), len(self.queue))
        self.queue[index:index] = [(key, text) for text in messages]
        self.waiting.reorder(self.thread.id, self.queue, unread=messages)
        self.show_queue()

    async def mid_message(self, pane, event):
        """The agent read a message sent mid-run (its line says so), or never did (back in the line)."""
        sent = getattr(pane, "mid_sent", [])
        found = next((entry for entry in sent if entry[0] == event.text), None)
        if found is None:
            return
        text, item, line, automatic = found
        pane.mid_sent.remove(found)
        if event.state == "read":
            said = Text(one_line(redact.terminal(getattr(item, "shown", text)), 300))
            said.append("  read", style=DIM)
            if event.awareness:
                said.append("\n  " + event.awareness, style=DIM)
            line.text = said
            if line.is_attached:
                try:
                    line.query_one(".main", Static).update(said)
                    if line.parent is pane.block:
                        pane.block.archive(line, item_row(line))
                except NoMatches:
                    pass
            return
        if line.is_attached:
            await line.remove()
        pane.auto_send_unread.append(item)
        await self.send_now_refused(pane, automatic)

    def action_open_waiting(self):
        """alt+t: the card (or plan) that waits for him, as /tasks does, without typing."""
        self.run_worker(self.open_waiting())

    def action_auto_relay(self):
        self.finish_intro()
        self.end_switch_mode()
        if self.auto is not None:
            self.stop_auto("you pressed alt+r again")
            return
        self.run_worker(self.start_auto())

    async def auto_command(self, argument):
        """/auto: how many passes Alt+R makes; /auto <1-50> sets it (saved)."""
        words = argument.strip()
        if words:
            if not words.isdigit() or not 1 <= int(words) <= 50:
                await self.note("/auto takes a number from 1 to 50: how many passes alt+r makes.")
                return
            sessions.set_setting(self.ws.db, "auto.passes", str(int(words)))
        await self.note(f"alt+r passes replies between the two agents at most {self.auto_limit()} times. "
                        f"/auto <1-50> changes it.")

    def auto_limit(self):
        try:
            return min(50, max(1, int(sessions.setting(self.ws.db, "auto.passes") or 6)))
        except ValueError:
            return 6

    async def start_auto(self, source=None):
        """The selected entry and the other one pass ONE ball: the newest finished chat reply of
        either that the other has not been given yet (by ctrl+r or an earlier pass) goes to the
        other; from then on only the answer to the pass goes on, up to auto.passes (6). Nothing
        unseen but one of them answering now: that reply is the first pass, when it ends."""
        target = self.current
        if self.auto is not None:
            return
        replies = self.relay_replies()
        candidates = self.relay_partners(replies)
        if source is not None and source not in candidates:
            return
        source = source or self.relay_partner(candidates)
        if source is None and candidates:
            choices = [Choice((target, key), [(self.entry_name(key), PLAIN)]) for key in candidates]
            self.open_chooser(Picker("relay-partner", f"pass replies between {self.entry_name(target)} and …",
                                     choices, keeps_input=True))
            return
        key_of = {p.ws.session: k for k, p in self.panes.items() if p.ws.session}
        if source is None:
            await self.note("Nothing to pass yet: no finished reply from another agent in this chat. Auto stays off.")
            return
        pair = {source: target, target: source}
        unseen = None
        retry = False
        for item in replies:
            receiver = pair.get(key_of.get(item["session"]))
            if receiver is None:
                continue
            pane = self.panes[receiver]
            outcome = history.relay_delivery(self.ws.db, pane.ws.session, item) if pane.ws.session else None
            in_flight = getattr(pane.turn_prompt, "item", None) if pane.replying else None
            if outcome == "completed" or (in_flight and in_flight["id"] == item["id"]):
                continue
            unseen = item, receiver
            retry = outcome is not None
            break
        running = next((k for k in (source, target) if self.panes[k].replying and not self.panes[k].job_turn), None)
        if unseen is None and running is None:
            await self.note("Nothing to pass yet: each of the two already has the other's newest reply. "
                            "Auto stays off.")
            return
        self.auto = {"keys": (source, target), "done": 0, "max": self.auto_limit(), "proposal": None, "ball": None}
        active = self.auto
        self.refresh_status()
        names = f"{self.entry_name(source)} and {self.entry_name(target)}"
        if unseen is None:
            # Its running reply (to your own message) is the ball: it goes on when it ends.
            self.auto["ball"] = self.panes[running].turn_prompt
            await self.note(f"Auto on: {names} pass their replies to each other until both agree they are done "
                            f"(safety limit {self.auto['max']} passes). The first pass is {self.entry_name(running)}'s "
                            f"reply that is running now, when it ends. esc stops it.")
            return
        if retry:
            item, receiver = unseen
            await self.note(f"Auto on: {self.entry_name(receiver)} gets {self.relay_name(item)}'s reply again "
                            "(its last turn did not finish)")
        else:
            await self.note(f"Auto on: {names} pass their replies to each other until both agree they are done "
                            f"(safety limit {self.auto['max']} passes). esc stops it.")
        if self.auto is active:
            await self.auto_pass(*unseen)

    AUTO_NOTE = ("(xframe auto: you are working on this with {other}. Question its work, push back, ask what is "
                 "missing. When you think nothing is left to do, end your reply with a line `[done?] <why>`. If {other} "
                 "proposed that and you agree, end with `[agreed] <why>`; if something is missing, say what instead.)")
    AUTO_TAG = re.compile(r"^\s*\[(done\?|agreed)\]\s*(.*)$", re.M)

    @classmethod
    def auto_tag(cls, text):
        """("done?" | "agreed", reason) from a reply's last tag line, or (None, "")."""
        found = cls.AUTO_TAG.findall(text or "")
        return (found[-1][0], one_line(found[-1][1], 200)) if found else (None, "")

    @classmethod
    def auto_shown(cls, text):
        """The tags in plain words on screen (the raw tag stays in the record for the other agent)."""
        return cls.AUTO_TAG.sub(lambda m: ("→ proposes to stop: " if m.group(1) == "done?" else "→ agrees to stop: ")
                                + m.group(2), text)

    async def auto_pass(self, item, target):
        """The ball: the one pass in flight (it waits in the line or is being answered)."""
        active = self.auto
        if active["done"] == 0:
            painted = asyncio.get_running_loop().create_future()
            self.call_after_refresh(lambda: painted.done() or painted.set_result(None))
            await painted
            if self.auto is not active:
                return
        other = self.relay_name(item)
        text = Outgoing(relay_prompt("", item) + "\n\n" + self.AUTO_NOTE.format(other=other), "", other, item)
        text.automatic = True
        self.auto["ball"] = text
        pane = self.panes[target]
        if pane.replying or pane.ws.busy or pane.paused or target in self.windows or pane.needs \
                or any(a == target for a, _ in self.queue):
            self.queue.append((target, text))        # after what is already waiting for it
            self.show_queue()
            await self.send_next()
        else:
            await self.start_turn(text, target)
        self.refresh_status()

    def stop_auto(self, why):
        if self.auto is None:
            return
        done, ball, self.auto = self.auto["done"], self.auto.get("ball"), None
        if any(text is ball for _, text in self.queue):    # a pass still waiting is dropped (never counted)
            self.queue = [(key, text) for key, text in self.queue if text is not ball]
            self.show_queue()
        self.refresh_status()
        self.run_worker(self.note(f"Auto stopped after {done} pass{'es' if done != 1 else ''}: {why}."))

    async def auto_after(self, pane, clean_end):
        auto = self.auto
        if auto is None or pane.key not in auto["keys"]:
            return
        if pane.job_turn or pane.turn_prompt is not auto.get("ball"):
            return          # only the answer to the pass goes on: never his own message's, ctrl+r's, a job's
        auto["ball"] = None
        if not clean_end:
            self.stop_auto(f"{self.entry_name(pane.key)}'s reply failed or was stopped")
            return
        other = auto["keys"][1] if pane.key == auto["keys"][0] else auto["keys"][0]
        if other not in self.panes:
            self.stop_auto("one of the two was closed")
            return
        conversation = getattr(self.thread, "id", None)
        item = next((r for r in history.finished_replies(self.ws.db, conversation, self.RELAY_LIMIT)
                     if r["session"] == pane.ws.session), None) if conversation else None
        if item is None:
            self.stop_auto("there was nothing to pass")
            return
        tag, reason = self.auto_tag(item["text"])
        proposal = auto.get("proposal")
        if tag == "agreed" and proposal and proposal[0] == other:
            # Both agree: the one who proposed, then the one who agreed, each with their reason.
            self.stop_auto(f"both agree they are done. {self.entry_name(other)}: {proposal[1] or 'no reason given'}. "
                           f"{self.entry_name(pane.key)}: {reason or 'no reason given'}")
            return
        auto["proposal"] = (pane.key, reason) if tag in ("done?", "agreed") else None   # an objection: go on
        if auto["done"] >= auto["max"]:
            self.stop_auto(f"the safety limit of {auto['max']} passes was hit (/auto changes it)")
            return
        await self.auto_pass(item, other)

    # -- /simple and ctrl+s ---------------------------------------------------------------
    def action_simple(self):
        self.finish_intro()
        self.run_worker(self.simple_command("off" if simple_on(self.ws.db) else "on"))

    SIMPLE_MAX = 2000              # characters of your own /simple line

    async def simple_command(self, argument):
        words = argument.strip()
        db = self.ws.db
        if words.lower() in ("on", "off"):
            sessions.set_setting(db, "simple", words.lower())
        elif words.lower() == "reset":
            sessions.set_setting(db, "simple.line", "")
            sessions.set_setting(db, "simple", "on")
        elif words:
            sessions.set_setting(db, "simple.line", one_line(words, self.SIMPLE_MAX))
            sessions.set_setting(db, "simple", "on")
        state = "on" if simple_on(db) else "off"
        if words:                                  # a change: only the state, in two words
            await self.add(Line("", Text(f"simple {state}", style=ACCENT if state == "on" else DIM)))
            self.refresh_status()
            return
        line = sessions.setting(db, "simple.line") or SIMPLE_LINE
        text = Text()
        text.append(f"simple {state}", style=ACCENT if state == "on" else DIM)
        text.append(" · " + ("xframe adds this line under every message it sends to an agent:" if state == "on"
                             else "nothing is added; when on, xframe adds this line:"), style=DIM)
        text.append(f"\n{line}", style=PLAIN if state == "on" else DIMMER)
        text.append("\nctrl+s on/off · /simple <your words> · /simple reset · never in an agent's own window",
                    style=DIMMER)
        await self.add(Line("", text))
        self.refresh_status()

    def relay_name(self, item):
        """Who wrote an attached reply: "Codex", or "Codex gpt-6.2-sol" when Codex has several
        entries here."""
        name = agents.name(item["agent"])
        if item.get("model") and len(self.entries_of(item["agent"])) > 1:
            return f"{name} {item['model']}"
        return name

    def move_attachment(self):
        """The receiver became the author of the attached reply: the next older reply of another
        agent instead, else the newest one; none: dropped, said quietly."""
        old = self.attachment
        found = self.relay_candidates()
        older = [r for r in found if (r["finished"] or 0) <= (old["finished"] or 0)]
        pick = older[0] if older else (found[0] if found else None)
        self.set_attachment(pick)
        if pick is None:
            self.run_worker(self.note(f"{self.relay_name(old)}'s reply is no longer attached: "
                                      "it would go back to its own author."))

    def set_attachment(self, item, *, now=False):
        """now: the owner's own key (Ctrl+R, Esc) attached or removed it. That is saved at once: a
        hard end in the typing delay must not bring back a reply he removed or lose one he attached."""
        if self.draft_slot is not None and item is not None and self.attachment is None and not self.composer.text:
            self.draft_recipient = self.entry_target()
        self.attachment = item
        if self.draft_slot is not None:
            self.save_draft() if now else self.save_draft_later()
        self.show_relay()

    def update_attachment_target(self):
        if self.attachment is not None:
            if not self.attachment.get("quote") and self.attachment["session"] == self.ws.session:
                self.move_attachment()
            else:
                self.show_relay()

    def show_relay(self):
        try:
            line = self.query_one("#relay", RelayLine)
        except NoMatches:
            return
        if self.editing is not None:
            key, _, stopped = self.editing
            detail = (" · its reply was stopped · enter sends the new text · esc keeps the old message"
                      if stopped else " · enter sends the new text · esc keeps the old one")
            line.update(Text(f"  editing your last message to {self.entry_name(key)}{detail}",
                             style=DIM, no_wrap=True, overflow="ellipsis"))
            line.display = True
            self.refresh_status()
            return
        item = self.attachment
        if item is None:
            line.display = False
            self.refresh_status()
            return
        from ui.theme import meta_style
        g = self.glyphs
        if item.get("quote"):
            title = saved_find.quote_label(item, short=True)
            text = f"  earlier turn · {title} · {saved_find.quote_size(item)}"
            line.update(Text(text, style=meta_style("yellow"), no_wrap=True, overflow="ellipsis"))
            line.display = True
            self.refresh_status()
            return
        source = next((key for key, pane in self.panes.items() if pane.ws.session == item["session"]), None)
        name = self.entry_name(source) if source is not None else self.relay_name(item)
        newest = next((r for r in self.relay_replies() if r["session"] == item["session"]), None)
        which = f"{name}'s last reply" if newest is None or newest["id"] == item["id"] else f"An older reply of {name}"
        count = len(item["text"].splitlines())
        size = f" ({count} line{'s' if count != 1 else ''})"
        arrow = '→' if g.fancy else '->'
        head = f"  {'↪' if g.fancy else '->'} {which} is attached {arrow} {self.entry_name(self.input_target)}  "
        room = max(8, (self.size.width or 100) - len(head) - len(size) - 4)
        words = " ".join(clean(plain_words(item["text"])).split())
        if len(words) > room:
            words = words[:room - 1].rstrip() + g.ellipsis
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(head, style=meta_style("yellow"))
        text.append(f'"{words}"', style=DIM)
        text.append(size, style=DIM)
        text.append(f"\n    ctrl+r again: an older reply or another agent's {g.dot} esc: drop it", style=DIMMER)
        line.update(text)
        line.display = True
        self.refresh_status()

    # -- voice ------------------------------------------------------------------
    def voice_on(self):
        return sessions.setting(self.ws.db, "voice") != "off" and not os.environ.get("XFRAME_NO_VOICE")

    def start_voice(self):
        """The hidden Claude Code session for voice, in the background once the agents are
        checked: only with Claude Code installed and logged in, not over SSH, voice on."""
        import voice
        if (self.voice is not None or self.voice_failed_said or not self.voice_on() or not voice.wanted()
                or "claude" not in agents.ids()):
            return
        status = self.ws.status("claude")
        if status.state in ("not installed", "not logged in", "cannot start", "checking") or not status.installed:
            return
        program = voice.find_program()
        if not program:
            return
        self.voice = voice.Hidden(program, voice.settings_file(sessions.state_dir()),
                                  on_change=self.voice_changed)
        self.run_worker(self._start_voice(self.voice), group="voice")

    async def _start_voice(self, hidden):
        import voice
        if await hidden.start(voice.READY_SECONDS):
            if hidden is self.voice:
                self.dictation = voice.Dictation(hidden, self.composer, self.set_voice_chip,
                                                 on_stale=self.voice_stale)
            return
        if hidden is self.voice:
            self.voice = self.dictation = None
            if not self.voice_failed_said and not (self._closing or self._closed):
                self.voice_failed_said = True
                await self.note("Voice is off: Claude Code did not get ready. /voice turns it on again.")

    def voice_changed(self):
        if self.dictation is not None:
            self.dictation.screen_changed()
            if self.voice_chip == "listening":
                self.refresh_agents_line()             # its level meter

    def voice_space(self):
        """A Space in the input with voice on. True when it is part of a hold (not typed)."""
        hidden = self.voice
        if hidden is not None and not hidden.alive():
            # It died: start it again once, at this press; this Space is an ordinary space.
            self.dictation = None
            self.voice = None
            hidden.stop()
            if not self.voice_restarted:
                self.voice_restarted = True
                self.start_voice()
            return False
        return self.dictation.space()

    STALE_RESTART_GAP = 60       # a stale hidden session is restarted at most once a minute
    STALE_KEEP = 5               # voice-stale-*.txt files kept

    def voice_stale(self, lines):
        """A confirmed hold the hidden session did not react to (it went stale after hours open).
        Called from the voice timer: handled on the app's own message queue, so the screen
        is drawn as after a key. The rest of this hold's Spaces are not typed."""
        self.swallow_spaces_at = time.monotonic()
        self.call_later(self.handle_voice_stale, lines)

    async def handle_voice_stale(self, lines):
        """Keep the hidden screen for a look later, restart it (at most once a minute), say so."""
        now = time.monotonic()
        try:
            folder = sessions.state_dir()
            private_files.directory(folder)
            path = folder / f"voice-stale-{time.strftime('%Y%m%d-%H%M%S')}.txt"
            private_files.write_text(path, redact.terminal("\n".join(lines)) + "\n")
            for old in sorted(folder.glob("voice-stale-*.txt"))[:-self.STALE_KEEP]:
                old.unlink()
        except OSError:
            pass                                   # the record is extra; the restart is what matters
        if now - getattr(self, "voice_stale_at", -1e9) < self.STALE_RESTART_GAP:
            await self.note("Voice is not answering, and it was restarted less than a minute ago. Try again in "
                            "a minute, or /voice off and /voice on.")
            self.voice_note_in_sight()
            return
        self.voice_stale_at = now
        self.stop_voice()
        self.start_voice()
        await self.note("Voice had gone stale and was restarted. Hold Space again.")
        self.voice_note_in_sight()

    def voice_note_in_sight(self):
        """The chat is shown to its end (a line said with no key pressed)."""
        self.call_after_refresh(self.action_to_bottom)

    def set_voice_chip(self, text):
        if text == "listening":
            self.voice_since = time.monotonic()
        self.voice_chip = text
        self.update_placeholder()
        self.refresh_agents_line()

    def stop_voice(self):
        hidden, self.voice = self.voice, None
        if self.dictation is not None:
            self.dictation.cancel()
        self.dictation = None
        self.voice_chip = ""
        if hidden is not None:
            hidden.stop()

    async def toggle_voice(self, argument=""):
        wanted = argument.strip().lower()
        if wanted not in ("", "on", "off"):
            await self.note("/voice turns voice on or off: /voice on, /voice off, or /voice alone to switch.")
            return
        on = wanted == "on" or (wanted != "off" and not self.voice_on())
        sessions.set_setting(self.ws.db, "voice", "on" if on else "off")
        if on:
            self.voice_failed_said = False
            self.start_voice()
            await self.note("Voice is on: hold Space to talk.")
        else:
            self.stop_voice()
            self.refresh_agents_line()
            await self.note("Voice is off.")

    async def run_command(self, line):
        """Terminal mode: run one shell command in the terminal folder and show it in the chat.
        No agent sees it. `cd` is handled here (it moves the folder for the next commands)."""
        from ui import terminal
        line = line.strip()
        if not line:
            return
        if self.terminal_run is not None:
            if not self.composer.text.strip():
                self.composer.set_value(line)            # kept for when it ends
            await self.note("A command is running: esc stops it.")
            return
        moved = terminal.change_folder(line, self.terminal_folder, self.terminal_previous)
        if moved is not None:
            folder, previous, error = moved
            if error:
                await self.add(error_line(self.glyphs, error))
            else:
                self.terminal_cwd, self.terminal_previous = folder, previous
            self.refresh_status()
            return
        self.action_to_bottom()
        band = UserMessage(line, self.glyphs, terminal=True)
        output = terminal.CommandOutput(self.glyphs)
        await self.add(band)
        await self.add(output)
        run = terminal.Run(line, self.terminal_folder, output)
        self.terminal_run = run
        self.refresh_status()
        self.command_worker(run)

    @work(group="terminal")
    async def command_worker(self, run):
        ticker = self.set_interval(1.0, run.output.tick)
        try:
            state, code = await run.go()
        finally:
            ticker.stop()
            if self.terminal_run is run:
                self.terminal_run = None
        seconds = time.time() - run.started
        run.output.show_end(state, seconds, code)
        run.output.stored_end = (state, seconds, code)
        self.transcript.archive(run.output, item_row(run.output))
        if self.thread.id is None:
            import uuid
            self.thread.id = str(uuid.uuid4())       # a chat with only commands so far: its id now
        error = sessions.store_terminal_run(self.ws.db, self.thread.id, run.started, time.time(), run.cwd,
                                            run.command, run.output.output_text(), state, code)
        if error:
            await self.add(warn_line(self.glyphs, f"Could not save to history: {one_line(error, 120)}"))
        self.transcript.call_after_refresh(self.transcript.follow)
        self.refresh_status()

    def stored_terminal_widgets(self, row):
        """A terminal command of a reopened chat, as it was shown."""
        from ui import terminal
        band = UserMessage(row["command"], self.glyphs, terminal=True)
        output = terminal.CommandOutput(self.glyphs, row["output"],
                                        end=(row["state"], row["finished"] - row["started"], row["code"]))
        return [band, output]

    # -- native handoff -------------------------------------------------------
    WINDOW_START_SECONDS = 30

    @work(group="window")
    async def open_window(self, key):
        """Tab+Left/Right: the agent's own program in a new terminal window, on this
        conversation's session of it (a new one if it has none yet). This window stays usable;
        the program runs under `cli.py native-run`, which holds the session's lock while it
        runs, and this window watches that lock. Messages for that agent wait meanwhile."""
        import json
        import secrets
        import sys
        import terminals
        if await self.provider_blocked(self.panes[key]):
            return
        name = agents.name(self.agent_of(key))
        shown = self.next_model(key)[0].partition(" · ")[0]     # the model that window starts with
        if shown:
            shown = agents.get(self.agent_of(key)).model_label(shown)
        if key in self.windows:
            said = f"{name} is already open in its own window."
            if not (isinstance(self.last_item, Line) and self.last_item.text.plain == said):
                await self.note(said)                     # once in a row, never stacked
            return
        pane = self.panes[key]
        ws = pane.ws
        if pane.replying or ws.busy:
            await self.note(f"A reply from {name} is running. Stop it before opening its window.", local=True)
            return
        try:
            argv, cwd, lock = await ws.prepare_native()     # the same refusals and trust gate first
            self.panes[key].pending = False                  # its own window makes the entry real
            self.panes[key].last_used = time.monotonic()
        except (ProtocolError, OSError) as exc:
            from workspace import NeedsTrust
            await self.add((warn_line if isinstance(exc, NeedsTrust) else error_line)(self.glyphs, str(exc)))
            return
        try:
            terminal = await asyncio.to_thread(terminals.detect)
        except terminals.NoTerminal as exc:
            ws.finish_native(lock, None, 0)              # nothing ran: a new, empty session is not kept
            await self.add(warn_line(self.glyphs, f"No terminal window could be opened: {exc}."))
            return
        for handle in lock.handles:               # the program's window takes the lock from here
            handle.close()
        lock.handles = []
        session = ws.session
        if key not in self.order:
            self.order.append(key)
        if session not in self.closing_transcript:
            self.closing_transcript.append(session)
        folder = sessions.state_dir() / "windows"
        private_files.directory(folder)
        token = secrets.token_hex(8)
        status = folder / f"{token}.status"
        job = folder / f"{token}.job"
        database = ws.db.execute("PRAGMA database_list").fetchone()[2]
        with private_files.open_file(job, "x") as handle:  # holds the environment
            child_env = ws.adapter.process_env()
            json.dump({"argv": argv, "cwd": cwd, "env": dict(os.environ) if child_env is None else child_env,
                       "db": database, "session": session,
                       "name": name, "status": str(status)}, handle)
        self.windows[key] = {"session": session, "status": status, "started": time.monotonic(),
                             "ws": ws, "lock": lock, "job": job, "model": shown}
        self.show_queue()
        wrapper = [sys.executable, str(Path(__file__).resolve().parent.parent / "cli.py"), "native-run", str(job)]
        try:
            await asyncio.to_thread(terminals.launch, terminal[1], wrapper, cwd)
        except terminals.NoTerminal as exc:
            self.windows.pop(key, None)
            self.show_queue()
            job.unlink(missing_ok=True)
            ws.finish_native(lock, None, 0)
            await self.add(warn_line(self.glyphs, f"No terminal window could be opened: {exc}."))
            self.refresh_status()
            return
        code, reason = await self.watch_window(key)
        closed = list((self.windows.get(key) or {}).get("closed") or [])
        tail = (self.windows.get(key) or {}).get("error_tail", "")
        finished = self.finish_window(key, code)
        if finished is None or self.leaving or self._closing or self._closed:
            return                               # /close or leaving already finished the visit
        ran, grew, error = finished
        if reason:
            await self.add(warn_line(self.glyphs, f"{name}'s own window: {reason}"))
        else:
            await self.note(window_closed(name, shown, ran, grew))
            if tail:
                await self.add(warn_line(self.glyphs, tail), local=True)
        from agents.base import closed_line
        line = closed_line([str(n) for n in closed])          # what its keeper closed (agents/keeper.py)
        if line:
            await self.note(line[0].upper() + line[1:] + ".")
        if error:
            await self.add(warn_line(self.glyphs, f"Could not save to history: {one_line(error, 120)}"))
        self.refresh_status()
        agent = self.agent_of(key)
        from agents.profiles import Provider
        for other, pane in self.panes.items():
            adapter = pane.ws.adapter
            if (pane.needs == "trust" and isinstance(adapter, Provider)
                    and adapter.live_enabled and adapter.runtime == agent):
                await self.check_needs(other)
        waiting = [k for k, p in self.panes.items() if p.agent == agent and p.needs]
        if waiting:
            await self.ws.ensure_checked(agent, True)  # it may have logged in there: known before sending
            self.refresh_facts()
            for other in waiting:
                self.panes[other].needs = None         # asked again now: still needed -> said again
        self.check_agents([agent], again=True)       # it may have logged in or out there
        if self.queue:
            await self.send_next()

    def finish_window(self, key, code=None):
        """The visit in an entry's own window is over: record it (once) and forget the window.
        Returns (how long its program ran, whether a message was sent, history error),
        or None when already done."""
        window = self.windows.pop(key, None)
        if window is None:
            return None
        seconds = time.monotonic() - window["started"]
        ran = window.get("ran")                  # how long the program itself ran (its wrapper says)
        window["job"].unlink(missing_ok=True)
        window["status"].unlink(missing_ok=True)
        grew, error = window["ws"].finish_native(window["lock"], code, seconds, ran=ran, model=window["model"])
        try:
            self.show_queue()
        except NoMatches:
            pass
        return ran, grew, error

    @staticmethod
    def window_program(window):
        """(pid, process group) of the native-run wrapper in that window, or None."""
        import json
        try:
            pid = int(json.loads(window["status"].read_text()).get("pid"))
            group = os.getpgid(pid)
        except (OSError, ValueError, TypeError):
            return None
        return pid, group

    @staticmethod
    def signal_program(program, number):
        pid, group = program
        try:
            if group != os.getpgrp():        # never our own group
                os.killpg(group, number)
            else:
                os.kill(pid, number)
        except (ProcessLookupError, PermissionError):
            pass

    @staticmethod
    def program_alive(program):
        try:
            os.kill(program[0], 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    async def close_window(self, key):
        """End the program in an entry's own window: TERM to its wrapper's process group, KILL
        after 2 s; the terminal window goes with it, and the visit is recorded as finished."""
        window = self.windows.get(key)
        if window is None:
            return
        program = self.window_program(window)
        if program is not None:
            self.signal_program(program, signal.SIGTERM)
            deadline = time.monotonic() + 2
            while self.program_alive(program) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if self.program_alive(program):
                self.signal_program(program, signal.SIGKILL)
        self.finish_window(key)

    def close_windows_now(self):
        """Leaving: every window XFRAME opened is closed the same way (TERM, KILL after 2 s,
        all at once) and every visit recorded as finished."""
        programs = [(key, self.window_program(window)) for key, window in list(self.windows.items())]
        for _, program in programs:
            if program is not None:
                self.signal_program(program, signal.SIGTERM)
        deadline = time.monotonic() + 2
        while any(p is not None and self.program_alive(p) for _, p in programs) and time.monotonic() < deadline:
            time.sleep(0.05)
        for key, program in programs:
            if program is not None and self.program_alive(program):
                self.signal_program(program, signal.SIGKILL)
            try:
                self.finish_window(key)
            except Exception:                # leaving: one broken record must not keep others open
                pass

    async def watch_window(self, key):
        """Until the agent's own window is done: (exit code or None, a reason when it never ran)."""
        import json
        window = self.windows[key]
        seen_running = False
        while not (self.leaving or self._closing or self._closed):
            try:
                state = json.loads(window["status"].read_text())
            except (OSError, ValueError):
                state = {}
            if state.get("state") == "failed":
                return None, f"it did not start ({one_line(state.get('reason', ''), 160)})"
            if state.get("state") == "done":
                window["ran"] = state.get("seconds")
                window["closed"] = state.get("closed") or []
                window["error_tail"] = state.get("error_tail") or ""
                return state.get("code"), ""
            if state.get("state") == "ended":         # the program ended; its window shows why
                window["ran"] = state.get("seconds")
            if state.get("state") in ("running", "ended"):
                seen_running = True
                if not sessions.is_locked(window["session"]):
                    return None, ""                  # the window was closed with the program in it
            elif not seen_running and time.monotonic() - window["started"] > self.WINDOW_START_SECONDS:
                return None, (f"no window started within {self.WINDOW_START_SECONDS} s; set XFRAME_TERMINAL, "
                              f"for example XFRAME_TERMINAL='tilix -e {{command}}'")
            await asyncio.sleep(0.4)
        return None, ""

    def action_native(self, key=None):
        """ctrl+t, /native: the selected agent's own program in its own window, as Tab+Left/Right
        do; this window stays usable."""
        self.finish_intro()
        self.end_switch_mode()
        self.close_chooser()
        self.open_window(key or self.current)
