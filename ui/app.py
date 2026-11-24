"""The XFRAME workspace: transcript / input / status line, top to bottom."""

import asyncio
from dataclasses import dataclass
import functools
import signal
import sqlite3
import threading
import time

from rich.text import Text
from textual import work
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
from textsafe import one_line
from ui import intro
from ui.chooser import Choice, Chooser, Picker
from ui.composer import Composer
from ui.actions import Actions
from ui.items import (usage_text, AsciiScrollBar, Gutter, Line, QuietScrollBar, Reply, Rule, ToolRow, Transcript,
                      UserMessage, Welcome, WORDMARK_WIDTH, config_line, cut, error_line, footer_line, reply_from_text,
                      info_line, warn_line)
from ui.theme import ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR, PLAIN, THEME, WARN, Glyphs, unicode_ok
from workspace import SessionStarted, Workspace, relative_time, tilde

COMMANDS = [
    ("/new", "Start a new conversation", "clear fresh reset"),
    ("/sessions", "Resume a saved conversation", "resume history"),
    ("/agents", "Switch between Claude Code and Codex", "agent switch"),
    ("/model", "Model and effort for interactive turns", "models alias"),
    ("/effort", "Effort level for interactive turns", "reasoning thinking"),
    ("/task", "Create a tracked task", "todo add"),
    ("/tasks", "Browse tracked tasks", "todo list"),
    ("/benchmark", "Run or reopen a benchmark trial", "trial bench"),
    ("/native", "Open this conversation in the agent's own terminal", "open terminal handoff tui"),
    ("/usage", "Plan usage as the agent CLIs report it", "limits quota weekly"),
    ("/help", "Keys and commands", "keys shortcuts"),
    ("/exit", "Leave XFRAME", "quit close"),
]
ALIASES = {"/resume": "/sessions", "/agent": "/agents", "/quit": "/exit", "/clear": "/new",
           "/bench": "/benchmark", "/models": "/model", "/open": "/native"}
HISTORY_TURNS = 40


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


def turn_end(g, name, seconds, tool_count, interrupted, done):
    """The line that closes a turn: who spoke, how long, tools, and cost/tokens when reported."""
    if interrupted:
        return Line(g.stop, f"{name} {g.dot} interrupted {g.dot} {duration(seconds)}",
                    glyph_style=WARN, style=DIM)
    if done is None and not tool_count:
        return None     # the error line already ends this turn; a bare "0.0s" says nothing
    parts = [name, duration(seconds)]
    if tool_count:
        parts.append(f"{tool_count} tool{'s' if tool_count != 1 else ''}")
    if done is not None and done.cost:
        parts.append(f"${done.cost:.4f}")
    if done is not None and done.tokens_in:
        parts.append(f"{tokens(done.tokens_in)} in")
    if done is not None and done.tokens_out:
        parts.append(f"{tokens(done.tokens_out)} out")
    return footer_line(g, parts)


@dataclass
class Ask:
    """The input temporarily collects a value (task objective, note, model name...)."""
    kind: str
    placeholder: str
    context: object = None


def render_turn(g, row, logged, locked_now=False):
    """Transcript items for one logged turn (history replay)."""
    name = agents.name(row["agent"])
    if row["outcome"] == "native":
        return [info_line(g, f"continued in {name}'s terminal {g.dash} not shown here")]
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
        line = turn_end(g, name, seconds, len(tools), end.get("interrupted"), done)
        if line is not None:
            items.append(line)
    elif row["outcome"] == "running" and not locked_now:
        items.append(warn_line(g, "This turn never finished: XFRAME stopped while it ran."))
    return items


class StatusLine(Static):
    """agent · model · session · task · state on the left, the keys that matter on the right.

    When space is short whole items are dropped by priority; a word is never cut.
    """
    DEFAULT_CSS = "StatusLine { height: 1; width: 1fr; }"

    def parts(self):
        app = self.app
        g = app.glyphs
        ws = app.ws
        state = Text()
        if app.busy_since is not None:
            state.append(g.spin(app.frame) + " ", style=ACCENT)
            state.append(app.activity, style=ACCENT)
            state.append(" " + duration(time.monotonic() - app.busy_since), style=DIM)
        elif app.welcome.agents is not None and not any(
                a and a.id == ws.agent and a.installed for a in app.welcome.agents):
            state.append("not installed", style=WARN)
        else:
            state.append(app.idle_state, style=DIMMER)
        model = app.shown_model()
        rows = ws.usage()
        used = usage_text(rows, g) if rows else None
        resets = None
        if rows and rows[-1]["resets_at"]:
            resets = Text(f"resets {usage_mod.when_text(rows[-1]['resets_at'])}", style=DIMMER)
        items = [  # in display order; (priority: lower is kept longer, text)
            (2, Text(ws.name)),
            (5, Text(model, style=DIM) if model else None),
            (3, Text(ws.session[:8], style=DIM) if ws.session else Text("new session", style=DIMMER)),
            (4, Text(f"task #{ws.task}", style=DIM) if ws.task else None),
            (4.5, used),
            (6, resets),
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
        everything = [("L", p, t) for p, t in left_items] + [("R", p, t) for p, t in hints]
        keep = set(range(len(everything)))

        def size(chosen):
            left = [everything[i][2] for i in sorted(chosen) if everything[i][0] == "L"]
            right = [everything[i][2] for i in sorted(chosen) if everything[i][0] == "R"]
            total = 2 + sum(t.cell_len for t in left) + 3 * max(0, len(left) - 1)
            if right:
                total += 2 + sum(t.cell_len for t in right) + 3 * (len(right) - 1) + 1
            return total

        for index in sorted(keep, key=lambda i: -everything[i][1]):
            if size(keep) <= width:
                break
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
            left.append(" " * max(2, width - left.cell_len - right.cell_len - 1))
            left.append_text(right)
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
        scrollbar-color: ansi_bright_black; scrollbar-color-hover: ansi_default;
        scrollbar-color-active: ansi_green; scrollbar-background: ansi_default;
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
        self.register_theme(THEME)
        self.theme = "xframe"
        self.ws = Workspace(db, path)
        self.glyphs = Glyphs(unicode_ok())
        self.busy_since = None
        self.activity = ""
        self.idle_state = "ready"
        self.frame = 0
        self.exit_armed = 0.0
        self.tool_rows = {}
        self.last_item = None
        self.turns_finished = 0
        self.seen_notices = set()
        self.queued = None
        self.ask = None
        self.reported_model = {}     # session id -> model the stream reported
        self.flow = None

    # -- layout ---------------------------------------------------------------
    def compose(self):
        self.welcome = Welcome(self.glyphs, self.ws.path, self.facts(probe=False))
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
        self.refresh_usage()
        if self.welcome.agents is None:
            self.probe_agents()
        elif not any(a.installed for a in self.welcome.agents):
            self.run_worker(self.no_agents_hint())

    # -- opening animation (once per launch) ----------------------------------
    def start_intro(self):
        if not intro.wanted(self.glyphs) or not self.welcome.big(self.size.width):
            return
        self.welcome.intro = intro.Intro(WORDMARK_WIDTH, 0)
        self.intro_timer = self.set_interval(1 / 30, self.intro_tick)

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

    def on_key(self, event):
        """A printable key no widget took (e.g. typed while focus is still settling at start)
        belongs in the input, never on the floor."""
        if event.is_printable and event.character:
            try:
                composer = self.composer
            except NoMatches:
                self.typeahead += event.character
                return
            event.stop()
            self.finish_intro()
            composer.focus()
            composer.insert(event.character)

    def terminate(self, number):
        """SIGTERM/SIGHUP: stop the agent's process group now, then leave cleanly."""
        turn = self.ws.turn
        if turn is not None and turn.process is not None and turn.process.returncode is None:
            events.kill_group(turn.process.pid, signal.SIGTERM)
            timer = threading.Timer(1.5, events.kill_group, (turn.process.pid, signal.SIGKILL))
            timer.daemon = True
            timer.start()
        self.exit(return_code=128 + number)

    def facts(self, probe=True):
        """What the welcome block shows. Without probing, agents come from the cache or None."""
        reports = self.ws.agents(probe)
        recent_tasks = tasks.listing(self.ws.db, self.ws.path)[:3]
        return {"agents": None if None in reports else reports, "recent": self.ws.recent(),
                "usage": {key: self.ws.usage(key) for key in agents.ids()},
                "tasks": tasks.summary(self.ws.db, self.ws.path), "recent_tasks": recent_tasks}

    @work(group="probe")
    async def probe_agents(self):
        # Probe in threads (no database there), then cache through the database here.
        await asyncio.gather(*(asyncio.to_thread(agents.get(key).capabilities) for key in agents.ids()))
        facts = self.facts(probe=True)
        self.welcome.set_facts(facts)
        if not any(a.installed for a in facts["agents"]):
            await self.no_agents_hint()
        self.update_placeholder()

    @work(group="usage", exclusive=True)
    async def refresh_usage(self, keys=None):
        """Read usage for agents that can report it without a turn (in the background)."""
        changed = False
        for key in keys or agents.ids():
            changed = await self.ws.refresh_usage(key) or changed
        if changed:
            self.welcome.facts["usage"] = {k: self.ws.usage(k) for k in agents.ids()}
            self.welcome.refresh(layout=True)
            self.refresh_status()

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

    def refresh_status(self):
        self.query_one(StatusLine).refresh()

    def shown_model(self):
        """Only a model the stream reported (now, or logged for this session), or one the user set."""
        if self.ws.session and self.ws.session not in self.reported_model:
            self.reported_model[self.ws.session] = history.last_model(self.ws.db, self.ws.session)
        return self.reported_model.get(self.ws.session) or self.ws.model()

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
        if self.composer.text.strip():
            return [f"{g.enter} send", "ctrl+j newline"]
        caps = self.ws.agent_info() if self.welcome.agents is not None else None
        return ["/ commands", "ctrl+t native"] if caps is None or caps.native else ["/ commands"]

    def update_placeholder(self):
        if self.chooser.is_open and self.chooser.picker.kind != "palette":
            text = "type to filter"
        elif self.ask is not None:
            text = self.ask.placeholder
        elif self.busy_since is not None:
            text = ""
        elif self.welcome.agents is not None and not any(a.installed for a in self.welcome.agents):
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
        await self.transcript.mount(widget)
        self.last_item = widget
        self.transcript.call_after_refresh(self.transcript.follow)
        return widget

    async def note(self, text, tight=False):
        await self.add(info_line(self.glyphs, text, tight))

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
            choice = chooser.current()
            picker = chooser.picker
            typed = self.composer.text.strip()
            if picker.kind == "palette" and (typed in ALIASES or typed in [c[0] for c in COMMANDS]):
                self.close_chooser()
                self.composer.set_value("")
                self.run_worker(self.command(typed, ""))
                return True
            if choice is None:
                if not chooser.matches and picker.kind == "palette":
                    word = self.composer.text.strip()
                    self.close_chooser()
                    self.composer.set_value("")
                    self.run_worker(self.note(f"Unknown command {word}. Type / to see the list, "
                                              "or start with // to send a message that begins with /."))
                return True
            self.on_chooser_picked(Chooser.Picked(picker, choice))
            return True
        return False

    def on_chooser_picked(self, message):
        self.close_chooser()
        self.composer.set_value("")
        self.run_worker(self.picked(message.picker.kind, message.choice.value, message.picker))

    def on_text_area_changed(self, event):
        text = self.composer.text
        chooser = self.chooser
        if chooser.is_open and chooser.picker.kind != "palette":
            chooser.filter(text)
        elif (self.ask is None and text.startswith("/") and not text.startswith("//")
              and "\n" not in text and " " not in text):
            if not chooser.is_open:
                self.open_chooser(self.palette())
            chooser.filter(text[1:])
        elif chooser.is_open:
            self.close_chooser()
        if self.exit_armed:
            self.exit_armed = 0.0
        self.refresh_status()

    def open_chooser(self, picker):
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
            self.close_chooser()
            if kind != "palette" or self.composer.text.startswith("/"):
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
            self.ws.interrupt()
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
        elif not self.ws.busy and not self.chooser.is_open and self.ask is None:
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
        return Picker("palette", "commands", rows)

    def agents_picker(self):
        choices = []
        for caps in self.ws.agents():
            if not caps.installed:
                detail, enabled = "not installed", False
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
            where = "" if row["workspace"] == self.ws.path else tilde(row["workspace"])
            task = f"task #{row['task_id']}" if row["task_id"] else ""
            choices.append(Choice(row["native_id"], [
                (agents.name(row["agent"]), DIM),
                (one_line(row["title"], 200), PLAIN),
                (row["native_id"][:8], DIMMER),
                (relative_time(row["updated"]), DIMMER),
                (task, DIMMER),
                (where, DIMMER)], search=row["native_id"] + " " + row["workspace"], name_column=1))
        return Picker("sessions", "saved conversations", choices,
                      empty="no saved conversations yet · send a message to start one")

    @guarded
    async def picked(self, kind, value, picker=None):
        if kind == "palette":
            await self.command(value, "")
        elif kind == "agents":
            if value != self.ws.agent:
                self.ws.set_agent(value)
                await self.note(f"{agents.name(value)} {self.glyphs.dot} new conversation")
            self.update_placeholder()
        elif kind == "sessions":
            await self.resume_session(value)
        else:
            await self.extra_picked(kind, value, picker)
        self.refresh_status()

    async def resume_session(self, native_id, announce=True):
        if self.ws.busy:
            await self.note("A turn is running. Press esc to interrupt it first.")
            return
        try:
            row = self.ws.resume(native_id)
        except ProtocolError as exc:
            await self.add(error_line(self.glyphs, str(exc)))
            return
        await self.clear_transcript()
        if announce:
            parts = [f"resumed {agents.name(row['agent'])}", one_line(row["title"], 80),
                     row["native_id"][:8]]
            if row["workspace"] != self.ws.path:
                parts.append(tilde(row["workspace"]))
            await self.note(f" {self.glyphs.dot} ".join(parts))
        await self.replay(native_id)
        self.update_placeholder()

    async def replay(self, native_id):
        turns, hidden = history.load(self.ws.db, native_id, HISTORY_TURNS)
        g = self.glyphs
        if hidden:
            await self.note(f"{hidden} earlier turn{'s' if hidden != 1 else ''} not shown")
        if not turns:
            await self.note("No history recorded by XFRAME for this conversation "
                            "(turns typed in the agent's own terminal are not captured).")
            return
        widgets = []
        for row, logged in turns:
            widgets.extend(render_turn(g, row, logged, sessions.is_locked(native_id)))
        for previous, widget in zip(widgets, widgets[1:]):
            if isinstance(widget, ToolRow) and isinstance(previous, ToolRow):
                widget.add_class("tight")
        await self.transcript.mount_all(widgets)
        self.last_item = widgets[-1] if widgets else None
        self.transcript.scroll_end(animate=False)
        self.transcript.call_after_refresh(self.transcript.follow, True)

    @guarded
    async def command(self, name, argument):
        name = ALIASES.get(name, name)
        if name == "/new":
            if self.ws.busy:
                await self.note("A turn is running. Press esc to interrupt it first.")
                return
            self.ws.new_conversation()
            await self.note(f"new conversation {self.glyphs.dot} {self.ws.name}")
        elif name == "/sessions":
            self.open_chooser(self.sessions_picker())
        elif name == "/agents":
            if agents.known(argument):
                await self.picked("agents", argument)
            else:
                self.open_chooser(self.agents_picker())
        elif name == "/native":
            self.action_native()
        elif name == "/usage":
            await self.add(Line("", self.usage_report()))
        elif name == "/help":
            await self.add(Line("", self.help_text()))
        elif name == "/exit":
            self.exit()
        elif not await self.extra_command(name, argument):
            await self.note(f"Unknown command {name}. Type / to see the list, "
                            "or start with // to send a message that begins with /.")
        self.update_placeholder()
        self.refresh_status()

    def usage_report(self):
        g = self.glyphs
        text = Text()
        text.append("usage", style=BOLD)
        text.append("  as the CLIs report it; never estimated\n", style=DIMMER)
        for caps in self.ws.agents():
            key = caps.id
            rows = self.ws.usage(key)
            text.append(f"  {caps.name:<13}")
            if not caps.usage:
                text.append(caps.refusal("usage") + "\n", style=DIMMER)
                continue
            if not rows:
                text.append(f"7d {g.dash}  no data yet {g.dash} shown once {caps.name} reports it\n", style=DIMMER)
                continue
            for index, row in enumerate(rows):
                if index:
                    text.append(" " * 15)
                tone = {"limit": ERROR, "warn": WARN, "ok": PLAIN}[usage_mod.level(row)]
                text.append(f"{row['window']:<4}", style=DIM)
                text.append(f"{row['percent']:>5.0f}%", style=tone)
                if row["status"] in usage_mod.LIMITED:
                    text.append("  limit reached", style=ERROR)
                if row["resets_at"]:
                    text.append(f"  resets {usage_mod.when_text(row['resets_at'])}", style=DIM)
                text.append(f"  seen {relative_time(row['observed'])}", style=DIMMER)
                if row["plan"]:
                    text.append(f"  plan {row['plan']}", style=DIMMER)
                text.append(f"  via {row['source']}\n", style=DIMMER)
        text.rstrip()
        return text

    def help_text(self):
        g = self.glyphs
        aliases = {}
        for alias, target in ALIASES.items():
            aliases.setdefault(target, []).append(alias)
        text = Text()
        text.append("commands\n", style=BOLD)
        for name, about, _ in COMMANDS:
            text.append(f"  {name:<12}")
            text.append(about, style=DIM)
            if aliases.get(name):
                text.append(f"  (also {', '.join(aliases[name])})", style=DIMMER)
            text.append("\n")
        text.append("\nkeys\n", style=BOLD)
        keys = [
            ("enter", "send; while a turn runs, queue one message"),
            ("ctrl+j", "new line (also alt+enter, or \\ then enter)"),
            (g.up_down, "previous and next input"),
            ("esc", "close a list; drop the queued message; interrupt the turn"),
            ("ctrl+t", "open this conversation in the agent's own terminal (native)"),
            ("pgup pgdn", "scroll the transcript"),
            ("ctrl+c", "interrupt, clear the input, twice to exit"),
            ("ctrl+d", "exit when the input is empty"),
            ("//text", "send a message that starts with /"),
        ]
        for key, about in keys:
            text.append(f"  {key:<12}")
            text.append(about + "\n", style=DIM)
        text.append("\nenvironment\n", style=BOLD)
        for name, about in (("XFRAME_NO_ANIMATION=1", "no opening animation"),
                            ("NO_COLOR=1", "no colour"),
                            ("XFRAME_ASCII=1", "ASCII glyphs only")):
            text.append(f"  {name:<24}")
            text.append(about + "\n", style=DIM)
        text.rstrip()
        return text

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
            self.composer.set_value("")
            self.close_chooser()
            await self.command(word, argument.strip())
            return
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
        self.activity = "starting"
        self.tool_rows = {}
        self.update_placeholder()
        self.refresh_status()
        reply = None
        done = None
        clean_end = False
        try:
            async for event in self.ws.send(prompt):
                if isinstance(event, SessionStarted):
                    self.activity = "thinking"
                elif isinstance(event, events.Model):
                    self.reported_model[self.ws.session] = event.name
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
                    self.activity = "thinking"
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
                    self.activity = running[-1] if running else "thinking"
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
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    for row in self.tool_rows.values():
                        row.stop()
                    await self.turn_footer(event, done)
                    clean_end = (event.code == 0 and not event.interrupted
                                 and done is not None and done.ok)
                self.refresh_status()
        except ProtocolError as exc:
            await self.add(error_line(self.glyphs, str(exc)))
        except Exception as exc:  # keep the app alive; show what broke
            await self.add(error_line(self.glyphs, f"Turn failed inside XFRAME: {exc.__class__.__name__}",
                                      one_line(exc, 300)))
        finally:
            self.busy_since = None
            self.turns_finished += 1
            self.idle_state = "ready"
            if self._closing or self._closed:
                return                # the app is closing: the widgets may already be gone
            try:
                if reply is not None and reply.streaming:
                    await reply.finish()
                self.update_placeholder()
                self.refresh_status()
            except NoMatches:
                return
        self.welcome.facts["usage"] = {k: self.ws.usage(k) for k in agents.ids()}
        self.refresh_usage([self.ws.agent])
        await self.after_turn(clean_end)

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

    async def turn_footer(self, exit_event, done):
        line = turn_end(self.glyphs, self.ws.name, exit_event.seconds, exit_event.tools,
                        exit_event.interrupted, done)
        if line is not None:
            await self.add(line)

    # -- native handoff -------------------------------------------------------
    def action_native(self):
        self.finish_intro()
        if self.ws.busy:
            self.bell()
            self.run_worker(self.note("A turn is running. Press esc to interrupt it before ctrl+t."))
            return
        self.close_chooser()
        self.native_handoff()

    @work(group="native", exclusive=True)
    async def native_handoff(self):
        name = self.ws.name
        try:
            argv, cwd, lock = await self.ws.prepare_native()
        except (ProtocolError, OSError) as exc:
            await self.add(error_line(self.glyphs, str(exc)))
            return
        started = time.monotonic()
        code = None
        try:
            with self.suspend():
                code = sessions.run_native(argv, cwd, tuple(h.fileno() for h in lock.handles))
        except SuspendNotSupported:
            self.ws.finish_native(lock, None, 0)
            await self.add(error_line(self.glyphs, "Native handoff needs a real terminal."))
            return
        except OSError as exc:
            self.ws.finish_native(lock, None, 0)
            await self.add(error_line(self.glyphs, f"Could not start {name}: {exc}"))
            return
        seconds = time.monotonic() - started
        error = self.ws.finish_native(lock, code, seconds)
        g = self.glyphs
        parts = [f"returned from {name}", f"exit {code}", duration(seconds), self.ws.session[:8]]
        await self.add(Line("", Text(f" {g.dot} ".join(parts), style=DIM if code == 0 else WARN)))
        if error:
            await self.add(warn_line(g, f"Could not save to history: {one_line(error, 120)}"))
        self.transcript.follow(force=True)
        self.refresh_status()
