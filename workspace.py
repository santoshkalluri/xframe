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
import trust
import tasks
import textsafe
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
        self.turn_agent = None       # the agent of the running turn (never relabelled mid-turn)
        self.sending = False         # from Enter until the turn ends (busy)
        self.stop_requested = False  # Esc before the agent's process existed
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

    def agents(self):
        """Capability reports for every registered agent, without probing (see agent_info)."""
        return [self.agent_info(key) for key in agents.ids()]

    def agent_info(self, key=None):
        """The capability report without probing (never blocks the screen): this run's
        check, the stored one from the last run, or one that says "still being checked"."""
        adapter = agents.get(key or self.agent)
        caps = adapter.capabilities(self.db, probe=False)
        if caps is None:
            from agents.base import Capabilities, yes
            caps = Capabilities(adapter.id, adapter.name, yes())
        return caps

    async def ensure_checked(self, key=None):
        """Wait (without blocking the screen) for this agent's start-up check."""
        await asyncio.to_thread(agents.get(key or self.agent).check_once, self.path)

    def model(self, key=None):
        return sessions.setting(self.db, f"model:{key or self.agent}") or None

    def effort(self, key=None):
        return sessions.setting(self.db, f"effort:{key or self.agent}") or None

    def set_model(self, value, key=None):
        sessions.set_setting(self.db, f"model:{key or self.agent}", value or "")
        # Whatever was seen before this choice no longer says what the next turn uses.
        sessions.set_setting(self.db, f"model-seen-after:{key or self.agent}", str(time.time()))

    def set_effort(self, value, key=None):
        sessions.set_setting(self.db, f"effort:{key or self.agent}", value or "")

    def set_agent(self, key):
        if self.busy:
            raise ProtocolError(BUSY)
        if key != self.agent:
            self.session, self.fresh, self.task = None, False, None
        self.agent = key
        sessions.set_setting(self.db, "last_agent", key)

    # -- conversations --------------------------------------------------------
    def new_conversation(self):
        if self.busy:
            raise ProtocolError(BUSY)
        self.session, self.fresh, self.task = None, False, None

    def resume(self, native_id):
        if self.busy:
            raise ProtocolError(BUSY)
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
        if caps.problem:
            raise ProtocolError(f"{self.name} cannot start: {caps.problem}")
        return caps

    def status(self, key=None):
        return agents.get(key or self.agent).get_status(self.db, self.path, probe=False)

    def _session_workspace(self):
        row = self.session_row()
        return textsafe.path_from_key(row["workspace"]) if row else self.path

    # -- folder trust ----------------------------------------------------------
    def trust_state(self, path=None):
        """("xframe" | "agent" | "changed" | "replaced" | "no"): why this folder does or does
        not count as trusted for the current agent. See trust.py for the rules."""
        folder = trust.real(path or self._session_workspace())
        record = sessions.folder_record(self.db, folder)
        if record is not None:
            if record["identity"] != trust.identity(folder):
                state = "replaced"
            elif record["fingerprint"] != trust.fingerprint(self._all_items(folder)):
                state = "changed"
            else:
                return "xframe"
        else:
            state = "no"
        if self.adapter.trusted(folder) is True:
            return "agent"
        return state

    def trusted(self, path=None):
        return self.trust_state(path) in ("xframe", "agent")

    def _all_items(self, folder):
        return [item for key in agents.ids() for item in agents.get(key).project_files(folder)]

    def trust_report(self, path=None):
        """[(agent name, [trust.Item], side effect sentence or None)] for the folder."""
        folder = trust.real(path or self.path)
        return [(agents.name(key), agents.get(key).project_files(folder), agents.get(key).trust_side_effect(folder))
                for key in agents.ids()]

    def trust(self, path=None):
        """Record the user's yes for exactly this folder, bound to what /trust showed."""
        folder = trust.real(path or self.path)
        items = self._all_items(folder)
        files = [f"{name}: {item.path}" for name, found, _ in self.trust_report(folder) for item in found]
        sessions.trust_folder(self.db, folder, files, trust.identity(folder), trust.fingerprint(items))

    def _require_trust(self):
        state = self.trust_state()
        if state in ("xframe", "agent"):
            return
        name = self.name
        if state == "changed":
            raise NeedsTrust("Not sent: this folder's project files changed since you trusted it. "
                             "/trust shows them again.")
        if state == "replaced":
            raise NeedsTrust("Not sent: this is not the folder you trusted (it was replaced or moved). "
                             "/trust shows what it would load.")
        raise NeedsTrust(f"Not sent: this folder is not trusted for {name}, and a turn would load its project "
                         f"files without asking. ctrl+t opens {name}'s terminal (it asks), or /trust "
                         f"shows what would load.")

    def _refuse_outside_writer(self, native_id):
        holder = self.adapter.outside_process(native_id)
        if holder:
            raise ProtocolError(f"This session is open in another program: {holder}. Close it first.")

    async def _ensure_session(self, prompt):
        if self.session is not None:
            return None
        task = tasks.get(self.db, self.task) if self.task else None
        title = sessions.title_for(task["objective"] if task else prompt, self.name)
        workspace = textsafe.path_from_key(task["workspace"]) if task else self.path
        native_id = await asyncio.to_thread(self.adapter.start_session, workspace, title)
        self._stopped_before_start()     # Esc while the session was being created: keep nothing
        await sessions.save_session(self.db, self.agent, workspace, title, self.task, native_id)
        if task:
            try:
                with self.db:
                    tasks.record(self.db, self.task, f"Started {self.name} session {native_id[:8]}")
            except sqlite3.Error:
                pass
        self.session, self.fresh = native_id, True
        return SessionStarted(native_id)

    async def send(self, prompt):
        """Run one interactive turn, log it, and yield its events. Raises ProtocolError before it
        starts (the message never reached the agent; the caller gives it back to the user)."""
        if self.sending:
            raise ProtocolError(BUSY)
        self.sending, self.stop_requested = True, False
        try:
            async for event in self._send(prompt):
                yield event
        finally:
            self.sending = False

    def _stopped_before_start(self):
        if self.stop_requested:
            raise StoppedBeforeStart("Stopped before it started: nothing was sent. Your message is back in "
                                     "the input.")

    async def _send(self, prompt):
        await self.ensure_checked()
        caps = self.check("sessions", "interactive")
        status = self.status()
        if status.state == "not logged in":
            raise ProtocolError(status.reason)
        self._require_trust()
        started = await self._ensure_session(prompt)
        if started:
            yield started
        native_id = self.session
        self._stopped_before_start()
        lock = sessions.SessionLock(self.db, native_id)
        lock.acquire()
        try:
            self._refuse_outside_writer(native_id)
            self.fresh = self.adapter.fresh(native_id, self.fresh)
            self._require_trust()        # again, as late as possible before the agent starts
            self._stopped_before_start()
        except ProtocolError:
            lock.release()
            raise
        log = history.TurnLog(self.db, native_id, self.agent, self.task)
        log.event("user", text=prompt)
        recorder = Recorder(log)
        code, interrupted, done = None, False, None
        warned = False
        errors = 0
        limited_now = False
        try:
            adapter = self.adapter
            self.turn_agent = self.agent
            # The lock handles are not passed down: the agent dies with XFRAME (parent-death
            # signal), and anything it leaves running in the background must not hold the lock.
            self.turn = adapter.send_message(native_id, self.fresh, prompt, self._session_workspace(), (),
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
            self.turn_agent = None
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
        """Stop the running turn. Before the agent's process exists (the session is still
        being created) the request is kept, and the turn then never starts."""
        if self.turn is not None:
            self.turn.adapter.interrupt(self.turn)
            return True
        if self.sending:
            self.stop_requested = True
            return True
        return False

    @property
    def busy(self):
        """From Enter until the turn has ended, including while its session is created."""
        return self.sending or self.turn is not None

    # -- native handoff -------------------------------------------------------
    async def prepare_native(self):
        """Reserve a session if needed. Returns (argv, cwd, lock); lock.before is how far
        the agent's own session record had got before the visit (None when there is none)."""
        if self.busy:
            raise ProtocolError(BUSY)
        await self.ensure_checked()
        caps = self.check("sessions", "native")
        if self.session is None:
            effect = self.adapter.trust_side_effect(self._session_workspace())
            if effect and self.trust_state() not in ("xframe", "agent"):
                # Starting the conversation would make the agent record this folder as
                # trusted before its own terminal could ask.
                raise NeedsTrust(f"Not opened: {effect} /trust shows what this folder would load and "
                                 f"asks first.")
            await self._ensure_session(f"{self.name} session")
        lock = sessions.SessionLock(self.db, self.session)
        lock.acquire()
        try:
            self._refuse_outside_writer(self.session)
        except ProtocolError:
            lock.release()
            raise
        lock.log = history.TurnLog(self.db, self.session, self.agent, self.task, kind="native")
        try:
            self.fresh = self.adapter.fresh(self.session, self.fresh)
            lock.before = self.adapter.session_progress(self.session)
            argv = self.adapter.open_native(self.session, self.fresh,
                                            self.model() if caps.model else None,
                                            self.effort() if caps.effort else None)
        except BaseException:
            lock.log.finish(None, "native")
            lock.release()
            raise
        return argv, self._session_workspace(), lock

    def finish_native(self, lock, code, seconds):
        """After the agent's own terminal exits. Returns (grew, history error):
        grew is True/False when the agent's session record says whether anything was added,
        None when it cannot tell. A brand-new session that got nothing is forgotten."""
        lock.release()
        after = self.adapter.session_progress(self.session)
        if after is not None:
            grew = after > (lock.before or 0)       # no record before = nothing yet
        elif lock.before is None and self.adapter.session_record_supported:
            grew = False
        else:
            grew = None
        lock.log.event("native", grew=grew, exit_code=code)
        lock.log.finish(code, "native")
        try:
            sessions.finish_session(self.db, self.session, code)
        except sqlite3.Error:
            pass
        self.fresh = False
        if grew is False and not after and not history.has_turns(self.db, self.session):
            # Nothing was ever said in this conversation: do not leave a dead entry behind.
            sessions.forget_session(self.db, self.session)
            self.session, self.fresh = None, False
        return grew, lock.log.error


class NeedsTrust(ProtocolError):
    """The folder is not trusted for interactive turns yet (shown as a warning, not an error)."""


class StoppedBeforeStart(ProtocolError):
    """Esc arrived before the agent's process existed: the turn never started."""


BUSY = "A turn is running. Press esc to stop it first."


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
            log.event("error", text=event.text, detail=event.detail, **({"raw": event.raw} if event.raw else {}))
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
    """A folder for display: ~ for home, escape sequences and controls removed."""
    path = Path(path)
    try:
        shown = "~/" + str(path.relative_to(Path.home())) if path != Path.home() else "~"
    except ValueError:
        shown = str(path)
    return textsafe.one_line(shown)
