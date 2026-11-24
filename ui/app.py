"""The XFRAME workspace: transcript / input / status line, top to bottom."""

import asyncio
import time

from rich.text import Text
from textual import work
from textual.app import App, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal

import embedded
import sessions
from sessions import NAMES, ProtocolError
from textsafe import one_line
from ui.chooser import Choice, Chooser, Picker
from ui.composer import Composer
from ui.items import (Gutter, Line, Reply, Rule, ToolRow, Transcript, UserMessage, Welcome, error_line,
                      footer_text, info_line, warn_line)
from ui.theme import ACCENT, ACCENT_BOLD, BOLD, DIM, DIMMER, PLAIN, THEME, WARN, Glyphs, unicode_ok
from workspace import Agent, SessionStarted, Workspace, relative_time, tilde

COMMANDS = [
    ("/new", "Start a new conversation", "clear fresh reset"),
    ("/sessions", "Resume a saved conversation", "resume history open"),
    ("/agents", "Switch between Claude Code and Codex", "agent model switch"),
    ("/native", "Open this conversation in the agent's own terminal", "terminal handoff tui"),
    ("/help", "Keys and commands", "keys shortcuts"),
    ("/exit", "Leave XFRAME", "quit close"),
]
ALIASES = {"/resume": "/sessions", "/agent": "/agents", "/quit": "/exit", "/clear": "/new"}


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


class StatusLine(Horizontal):
    """mode · agent · session · state on the left, the hints that matter on the right."""
    DEFAULT_CSS = "StatusLine { height: 1; width: 1fr; }"

    def left(self, compact):
        """compact 0: everything; 1: no mode word; 2: also a shorter session label."""
        app = self.app
        g = app.glyphs
        sep = f" {g.dot} "
        left = Text("  ")
        if compact < 1:
            left.append("embedded", style=DIM)
            left.append(sep, style=DIMMER)
        left.append(NAMES[app.ws.agent])
        left.append(sep, style=DIMMER)
        if app.ws.session:
            left.append(app.ws.session[:8], style=DIM)
        else:
            left.append("new session" if compact < 2 else "new", style=DIMMER)
        left.append(sep, style=DIMMER)
        if app.busy_since is not None:
            left.append(g.spinner[app.frame % len(g.spinner)] + " ", style=ACCENT)
            left.append(app.activity, style=ACCENT)
            left.append(" " + duration(time.monotonic() - app.busy_since), style=DIM)
        else:
            left.append(app.idle_state, style=DIMMER)
        return left

    def render(self):
        g = self.app.glyphs
        width = self.size.width
        hints = self.app.hints()
        # Give up our own words before giving up the first hint; then drop hints.
        for compact in (0, 1, 2):
            left = self.left(compact)
            first = Text(hints[0]) if hints else Text()
            if left.cell_len + first.cell_len + 4 <= width:
                break
        right = Text()
        while hints:
            right = Text(f" {g.dot} ".join(hints), style=DIMMER)
            if left.cell_len + right.cell_len + 4 <= width:
                break
            hints = hints[:-1]
            right = Text()
        if left.cell_len > width:
            left.truncate(width)
        line = left
        if right:
            line.append(" " * max(1, width - left.cell_len - right.cell_len - 2))
            line.append_text(right)
        return line


class XframeApp(App):
    ENABLE_COMMAND_PALETTE = False
    TITLE = "XFRAME"
    CSS = """
    Screen { background: ansi_default; layout: vertical; overflow: hidden hidden; }
    #transcript {
        height: 1fr; width: 1fr; padding: 0 1 1 0;
        scrollbar-size-vertical: 1; scrollbar-gutter: stable;
        background: ansi_default;
    }
    #chooser { display: none; margin-top: 1; }
    #input-row { height: auto; width: 1fr; }
    #prompt { width: 2; }
    """
    BINDINGS = [
        Binding("ctrl+t", "native", "native", priority=True, show=False),
        Binding("ctrl+c", "ctrl_c", "interrupt / clear / exit", priority=True, show=False),
        Binding("ctrl+d", "ctrl_d", show=False),
        Binding("escape", "escape", show=False, priority=True),
        Binding("pageup", "page(-1)", show=False, priority=True),
        Binding("pagedown", "page(1)", show=False, priority=True),
        Binding("ctrl+end", "to_bottom", show=False, priority=True),
    ]

    def __init__(self, db, path=None):
        super().__init__(ansi_color=True)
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

    # -- layout ---------------------------------------------------------------
    def compose(self):
        agents = self._cached_agents()
        self.welcome = Welcome(self.glyphs, self.ws.path, agents, self.ws.recent())
        with Transcript(id="transcript"):
            yield self.welcome
        yield Chooser(self.glyphs, id="chooser")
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
        self.composer.set_history(self.ws.history())
        self.update_placeholder()
        self.composer.cursor_blink = False
        self.composer.focus()
        self.set_interval(0.08, self.tick)
        if self.welcome.agents is None:
            self.probe_agents()

    def _cached_agents(self):
        cached = []
        for key, name in NAMES.items():
            info = self._probe_cache(key)
            if info is None:
                return None
            cached.append(info)
        return cached

    def _probe_cache(self, key):
        import json
        import os
        import shutil
        executable = shutil.which(key)
        if not executable:
            return Agent(key, NAMES[key], False)
        try:
            stamp = os.stat(executable).st_mtime_ns
        except OSError:
            return Agent(key, NAMES[key], False)
        raw = sessions.setting(self.ws.db, f"probe:{key}:{executable}:{stamp}")
        if raw is None:
            return None
        info = json.loads(raw)
        return Agent(key, NAMES[key], True, sessions.short_version(info), info.get("sessions", False),
                     info.get("embedded", False), info.get("error", ""))

    @work(group="probe")
    async def probe_agents(self):
        infos = await asyncio.gather(*(asyncio.to_thread(sessions.capabilities, key) for key in NAMES))
        for key, info in zip(NAMES, infos):
            if info.get("installed") and not info.get("error"):
                sessions.store_probe(self.ws.db, key, info)
        agents = [Agent(key, NAMES[key], info.get("installed", False), sessions.short_version(info),
                        info.get("sessions", False), info.get("embedded", False), info.get("error", ""))
                  for key, info in zip(NAMES, infos)]
        self.welcome.set_facts(agents, self.ws.recent())

    # -- ticking --------------------------------------------------------------
    def tick(self):
        self.frame += 1
        if self.busy_since is not None:
            for row in self.tool_rows.values():
                row.tick(self.frame)
            self.query_one(StatusLine).refresh()
        elif self.exit_armed and time.monotonic() - self.exit_armed > 2:
            self.exit_armed = 0.0
            self.refresh_status()

    def refresh_status(self):
        self.query_one(StatusLine).refresh()

    def hints(self):
        g = self.glyphs
        if self.exit_armed:
            return ["ctrl+c again to exit"]
        if self.chooser.is_open:
            if self.chooser.picker.kind == "palette":
                return [f"{g.up_down} move", "tab complete", f"{g.enter} run", "esc close"]
            return [f"{g.up_down} move", f"{g.enter} select", "esc close"]
        if self.busy_since is not None:
            return ["esc interrupt"]
        if self.composer.text.strip():
            return [f"{g.enter} send", "ctrl+j newline"]
        return ["/ commands", "ctrl+t native"]

    def update_placeholder(self):
        if self.chooser.is_open and self.chooser.picker.kind != "palette":
            text = "type to filter"
        elif self.busy_since is not None:
            text = ""
        else:
            text = f"Message {NAMES[self.ws.agent]}"
        self.composer.placeholder = text

    # -- transcript -----------------------------------------------------------
    async def add(self, widget):
        await self.transcript.mount(widget)
        self.last_item = widget
        self.transcript.call_after_refresh(self.transcript.follow)
        return widget

    async def note(self, text, tight=False):
        await self.add(info_line(self.glyphs, text, tight))

    # -- keys -----------------------------------------------------------------
    def composer_key(self, key):
        """Keys the chooser takes before the text area. Returns True when handled."""
        chooser = self.chooser
        if not chooser.is_open:
            return False
        if key in ("up", "ctrl+p"):
            chooser.move(-1)
            return True
        if key in ("down", "ctrl+n"):
            chooser.move(1)
            return True
        if key == "tab":
            choice = chooser.current()
            if choice and chooser.picker.kind == "palette":
                self.composer.set_value(choice.value)
            return True
        if key == "enter":
            choice = chooser.current()
            picker = chooser.picker
            if choice is None:
                if not chooser.matches and picker.kind == "palette":
                    self.close_chooser()
                    self.composer.set_value("")
                    self.run_worker(self.note("Unknown command. Type / to see the list."))
                return True
            self.close_chooser()
            self.composer.set_value("")
            self.run_worker(self.picked(picker.kind, choice.value))
            return True
        return False

    def on_text_area_changed(self, event):
        text = self.composer.text
        chooser = self.chooser
        if chooser.is_open and chooser.picker.kind != "palette":
            chooser.filter(text)
        elif text.startswith("/") and "\n" not in text and " " not in text:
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
        self.chooser.close()
        self.update_placeholder()
        self.refresh_status()

    def action_escape(self):
        if self.chooser.is_open:
            kind = self.chooser.picker.kind
            self.close_chooser()
            if kind != "palette" or self.composer.text.startswith("/"):
                self.composer.set_value("")
        elif self.ws.busy:
            self.ws.interrupt()

    def action_ctrl_c(self):
        if self.chooser.is_open:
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
        if not self.composer.text and not self.ws.busy:
            self.exit()

    def action_page(self, step):
        if step < 0:
            self.transcript.scroll_page_up()
        else:
            self.transcript.scroll_page_down()

    def action_to_bottom(self):
        self.transcript.scroll_end(animate=False)
        self.transcript.follow(force=True)

    # -- commands and pickers -------------------------------------------------
    def palette(self):
        return Picker("palette", "commands", [
            Choice(name, [(name, PLAIN), (text, DIM)], search=extra) for name, text, extra in COMMANDS])

    def agents_picker(self):
        agents = self.ws.agents()
        choices = []
        for agent in agents:
            if not agent.installed:
                detail, enabled = "not installed", False
            elif agent.error:
                detail, enabled = agent.error, False
            elif not agent.sessions:
                detail, enabled = "no session support", False
            else:
                detail = agent.version + ("" if agent.embedded else "   native only")
                enabled = True
            current = "current" if agent.key == self.ws.agent else ""
            choices.append(Choice(agent.key, [(agent.name, PLAIN), (detail, DIM), (current, DIMMER)],
                                  enabled=enabled))
        return Picker("agents", "agents", choices)

    def sessions_picker(self):
        rows = self.ws.all_sessions()
        choices = []
        for row in rows:
            where = "" if row["workspace"] == self.ws.path else tilde(row["workspace"])
            choices.append(Choice(row["native_id"], [
                (NAMES.get(row["agent"], row["agent"]), DIM),
                (one_line(row["title"], 200), PLAIN),
                (row["native_id"][:8], DIMMER),
                (relative_time(row["updated"]), DIMMER),
                (where, DIMMER)], search=row["native_id"] + " " + row["workspace"], name_column=1))
        return Picker("sessions", "saved conversations", choices,
                      empty="no saved conversations yet · send a message to start one")

    async def picked(self, kind, value):
        if kind == "palette":
            await self.command(value)
        elif kind == "agents":
            if value != self.ws.agent:
                self.ws.set_agent(value)
                await self.note(f"{NAMES[value]} · new conversation")
            self.update_placeholder()
        elif kind == "sessions":
            try:
                row = self.ws.resume(value)
            except ProtocolError as exc:
                await self.add(error_line(self.glyphs, str(exc)))
                return
            parts = [f"resumed {NAMES.get(row['agent'], row['agent'])}", one_line(row["title"], 80),
                     row["native_id"][:8]]
            if row["workspace"] != self.ws.path:
                parts.append(tilde(row["workspace"]))
            await self.note(f" {self.glyphs.dot} ".join(parts))
            self.update_placeholder()
        self.refresh_status()

    async def command(self, name):
        name = ALIASES.get(name, name)
        if name == "/new":
            if self.ws.busy:
                await self.note("A turn is running. Press esc to interrupt it first.")
                return
            self.ws.new_conversation()
            await self.note(f"new conversation {self.glyphs.dot} {NAMES[self.ws.agent]}")
        elif name == "/sessions":
            self.open_chooser(self.sessions_picker())
        elif name == "/agents":
            self.open_chooser(self.agents_picker())
        elif name == "/native":
            self.action_native()
        elif name == "/help":
            await self.add(Line("", self.help_text()))
        elif name == "/exit":
            self.exit()
        else:
            await self.note(f"Unknown command {name}. Type / to see the list.")
        self.refresh_status()

    def help_text(self):
        g = self.glyphs
        text = Text()
        text.append("commands\n", style=BOLD)
        for name, about, _ in COMMANDS:
            text.append(f"  {name:<11}")
            text.append(about + "\n", style=DIM)
        text.append("\nkeys\n", style=BOLD)
        keys = [
            (g.enter, "send the message"),
            ("ctrl+j", "new line (also alt+enter, or \\ then enter)"),
            (g.up_down, "previous and next input"),
            ("esc", "interrupt the running turn, close a list"),
            ("ctrl+t", "open this conversation in the agent's own terminal"),
            ("pgup pgdn", "scroll the transcript"),
            ("ctrl+c", "interrupt, clear the input, twice to exit"),
        ]
        for key, about in keys:
            text.append(f"  {key:<11}")
            text.append(about + "\n", style=DIM)
        text.rstrip()
        return text

    # -- sending --------------------------------------------------------------
    async def on_composer_submitted(self, message):
        text = message.text
        stripped = text.strip()
        if not stripped:
            return
        if self.ws.busy:
            self.bell()
            return
        if stripped.startswith("/") and "\n" not in stripped:
            word = stripped.split()[0]
            if word in ALIASES or word in [c[0] for c in COMMANDS]:
                self.composer.set_value("")
                self.close_chooser()
                await self.command(word)
                return
        self.composer.set_value("")
        self.composer.remember(text)
        self.ws.remember(text)
        self.close_chooser()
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
        try:
            async for event in self.ws.send(prompt):
                if isinstance(event, SessionStarted):
                    self.activity = "thinking"
                elif isinstance(event, embedded.TextDelta):
                    if reply is None or not reply.streaming:
                        reply = await self.add(Reply(streaming=True))
                    self.activity = "writing"
                    await reply.write(event.text)
                elif isinstance(event, embedded.Text):
                    if reply is not None and reply.streaming and event.text.startswith(reply.source[:40]):
                        await reply.finish(event.text)
                    else:
                        if reply is not None and reply.streaming:
                            await reply.finish()
                        reply = await self.add(Reply(streaming=False))
                        await reply.finish(event.text)
                    self.activity = "thinking"
                elif isinstance(event, embedded.Tool):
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
                elif isinstance(event, embedded.Notice):
                    # Config warnings (e.g. from Codex) repeat every turn; show each once per run.
                    if event.level == "warn" and event.text in self.seen_notices:
                        continue
                    self.seen_notices.add(event.text)
                    if event.level == "warn":
                        await self.add(warn_line(self.glyphs, event.text))
                    else:
                        await self.note(event.text)
                elif isinstance(event, embedded.Error):
                    await self.add(error_line(self.glyphs, event.text, event.detail))
                elif isinstance(event, embedded.Done):
                    done = event
                elif isinstance(event, embedded.Exit):
                    if reply is not None and reply.streaming:
                        await reply.finish()
                    for row in self.tool_rows.values():
                        row.stop()
                    await self.turn_footer(event, done)
                self.refresh_status()
        except ProtocolError as exc:
            await self.add(error_line(self.glyphs, str(exc)))
        except Exception as exc:  # keep the app alive; show what broke
            await self.add(error_line(self.glyphs, f"Turn failed inside XFRAME: {exc.__class__.__name__}",
                                      one_line(exc, 300)))
        finally:
            if reply is not None and reply.streaming:
                await reply.finish()
            self.busy_since = None
            self.turns_finished += 1
            self.idle_state = "ready"
            self.update_placeholder()
            self.refresh_status()

    async def turn_footer(self, exit_event, done):
        g = self.glyphs
        if exit_event.interrupted:
            await self.add(Line(g.stop, f"interrupted {g.dot} {duration(exit_event.seconds)}",
                                glyph_style=WARN, style=DIM))
            return
        if done is None and not exit_event.tools:
            return      # the error line already ends this turn; a bare "0.0s" says nothing
        parts = [duration(exit_event.seconds)]
        if exit_event.tools:
            parts.append(f"{exit_event.tools} tool{'s' if exit_event.tools != 1 else ''}")
        if done is not None and done.cost:
            parts.append(f"${done.cost:.4f}")
        if done is not None and done.tokens_in:
            parts.append(f"{tokens(done.tokens_in)} in")
        if done is not None and done.tokens_out:
            parts.append(f"{tokens(done.tokens_out)} out")
        await self.add(Line("", footer_text(g, parts)))

    # -- native handoff -------------------------------------------------------
    def action_native(self):
        if self.ws.busy:
            self.bell()
            return
        self.native_handoff()

    @work(group="native", exclusive=True)
    async def native_handoff(self):
        name = NAMES[self.ws.agent]
        try:
            argv, cwd, lock = await self.ws.prepare_native()
        except (ProtocolError, OSError) as exc:
            await self.add(error_line(self.glyphs, str(exc)))
            return
        started = time.monotonic()
        code = None
        try:
            with self.suspend():
                code = sessions.run_native(argv, cwd, lock.handles and tuple(h.fileno() for h in lock.handles))
        except SuspendNotSupported:
            await self.add(error_line(self.glyphs, "Native handoff needs a real terminal."))
            lock.release()
            return
        except OSError as exc:
            await self.add(error_line(self.glyphs, f"Could not start {name}: {exc}"))
            lock.release()
            return
        seconds = time.monotonic() - started
        self.ws.finish_native(lock, code, seconds)
        g = self.glyphs
        parts = [f"returned from {name}", f"exit {code}", duration(seconds), self.ws.session[:8]]
        await self.add(Line("", Text(f" {g.dot} ".join(parts), style=DIM if code == 0 else WARN)))
        self.transcript.follow(force=True)
        self.refresh_status()


def run(db):
    XframeApp(db).run()
