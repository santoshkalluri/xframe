"""The XFRAME workspace: transcript / input / status line, top to bottom."""

import asyncio
from dataclasses import dataclass
import functools
import signal
import sqlite3
import threading
import time

from rich.text import Text
from textual import events as tevents, work
from textual.app import App, SuspendNotSupported
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.containers import Horizontal
from textual.widgets import Static

import agents
from agents import base as events
import history
import sessions
import tasks
import usage as usage_mod
from sessions import ProtocolError
import textsafe
from textsafe import clean, one_line
from ui import intro
from ui import safe_output
from ui.chooser import Choice, Chooser, Picker
from ui.composer import Composer
from ui.actions import Actions
from ui.items import (columns, cut, footer_usage, left_cut, usage_bar, usage_entries, usage_text, AsciiScrollBar, Gutter, Line, QuietScrollBar, Reply, Rule, ToolRow, Transcript,
                      UserMessage, Welcome, config_line, cut, error_line, footer_line, reply_from_text,
                      info_line, warn_line)
from ui.theme import ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, PLAIN, THEME, WARN, Glyphs, unicode_ok
from workspace import SessionStarted, Workspace, relative_time, tilde

COMMANDS = [
    ("/new", "Start a new chat", "clear fresh reset conversation"),
    ("/sessions", "Open a saved chat", "resume history conversation"),
    ("/model", "Which model the agent uses", "models alias"),
    ("/effort", "How much effort the agent puts in (thinking level)", "reasoning thinking"),
    ("/tasks", "Job cards: a named job, the chat for it, notes, done or not", "task todo job new"),
    ("/benchmark", "Run or reopen a benchmark trial", "trial bench"),
    ("/native", "Open this conversation in the agent's own terminal", "open terminal handoff tui"),
    ("/usage", "Plan usage as the agent CLIs report it", "limits quota weekly"),
    ("/trust", "Show what this folder would load, then trust it or not", "hooks mcp project trusted"),
    ("/help", "Keys and commands", "keys shortcuts"),
    ("/exit", "Leave XFRAME", "quit close"),
]
ALIASES = {"/resume": "/sessions", "/quit": "/exit", "/clear": "/new",
           "/bench": "/benchmark", "/models": "/model", "/open": "/native"}
RETIRED = ("/agents", "/agent")           # replaced by one command per agent (/claude, /codex)
HIDDEN = ("/task",)                        # "/task some text": a quiet shortcut, not listed (/tasks is the door)


def agent_commands():
    """{"/claude": "claude", ...} from the adapter registry (agents.commands): never hardcoded.
    A clash with an XFRAME command or alias gets "-agent" added."""
    return agents.commands({name for name, _, _ in COMMANDS} | set(ALIASES) | set(RETIRED) | set(HIDDEN))


def retired_hint(word):
    """The one line for a command that no longer exists, naming the new ones."""
    return (f"{word} is gone: switch agents with " + " or ".join(agent_commands()) +
            " (the palette shows each with its state).")
HISTORY_TURNS = 40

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


def turn_end(g, name, seconds, tool_count, interrupted, done, show_cost=False, partial_dropped=False):
    """The line that closes a turn: who spoke, how long, tools, and cost/tokens when reported."""
    if interrupted:
        dropped = f" {g.dot} the partial reply above was not kept by {name}" if partial_dropped else ""
        return Line(g.stop, f"{name} {g.dot} interrupted {g.dot} {duration(seconds)}{dropped}",
                    glyph_style=WARN, style=DIM)
    if done is None and not tool_count:
        return None     # the error line already ends this turn; a bare "0.0s" says nothing
    parts = [name, duration(seconds)]
    if tool_count:
        parts.append(f"{tool_count} tool{'s' if tool_count != 1 else ''}")
    if show_cost and done is not None and done.cost:    # only when the account pays per token
        parts.append(f"${done.cost:.4f}")
    if done is not None and done.tokens_in:
        parts.append(f"{tokens(done.tokens_in)} tokens in")
    if done is not None and done.tokens_out:
        parts.append(f"{tokens(done.tokens_out)} out")
    return footer_line(g, parts)


@dataclass
class Ask:
    """The input temporarily collects a value (task objective, note, model name...)."""
    kind: str
    placeholder: str
    context: object = None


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


def render_turn(g, row, logged, locked_now=False, show_cost=False):
    """Transcript items for one logged turn (history replay)."""
    name = agents.name(row["agent"])
    if row["outcome"] == "native":
        visit = next((data for kind, data in logged if kind == "native"), {})
        if visit.get("grew") is False:
            return [info_line(g, f"opened {name}'s terminal {g.dash} nothing was sent there")]
        if visit.get("grew"):
            return [info_line(g, f"continued in {name}'s terminal {g.dash} not shown here")]
        return [info_line(g, f"opened {name}'s terminal {g.dash} what happened there is not shown")]
    items, tools, done, end = [], {}, None, None
    for kind, data in logged:
        if kind == "user":
            items.append(UserMessage(data.get("text", ""), g))
        elif kind == "text":
            items.append(reply_from_text(data.get("text", "")))
        elif kind in ("tool_start", "tool_end"):
            tool = events.Tool(data.get("id", ""), data.get("name", ""), data.get("summary", ""),
                                 data.get("state", "running"), data.get("output", ""))
            if tool.id not in tools:
                tools[tool.id] = ToolRow(tool, g)
                items.append(tools[tool.id])
            row_widget = tools[tool.id]
            row_widget.tool_name = tool.name or row_widget.tool_name
            row_widget.summary = tool.summary or row_widget.summary
            row_widget.output = tool.output or row_widget.output
            if not (row_widget.state == "denied" and tool.state != "denied"):
                row_widget.state = tool.state
        elif kind == "notice":
            level = data.get("level")
            make = config_line if level == "config" else warn_line if level == "warn" else info_line
            items.append(make(g, data.get("text", "")))
        elif kind == "error":
            items.append(error_line(g, data.get("text", ""), data.get("detail", "")))
        elif kind == "result":
            done = events.Done(bool(data.get("ok")), data.get("seconds"), data.get("cost"),
                                 data.get("tokens_in"), data.get("tokens_out"))
        elif kind == "exit":
            end = data
    for widget in tools.values():
        if widget.state == "running":
            widget.state = "stopped"
    seconds = (row["finished"] or row["started"]) - row["started"]
    if end is not None:
        line = turn_end(g, name, seconds, len(tools), end.get("interrupted"), done, show_cost)
        if line is not None:
            items.append(line)
    elif row["outcome"] == "running" and not locked_now:
        items.append(warn_line(g, "This turn never finished: XFRAME stopped while it ran."))
    return items


class StatusLine(Static):
    """Two lines at the bottom. First: agent · model · effort · chat title · state on the left,
    the keys that matter on the right (when space is short whole items are dropped by
    priority; a word is never cut). Second: plan usage of every agent, each with its name
    (items.footer_usage)."""
    DEFAULT_CSS = "StatusLine { height: 2; width: 1fr; }"

    def parts(self):
        app = self.app
        g = app.glyphs
        ws = app.ws
        state = Text()
        busy = app.busy_since is not None
        agent = ws.turn_agent if busy and ws.turn_agent else ws.agent   # a running turn keeps its agent
        status = ws.status(agent)
        if busy:
            state.append(g.spin(app.frame) + " ", style=ACCENT)
            # Slow folder work before the agent starts says so (Esc still stops it).
            state.append(ws.phase if ws.phase and app.activity == "starting" else app.activity, style=ACCENT)
            state.append(" " + duration(time.monotonic() - app.busy_since), style=DIM)
        elif ws.phase:
            state.append(g.spin(app.frame) + " " + ws.phase, style=ACCENT)
        elif ws.session and sessions.is_locked(ws.session):
            state.append("in use in another window", style=WARN)      # not ready: it is running there
        else:
            tone = {"ready": DIMMER, "checking": DIMMER, "limit reached": ERROR}.get(status.state, WARN)
            state.append(status.state + ("" if status.state != "checking" else g.ellipsis), style=tone)
            if status.state == "limit reached" and status.reason:
                state.append(f" {g.dot} " + status.reason.split(", ", 1)[-1], style=DIMMER)
        model = app.shown_model(agent, status)
        row = sessions.get_session(ws.db, ws.session) if ws.session else None
        title = one_line(row["title"], 200) if row else ""
        chat = (Text(cut(title, 32, g.ellipsis), style=DIM) if title else Text("new chat", style=DIMMER))
        items = [  # in display order; (priority: lower is kept longer, text)
            (2, Text(agents.name(agent))),
            (2.5, Text(model, style=DIM) if model else None),       # the model stays as long as it can
            (5, chat),                                              # the chat's title, never its id
            (4, Text(f"task #{ws.task}", style=DIM) if ws.task else None),
            (1, state),
        ]
        return [(p, t) for p, t in items if t is not None]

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
        statuses = [self.app.ws.status(key) for key in agents.ids()]
        left.append("\n")
        left.append_text(footer_usage(statuses, g, width))
        return left


class QueuedLine(Static):
    DEFAULT_CSS = "QueuedLine { height: 1; width: 1fr; display: none; }"


class XframeApp(Actions, App):
    ENABLE_COMMAND_PALETTE = False
    TITLE = "XFRAME"
    CSS = """
    Screen { background: ansi_default; layout: vertical; overflow: hidden hidden; }
    #transcript {
        height: 1fr; width: 1fr; padding: 0 1 1 0;
        scrollbar-size-vertical: 1; scrollbar-gutter: stable;
        scrollbar-color: $xf-muted; scrollbar-color-hover: ansi_default;
        scrollbar-color-active: $xf-accent; scrollbar-background: ansi_default;
        scrollbar-background-hover: ansi_default; scrollbar-background-active: ansi_default;
        background: ansi_default;
    }
    #chooser { display: none; }
    #input-row { height: auto; width: 1fr; }
    #prompt { width: 2; }
    """
    BINDINGS = [
        Binding("ctrl+t", "native", "native", priority=True, show=False),
        Binding("ctrl+c", "ctrl_c", priority=True, show=False),
        Binding("ctrl+d", "ctrl_d", priority=True, show=False),
        Binding("escape", "escape", show=False, priority=True),
        Binding("pageup", "page(-1)", show=False, priority=True),
        Binding("pagedown", "page(1)", show=False, priority=True),
        Binding("ctrl+end", "to_bottom", show=False, priority=True),
    ]

    def __init__(self, db, path=None, typeahead=""):
        super().__init__(ansi_color=True)
        self.typeahead = typeahead          # keys typed before the app could read them
        self.started_at = time.time()
        self.register_theme(THEME)
        self.theme = "xframe"
        self.ws = Workspace(db, path)
        self.glyphs = Glyphs(unicode_ok())
        self.busy_since = None
        self.activity = ""
        self.idle_state = "ready"
        self.frame = 0
        self.exit_armed = 0.0
        self._phase_shown = False
        self.agent_chats = {}             # agent -> the chat it had open in this window
        self.opened_with = ""
        self.hung_up = False
        self.unbindable_shown = set()
        self.tool_rows = {}
        self.last_item = None
        self.turns_finished = 0
        self.seen_notices = set()
        self.queued = None
        self.ask = None
        self.reported_model = {}     # session id -> model the stream reported
        self.flow = None
        self.leave_armed = 0.0
        self.turn_over = True
        self.unknown_once = None     # an unknown /word Enter was pressed on once
        self.groups_to_stop = set()  # process groups of turns stopped on the way out
        self.leaving = False
        self.closing_transcript = []     # sessions this run touched, printed after exit

    # -- layout ---------------------------------------------------------------
    def compose(self):
        from ui import banners
        self.welcome = Welcome(self.glyphs, self.ws.path, self.facts(probe=False), tip=banners.tip())
        with Transcript(id="transcript"):
            yield self.welcome
        yield Chooser(self.glyphs, id="chooser")
        yield QueuedLine(id="queued")
        yield Rule(self.glyphs.rule, id="rule-top")
        with Horizontal(id="input-row"):
            yield Gutter(Text(self.glyphs.prompt, style=ACCENT_BOLD), id="prompt")
            yield Composer(id="composer")
        yield Rule(self.glyphs.rule, id="rule-bottom")
        yield StatusLine(id="status")

    @property
    def transcript(self):
        return self.query_one("#transcript", Transcript)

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
        self.transcript.vertical_scrollbar.renderer = (QuietScrollBar if self.glyphs.fancy
                                                       else AsciiScrollBar)
        self.composer.set_history(self.ws.history())
        self.composer.cursor_blink = False
        self.update_placeholder()
        self.composer.focus()
        if self.typeahead:
            self.composer.insert(self.typeahead)
        self.set_interval(0.08, self.tick)
        if not self.typeahead:
            self.start_intro()           # someone already typing does not get an animation
        self.check_agents()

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
        line_break = isinstance(event, tevents.Key) and event.key in ("enter", "ctrl+j")
        if (isinstance(event, tevents.Key) and not event.is_forwarded
                and (line_break or (event.is_printable and event.character))
                and len(self.screen_stack) == 1 and self.is_mounted_input()
                and (self.focused is None or isinstance(self.focused, Transcript))):
            # A line break here is what on_key makes of it too: a new line, never a send (an
            # unbracketed paste's line break must stay between its lines).
            self.app_focus = True
            self.finish_intro()
            self.composer.focus()
            self.composer.insert("\n" if line_break else event.character)
            return
        await super().on_event(event)

    def on_key(self, event):
        """A printable key no widget took (e.g. typed while focus is still settling at start)
        belongs in the input, never on the floor."""
        if event.key in ("enter", "ctrl+j"):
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
            self.typeahead += clean(event.text.replace(PLACEHOLDER, "\x1b"))
            return
        event.stop()
        self.finish_intro()
        composer.focus()
        composer.insert(clean(event.text.replace(PLACEHOLDER, "\x1b"), tab=4))

    def stop_turn_group(self):
        """Leaving while a turn runs: SIGTERM its process group now and remember it, so the
        caller (cli.py, after the screen is gone) can make sure it is gone, with SIGKILL after
        1.5 s if needed. A timer thread here would die with XFRAME before it fired."""
        turn = self.ws.turn
        if turn is not None and turn.process is not None and turn.process.returncode is None:
            events.kill_group(turn.process.pid, signal.SIGTERM)
            self.groups_to_stop.add(turn.process.pid)
        self.ws.interrupt()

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
        turn = self.ws.turn
        self.leaving = True                       # nothing more is drawn from here on
        self.stop_turn_group()
        process = getattr(turn, "process", None)
        if process is not None:
            deadline = time.monotonic() + 1.5
            while process.returncode is None and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            if process.returncode is None:
                events.kill_group(process.pid, signal.SIGKILL)
                deadline = time.monotonic() + 1.0
                while process.returncode is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
        self.workers.cancel_group(self, "turn")   # its last events must not draw on a closing screen
        self.exit(return_code=code)

    def facts(self, probe=True):
        """What the welcome block shows; per agent, so one slow or broken agent hides nothing."""
        recent_tasks = tasks.listing(self.ws.db, self.ws.path)[:3]
        return {"agents": [self.ws.status(key) for key in agents.ids()], "recent": self.ws.recent(),
                "usage": {key: self.ws.usage(key) for key in agents.ids()},
                "tasks": tasks.summary(self.ws.db, self.ws.path), "recent_tasks": recent_tasks,
                "chats": len([r for r in sessions.list_sessions(self.ws.db, self.ws.path)
                              if agents.known(r["agent"])])}

    @work(group="probe")
    async def check_agents(self, keys=None, again=False):
        """Every launch: probe each CLI, its login and what it reports without a turn (in
        threads, during the intro), then usage. Results replace anything cached. again=True
        checks anew (back from the agent's own terminal, after a turn that failed): the
        agent shows "checking" until the new answer is in."""
        keys = keys or agents.ids()

        async def one(key):
            # Each agent shows its own result as soon as it has one: a slow one holds up nobody.
            if again:
                agents.get(key).mark_checking()              # "checking" from this moment on
                self.refresh_facts()
            self.set_timer(0.1, self.refresh_facts)
            # In XFRAME's neutral folder, never the one in use; then what an approved folder changes.
            await self.ws.ensure_checked(key, again)
            agents.get(key).capabilities(self.ws.db)      # already probed: just stored for next start
            self.refresh_facts()
        await asyncio.gather(*(one(key) for key in keys))
        if not any(s.installed for s in self.welcome.facts["agents"]):
            await self.no_agents_hint()
        self.update_placeholder()
        self.refresh_usage()

    def refresh_facts(self):
        """New agent facts and usage; the recent and task lists stay as they were at launch."""
        if self._closing or self._closed:
            return
        facts = dict(self.welcome.facts)
        facts["agents"] = [self.ws.status(key) for key in agents.ids()]
        facts["usage"] = {key: self.ws.usage(key) for key in agents.ids()}
        self.welcome.set_facts(facts)
        self.refresh_status()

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

    async def no_agents_hint(self):
        adapters = [agents.get(key) for key in agents.ids()]
        found = ", ".join(a.executable for a in adapters)
        names = " or ".join(a.name for a in adapters)
        await self.add(warn_line(self.glyphs, f"No agent CLI found on PATH ({found}). Install {names}, "
                                              "then start XFRAME again."))

    # -- ticking --------------------------------------------------------------
    def tick(self):
        self.frame += 1
        if self.busy_since is not None:
            if self.frame % 2 == 0:
                for row in self.tool_rows.values():
                    row.tick(self.frame)
            # A streaming reply grows without new widgets: start following once it overflows.
            # (If the user scrolled up, Textual has released the anchor and this leaves it alone.)
            self.transcript.follow()
            self.refresh_status()
        elif self.exit_armed and time.monotonic() - self.exit_armed > 2:
            self.exit_armed = 0.0
            self.refresh_status()
        elif self.ws.phase or self._phase_shown:
            self._phase_shown = bool(self.ws.phase)        # one more refresh once it is over
            self.refresh_status()

    def refresh_status(self):
        try:
            self.query_one(StatusLine).refresh()
        except NoMatches:
            pass            # the screen is gone (leaving while a late check finished): nothing to draw

    def shown_model(self, agent=None, status=None):
        """What the next turn will really use, in plain words: "fable · high effort". Your
        choice when you made one (it is passed to the agent), else, for an agent whose chat
        keeps its model (Codex), what this chat last reported, else the agent's own default
        when XFRAME can read it. Where it comes from is told in /help, not here. Unknown:
        nothing is shown (a model only seen in earlier turns is history, never the next one)."""
        model, effort = self.next_model(agent, status)
        return plain_model(model, effort)

    def next_model(self, agent=None, status=None):
        """(model, effort) the next turn uses, each "" when not known."""
        agent = agent or self.ws.agent
        adapter = agents.get(agent)
        caps = self.ws.agent_info(agent)
        chosen = self.ws.model(agent) if caps.model else None          # only what is really passed
        chosen_effort = self.ws.effort(agent) if caps.effort else None
        reported = None
        if self.busy_since is not None and self.ws.session:
            reported = self.reported_model.get(self.ws.session)     # the running turn's own report
        elif adapter.conversation_keeps_model and self.ws.session:
            if self.ws.session not in self.reported_model:
                self.reported_model[self.ws.session] = history.last_model(self.ws.db, self.ws.session)
            reported = self.reported_model.get(self.ws.session)
        said_model, _, said_effort = (reported or "").partition(" · ")
        status = status or self.ws.status(agent)
        model = chosen or said_model or status.model or ""
        effort = chosen_effort or (said_effort if said_model and (not chosen or chosen == said_model) else "") \
            or status.effort or ""
        return model, effort

    def hints(self):
        g = self.glyphs
        if self.exit_armed:
            return ["ctrl+c again to exit"]
        if self.chooser.is_open:
            if self.chooser.picker.kind == "palette":
                return [f"{g.up_down} move", "tab complete", f"{g.enter} run", "esc close"]
            return [f"{g.up_down} move", f"{g.enter} select", "esc close"]
        if self.ask is not None:
            return [f"{g.enter} save", "esc cancel"]
        if self.busy_since is not None:
            if self.queued is not None:
                return ["esc drops the queued message"]
            if self.composer.text.strip():
                return [f"{g.enter} queues", "esc interrupt"]
            return ["esc interrupt"]
        switch = ["tab switch agent"] if len(agents.ids()) > 1 else []
        if self.composer.text.strip():
            return [f"{g.enter} send", *switch, "ctrl+j newline"]
        caps = agents.get(self.ws.agent).capabilities(self.ws.db, probe=False)
        return ["/ commands", *switch, "ctrl+t native"] if caps is None or caps.native else ["/ commands", *switch]

    def update_placeholder(self):
        if self.chooser.is_open and self.chooser.picker.kind != "palette":
            text = "type to filter"
        elif self.ask is not None:
            text = self.ask.placeholder
        elif self.busy_since is not None:
            text = ""
        elif self.welcome.agents and not any(a.installed or a.state == "checking" for a in self.welcome.agents):
            text = "no agent installed"
        else:
            text = f"Message {self.ws.name}"
        self.composer.placeholder = text

    def show_queue(self):
        line = self.query_one("#queued", QueuedLine)
        if self.queued is None:
            line.display = False
        else:
            first = self.queued.strip().splitlines()[0] if self.queued.strip() else ""
            text = Text("  ")
            text.append("queued ", style=DIM)
            text.append(cut(first, max(4, self.size.width - 12), self.glyphs.ellipsis), style=DIMMER)
            line.update(text)
            line.display = True
        self.update_placeholder()
        self.refresh_status()

    # -- transcript -----------------------------------------------------------
    async def add(self, widget):
        if self.leaving:
            raise asyncio.CancelledError()        # leaving: the turn's last events are not drawn
        await self.transcript.mount(widget)
        self.last_item = widget
        self.transcript.call_after_refresh(self.transcript.follow)
        return widget

    async def note(self, text, tight=False):
        await self.add(info_line(self.glyphs, text, tight))

    async def chat_header(self, title, detail=""):
        """A chat starts on a clean area with a header saying which chat it is."""
        await self.clear_transcript()
        text = Text(title, style=BOLD)
        if detail:
            text.append("\n" + detail, style=DIMMER)
        await self.add(Line(self.glyphs.bar, text, glyph_style=ACCENT))

    async def clear_transcript(self):
        """Remove everything after the welcome block (switching conversations)."""
        await self.transcript.query("Item").remove()
        self.last_item = None

    # -- keys -----------------------------------------------------------------
    def composer_key(self, key):
        """Keys the chooser takes before the text area. Returns True when handled."""
        self.finish_intro()       # any key ends the opening animation; the key still counts
        chooser = self.chooser
        if not chooser.is_open:
            if key == "tab" and self.ask is None:
                self.run_worker(self.tab_switch())   # Tab: the other agent; the draft stays
                return True
            return False
        if key in ("up", "ctrl+p"):
            chooser.move(-1)
            return True
        if key in ("down", "ctrl+n"):
            chooser.move(1)
            return True
        if key in ("pageup", "pagedown"):
            chooser.move(-5 if key == "pageup" else 5)
            return True
        if key == "tab":
            choice = chooser.current()
            if choice and chooser.picker.kind == "palette":
                self.composer.set_value(choice.value)
            return True
        if key == "enter":
            # Act on what the input says NOW, not on what the list last filtered by: keys that
            # arrive in one read ("/help" + Enter over SSH) are all in the input before the
            # list has caught up with them.
            self.follow_input()
            chooser = self.chooser
            if not chooser.is_open:
                return False
            picker = chooser.picker
            typed = self.composer.text.strip()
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
                self.close_chooser()
                self.composer.set_value("")
                self.run_worker(self.command(typed, ""))
                return True
            if choice is None:
                if not chooser.matches and picker.kind == "palette":
                    # Not a command: close the list and let Enter submit the text as typed
                    # (on_composer_submitted decides: a path is sent, a typo is kept).
                    self.close_chooser()
                    return False
                return True
            self.on_chooser_picked(Chooser.Picked(picker, choice))
            return True
        return False

    def on_chooser_picked(self, message):
        self.close_chooser()
        if not message.picker.keeps_input:
            self.composer.set_value("")
        self.run_worker(self.picked(message.picker.kind, message.choice.value, message.picker))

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
        slash = self.is_command_text(text)
        if picker is not None and picker.kind != "palette" and slash and (
                not picker.keeps_input or not self.opened_with.strip()):
            self.close_chooser()
            picker = None
        if picker is not None and picker.keeps_input:
            return                                   # a question about the draft: the draft stays
        if picker is not None and picker.kind != "palette":
            if chooser.query != text:                # unchanged: keep the row the arrows chose
                chooser.filter(text)
        elif slash and " " not in text:
            if picker is None:
                self.open_chooser(self.palette())
            if self.chooser.query != text[1:]:
                self.chooser.filter(text[1:])
        elif picker is not None:
            self.close_chooser()

    def on_text_area_changed(self, event):
        self.follow_input()
        if self.exit_armed:
            self.exit_armed = 0.0
        self.refresh_status()

    def open_chooser(self, picker):
        self.opened_with = self.composer.text       # what the input held when this list opened
        if not picker.choices:
            # Nothing to pick: no list at all, one line saying what to do; the input stays free.
            self.run_worker(self.note(picker.empty))
            return
        self.chooser.open(picker)
        self.update_placeholder()
        self.refresh_status()

    def close_chooser(self):
        if self.chooser.is_open:
            self.chooser.close()
        self.update_placeholder()
        self.refresh_status()

    def cancel_ask(self):
        self.ask = None
        self.composer.set_value("")
        self.update_placeholder()
        self.refresh_status()

    def action_escape(self):
        self.finish_intro()
        if self.chooser.is_open:
            kind = self.chooser.picker.kind
            keeps = self.chooser.picker.keeps_input
            self.close_chooser()
            if not keeps and (kind != "palette" or self.composer.text.startswith("/")):
                self.composer.set_value("")
            self.flow = None
        elif self.ask is not None:
            self.cancel_ask()
        elif self.ws.busy and self.queued is not None:
            self.queued = None
            self.show_queue()
        elif self.ws.busy:
            self.ws.interrupt()

    def action_ctrl_c(self):
        self.finish_intro()
        if self.chooser.is_open or self.ask is not None:
            self.action_escape()
        elif self.ws.busy:
            # First press stops the turn and arms leaving; a second press leaves.
            if self.exit_armed and time.monotonic() - self.exit_armed <= 2:
                self.run_worker(self.leave_now())
                return
            self.ws.interrupt()
            self.exit_armed = time.monotonic()
            self.refresh_status()
        elif self.composer.text:
            self.composer.set_value("")
        elif self.exit_armed and time.monotonic() - self.exit_armed <= 2:
            self.exit()
        else:
            self.exit_armed = time.monotonic()
            self.refresh_status()

    def action_ctrl_d(self):
        self.finish_intro()
        if self.composer.text:
            self.composer.action_delete_right()
        elif self.ws.busy:
            self.run_worker(self.leave_during_turn("ctrl+d"))
        elif not self.chooser.is_open and self.ask is None:
            self.exit()

    def action_page(self, step):
        self.finish_intro()
        if self.chooser.is_open:
            self.chooser.move(5 * step)
        elif step < 0:
            self.transcript.scroll_page_up()
        else:
            self.transcript.scroll_page_down()

    def action_to_bottom(self):
        self.finish_intro()
        self.transcript.scroll_end(animate=False)
        self.transcript.follow(force=True)

    # -- commands and pickers -------------------------------------------------
    def palette(self):
        caps = self.ws.agent_info()
        needs = {"/effort": "effort", "/model": "model", "/native": "native", "/usage": "usage"}
        rows = []
        for name, text, extra in COMMANDS:
            if name in needs and not getattr(caps, needs[name]):
                continue          # only offer what this agent supports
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

    async def tab_switch(self):
        """Tab: the next registered agent that can be used (wraps around)."""
        ids = agents.ids()
        start = ids.index(self.ws.agent) if self.ws.agent in ids else -1
        for step in range(1, len(ids)):
            key = ids[(start + step) % len(ids)]
            if self.ws.status(key).state not in ("not installed", "not logged in", "cannot start"):
                await self.switch_agent(key)
                return
        await self.note("No other agent can be used now: /help shows why.")

    async def switch_agent(self, key):
        """/claude, /codex: switch now, or say plainly why not."""
        status = self.ws.status(key)
        name = agents.name(key)
        if key == self.ws.agent:
            await self.note(f"{name} is already the agent here.")
            return
        if status.state in ("not installed", "not logged in", "cannot start"):
            await self.note(f"Not switched: {name} is {status.state}"
                            + (f" ({status.reason})" if status.reason else "") + ".")
            return
        await self.picked("agents", key)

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
        choices = []
        for row in self.ws.all_sessions():
            folder = textsafe.path_from_key(row["workspace"])
            where = "" if folder == self.ws.path else left_cut(tilde(folder), 40, self.glyphs.ellipsis)
            task = f"task #{row['task_id']}" if row["task_id"] else ""
            known = agents.known(row["agent"])
            if not known:
                # From another XFRAME with an agent this one does not have: listed, not offered.
                task = f"{one_line(row['agent'], 30)} is not an agent of this XFRAME"
            choices.append(Choice(row["native_id"], [
                (agents.name(row["agent"]), DIM),
                (one_line(row["title"], 200), PLAIN),
                (row["native_id"][:8], DIMMER),
                (relative_time(row["updated"]), DIMMER),
                (task, DIMMER),
                (where, DIMMER)], search=row["native_id"] + " " + row["workspace"], name_column=1,
                enabled=known))
        return Picker("sessions", "saved chats", choices,
                      empty="No saved chats yet. Send a message to start one.")

    @guarded
    async def picked(self, kind, value, picker=None):
        if kind == "palette":
            await self.command(value, "")
        elif kind == "agents":
            if self.ws.busy:
                await self.note("A reply is running: switching agents waits until it ends. Press esc to stop it first.")
            elif value != self.ws.agent:
                # Back to the chat this agent had open in this window, if any; else a new one.
                self.agent_chats[self.ws.agent] = self.ws.session
                earlier = self.agent_chats.get(value)
                if earlier and sessions.get_session(self.ws.db, earlier) is not None:
                    await self.resume_session(earlier)
                else:
                    self.ws.set_agent(value)
                    await self.chat_header(f"New chat with {agents.name(value)}",
                                           "the previous chat is in /sessions")
                self.update_view()
            self.update_placeholder()
        elif kind == "sessions":
            await self.resume_session(value)
        elif kind == "didyoumean":
            action, command, argument = value
            if action == "run":
                self.composer.set_value("")
                await self.command(command, argument)
            elif action == "send":
                text = self.composer.text
                self.composer.set_value("")
                self.composer.remember(text)
                self.ws.remember(text)
                await self.start_turn(text)
        elif kind == "newconv":
            if value == "yes":
                self.ws.new_conversation()
                await self.chat_header(f"New chat with {self.ws.name}",
                                       "the previous chat is in /sessions · enter sends your message")
        elif kind == "trust":
            answer, folder, fingerprint, identity = value
            if answer == "yes":
                self.answer_trust(folder, fingerprint, identity)
            else:
                await self.note("Not trusted. Interactive turns stay refused here.")
        else:
            await self.extra_picked(kind, value, picker)
        self.refresh_status()

    async def resume_session(self, native_id, announce=True):
        if self.ws.busy:
            await self.note("A reply is running. Press esc to stop it first.")
            return
        try:
            row = self.ws.resume(native_id)
        except ProtocolError as exc:
            await self.add(error_line(self.glyphs, str(exc)))
            return
        if announce:
            where = (f" {self.glyphs.dot} in {tilde(textsafe.path_from_key(row['workspace']))}"
                     if textsafe.path_from_key(row["workspace"]) != self.ws.path else "")
            await self.chat_header(f"Chat: {one_line(row['title'], 80)} {self.glyphs.dot} {agents.name(row['agent'])}"
                                   f" {self.glyphs.dot} last used {relative_time(row['updated'])}{where}",
                                   "its earlier messages follow")
        else:
            await self.clear_transcript()
        await self.replay(native_id)
        self.update_placeholder()
        self.refresh_status()                     # the line must show this conversation now
        self.update_view()                        # its folder may be another one

    async def replay(self, native_id):
        turns, hidden = history.load(self.ws.db, native_id, HISTORY_TURNS)
        g = self.glyphs
        if hidden:
            await self.note(f"{hidden} earlier turn{'s' if hidden != 1 else ''} not shown")
        if not turns:
            row = sessions.get_session(self.ws.db, native_id)
            since = float(sessions.setting(self.ws.db, "history-since") or 0)
            if row is not None and row["updated"] < since:
                await self.note("This conversation is from an older XFRAME that kept no history, so "
                                "there is nothing to show here. It continues normally.")
            else:
                await self.note("No turns recorded by XFRAME for this conversation yet.")
            return
        widgets = []
        billed = {}
        for row, logged in turns:
            if row["agent"] not in billed:
                status = self.ws.status(row["agent"]) if agents.known(row["agent"]) else None
                billed[row["agent"]] = bool(status and (status.account or {}).get("billed") is True)
            widgets.extend(render_turn(g, row, logged, sessions.is_locked(native_id), billed[row["agent"]]))
        for previous, widget in zip(widgets, widgets[1:]):
            if isinstance(widget, ToolRow) and isinstance(previous, ToolRow):
                widget.add_class("tight")
        await self.transcript.mount_all(widgets)
        self.last_item = widgets[-1] if widgets else None
        self.transcript.scroll_end(animate=False)
        self.transcript.call_after_refresh(self.transcript.follow, True)

    def is_command(self, word):
        """Only an exact known command (or one of the agent's own, which gets a hint) is
        a command. Anything else starting with / is text the user means to send."""
        word = ALIASES.get(word, word)
        return (word in {name for name, _, _ in COMMANDS} or word in agent_commands() or word in RETIRED
                or word in HIDDEN or word in self.ws.adapter.native_commands)

    @staticmethod
    def looks_like_path(word):
        return word.count("/") > 1 or "." in word or "~" in word

    # One rule while a turn runs: anything that would change which agent, conversation,
    # model or effort the turn belongs to is refused with one plain line; reading things
    # (help, usage, tasks list, benchmark) is fine. The running turn keeps its own agent.
    BUSY_REFUSED = {"/new", "/sessions", "/model", "/effort", "/native", "/trust"}   # and every agent command

    @guarded
    async def command(self, name, argument):
        name = ALIASES.get(name, name)
        if name in RETIRED:
            await self.note(retired_hint(name))
            return
        switch = agent_commands().get(name)
        if self.ws.busy and (name in self.BUSY_REFUSED or switch):
            await self.note(f"A reply is running: {name} waits until it ends. Press esc to stop it first.")
            if not self.composer.text.strip():
                self.composer.set_value(f"{name} {argument}".rstrip() + " ")     # kept for when it ends
            return
        if name == "/exit" and self.ws.busy:
            await self.leave_during_turn("/exit")
            return
        if name == "/new":
            self.ws.new_conversation()
            await self.chat_header(f"New chat with {self.ws.name}", "the previous chat is in /sessions")
        elif name == "/sessions":
            self.open_chooser(self.sessions_picker())
        elif switch:
            await self.switch_agent(switch)
        elif name == "/native":
            self.action_native()
        elif name == "/usage":
            text, body = self.usage_report()
            await self.add(Line("", text, body=body))
        elif name == "/help":
            text, body = self.help_text()
            await self.add(Line("", text, body=body))
        elif name == "/exit":
            self.exit()
        elif name == "/trust":
            self.open_trust()
        elif not await self.extra_command(name, argument):
            if name in self.ws.adapter.native_commands:
                await self.note(f"{name} belongs to {self.ws.name}'s own terminal: press ctrl+t, then "
                                f"type {name} there.")
                self.composer.set_value(f"{name} {argument}".rstrip() + " ")     # typed text is never lost
            else:
                await self.note(f"Unknown command {name}. Type / to see the list, "
                                "or start with // to send a message that begins with /.")
        self.update_placeholder()
        self.refresh_status()

    async def leave_during_turn(self, how):
        """Leaving while a turn runs: say so once; the same key again stops it and leaves."""
        if self.turn_over:                   # only the bookkeeping is left: nothing to stop
            self.exit()
            return
        if self.leave_armed and time.monotonic() - self.leave_armed <= 3:
            await self.leave_now()
            return
        self.leave_armed = time.monotonic()
        await self.note(f"A reply is running. {how} again within 3 seconds stops it and leaves.")

    def ask_new_conversation(self):
        self.open_chooser(Picker("newconv", "start a new chat for this message?", keeps_input=True,
                                 choices=[Choice("no", [("no", PLAIN), ("keep it in the input", DIM)]),
                                          Choice("yes", [("yes, new chat", PLAIN),
                                                         ("then Enter sends the message there", DIM)])]))

    @work(group="trust", exclusive=True)
    async def open_trust(self, folder=None):
        """/trust, in a worker: reading a hostile folder must not hold up the screen."""
        await self.show_trust(folder)

    @work(group="trust", exclusive=True)
    async def answer_trust(self, folder, fingerprint, identity):
        """The yes: compared with the folder right now. If it changed while the screen was
        being read, nothing is recorded and the new screen is shown at once."""
        same = await self.ws._off_loop(self.ws.as_shown, folder, fingerprint, identity)
        if not same:
            await self.add(warn_line(self.glyphs, "Not recorded: it changed while you were reading. "
                                                  "This is what it is now."))
            await self.show_trust(folder)
            return
        self.ws.trust(folder, fingerprint, identity=identity)       # what the screen showed
        ready = " Your message is still in the input: Enter sends it." if self.composer.text.strip() else ""
        await self.note(f"This folder is trusted for chats {self.glyphs.dot} "
                        f"recorded {self.glyphs.dot} {tilde(folder)}.{ready}")
        await self.ws.refresh_views()       # approved: what its config changes may now be shown
        self.refresh_facts()

    async def show_trust(self, folder=None, compact=False):
        """What a turn would load in the folder the agent will run in, then an explicit
        choice. The yes is bound to what this screen shows (its fingerprint is taken now).
        The folder is read in a thread; the window says so if that takes a moment."""
        import trust
        from rich.console import Group
        from rich.padding import Padding
        g = self.glyphs
        folder, report, fingerprint, identity, state = await self.ws.trust_screen(folder)
        self.refresh_status()
        styles = {"title": BOLD, "path": DIM, "agent": BOLD, "item": WARN, "detail": PLAIN, "danger": PLAIN,
                  "more": DIMMER, "effect": WARN, "none": DIMMER, "note": DIMMER}
        indent = {"title": 0, "path": 2, "agent": 0, "item": 2, "detail": 6, "danger": 6, "more": 6,
                  "effect": 2, "none": 2, "note": 0}
        unbindable = (self.ws.too_large or True) if fingerprint is None else False
        if unbindable and compact:
            # Asked before every message: after the full screen once, only the question.
            lines = [("title", "trust this folder for one more turn?"), ("path", one_line(folder)),
                     ("note", f"Still too large to check for changes ({self.ws.too_large or 'too large'}); "
                              f"/trust shows everything it would load.")]
        else:
            lines = trust.report_lines(folder, report, state=state, unbindable=unbindable)
        text = Text("\n".join(" " * indent[kind] + line for kind, line in lines))
        # Long lines (full commands) wrap under their own indent, never back to the left edge.
        body = Group(*(Padding(Text(line, style=styles[kind]), (0, 0, 0, indent[kind])) for kind, line in lines))
        await self.add(Line(g.warn, text, glyph_style=WARN, body=body))
        self.open_chooser(Picker("trust", "trust this folder for chats?", keeps_input=True, choices=[
            Choice(("no", folder, fingerprint, identity), [("no", PLAIN), ("keep asking", DIM)]),
            Choice(("yes", folder, fingerprint, identity),
                   [("yes, trust it", PLAIN), ("recorded in XFRAME's database for this folder", DIM)])]))

    def usage_report(self):
        """(plain text, laid-out body), as help_text."""
        g = self.glyphs
        rows = []
        # One label column for every agent, wide enough for the longest label.
        width = max([len(entry[0]) for key in agents.ids()
                     for entry in usage_entries(self.ws.status(key), g)] + [7]) + 2
        for caps in self.ws.agents():
            key = caps.id
            observed = self.ws.usage(key)
            if not caps.usage:
                rows.append((caps.name, Text(caps.refusal("usage"), style=DIMMER)))
                continue
            status = self.ws.status(key)
            from ui.items import WINDOW_WORDS
            shown = sorted([r for r in status.usage or [] if r["window"] in WINDOW_WORDS or (
                not r.get("reset") and (r["status"] in usage_mod.LIMITED or r["percent"] >= 80))],
                key=lambda r: (r["window"] != "7d", r["window"]))
            entries = usage_entries(status, g)
            for index, (word, percent, level, words) in enumerate(entries):
                row = shown[index] if index < len(shown) else None
                value = Text(f"{word:<{width}}", style=DIM)
                value.append_text(usage_bar(g, percent, level, 20))
                tone = {"limit": ERROR, "warn": WARN}.get(level, PLAIN if percent is not None else DIMMER)
                value.append(f"  {words}", style=tone)
                if row is not None:
                    if row.get("reset"):
                        value.append(f" (reset {usage_mod.when_text(row['resets_at'])}; it was "
                                     f"{row['percent']:.0f}% before)", style=DIMMER)
                    if not row.get("reset") and words.count(f" {g.dot} seen ") == 0:
                        value.append(f"  seen {relative_time(row['observed'])}", style=DIMMER)
                    if row["plan"]:
                        value.append(f"  plan {row['plan']}", style=DIMMER)
                    origin = {"stream": "from its replies", "app-server": f"from {caps.name} itself"}.get(
                        row["source"], f"from {row['source']}")
                    value.append(f"  {origin}", style=DIMMER)
                rows.append((caps.name if index == 0 else "", value))
        heading = Text("usage", style=BOLD)
        heading.append("  as each agent reports it", style=DIMMER)
        sections = [(heading, rows)]
        return _flat(sections), columns(sections, label_width=13)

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
            if name == "/sessions":
                for command, key in agent_commands().items():
                    rows.append((command, Text(f"Switch to {agents.name(key)}", style=DIM)))
        sections.append((Text("commands", style=BOLD), rows))
        keys = [
            ("enter", "send; while a turn runs, queue one message"),
            ("ctrl+j", "new line (also alt+enter, or \\ then enter)"),
            (g.up_down, "previous and next input"),
            ("esc", "close a list; drop the queued message; interrupt the turn"),
            ("tab", "switch to the other agent (back to the chat you had with it here)"),
            ("ctrl+t", "open this conversation in the agent's own terminal (native)"),
            ("pgup pgdn", "scroll the transcript"),
            ("ctrl+c", "interrupt, clear the input, twice to exit"),
            ("ctrl+d", "exit when the input is empty (twice while a turn runs)"),
            ("//text", "send a message that starts with /"),
        ]
        sections.append((Text("\nkeys", style=BOLD), [(key, Text(about, style=DIM)) for key, about in keys]))
        rows = []
        for key in agents.ids():
            status = self.ws.status(key)
            value = Text(f"{status.state}" + (f" {g.dash} {status.reason}" if status.reason else ""), style=DIM)
            if status.model or status.effort:       # where the default comes from: told here only
                value.append(f"  model {plain_model(status.model, status.effort)}"
                             + (f" (from {status.model_source})" if status.model_source else ""), style=DIMMER)
            if status.turns_via:
                value.append(f"  turns via {status.turns_via}", style=DIMMER)
            rows.append((status.name, value))
        sections.append((Text("\nagents", style=BOLD), rows))
        sections.append((Text("\nenvironment", style=BOLD), [
            (Text(name), Text(about, style=DIM)) for name, about in (
                ("XFRAME_NO_ANIMATION=1", "no opening animation"), ("NO_COLOR=1", "no colour"),
                ("XFRAME_ASCII=1", "ASCII glyphs only"))]))
        return _flat(sections), columns(sections, label_width=12)

    # -- sending --------------------------------------------------------------
    @guarded
    async def on_composer_submitted(self, message):
        text = message.text
        stripped = text.strip()
        if self.ask is not None:
            ask, self.ask = self.ask, None
            self.composer.set_value("")
            self.update_placeholder()
            await self.ask_answered(ask, stripped)
            self.refresh_status()
            return
        if not stripped:
            return
        if stripped.startswith("/") and not stripped.startswith("//"):
            word, _, argument = stripped.partition(" ")
            if self.is_command(word):
                self.composer.set_value("")
                self.close_chooser()
                await self.command(word, argument.strip())
                return
            near = None if self.looks_like_path(word) else closest_command(word)
            if near:
                # A near-miss of a real command: the easy choice is the command, never a
                # silent send of the typo to the agent.
                self.close_chooser()
                self.open_chooser(Picker("didyoumean", f"{word} is not a command. Did you mean {near}?",
                                         keeps_input=True, choices=[
                    Choice(("run", near, argument.strip()), [(f"run {near}", PLAIN), ("enter", DIMMER)]),
                    Choice(("send", None, None), [("send it as a message", PLAIN), (word, DIMMER)]),
                    Choice(("edit", None, None), [("keep editing", PLAIN), ("esc", DIMMER)])]))
                return
            if not self.looks_like_path(word) and self.unknown_once != stripped:
                # Not a command and not clearly a path: keep it, say so; Enter again sends it.
                self.unknown_once = stripped
                self.close_chooser()
                await self.note(f"{word} is not a command. Enter again sends it as a message; "
                                "/ lists the commands.")
                return
        self.unknown_once = None
        if stripped.startswith("//"):
            text = text.lstrip()[1:]
        self.composer.set_value("")
        self.composer.remember(message.text)
        self.ws.remember(message.text)
        if self.ws.busy:
            if self.queued is None:
                self.queued = text
                self.show_queue()
            else:
                self.composer.set_value(text)
                self.bell()
            return
        self.close_chooser()
        await self.start_turn(text)

    async def start_turn(self, text):
        self.transcript.follow(force=True)
        await self.add(UserMessage(text, self.glyphs))
        self.run_turn(text)

    @work(group="turn", exclusive=True)
    async def run_turn(self, prompt):
        self.busy_since = time.monotonic()
        turn_agent = self.ws.agent               # the turn keeps its own agent
        self.activity = "starting"           # until the agent says anything
        self.turn_over = False               # set when the agent's process has ended
        self.tool_rows = {}
        self.update_placeholder()
        self.refresh_status()
        reply = None
        done = None
        clean_end = False
        try:
            async for event in self.ws.send(prompt):
                if self.activity == "starting" and not isinstance(event, SessionStarted):
                    self.activity = "working"        # the agent has answered
                if isinstance(event, SessionStarted):
                    if self.ws.session not in self.closing_transcript:
                        self.closing_transcript.append(self.ws.session)
                elif isinstance(event, events.Model):
                    self.reported_model[self.ws.session] = one_line(event.name, 80)
                elif isinstance(event, events.TextDelta):
                    if reply is None or not reply.streaming:
                        reply = await self.add(Reply(streaming=True))
                    self.activity = "writing"
                    await reply.write(event.text)
                elif isinstance(event, events.Text):
                    if reply is not None and reply.streaming and event.text.startswith(reply.source[:40]):
                        await reply.finish(event.text)
                    else:
                        if reply is not None and reply.streaming:
                            await reply.finish()
                        reply = await self.add(Reply(streaming=False))
                        await reply.finish(event.text)
                    self.activity = "working"
                elif isinstance(event, events.Tool):
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    row = self.tool_rows.get(event.id)
                    if row is None:
                        row = ToolRow(event, self.glyphs)
                        if isinstance(self.last_item, ToolRow):
                            row.add_class("tight")
                        self.tool_rows[event.id] = row
                        await self.add(row)
                    row.apply(event)
                    running = [r.tool_name for r in self.tool_rows.values() if r.state == "running"]
                    self.activity = running[-1] if running else "working"
                elif isinstance(event, events.Notice):
                    # Config warnings repeat every turn; show each once per run.
                    if event.level in ("warn", "config") and event.text in self.seen_notices:
                        continue
                    self.seen_notices.add(event.text)
                    if event.level == "config":
                        await self.add(config_line(self.glyphs, event.text))
                    elif event.level == "warn":
                        await self.add(warn_line(self.glyphs, event.text))
                    else:
                        await self.note(event.text)
                elif isinstance(event, events.Error):
                    await self.add(error_line(self.glyphs, event.text, event.detail))
                elif isinstance(event, events.Done):
                    done = event
                elif isinstance(event, events.Exit):
                    self.turn_over = True
                    if self.ws.session and self.ws.session not in self.closing_transcript:
                        self.closing_transcript.append(self.ws.session)     # resumed ones too
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    for row in self.tool_rows.values():
                        row.stop()
                    await self.turn_footer(event, done, partial=reply is not None and done is None)
                    clean_end = (event.code == 0 and not event.interrupted
                                 and done is not None and done.ok)
                    if event.delivered is False:
                        self.give_back(prompt)          # the agent never had it: it is yours again
                self.refresh_status()
        except ProtocolError as exc:
            # Nothing ran: say why, and give the message back so it is not lost.
            from workspace import NeedsTrust, StoppedBeforeStart
            from sessions import StaleSession
            if isinstance(exc, StoppedBeforeStart):
                await self.note(str(exc))
            else:
                await self.add((warn_line if isinstance(exc, NeedsTrust) else error_line)(self.glyphs, str(exc)))
            self.give_back(prompt)
            # Following the suggestion must not cost the draft: the question opens right here.
            if isinstance(exc, NeedsTrust):
                # Config too large to bind asks before every message: the full screen once, then short.
                again = exc.state == "unbindable" and exc.folder in self.unbindable_shown
                if exc.state == "unbindable":
                    self.unbindable_shown.add(exc.folder)
                await self.show_trust(exc.folder, compact=again)
            elif isinstance(exc, StaleSession):
                self.ask_new_conversation()
        except Exception as exc:  # keep the app alive; show what broke
            await self.add(error_line(self.glyphs, f"Turn failed inside XFRAME: {exc.__class__.__name__}",
                                      one_line(exc, 300)))
            if not self.turn_over:
                self.give_back(prompt)       # it may never have reached the agent: keep the text
        finally:
            self.busy_since = None
            self.turns_finished += 1
            self.idle_state = "ready"
            closing = self._closing or self._closed      # the widgets may already be gone
            if not closing:
                try:
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    self.update_placeholder()
                    self.refresh_status()
                except NoMatches:
                    closing = True
        if closing:
            return
        if not clean_end:
            # A model named by a turn that did not complete is not "the model in use".
            self.reported_model.pop(self.ws.session, None)
            if self.turn_over:
                # It ran and failed: the login or the agent may have changed under it. Ask again.
                self.check_agents([turn_agent], again=True)
        self.refresh_facts()              # the welcome block too: a turn may have reported usage
        self.refresh_usage([self.ws.agent])
        await self.after_turn(clean_end)

    def give_back(self, prompt):
        """Put a message that never ran back in the input (in front of anything typed since)."""
        current = self.composer.text
        if prompt.strip() and prompt.strip() not in current:
            self.composer.set_value(prompt + ("\n" + current if current.strip() else ""))

    async def after_turn(self, clean_end):
        """Send the queued message after a clean turn; otherwise keep it as a draft."""
        if self.queued is None:
            return
        text, self.queued = self.queued, None
        self.show_queue()
        if clean_end:
            await self.start_turn(text)
            return
        current = self.composer.text
        self.composer.set_value(text + ("\n" + current if current.strip() else ""))
        await self.note("The turn did not finish cleanly; your queued message is back in the input.")

    async def turn_footer(self, exit_event, done, partial=False):
        agent = self.ws.turn_agent or self.ws.agent
        shown = self.ws.status(agent)
        account = dict(shown.account or {})
        if shown.folder_login:
            account["billed"] = True        # an approved folder's own key: its cost is real
        dropped = partial and exit_event.interrupted and agents.get(agent).keeps_partial_reply is False
        line = turn_end(self.glyphs, agents.name(agent), exit_event.seconds, exit_event.tools,
                        exit_event.interrupted, done, show_cost=account.get("billed") is True,
                        partial_dropped=dropped)
        if line is not None:
            await self.add(line)

    # -- native handoff -------------------------------------------------------
    def action_native(self):
        self.finish_intro()
        if self.ws.busy:
            self.bell()
            self.run_worker(self.note("A reply is running. Press esc to stop it before ctrl+t."))
            return
        self.close_chooser()
        self.native_handoff()

    @work(group="native", exclusive=True)
    async def native_handoff(self):
        name = self.ws.name
        agent = self.ws.agent
        try:
            argv, cwd, lock = await self.ws.prepare_native()
        except (ProtocolError, OSError) as exc:
            from workspace import NeedsTrust
            if isinstance(exc, NeedsTrust):
                await self.add(warn_line(self.glyphs, str(exc)))
                await self.show_trust(exc.folder)
            else:
                await self.add(error_line(self.glyphs, str(exc)))
            return
        started = time.monotonic()
        code, tail = None, ""
        if self.ws.session not in self.closing_transcript:
            self.closing_transcript.append(self.ws.session)
        try:
            with self.suspend():
                code, tail = sessions.run_native(argv, cwd, tuple(h.fileno() for h in lock.handles))
        except SuspendNotSupported:
            self.ws.finish_native(lock, None, 0)
            await self.add(error_line(self.glyphs, "Native handoff needs a real terminal."))
            return
        except OSError as exc:
            self.ws.finish_native(lock, None, 0)
            await self.add(error_line(self.glyphs, f"Could not start {name}: {exc}"))
            return
        seconds = time.monotonic() - started
        session = self.ws.session
        grew, error = self.ws.finish_native(lock, code, seconds)
        g = self.glyphs
        if grew:
            parts = [f"continued in {name}'s terminal", f"exit {code}", duration(seconds), session[:8]]
        elif grew is False:
            parts = [f"opened {name}'s terminal", "nothing was sent", f"exit {code}", duration(seconds)]
        else:
            parts = [f"opened {name}'s terminal", f"exit {code}", duration(seconds), session[:8]]
        await self.add(Line("", Text(f" {g.dot} ".join(parts), style=DIM if code == 0 else WARN)))
        if code and seconds < 10:
            # It failed fast; its own words were on the terminal and the redraw wiped them.
            lines = [line for line in clean(tail).splitlines() if line.strip()][-4:]
            from agents.base import exit_words
            await self.add(error_line(g, f"{name} {exit_words(code)} right away",
                                      "\n".join(lines) or "it wrote nothing to stderr"))
        if self.ws.session is None:
            await self.note("Nothing was said in that conversation, so it is not kept in /sessions.")
        if error:
            await self.add(warn_line(g, f"Could not save to history: {one_line(error, 120)}"))
        self.transcript.follow(force=True)
        self.refresh_status()
        # In its own terminal the user may have logged in or out: check that agent again.
        self.check_agents([agent], again=True)
