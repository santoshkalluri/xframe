"""The state of one XFRAME window: workspace, agent, active session, running turn.

Shared by the full-screen app and the plain line mode. No printing here.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import shutil
import time

import embedded
import sessions
from sessions import NAMES, ProtocolError


@dataclass
class Agent:
    key: str
    name: str
    installed: bool
    version: str = ""
    sessions: bool = False
    embedded: bool = False
    error: str = ""


@dataclass
class SessionStarted:
    """A new native session was reserved for this conversation."""
    native_id: str


class Workspace:
    def __init__(self, db, path=None):
        self.db = db
        self.path = str(Path(path or Path.cwd()).resolve())
        sessions.initialize(db)
        self.session = None          # native id of the active conversation
        self.fresh = False           # True until the first turn or native run on a new id
        self.turn = None
        self.agent = self._initial_agent()

    # -- agents ---------------------------------------------------------------
    def _initial_agent(self):
        saved = sessions.setting(self.db, "last_agent")
        if saved in NAMES and shutil.which(saved):
            return saved
        for key in NAMES:
            if shutil.which(key):
                return key
        return saved if saved in NAMES else "claude"

    def agents(self):
        result = []
        for key, name in NAMES.items():
            info = sessions.capabilities(key, self.db)
            result.append(Agent(key, name, info.get("installed", False),
                                sessions.short_version(info), info.get("sessions", False),
                                info.get("embedded", False), info.get("error", "")))
        return result

    def set_agent(self, key):
        if key != self.agent:
            self.session, self.fresh = None, False
        self.agent = key
        sessions.set_setting(self.db, "last_agent", key)

    # -- conversations --------------------------------------------------------
    def new_conversation(self):
        self.session, self.fresh = None, False

    def resume(self, native_id):
        row = sessions.get_session(self.db, native_id)
        if row is None:
            raise ProtocolError("Unknown XFRAME session.")
        self.session, self.fresh = native_id, False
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
    def _check_agent(self, need_embedded):
        info = sessions.capabilities(self.agent, self.db)
        name = NAMES[self.agent]
        if not info.get("installed"):
            raise ProtocolError(f"{name} is not installed (not found on PATH).")
        if not info.get("sessions"):
            raise ProtocolError(info.get("error") or f"{name} does not support saved sessions.")
        if need_embedded and not info.get("embedded"):
            raise ProtocolError(f"{name} does not support embedded turns. Use ctrl+t to open it natively.")

    def _session_workspace(self):
        row = self.session_row()
        return row["workspace"] if row else self.path

    async def _ensure_session(self, prompt):
        if self.session is not None:
            return None
        title = sessions.title_for(prompt, self.agent)
        native_id = await asyncio.to_thread(sessions.reserve_id, self.agent, self.path, title)
        sessions.create_session(self.db, self.agent, self.path, title, native_id=native_id)
        self.session, self.fresh = native_id, True
        return SessionStarted(native_id)

    async def send(self, prompt):
        """Run one embedded turn and yield its events. Raises ProtocolError before it starts."""
        self._check_agent(need_embedded=True)
        started = await self._ensure_session(prompt)
        if started:
            yield started
        native_id = self.session
        lock = sessions.SessionLock(self.db, native_id)
        lock_fds = lock.acquire()
        code = None
        try:
            self.turn = embedded.Turn(self.agent, native_id, self.fresh, prompt,
                                      self._session_workspace(), lock_fds)
            async for event in self.turn.events():
                if isinstance(event, embedded.Exit):
                    code = event.code
                yield event
        finally:
            # From here on the id may exist. If it does not, the Claude retry
            # in embedded.Turn switches back to --session-id once.
            self.fresh = False
            self.turn = None
            lock.release()
            sessions.finish_session(self.db, native_id, code)

    def interrupt(self):
        if self.turn is not None:
            self.turn.interrupt()
            return True
        return False

    @property
    def busy(self):
        return self.turn is not None

    # -- native handoff -------------------------------------------------------
    async def prepare_native(self):
        """Reserve a session if needed. Returns (argv, cwd, lock)."""
        self._check_agent(need_embedded=False)
        if self.session is None:
            title = f"{NAMES[self.agent]} session"
            native_id = await asyncio.to_thread(sessions.reserve_id, self.agent, self.path, title)
            sessions.create_session(self.db, self.agent, self.path, title, native_id=native_id)
            self.session, self.fresh = native_id, True
        lock = sessions.SessionLock(self.db, self.session)
        lock.acquire()
        argv = sessions.native_argv(self.agent, self.session, self.fresh)
        return argv, self._session_workspace(), lock

    def finish_native(self, lock, code, seconds):
        lock.release()
        sessions.finish_session(self.db, self.session, code)
        # Claude creates the conversation only once a message is sent. If none was,
        # the embedded retry switches between --session-id and --resume as needed.
        self.fresh = False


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
