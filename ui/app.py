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
                      ReplyBlock, UserMessage, Welcome, config_line, cut, error_line, footer_line, reply_from_text,
                      info_line, warn_line)
from ui.theme import (ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, LINE, PLAIN, THEME, WARN, Glyphs, agent_style,
                      unicode_ok)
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


def turn_end(g, name, seconds, tool_count, interrupted, done, show_cost=False, partial_dropped=False,
             agent=None):
    """The line that closes a turn: who spoke (in the agent's colour), how long, tools, and
    cost/tokens when reported."""
    if interrupted:
        dropped = f" {g.dot} the partial reply above was not kept by {name}" if partial_dropped else ""
        text = Text(name, style=agent_style(agent) if agent else DIM)
        text.append(f" {g.dot} interrupted {g.dot} {duration(seconds)}{dropped}", style=DIM)
        return Line(g.stop, text, glyph_style=WARN)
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
    if agent is None:
        return footer_line(g, parts)
    text = Text(parts[0], style=agent_style(agent))
    text.append(f" {g.dot} " + f" {g.dot} ".join(parts[1:]), style=DIMMER)
    return Line("", text)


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
        line = turn_end(g, name, seconds, len(tools), end.get("interrupted"), done, show_cost,
                        agent=row["agent"] if agents.known(row["agent"]) else None)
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
        row = sessions.get_session(ws.db, ws.session) if ws.session else None
        title = one_line(row["title"], 200) if row else ""
        chat = (Text(cut(title, 32, g.ellipsis), style=DIM) if title else Text("new chat", style=DIMMER))
        items = [  # in display order; (priority: lower is kept longer, text). The agent and its
            # model are on the tab bar.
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
    """The pane's waiting messages, oldest first, right above the input."""
    DEFAULT_CSS = "QueuedLine { height: auto; width: 1fr; display: none; }"


QUEUE_CAP = 20


def tab_order():
    """The agents left to right on the tab bar (each adapter's tab_position)."""
    ids = agents.ids()
    return sorted(ids, key=lambda key: (agents.get(key).tab_position, ids.index(key)))


class Pane:
    """One agent's chat in this window, kept alive while another is shown: its own workspace
    (agent, chat, running reply), transcript (and scroll position), draft and waiting
    messages."""

    def __init__(self, key, ws):
        self.key = key
        self.ws = ws
        self.transcript = None
        self.welcome = None
        self.busy_since = None
        self.activity = ""
        self.turn_over = True
        self.tool_rows = {}
        self.last_item = None
        self.block = None             # the ReplyBlock of the running turn
        self.queue = []               # waiting messages, oldest first (never stored)
        self.paused = False           # a turn did not end cleanly: the queue waits for Enter
        self.draft = ("", {})
        self.unseen = False           # a reply finished while another pane was shown
        self.grew_hidden = False
        self.idle_state = "ready"


def _pane_attribute(name):
    """App attributes that belong to the pane shown now."""
    return property(lambda self: getattr(self.pane, name),
                    lambda self, value: setattr(self.pane, name, value))


class TabBar(Static):
    """The first two rows: one tab per agent (state, name, model · effort, waiting messages),
    the shown one bold in its agent's colour over a heavy rule, the rest quiet."""
    DEFAULT_CSS = "TabBar { height: 2; width: 1fr; }"

    def tab(self, key):
        app = self.app
        g = app.glyphs
        pane = app.panes[key]
        current = key == app.current
        status = pane.ws.status(key)
        piece = Text(" ")
        if pane.busy_since is not None:
            piece.append(g.spin(app.frame), style=WARN)
            piece.append(" " + duration(time.monotonic() - pane.busy_since), style=DIM)
        elif pane.unseen:
            piece.append(g.ok + " new reply", style=ACCENT_BOLD)
        elif status.state == "ready":
            piece.append(g.dot_on, style=ACCENT)
        elif status.state == "checking":
            piece.append(g.dot_off + " checking" + g.ellipsis, style=DIMMER)
        else:
            piece.append(g.warn + " " + status.state, style=WARN)
        piece.append(" " + agents.name(key), style=agent_style(key, bold=True) if current else DIM)
        model = app.shown_model(key)
        if model:
            piece.append("  " + model, style=DIMMER)
        if pane.queue:
            piece.append(f"  +{len(pane.queue)}", style=DIM)
        piece.append(" ")
        return piece

    def render(self):
        app = self.app
        g = app.glyphs
        width = max(1, self.size.width)
        top, rule = Text(no_wrap=True, overflow="ellipsis"), Text(no_wrap=True)
        quiet = LINE
        for index, key in enumerate(tab_order()):
            piece = self.tab(key)
            if index:
                top.append("  ")
                rule.append(g.tab_off * 2, style=quiet)
            top.append_text(piece)
            current = key == app.current
            rule.append((g.tab_on if current else g.tab_off) * piece.cell_len,
                        style=agent_style(key) if current else (DIM if app.switch_mode else quiet))
        if app.switch_mode:
            order = tab_order()
            index = order.index(app.switch_origin or app.current)
            left, right = order[max(0, index - 1)], order[min(len(order) - 1, index + 1)]
            keys = Text()
            keys.append(("←" if g.fancy else "left") + " ", style=BOLD)
            keys.append(agents.name(left) + " program   ", style=agent_style(left, True))
            keys.append(("→" if g.fancy else "right") + " ", style=BOLD)
            keys.append(agents.name(right) + " program   ", style=agent_style(right, True))
            keys.append(g.up_down + " model ", style=BOLD)
            gap = width - top.cell_len - keys.cell_len
            top.append(" " * max(2, gap))
            top.append_text(keys)
        top.truncate(width, overflow="ellipsis")
        if rule.cell_len < width:
            rule.append(g.tab_off * (width - rule.cell_len), style=quiet)
        rule.truncate(width)
        top.append("\n")
        top.append_text(rule)
        return top


class XframeApp(Actions, App):
    # The pane shown now owns these (each agent's pane keeps its own while hidden).
    busy_since = _pane_attribute("busy_since")
    activity = _pane_attribute("activity")
    turn_over = _pane_attribute("turn_over")
    tool_rows = _pane_attribute("tool_rows")
    last_item = _pane_attribute("last_item")
    idle_state = _pane_attribute("idle_state")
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
        first = Workspace(db, path)
        self.panes = {}
        for key in tab_order():
            ws = first if key == first.agent else Workspace(db, path)
            ws.agent = key
            ws._views = first._views          # what folders change is known once, for every pane
            ws.switch_pane = self.show_pane
            self.panes[key] = Pane(key, ws)
        self.current = first.agent if first.agent in self.panes else tab_order()[0]
        self.glyphs = Glyphs(unicode_ok())
        self.frame = 0
        self.exit_armed = 0.0
        self._phase_shown = False
        self.opened_with = ""
        self.hung_up = False
        self.unbindable_shown = set()
        self.turns_finished = 0
        self.seen_notices = set()
        self.ask = None
        self.reported_model = {}     # session id -> model the stream reported
        self.flow = None
        self.leave_armed = 0.0
        self.unknown_once = None     # an unknown /word Enter was pressed on once
        self.groups_to_stop = set()  # process groups of turns stopped on the way out
        self.leaving = False
        self.closing_transcript = []     # sessions this run touched, printed after exit
        self.model_changed = {}          # agent -> True: chosen during a reply, shown for the next one
        self.switch_mode = False         # Tab held or tapped: arrows open a program or change the model
        self.switch_timer = None
        self.switch_tap_timer = None
        self.switch_origin = None
        self.switch_tapped = False

    # -- layout ---------------------------------------------------------------
    @property
    def pane(self):
        return self.panes[self.current]

    @property
    def ws(self):
        return self.pane.ws

    @property
    def welcome(self):
        return self.pane.welcome

    def pane_of(self, key):
        return self.panes.get(key)

    def compose(self):
        from ui import banners
        tip = banners.tip()
        facts = self.facts(probe=False)
        yield TabBar(id="tabs")
        for key, pane in self.panes.items():
            pane.welcome = Welcome(self.glyphs, pane.ws.path, facts, tip=tip)
            pane.transcript = Transcript(id=f"transcript-{key}", classes="transcript")
            pane.transcript.display = key == self.current
            with pane.transcript:
                yield pane.welcome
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
        return self.pane.transcript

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
        for pane in self.panes.values():
            pane.transcript.vertical_scrollbar.renderer = (QuietScrollBar if self.glyphs.fancy
                                                           else AsciiScrollBar)
        self.update_prompt()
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
        for pane in self.panes.values():
            turn = pane.ws.turn
            if turn is not None and turn.process is not None and turn.process.returncode is None:
                events.kill_group(turn.process.pid, signal.SIGTERM)
                self.groups_to_stop.add(turn.process.pid)
            pane.ws.interrupt()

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
        self.leaving = True                       # nothing more is drawn from here on
        self.stop_turn_group()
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
        for key in self.panes:
            self.workers.cancel_group(self, f"turn-{key}")   # last events must not draw on a closing screen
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
        for pane in self.panes.values():
            pane.welcome.set_facts(facts)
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
    def busy_panes(self):
        return [pane for pane in self.panes.values() if pane.ws.busy or pane.busy_since is not None]

    def tick(self):
        self.frame += 1
        busy = [pane for pane in self.panes.values() if pane.busy_since is not None]
        if busy:
            if self.frame % 2 == 0:
                for pane in busy:
                    for row in pane.tool_rows.values():
                        row.tick(self.frame)
            # A streaming reply grows without new widgets: start following once it overflows.
            # (If the user scrolled up, Textual has released the anchor and this leaves it alone.)
            if self.busy_since is not None:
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
            self.query_one(TabBar).refresh()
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
        pane = self.panes.get(agent, self.pane)
        ws = pane.ws
        adapter = agents.get(agent)
        caps = ws.agent_info(agent)
        chosen = ws.model(agent) if caps.model else None          # only what is really passed
        chosen_effort = ws.effort(agent) if caps.effort else None
        reported = None
        if pane.busy_since is not None and ws.session and not self.model_changed.get(agent):
            reported = self.reported_model.get(ws.session)     # the running turn's own report
        elif adapter.conversation_keeps_model and ws.session:
            if ws.session not in self.reported_model:
                self.reported_model[ws.session] = history.last_model(ws.db, ws.session)
            reported = self.reported_model.get(ws.session)
        said_model, _, said_effort = (reported or "").partition(" · ")
        status = status or ws.status(agent)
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
        if self.switch_mode:
            return [f"{g.left_right} open its program", f"{g.up_down} model", "esc done"]
        switch = (["tab agent", f"tab+{g.left_right} open its program"] if len(agents.ids()) > 1
                  else [f"tab+{g.left_right} open its program"])
        esc = "esc take back last waiting" if self.pane.queue else "esc interrupt"
        if self.busy_since is not None:
            if self.composer.text.strip():
                return [f"{g.enter} queues", esc]
            return [esc, *switch, f"tab+{g.up_down} model"]
        if self.pane.queue:
            return [f"{g.enter} sends the next", "esc take back last waiting", *switch]
        if self.composer.text.strip():
            return [f"{g.enter} send", *switch, "ctrl+j newline"]
        caps = agents.get(self.ws.agent).capabilities(self.ws.db, probe=False)
        native = ["ctrl+t native"] if caps is None or caps.native else []
        return [*switch, f"tab+{g.up_down} model", "/ commands", *native]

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
        self.update_prompt()

    def update_prompt(self):
        """The input's marker in the shown pane's agent colour."""
        try:
            self.query_one("#prompt", Gutter).update(Text(self.glyphs.prompt, style=agent_style(self.current, True)))
        except NoMatches:
            pass

    def show_queue(self):
        """The shown pane's waiting messages, oldest first: one line each, numbered; more than
        four: the first three, then how many more."""
        line = self.query_one("#queued", QueuedLine)
        queue = self.pane.queue
        if not queue:
            line.display = False
        else:
            shown = queue if len(queue) <= 4 else queue[:3]
            text = Text()
            for number, message in enumerate(shown, 1):
                first = message.strip().splitlines()[0] if message.strip() else ""
                text.append(f"  {number} waiting  ", style=DIM)
                text.append(cut(first, max(4, self.size.width - 16), self.glyphs.ellipsis), style=DIMMER)
                text.append("\n")
            if len(queue) > len(shown):
                text.append(f"  +{len(queue) - len(shown)} more waiting\n", style=DIM)
            text.rstrip()
            line.update(text)
            line.display = True
        self.update_placeholder()
        self.refresh_status()

    # -- transcript -----------------------------------------------------------
    async def add(self, widget, pane=None):
        """Into a pane's transcript (the shown one unless named); inside its running turn's
        block when there is one."""
        if self.leaving:
            raise asyncio.CancelledError()        # leaving: the turn's last events are not drawn
        pane = pane or self.pane
        if pane.block is not None and pane.block.is_attached:
            await pane.block.mount(widget)
        else:
            await pane.transcript.mount(widget)
        pane.last_item = widget
        if pane is self.pane:
            pane.transcript.call_after_refresh(pane.transcript.follow)
        else:
            pane.grew_hidden = True
        return widget

    async def note(self, text, tight=False, pane=None):
        await self.add(info_line(self.glyphs, text, tight), pane)

    async def chat_header(self, title, detail="", pane=None):
        """A chat starts on a clean area with a header saying which chat it is."""
        await self.clear_transcript(pane)
        text = Text(title, style=BOLD)
        if detail:
            text.append("\n" + detail, style=DIMMER)
        await self.add(Line(self.glyphs.bar, text, glyph_style=ACCENT), pane)

    async def clear_transcript(self, pane=None):
        """Remove everything after the welcome block (switching conversations)."""
        pane = pane or self.pane
        await pane.transcript.query("ReplyBlock, Item").remove()
        pane.last_item = None
        pane.block = None

    # -- keys -----------------------------------------------------------------
    def composer_key(self, key):
        """Keys the chooser takes before the text area. Returns True when handled."""
        self.finish_intro()       # any key ends the opening animation; the key still counts
        chooser = self.chooser
        if self.switch_mode:
            if key == "tab":
                self.keep_switch_mode()              # the key repeat of a held Tab: ignored
                return True
            if key in ("left", "right"):
                self.switch_open_program(key)
                return True
            if key in ("up", "down"):
                self.switch_step_model(-1 if key == "up" else 1)
                return True
            self.end_switch_mode()                   # any other key: handled as usual
        if not chooser.is_open:
            if key == "tab" and self.ask is None:
                self.start_switch_mode()             # Tab (held or tapped) + arrows: agent and model
                return True
            if key == "tab":
                return True                          # in a question Tab does nothing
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
        if self.switch_mode:
            self.end_switch_mode()                  # Esc only leaves the mode
            return
        if self.chooser.is_open:
            kind = self.chooser.picker.kind
            keeps = self.chooser.picker.keeps_input
            self.close_chooser()
            if not keeps and (kind != "palette" or self.composer.text.startswith("/")):
                self.composer.set_value("")
            self.flow = None
        elif self.ask is not None:
            self.cancel_ask()
        elif self.pane.queue:
            # The newest waiting message comes back (into an empty input); nothing is interrupted.
            text = self.pane.queue.pop()
            if not self.composer.document.text:
                self.composer.set_value(text)
            if not self.pane.queue:
                self.pane.paused = False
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
            if self.leaving_needs_asking():
                self.run_worker(self.leave_now())         # another pane's reply: stopped, then out
            else:
                self.exit()
        else:
            self.exit_armed = time.monotonic()
            self.refresh_status()

    def action_ctrl_d(self):
        self.finish_intro()
        if self.composer.text:
            self.composer.action_delete_right()
        elif self.leaving_needs_asking():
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

    # -- switch mode: Tab held (its key repeat) or tapped, then arrows -----------
    SWITCH_MODE_SECONDS = 1.2

    TAP_SECONDS = 0.25

    def start_switch_mode(self):
        """Tab: the mode is on at once. No arrow within a quarter second: it was a tap, and the
        pane switches to the next agent. A terminal cannot see a key held or released, so a
        held Tab is its key repeat, ignored while the mode is on."""
        self.switch_mode = True
        self.switch_origin = self.current
        self.switch_tapped = False
        self.switch_tap_timer = self.set_timer(self.TAP_SECONDS, self.switch_tap)
        self.keep_switch_mode()

    def switch_tap(self):
        self.switch_tap_timer = None
        if not self.switch_mode:
            return
        self.switch_tapped = True
        order = tab_order()
        if len(order) > 1:
            target = order[(order.index(self.current) + 1) % len(order)]
            if self.refusal(target):
                self.run_worker(self.note(self.refusal(target)))
            else:
                self.show_pane(target)
        self.keep_switch_mode(1.0)

    def refusal(self, key):
        """Why that agent's pane is not shown (it cannot be used here), or ""."""
        status = self.panes[key].ws.status(key)
        if status.state in ("not installed", "not logged in", "cannot start"):
            return (f"Not switched: {agents.name(key)} is {status.state}"
                    + (f" ({status.reason})" if status.reason else "") + ".")
        return ""

    def cancel_tap(self):
        if self.switch_tap_timer is not None:
            self.switch_tap_timer.stop()
            self.switch_tap_timer = None

    def switch_open_program(self, key):
        """Tab + Left/Right: the agent of that side's own program (what ctrl+t does) on its
        pane's chat; Left is the leftmost tab's neighbour of where Tab was pressed, Right the
        other way (with two agents: Left is Codex, Right is Claude Code)."""
        self.cancel_tap()
        order = tab_order()
        index = order.index(self.switch_origin)
        target = order[max(0, index - 1)] if key == "left" else order[min(len(order) - 1, index + 1)]
        self.end_switch_mode()
        if self.refusal(target):
            self.run_worker(self.note(self.refusal(target).replace("Not switched", "Not opened")))
            return
        self.show_pane(target)                   # back from the program on THAT agent's pane
        self.action_native()

    def switch_step_model(self, step):
        """Tab + Up/Down (or the wheel): the model of the pane Tab was pressed on."""
        self.cancel_tap()
        if self.current != self.switch_origin:
            self.show_pane(self.switch_origin)
        self.step_model(step)
        self.keep_switch_mode()

    def keep_switch_mode(self, seconds=None):
        if self.switch_timer is not None:
            self.switch_timer.stop()
        self.switch_timer = self.set_timer(seconds or self.SWITCH_MODE_SECONDS, self.end_switch_mode)
        self.refresh_status()

    def end_switch_mode(self):
        self.cancel_tap()
        if self.switch_timer is not None:
            self.switch_timer.stop()
            self.switch_timer = None
        if self.switch_mode:
            self.switch_mode = False
            self.refresh_status()

    def show_pane(self, key):
        """Show another agent's pane, exactly as it was left: nothing is redrawn or replayed.
        Allowed any time, also while replies run (they keep streaming into their own pane)."""
        if key == self.current or key not in self.panes:
            return
        self.finish_intro()
        if self.chooser.is_open:
            self.close_chooser()
        old = self.pane
        old.draft = self.composer.snapshot()
        new = self.panes[key]
        new.transcript.display = True
        old.transcript.display = False
        self.current = key
        new.unseen = False
        self.composer.restore(new.draft)
        sessions.set_setting(self.ws.db, "last_agent", key)
        if new.grew_hidden:
            new.grew_hidden = False
            new.transcript.call_after_refresh(new.transcript.follow)
        self.exit_armed = 0.0
        self.show_queue()
        self.update_placeholder()
        self.refresh_status()

    def model_choices(self):
        """The current agent's model list, as /model shows it: Default ("") first."""
        info = self.ws.agent_info()
        current = self.ws.model() or ""
        values = ["", *info.model_aliases]
        if current and current not in values:
            values.append(current)
        return values, current

    def step_model(self, step):
        """Tab + Up/Down (or the mouse wheel in switch mode): the previous or next model of the
        shown agent, no wrap; shown on its tab at once, it applies from the next message."""
        if not self.ws.agent_info().model:
            self.bell()
            return
        values, current = self.model_choices()
        index = values.index(current) + step if current in values else 0
        if not 0 <= index < len(values):
            self.bell()
            return
        self.apply_model(values[index])
        if self.busy_since is not None:
            self.run_worker(self.note("Model for " + self.ws.name + ": " + (values[index] or "default")
                                      + ", from your next message."))

    def apply_model(self, value):
        self.ws.set_model(value)
        if self.busy_since is not None:
            self.model_changed[self.current] = True     # the running reply keeps its own
        self.reported_model[self.ws.session] = ""        # your choice, until a turn reports
        self.refresh_status()

    async def switch_agent(self, key):
        """/claude, /codex: show that agent's pane."""
        if key == self.current:
            await self.note(f"{agents.name(key)} is already the agent here.")
            return
        if self.refusal(key):
            await self.note(self.refusal(key))
            return
        self.show_pane(key)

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
            self.show_pane(value)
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
        """Open a saved chat in ITS agent's pane and show that pane."""
        row = sessions.get_session(self.ws.db, native_id)
        pane = self.panes.get(row["agent"]) if row is not None else None
        if pane is not None and pane.ws.busy:
            await self.note(f"A reply is running in {agents.name(pane.key)}'s pane. Press esc there to stop it first.")
            return
        try:
            row = (pane.ws if pane is not None else self.ws).resume(native_id)
        except ProtocolError as exc:
            await self.add(error_line(self.glyphs, str(exc)))
            return
        if pane is not None and pane.key != self.current:
            self.show_pane(pane.key)
        if pane is not None:
            pane.queue.clear()
            pane.paused = False
            self.show_queue()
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
            items = render_turn(g, row, logged, sessions.is_locked(native_id), billed[row["agent"]])
            for previous, widget in zip(items, items[1:]):
                if isinstance(widget, ToolRow) and isinstance(previous, ToolRow):
                    widget.add_class("tight")
            asked = [w for w in items if isinstance(w, UserMessage)]
            said = [w for w in items if not isinstance(w, UserMessage)]
            widgets.extend(asked)
            if said:
                widgets.append(ReplyBlock(row["agent"], g, *said))     # the agent's bar down its side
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
    # Switching panes (/claude, /codex), /model and /effort are fine: they act on other panes or
    # on the next message only.
    BUSY_REFUSED = {"/new", "/sessions", "/native", "/trust"}

    @guarded
    async def command(self, name, argument):
        name = ALIASES.get(name, name)
        if name in RETIRED:
            await self.note(retired_hint(name))
            return
        switch = agent_commands().get(name)
        if self.ws.busy and name in self.BUSY_REFUSED:
            await self.note(f"A reply is running: {name} waits until it ends. Press esc to stop it first.")
            if not self.composer.text.strip():
                self.composer.set_value(f"{name} {argument}".rstrip() + " ")     # kept for when it ends
            return
        if name == "/exit" and self.leaving_needs_asking():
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

    def leaving_needs_asking(self):
        """A reply that is really running (not only its bookkeeping) or a waiting message."""
        return any((pane.ws.busy and not pane.turn_over) or pane.queue for pane in self.panes.values())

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
        running = [agents.name(p.key) for p in self.panes.values() if p.ws.busy and not p.turn_over]
        parts = []
        if running:
            parts.append(f"{' and '.join(running)} {'is' if len(running) == 1 else 'are'} replying")
        for pane in self.panes.values():
            if pane.queue:
                count = len(pane.queue)
                parts.append(f"{count} message{'s' if count != 1 else ''} still waiting for {agents.name(pane.key)}")
        await self.note(f"{'; '.join(parts).capitalize()}. {how} again within 3 seconds stops "
                        f"{'them' if len(parts) > 1 or len(running) > 1 else 'it'} and leaves.")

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
            ("enter", "send; while a reply runs, the message waits its turn (up to 20)"),
            ("ctrl+j", "new line (also alt+enter, or \\ then enter)"),
            (g.up_down, "previous and next input"),
            ("esc", "close a list; take back the newest waiting message; interrupt the reply"),
            ("tab", "the other agent's chat, exactly as you left it (replies keep running)"),
            ("", f"hold Tab (or tap it) and press {'←' if g.fancy else 'left'} (Codex) or "
                 f"{'→' if g.fancy else 'right'} (Claude Code) to open that agent's own program,"),
            ("", f"{'↑' if g.fancy else 'up'} or {'↓' if g.fancy else 'down'} to change that agent's model"),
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
            if self.pane.queue and not self.ws.busy:
                await self.send_next(self.pane)       # a paused queue: Enter sends the next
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
        pane = self.pane
        if self.ws.busy or pane.queue:
            # A reply is running (or messages wait after one that did not end cleanly): this one
            # waits its turn. Nothing is cut off or replaced.
            if len(pane.queue) >= QUEUE_CAP:
                self.composer.set_value(text)
                self.bell()
                await self.note(f"{QUEUE_CAP} messages are already waiting: this one stays in the input.")
                return
            pane.queue.append(text)
            self.show_queue()
            if not self.ws.busy:
                await self.send_next(pane)           # paused: Enter sends the next one
            return
        self.close_chooser()
        await self.start_turn(text)

    async def start_turn(self, text, pane=None):
        pane = pane or self.pane
        if pane is self.pane:
            pane.transcript.follow(force=True)
        pane.block = None
        await self.add(UserMessage(text, self.glyphs), pane)
        # Everything the agent shows for this turn goes in one block with its colour bar.
        pane.block = ReplyBlock(pane.key, self.glyphs)
        await pane.transcript.mount(pane.block)
        self.run_turn(text, pane)

    def run_turn(self, prompt, pane=None):
        """Each pane runs its own turn: two agents may reply at the same time."""
        pane = pane or self.pane
        pane.busy_since = time.monotonic()      # busy from now (the worker starts a moment later)
        pane.activity = "starting"
        self.run_worker(self._run_turn(prompt, pane), group=f"turn-{pane.key}", exclusive=True)

    async def _run_turn(self, prompt, pane):
        ws = pane.ws
        pane.busy_since = time.monotonic()
        turn_agent = ws.agent                    # the turn keeps its own agent
        pane.activity = "starting"           # until the agent says anything
        pane.turn_over = False               # set when the agent's process has ended
        pane.tool_rows = {}
        self.model_changed.pop(pane.key, None)
        self.update_placeholder()
        self.refresh_status()
        reply = None
        done = None
        clean_end = False

        async def add(widget):
            return await self.add(widget, pane)

        try:
            async for event in ws.send(prompt):
                if pane.activity == "starting" and not isinstance(event, SessionStarted):
                    pane.activity = "working"        # the agent has answered
                if isinstance(event, SessionStarted):
                    if ws.session not in self.closing_transcript:
                        self.closing_transcript.append(ws.session)
                elif isinstance(event, events.Model):
                    self.reported_model[ws.session] = one_line(event.name, 80)
                elif isinstance(event, events.TextDelta):
                    if reply is None or not reply.streaming:
                        reply = await add(Reply(streaming=True))
                    pane.activity = "writing"
                    await reply.write(event.text)
                elif isinstance(event, events.Text):
                    if reply is not None and reply.streaming and event.text.startswith(reply.source[:40]):
                        await reply.finish(event.text)
                    else:
                        if reply is not None and reply.streaming:
                            await reply.finish()
                        reply = await add(Reply(streaming=False))
                        await reply.finish(event.text)
                    pane.activity = "working"
                elif isinstance(event, events.Tool):
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    row = pane.tool_rows.get(event.id)
                    if row is None:
                        row = ToolRow(event, self.glyphs)
                        if isinstance(pane.last_item, ToolRow):
                            row.add_class("tight")
                        pane.tool_rows[event.id] = row
                        await add(row)
                    row.apply(event)
                    running = [r.tool_name for r in pane.tool_rows.values() if r.state == "running"]
                    pane.activity = running[-1] if running else "working"
                elif isinstance(event, events.Notice):
                    # Config warnings repeat every turn; show each once per run.
                    if event.level in ("warn", "config") and event.text in self.seen_notices:
                        continue
                    self.seen_notices.add(event.text)
                    if event.level == "config":
                        await add(config_line(self.glyphs, event.text))
                    elif event.level == "warn":
                        await add(warn_line(self.glyphs, event.text))
                    else:
                        await self.note_in(pane, event.text)
                elif isinstance(event, events.Error):
                    await add(error_line(self.glyphs, event.text, event.detail))
                elif isinstance(event, events.Done):
                    done = event
                elif isinstance(event, events.Exit):
                    pane.turn_over = True
                    if ws.session and ws.session not in self.closing_transcript:
                        self.closing_transcript.append(ws.session)     # resumed ones too
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    for row in pane.tool_rows.values():
                        row.stop()
                    await self.turn_footer(event, done, partial=reply is not None and done is None, pane=pane)
                    clean_end = (event.code == 0 and not event.interrupted
                                 and done is not None and done.ok)
                    if event.delivered is False:
                        self.give_back(prompt, pane)          # the agent never had it: it is yours again
                self.refresh_status()
        except ProtocolError as exc:
            # Nothing ran: say why, and give the message back so it is not lost.
            from workspace import NeedsTrust, StoppedBeforeStart
            from sessions import StaleSession
            if isinstance(exc, StoppedBeforeStart):
                await self.note_in(pane, str(exc))
            else:
                await add((warn_line if isinstance(exc, NeedsTrust) else error_line)(self.glyphs, str(exc)))
            self.give_back(prompt, pane)
            # Following the suggestion must not cost the draft: the question opens right here.
            if isinstance(exc, NeedsTrust):
                # Config too large to bind asks before every message: the full screen once, then short.
                again = exc.state == "unbindable" and exc.folder in self.unbindable_shown
                if exc.state == "unbindable":
                    self.unbindable_shown.add(exc.folder)
                pane.block = None                  # the question is XFRAME's, not the agent's
                await self.show_trust(exc.folder, compact=again)
            elif isinstance(exc, StaleSession):
                self.ask_new_conversation()
        except Exception as exc:  # keep the app alive; show what broke
            await add(error_line(self.glyphs, f"Turn failed inside XFRAME: {exc.__class__.__name__}",
                                      one_line(exc, 300)))
            if not pane.turn_over:
                self.give_back(prompt, pane)       # it may never have reached the agent: keep the text
        finally:
            block, pane.block = pane.block, None
            if block is not None and block.is_attached and not block.children:
                block.remove()                     # nothing was shown for this turn
            pane.busy_since = None
            self.turns_finished += 1
            pane.idle_state = "ready"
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
            self.reported_model.pop(ws.session, None)
            if pane.turn_over:
                # It ran and failed: the login or the agent may have changed under it. Ask again.
                self.check_agents([turn_agent], again=True)
        self.refresh_facts()              # the welcome block too: a turn may have reported usage
        self.refresh_usage([ws.agent])
        await self.after_turn(clean_end, pane)

    def give_back(self, prompt, pane=None):
        """Put a message that never ran back in its pane's input (in front of anything typed
        since)."""
        pane = pane or self.pane
        if pane is self.pane:
            current = self.composer.text
            if prompt.strip() and prompt.strip() not in current:
                self.composer.set_value(prompt + ("\n" + current if current.strip() else ""))
            return
        shown, pastes = pane.draft
        if prompt.strip() and prompt.strip() not in shown:
            pane.draft = (prompt + ("\n" + shown if shown.strip() else ""), pastes)

    async def note_in(self, pane, text, tight=False):
        await self.note(text, tight, pane)

    async def after_turn(self, clean_end, pane):
        """After a clean turn the oldest waiting message is sent by itself; otherwise the
        queue waits (Enter sends the next, Esc takes them back)."""
        if pane is not self.pane:
            pane.unseen = True                 # a reply finished where you were not looking
            self.refresh_status()
        if not pane.queue:
            return
        if clean_end and not pane.paused:
            await self.send_next(pane)
            return
        pane.paused = True
        count = len(pane.queue)
        await self.note(f"{count} message{'s' if count != 1 else ''} waiting {self.glyphs.dot} enter sends "
                        f"the next {self.glyphs.dot} esc takes them back", pane=pane)

    async def send_next(self, pane):
        """The oldest waiting message of this pane, sent like any message."""
        if not pane.queue or pane.ws.busy:
            return
        pane.paused = False
        text = pane.queue.pop(0)
        if pane is self.pane:
            self.show_queue()
        await self.start_turn(text, pane)

    async def turn_footer(self, exit_event, done, partial=False, pane=None):
        pane = pane or self.pane
        agent = pane.ws.turn_agent or pane.ws.agent
        shown = self.ws.status(agent)
        account = dict(shown.account or {})
        if shown.folder_login:
            account["billed"] = True        # an approved folder's own key: its cost is real
        dropped = partial and exit_event.interrupted and agents.get(agent).keeps_partial_reply is False
        line = turn_end(self.glyphs, agents.name(agent), exit_event.seconds, exit_event.tools,
                        exit_event.interrupted, done, show_cost=account.get("billed") is True,
                        partial_dropped=dropped, agent=agent)
        if line is not None:
            await self.add(line, pane)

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
