"""The state of one XFRAME window: workspace, agent, active session, running turn.

Shared by the full-screen app and the plain line mode. No printing here.
"""

import asyncio
import sqlite3
from dataclasses import dataclass
from pathlib import Path
import time

import agents
from agents import base as events
import history
import sessions
import tasks
import usage
from sessions import ProtocolError


@dataclass
class SessionStarted:
    """A new native session was reserved for this conversation."""
    native_id: str


class Workspace:
    def __init__(self, db, path=None):
        self.db = db
        self.path = str(Path(path or Path.cwd()).resolve())
        try:
            # WAL: another process writing (or holding a write lock) never blocks our reads.
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        sessions.initialize(db)
        tasks.initialize(db)
        history.initialize(db)
        usage.initialize(db)
        self.task = None             # id of the task the conversation works on
        self.session = None          # native id of the active conversation
        self.fresh = False           # True until the first turn or native run on a new id
        self.turn = None
        self.agent = self._initial_agent()

    # -- agents ---------------------------------------------------------------
    @property
    def adapter(self):
        return agents.get(self.agent)

    @property
    def name(self):
        return agents.name(self.agent)

    def _initial_agent(self):
        saved = sessions.setting(self.db, "last_agent")
        if agents.known(saved) and agents.get(saved).detect():
            return saved
        for key in agents.ids():
            if agents.get(key).detect():
                return key
        return saved if agents.known(saved) else agents.ids()[0]

    def agents(self, probe=True):
        """Capability reports for every registered agent (None entries while not probed yet)."""
        return [agents.get(key).capabilities(self.db, probe) for key in agents.ids()]

    def agent_info(self, key=None):
        return agents.get(key or self.agent).capabilities(self.db)

    def model(self, key=None):
        return sessions.setting(self.db, f"model:{key or self.agent}") or None

    def effort(self, key=None):
        return sessions.setting(self.db, f"effort:{key or self.agent}") or None

    def set_model(self, value, key=None):
        sessions.set_setting(self.db, f"model:{key or self.agent}", value or "")

    def set_effort(self, value, key=None):
        sessions.set_setting(self.db, f"effort:{key or self.agent}", value or "")

    def set_agent(self, key):
        if key != self.agent:
            self.session, self.fresh, self.task = None, False, None
        self.agent = key
        sessions.set_setting(self.db, "last_agent", key)

    # -- conversations --------------------------------------------------------
    def new_conversation(self):
        self.session, self.fresh, self.task = None, False, None

    def resume(self, native_id):
        row = sessions.get_session(self.db, native_id)
        if row is None:
            raise ProtocolError("Unknown XFRAME session.")
        if not agents.known(row["agent"]):
            raise ProtocolError(f"No agent adapter for {row['agent']!r} is registered.")
        self.session = agents.get(row["agent"]).resume_session(native_id)
        self.fresh = False
        self.task = row["task_id"]
        self.agent = row["agent"]
        sessions.set_setting(self.db, "last_agent", row["agent"])
        return row

    def recent(self, limit=3):
        return sessions.list_sessions(self.db, self.path, limit)

    def all_sessions(self):
        return sessions.list_sessions(self.db)

    def session_row(self):
        return sessions.get_session(self.db, self.session) if self.session else None

    def history(self):
        return sessions.history(self.db, self.path)

    def remember(self, text):
        sessions.remember_input(self.db, self.path, text)

    # -- turns ----------------------------------------------------------------
    def check(self, *needed):
        """Raise ProtocolError with the adapter's own reason when a needed capability is missing."""
        caps = self.agent_info()
        for what in ("installed", *needed):
            if not getattr(caps, what):
                raise ProtocolError(caps.refusal(what))
        return caps

    def _session_workspace(self):
        row = self.session_row()
        return row["workspace"] if row else self.path

    async def _ensure_session(self, prompt):
        if self.session is not None:
            return None
        task = tasks.get(self.db, self.task) if self.task else None
        title = sessions.title_for(task["objective"] if task else prompt, self.name)
        workspace = task["workspace"] if task else self.path
        native_id = await asyncio.to_thread(self.adapter.start_session, workspace, title)
        sessions.create_session(self.db, self.agent, workspace, title, task_id=self.task,
                                native_id=native_id)
        if task:
            with self.db:
                tasks.record(self.db, self.task, f"Started {self.name} session {native_id[:8]}")
        self.session, self.fresh = native_id, True
        return SessionStarted(native_id)

    async def send(self, prompt):
        """Run one interactive turn, log it, and yield its events. Raises ProtocolError before it starts."""
        caps = self.check("sessions", "interactive")
        started = await self._ensure_session(prompt)
        if started:
            yield started
        native_id = self.session
        lock = sessions.SessionLock(self.db, native_id)
        lock_fds = lock.acquire()
        log = history.TurnLog(self.db, native_id, self.agent, self.task)
        log.event("user", text=prompt)
        recorder = Recorder(log)
        code, interrupted, done = None, False, None
        warned = False
        errors = 0
        limited_now = False
        try:
            adapter = self.adapter
            self.turn = adapter.send_message(native_id, self.fresh, prompt, self._session_workspace(), lock_fds,
                                             self.model() if caps.model else None,
                                             self.effort() if caps.effort else None)
            async for event in adapter.stream_events(self.turn):
                if isinstance(event, events.Usage):
                    usage.store(self.db, self.agent, event.observations, "stream")
                    limited_now = limited_now or any(o["status"] in usage.LIMITED for o in event.observations)
                if isinstance(event, events.Error):
                    errors += 1
                    limit = limited_now and usage.limit_message(self.db, self.agent, self.name)
                    if limit and limit != event.text:      # this turn's stream said which limit, until when
                        event = events.Error(limit, detail=event.text)
                if isinstance(event, events.Exit) and errors and not limited_now and caps.usage:
                    # The stream did not say whether a limit was the cause; ask once, if the agent can tell.
                    observations = await asyncio.to_thread(adapter.read_usage, self.path)
                    if observations:
                        usage.store(self.db, self.agent, observations, "app-server")
                    limit = observations and usage.limit_message(self.db, self.agent, self.name)
                    if limit:
                        recorder.add(events.Error(limit))
                        yield events.Error(limit)
                recorder.add(event)
                if isinstance(event, events.Done):
                    done = event
                if isinstance(event, events.Exit):
                    code, interrupted = event.code, event.interrupted
                if log.error and not warned:
                    warned = True
                    yield events.Notice(f"History is not being saved: {log.error}")
                yield event
        except (GeneratorExit, asyncio.CancelledError):
            interrupted = True      # XFRAME itself stopped the turn (closing, cancelled)
            raise
        finally:
            recorder.flush()
            log.finish(code, history.outcome(code, interrupted, done))
            # From here on the id may exist. If it does not, an adapter that can tell
            # (adapter.retry) switches its session flag once on the next turn.
            self.fresh = False
            self.turn = None
            lock.release()
            try:
                sessions.finish_session(self.db, native_id, code)
            except sqlite3.Error:
                pass

    async def refresh_usage(self, agent=None):
        """Read usage now for an agent that can report it without a turn. Returns True if read."""
        adapter = agents.get(agent or self.agent)
        if not adapter.detect():
            return False
        observations = await asyncio.to_thread(adapter.read_usage, self.path)
        return bool(observations) and usage.store(self.db, adapter.id, observations, "app-server")

    def usage(self, agent=None):
        return usage.latest(self.db, agent or self.agent)

    def interrupt(self):
        if self.turn is not None:
            self.turn.adapter.interrupt(self.turn)
            return True
        return False

    @property
    def busy(self):
        return self.turn is not None

    # -- native handoff -------------------------------------------------------
    async def prepare_native(self):
        """Reserve a session if needed. Returns (argv, cwd, lock)."""
        self.check("sessions", "native")
        if self.session is None:
            await self._ensure_session(f"{self.name} session")
        lock = sessions.SessionLock(self.db, self.session)
        lock.acquire()
        lock.log = history.TurnLog(self.db, self.session, self.agent, self.task, kind="native")
        try:
            argv = self.adapter.open_native(self.session, self.fresh)
        except BaseException:
            lock.log.finish(None, "native")
            lock.release()
            raise
        return argv, self._session_workspace(), lock

    def finish_native(self, lock, code, seconds):
        """Returns a history error message, or None."""
        lock.release()
        lock.log.finish(code, "native")
        try:
            sessions.finish_session(self.db, self.session, code)
        except sqlite3.Error:
            pass
        # Some CLIs create the conversation only once a message is sent; if none was,
        # the adapter's retry rule fixes the session flag on the next turn.
        self.fresh = False
        return lock.log.error


class Recorder:
    """Turns the event stream into log rows: final text per segment, tool starts and ends."""
    TEXT_LIMIT = 1_000_000

    def __init__(self, log):
        self.log = log
        self.buffer = []
        self.tools = {}

    def flush(self):
        text = "".join(self.buffer)
        if text.strip():
            self.log.event("text", text=text[:self.TEXT_LIMIT], partial=True,
                           truncated=len(text) > self.TEXT_LIMIT)
        self.buffer = []

    def add(self, event):
        log = self.log
        if isinstance(event, events.TextDelta):
            self.buffer.append(event.text)
        elif isinstance(event, events.Text):
            self.buffer = []
            log.event("text", text=event.text[:self.TEXT_LIMIT], truncated=len(event.text) > self.TEXT_LIMIT)
        elif isinstance(event, events.Tool):
            self.flush()
            seen = self.tools.setdefault(event.id, {"name": "", "summary": ""})
            seen["name"] = event.name or seen["name"]
            seen["summary"] = event.summary or seen["summary"]
            if event.state == "running":
                if (seen["name"], seen["summary"]) != seen.get("logged"):
                    seen["logged"] = (seen["name"], seen["summary"])
                    log.event("tool_start", id=event.id, name=seen["name"], summary=seen["summary"])
            else:
                log.event("tool_end", id=event.id, name=seen["name"], summary=seen["summary"],
                          state=event.state, output=event.output[:4000])
        elif isinstance(event, events.Notice):
            log.event("notice", level=event.level, text=event.text)
        elif isinstance(event, events.Error):
            log.event("error", text=event.text, detail=event.detail)
        elif isinstance(event, events.Usage):
            log.event("usage", windows=event.observations)
        elif isinstance(event, events.Model):
            log.model(event.name)
            log.event("model", name=event.name)
        elif isinstance(event, events.Done):
            log.event("result", ok=event.ok, seconds=event.seconds, cost=event.cost,
                      tokens_in=event.tokens_in, tokens_out=event.tokens_out)
        elif isinstance(event, events.Exit):
            self.flush()
            log.event("exit", code=event.code, interrupted=event.interrupted, seconds=event.seconds,
                      tools=event.tools)


def relative_time(stamp, now=None):
    seconds = max(0, int((now or time.time()) - stamp))
    if seconds < 60:
        return "just now"
    for size, unit in ((86400 * 7, "w"), (86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{seconds // size}{unit} ago"
    return "just now"


def tilde(path):
    path = Path(path)
    try:
        return "~/" + str(path.relative_to(Path.home())) if path != Path.home() else "~"
    except ValueError:
        return str(path)
