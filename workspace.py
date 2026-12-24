"""The state of one XFRAME window: workspace, agent, active session, running turn.

Shared by the full-screen app and the plain line mode. No printing here.
"""

import asyncio
from contextlib import aclosing
import json
import os
import re
import sys
import uuid
import sqlite3
import dataclasses
from dataclasses import dataclass
from pathlib import Path
import time

import agents
from agents import base as events
import aware
import catchup
import chat_memory
import chat_evidence
import folder_snapshot
import fresh
import edit
import history
import knowledge
import redact
import review
import saved_find
import sessions
import skills
import structure_map
import trust
import tasks
import textsafe
import usage
import wake
import waiting
from sessions import ProtocolError


COMPACT_KINDS = ("claude", "codex")


def token_limit(value, minimum, maximum):
    # Bound the significant digits before converting even a very long input.
    match = re.fullmatch(r"0*([0-9]{1,7})(k?)", value or "")
    if match:
        tokens = int(match[1]) * (1000 if match[2] else 1)
        if minimum <= tokens <= maximum:
            return tokens
    return None


@dataclass
class SessionStarted:
    """A new native session was reserved for this conversation."""
    native_id: str


@dataclass(frozen=True)
class TurnSettings:
    """Adapter overrides and the model and effort the screen can name."""
    model: str | None
    effort: str | None
    shown: tuple[str, str]


class FinishedContext(events.Context):
    """A context reading looked up in the agent's record after the turn ends."""


class Thread:
    """The conversation id shared by a window's workspaces, allocated when first needed."""
    def __init__(self):
        self.id = None
        self.shown_reviews = {}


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
        sessions.migrate_conversations(db)
        usage.initialize(db)
        self.observe_replies = False   # ordinary chat entry points opt in
        self.task = None             # id of the task the conversation works on
        self.session = None          # native id of the active conversation
        self.fresh = False           # True until the first turn or native run on a new id
        self.turn = None
        self.turn_id = None          # the `turns` row of the last turn sent (the controller links its try)
        self.turn_agent = None       # the agent of the running turn (never relabelled mid-turn)
        self.last_event_at = None
        self._recorder = None
        self.sending = False         # from Enter until the turn ends (busy)
        self._once = None            # (folder, identity): a one-turn yes for unbindable config
        self.stop_requested = False  # Esc before the agent's process existed
        self.phase = ""              # slow work before a turn ("checking this folder's agent config")
        self.too_large = ""          # why the last /trust screen's config could not be bound
        self._views = {}             # agent -> (folder, what turns there use instead of your setup)
        self.switch_pane = None      # set by the app: set_agent selects that agent instead
        self.thread = Thread()       # the conversation this session belongs to (the app shares one)
        # An entry of the window (an agent + a model + its own session): its model and effort
        # ("" = the agent's default). None: not an entry, the agent's chosen model applies.
        self.entry_model = None
        self.entry_effort = None
        self.entry_choice = None     # settings key while an explicitly chosen entry has no session
        self.agent = self._initial_agent()
        structure_map.prepare(self.path, self.adapter.process_path)

    # -- agents ---------------------------------------------------------------
    @property
    def adapter(self):
        return agents.get(self.agent)

    @property
    def name(self):
        return agents.name(self.agent)

    def _initial_agent(self):
        saved = sessions.setting(self.db, "last_agent")
        from agents.profiles import is_profile_id
        if is_profile_id(saved) and agents.known(saved):
            return saved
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

    async def ensure_checked(self, key=None, again=False):
        """Wait (without blocking the screen) for this agent's start-up check. The check
        describes your own setup and runs in XFRAME's neutral folder (agents.base.neutral_folder),
        never in the folder in use; then what an approved folder changes is read (refresh_view)."""
        key = key or self.agent
        await asyncio.to_thread(agents.get(key).check_once, self.run_folder(), again)
        if agents.get(key).program:
            await self.refresh_view(key)

    async def refresh_view(self, key=None):
        """What a turn in the run folder uses instead of your own setup (its model, its login),
        read only once that folder's config is approved: before that, nothing in the folder
        decides what XFRAME shows. Off the screen's loop."""
        key = key or self.agent
        folder = trust.real(self.run_folder())
        try:
            # What the folder's config changes is shown once the agent itself trusts the folder.
            trusted = not await asyncio.to_thread(agents.get(key).will_ask, folder)
            view = await asyncio.to_thread(agents.get(key).folder_view, folder) if trusted else {}
        except Exception:                    # a view is extra: never let it break a check
            view = {}
        self._views[key] = (folder, view or {})
        return view

    async def refresh_views(self):
        for key in agents.ids():
            await self.refresh_view(key)

    def view(self, key=None):
        entry = self._views.get(key or self.agent)
        return entry[1] if entry and entry[0] == trust.real(self.run_folder()) else {}

    def model(self, key=None):
        agent = key or self.agent
        if self.entry_model is not None and (key is None or key == self.agent):
            return self.entry_model or None
        return self.starting_model(agent)

    def starting_model(self, agent):
        """The model you chose for new chats, or None: the agent's own default, sent without --model."""
        return sessions.setting(self.db, f"model:{agent}") or None

    def reported_default(self, agent):
        """What the agent last said its default is. For display only: it may have changed since."""
        return sessions.setting(self.db, f"default-model:{agent}") or ""

    def effort(self, key=None):
        if self.entry_effort is not None and (key is None or key == self.agent):
            return self.entry_effort or None
        return sessions.setting(self.db, f"effort:{key or self.agent}") or None

    def model_defaults(self):
        return self.adapter.model_settings(self.db, self.view(), use_choices=False)

    def turn_settings(self):
        """Resolve the entry's overrides and the defaults the adapter is expected to use."""
        model, effort = self.model(), self.effort()
        caps = self.agent_info()
        chosen = model if caps.model else None
        chosen_effort = effort if caps.effort else None
        default_model, default_effort, _ = self.model_defaults()
        shown_model = chosen or default_model or self.reported_default(self.agent)
        levels = self.adapter.effort_levels_for(shown_model or None, caps)
        if chosen_effort and chosen_effort not in levels:
            chosen_effort = effort = None
        if chosen and chosen_effort:
            return TurnSettings(model, effort, (chosen, chosen_effort))
        if default_effort and caps.effort and default_effort not in levels:
            default_effort = ""
        shown_effort = chosen_effort or default_effort
        # A resumed Codex thread can carry different defaults. Apply the settings we show.
        if self.session and self.adapter.conversation_keeps_model:
            model = model or default_model
            effort = effort or shown_effort
        return TurnSettings(model, effort, (shown_model, shown_effort))

    async def constraints(self, argument):
        if self.task is not None or catchup.team_active(self.db, self.thread.id):
            return "/constraints is for chat."
        if argument.strip().startswith("add ") and not self.session and not self.db.execute(
                "SELECT 1 FROM agent_sessions WHERE conversation=? LIMIT 1", (self.thread.id,)).fetchone():
            # A rule can start a chat. Reserve its normal entry so /sessions can reopen it
            # even if the owner closes the window before sending the first message.
            try:
                self.session = await self._start_session("Chat rules")
            except (OSError, ProtocolError) as exc:
                return f"Could not open the chat to save its rule: {exc}"
            self.fresh = True
        return chat_memory.command(self.db, self.thread.id, argument)

    def compact_limit(self, kind):
        return token_limit(sessions.setting(self.db, f"compact_at:{kind}"), 100_000, 1_000_000)

    def launch_options(self, adapter, caps):
        kind = getattr(adapter, "runtime", adapter.id)
        options = adapter.compact_options(self.compact_limit(kind)) if caps.compact_limit_supported else ()
        if kind == "codex" and (cap := self.tool_limit()):
            return (*options, *adapter.tool_cap_options(cap))
        return options

    def compact_values(self, *, include_off=False):
        labels = []
        for kind in COMPACT_KINDS:
            limit = self.compact_limit(kind)
            if limit is None and not include_off:
                continue
            label = f"{limit // 1000}k" if limit and limit % 1000 == 0 else str(limit or "off")
            labels.append(f"{agents.name(kind)} {label}")
        return " · ".join(labels)

    async def compact_at(self, argument):
        words = argument.lower().split()
        if words:
            kinds = COMPACT_KINDS
            if len(words) == 2 and words[0] in kinds:
                kinds = (words.pop(0),)
            limit = token_limit(words[0], 100_000, 1_000_000) if len(words) == 1 else None
            if limit is None and words != ["off"]:
                return "Use off or a compact limit from 100,000 to 1,000,000 tokens."
            value = str(limit) if limit else ""
            if not sessions.set_settings(self.db, [(f"compact_at:{kind}", value) for kind in kinds]):
                return "Could not save the compact limit."
        claude = agents.get("claude")
        await asyncio.to_thread(claude.check_once, self.run_folder())
        text = self.compact_values(include_off=True)
        if self.agent_info("claude").compact_limit_supported is False:
            text += "\nThis Claude Code version has no --autocompact switch."
        return text

    def tool_limit(self):
        return token_limit(sessions.setting(self.db, "tool_cap:codex"), 500, 10_000)

    def tool_cap_label(self):
        cap = self.tool_limit()
        return f"{cap:,} tokens" if cap else ""

    def tool_cap(self, argument):
        words = argument.lower().split()
        if words:
            if len(words) == 2 and words[0] == "claude":
                return "Claude Code has no such switch."
            cap = token_limit(words[0], 500, 10_000) if len(words) == 1 else None
            if cap is None and words != ["off"]:
                return "Use off or a tool cap from 500 to 10,000 tokens."
            if not sessions.set_setting(self.db, "tool_cap:codex", str(cap) if cap else ""):
                return "Could not save the tool cap."
        return f"Codex tool cap is {self.tool_cap_label() or 'off'}."

    def set_model(self, value, key=None):
        """Also the model a new chat's first entry of this agent starts with (the last chosen)."""
        if self.entry_model is not None and (key is None or key == self.agent):
            self.entry_model = value or ""
            if self.session:
                sessions.set_entry(self.db, self.session, model=self.entry_model)
            else:
                self.save_entry_choice()
            # (A new chat starts with an entry's model only once a reply with it succeeded:
            # a name the agent refused is never remembered as the default.)
            sessions.set_setting(self.db, f"model-seen-after:{key or self.agent}", str(time.time()))
            return
        sessions.set_setting(self.db, f"model:{key or self.agent}", value or "")
        # Whatever was seen before this choice no longer says what the next turn uses.
        sessions.set_setting(self.db, f"model-seen-after:{key or self.agent}", str(time.time()))

    def set_effort(self, value, key=None):
        if self.entry_effort is not None and (key is None or key == self.agent):
            self.entry_effort = value or ""
            if self.session:
                sessions.set_entry(self.db, self.session, effort=self.entry_effort)
            else:
                self.save_entry_choice()
        sessions.set_setting(self.db, f"effort:{key or self.agent}", value or "")

    def save_entry_choice(self, *, extra=False):
        if self.thread.id is None:
            self.thread.id = str(uuid.uuid4())
        if self.entry_choice is None:
            entry = uuid.uuid4() if extra else self.agent
            self.entry_choice = f"chat.unused:{self.thread.id}:{entry}"
        sessions.set_setting(self.db, self.entry_choice,
                             json.dumps([self.agent, self.entry_model, self.entry_effort]))

    def discard_entry_choice(self):
        if self.entry_choice:
            try:
                with self.db:
                    self.db.execute("DELETE FROM settings WHERE key=?", (self.entry_choice,))
                self.entry_choice = None
            except sqlite3.Error:
                pass

    def set_agent(self, key):
        if self.switch_pane is not None:
            self.switch_pane(key)              # in the app each agent has its own pane and workspace
            return
        if self.busy:
            raise ProtocolError(BUSY)
        if key != self.agent:
            self.session, self.fresh, self.task = None, False, None
            self.thread.id = None
            self.entry_choice = None
        self.agent = key
        sessions.set_setting(self.db, "last_agent", key)

    # -- conversations --------------------------------------------------------
    def new_conversation(self):
        if self.busy:
            raise ProtocolError(BUSY)
        self.session, self.fresh, self.task = None, False, None
        self.thread.id = None
        self.entry_choice = None

    def resume(self, native_id, *, remember=True):
        if self.busy:
            raise ProtocolError(BUSY)
        row = sessions.get_session(self.db, native_id)
        if row is None:
            raise ProtocolError("Unknown XFRAME session.")
        if conversation := row["conversation"]:
            active = sessions.fresh_sessions(self.db, conversation).get(native_id, native_id)
            if active != native_id:
                native_id, row = active, sessions.get_session(self.db, active)
        from agents.profiles import active_record, is_profile_id
        if is_profile_id(row["agent"]):
            if not active_record(self.db, row["agent"]):
                raise ProtocolError("The provider for this session was removed or edited.")
        if not agents.known(row["agent"]):
            raise ProtocolError(f"No agent adapter for {row['agent']!r} is registered.")
        self.session = agents.get(row["agent"]).resume_session(native_id)
        self.entry_choice = None
        self.thread.id = row["conversation"] or native_id
        chat_memory.drain(self.db, self.thread.id)
        self.fresh = False
        self.task = row["task_id"]
        self.agent = row["agent"]
        structure_map.prepare(self.run_folder(), self.adapter.process_path)
        if "model" in row.keys() and row["model"] is not None:
            self.entry_model = row["model"] or ""            # the entry this session is
            self.entry_effort = row["effort"] or ""
        if remember:
            sessions.set_setting(self.db, "last_agent", row["agent"])
        return row

    def recent(self, limit=3):
        """This folder's latest conversations with an agent this XFRAME has (an old database
        may hold others: /sessions lists them, not offered)."""
        rows = sessions.list_conversations(self.db, self.path)
        return [row for row in rows if any(agents.known(a) for a in row["agents"])][:limit]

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
        if caps.installed and caps.problem:          # say what is wrong, not "not supported"
            raise ProtocolError(f"{self.name} {caps.problem.removeprefix('cannot start: ')}. XFRAME checks it "
                                f"again when you send (at most every {RECHECK_AFTER} s).")
        for what in ("installed", *needed):
            if not getattr(caps, what):
                raise ProtocolError(caps.refusal(what))
        return caps

    def status(self, key=None):
        return agents.get(key or self.agent).get_status(self.db, self.path, probe=False, view=self.view(key))

    def _session_workspace(self):
        return self.run_folder()

    def run_folder(self):
        """The folder the agent will really run in: the conversation's own folder, else the
        task's, else this window's. Every gate decision and /trust use this one."""
        row = self.session_row()
        if row:
            return textsafe.path_from_key(row["workspace"])
        task = tasks.get(self.db, self.task) if self.task else None
        if task:
            return textsafe.path_from_key(task["workspace"])
        return self.path

    # -- folder trust (rules in trust.py) -------------------------------------
    # Reading a folder's config (and hashing it) can be slow in a hostile folder: a huge
    # tree, a symlink loop. It never runs on the screen's loop: the *_async forms read
    # XFRAME's own record on the loop and do the folder work in a thread.
    def _gather(self, folder, agent, record, report=None, fingerprint=None):
        """The slow facts about a folder (no database: safe in a thread), or None when it
        carries nothing for the agent. `report` and `fingerprint`, when given, are the ones
        just read for the /trust screen (not read twice)."""
        adapter = agents.get(agent)
        if report is not None:
            items = next(found for name, found, _ in report if name == agents.name(agent))
        else:
            items = adapter.project_files(folder)
        # The Codex trust write happens only when a conversation starts, not on a resume.
        effect = adapter.trust_side_effect(folder) if self.session is None else None
        if not items and not effect:
            return None
        identity = trust.identity(folder)
        agent_trusts = bool(items and not effect and adapter.trusted(folder) is True)
        needed = (record is not None and record["identity"] == identity) or not agent_trusts
        if needed and report is None:
            fingerprint = trust.fingerprint(self._all_items(folder))
        return {"identity": identity, "agent_trusts": agent_trusts, "fingerprint": fingerprint if needed else None}

    def _decide(self, folder, gathered, record):
        if gathered is None:
            return "clean"
        if self._once == (folder, gathered["identity"]):
            return "once"
        state = "no"
        if record is not None:
            if record["identity"] != gathered["identity"]:
                state = "replaced"
            elif gathered["fingerprint"] is None:
                state = "unbindable"
            elif record["fingerprint"] != gathered["fingerprint"]:
                state = "changed"
            else:
                return "xframe"
        if gathered["agent_trusts"]:
            return "agent"
        if state == "no" and gathered["fingerprint"] is None:
            state = "unbindable"
        return state

    def trust_state(self, path=None, agent=None):
        """Whether a turn may run in this folder for this agent:
        "clean" (it carries no config for the agent), "xframe" (your /trust yes, still
        matching), "agent" (the agent's own record names exactly every carrying folder),
        "once" (a one-turn yes for config too large to bind), or why not: "no", "changed",
        "replaced", "unbindable". Blocking: the screen uses trust_state_async."""
        folder = trust.real(path or self.run_folder())
        record = sessions.folder_record(self.db, folder)
        return self._decide(folder, self._gather(folder, agent or self.agent, record), record)

    async def trust_state_async(self, path=None, agent=None):
        folder = trust.real(path or self.run_folder())
        record = sessions.folder_record(self.db, folder)
        gathered = await self._off_loop(self._gather, folder, agent or self.agent, record)
        return self._decide(folder, gathered, record)

    async def _off_loop(self, func, *args):
        """Run folder work in a thread. Past a moment the window says what it is doing
        (self.phase); Esc during a send stops waiting at once (the thread's answer is
        dropped; nothing was started)."""
        work = asyncio.ensure_future(asyncio.to_thread(func, *args))
        started = time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({work}, timeout=0.05)
                if done:
                    return work.result()
                if self.sending and self.stop_requested:
                    work.add_done_callback(lambda w: w.cancelled() or w.exception())
                    self._stopped_before_start()
                if time.monotonic() - started > 0.3:
                    self.phase = "checking this folder's agent config"
        finally:
            self.phase = ""

    def trusted(self, path=None):
        return self.trust_state(path) in OK_STATES

    def _all_items(self, folder):
        return [item for key in agents.ids() for item in agents.get(key).project_files(folder)]

    def trust_report(self, path=None):
        """[(agent name, [trust.Item], side effect sentence or None)] for the folder the agent
        will run in. Blocking (reads the folder): the screen uses trust_screen."""
        folder = trust.real(path or self.run_folder())
        report = [(agents.name(key), agents.get(key).project_files(folder),
                   agents.get(key).trust_side_effect(folder)) for key in agents.ids()]
        return report

    def screen_fingerprint(self, report, why=None):
        return trust.fingerprint([item for _, items, _ in report for item in items], why)

    async def trust_screen(self, path=None):
        """(folder, report, fingerprint, identity, state) for the /trust screen, built off the
        screen's loop. The yes binds this fingerprint and identity: what the screen SHOWED."""
        folder = trust.real(path or self.run_folder())
        record = sessions.folder_record(self.db, folder)

        why = []

        def build():
            report = self.trust_report(folder)
            fingerprint = self.screen_fingerprint(report, why)
            gathered = self._gather(folder, self.agent, record, report, fingerprint)
            return report, fingerprint, trust.identity(folder), gathered

        report, fingerprint, identity, gathered = await self._off_loop(build)
        self.too_large = why[0] if why else ""
        return folder, report, fingerprint, identity, self._decide(folder, gathered, record)

    def as_shown(self, folder, fingerprint, identity):
        """Whether the folder is still what its /trust screen showed (blocking: a thread)."""
        folder = trust.real(folder)
        return (trust.identity(folder) == identity and
                self.screen_fingerprint(self.trust_report(folder)) == fingerprint)

    def trust(self, path=None, fingerprint=None, report=None, identity=None):
        """Record your yes for exactly this folder, bound to what the screen SHOWED: pass
        the fingerprint (and identity) taken when the screen was built. The screen compares
        them with the folder at the moment of the yes first (as_shown) and records nothing
        when it changed; a change after the yes is caught before the agent starts."""
        folder = trust.real(path or self.run_folder())
        report = report if report is not None else self.trust_report(folder)
        if fingerprint is None and report is not None and identity is None:
            fingerprint = self.screen_fingerprint(report)
        identity = identity or trust.identity(folder)
        files = [f"{name}: {item.path}" for name, found, _ in report for item in found]
        if fingerprint is None:                  # too large to bind: this yes is for one turn
            self._once = (folder, identity)
            return
        sessions.trust_folder(self.db, folder, files, identity, fingerprint)

    async def _require_trust(self, action="sent"):
        """Sending follows the agent's own trust record, nothing else: when the agent's own
        terminal would ask about this folder, the message waits until the owner answered it
        there (NeedsTrust; the window shows one "needs your OK" line). XFRAME never asks its own
        question, and its old trusted_folders records are not consulted."""
        folder = self.run_folder()
        adapter = self.adapter
        if not await self._off_loop(adapter.will_ask, folder):
            return
        raise NeedsTrust(f"{self.name} needs your OK for this folder.", folder, "ask")

    def trust_facts(self, folder):
        """What /trust shows (blocking: reads the folder): [(agent id, asks, [shown paths])] for
        each installed agent; asks is False (its own record trusts the folder), True (its own
        terminal would ask) or None (not known). Read-only."""
        out = []
        for key in agents.ids():
            adapter = agents.get(key)
            if not self.agent_info(key).installed:
                continue
            try:
                recorded = adapter.recorded_trust() if hasattr(adapter, "recorded_trust") else None
                asks = adapter.will_ask(folder) if recorded is not None else None
            except Exception:
                asks = None
            try:
                items = adapter.project_files(folder)
            except Exception:
                items = []
            names = []
            for item in items:
                shown = (os.path.relpath(item.path, folder) if item.path.startswith(folder + os.sep)
                         else tilde(item.path))
                files = [text[5:].split(" (")[0] for kind, text in item.details
                         if kind == "file" and text.startswith("file ")]
                if files:                                  # a folder of config: its files, briefly
                    shown += f" ({', '.join(files[:3])}{', ...' if len(files) > 3 else ''})"
                if shown not in names:
                    names.append(shown)
            out.append((key, asks, names))
        return out

    async def trusted_by_agent(self, folder=None, agent=None):
        """Whether the agent's own terminal would go on here without asking (its own record)."""
        folder = folder or self.run_folder()
        return not await self._off_loop(agents.get(agent or self.agent).will_ask, folder)

    def _refuse_outside_writer(self, native_id):
        holder = self.adapter.outside_process(native_id)
        if holder:
            raise ProtocolError(f"This session is open in another program: {holder}. Close it first.")

    async def _start_session(self, prompt, *, fresh_from=None):
        task = tasks.get(self.db, self.task) if self.task else None
        if fresh_from:
            title = self.session_row()["title"]
        else:
            title = sessions.title_for(task["objective"] if task else getattr(prompt, "shown", prompt), self.name)
        workspace = self.run_folder()
        native_id = await asyncio.to_thread(self.adapter.start_session, workspace, title)
        self._stopped_before_start()     # Esc while the session was being created: keep nothing
        if fresh_from and catchup.team_active(self.db, self.thread.id):
            raise ProtocolError(catchup.CHAT_ONLY)
        if self.thread.id is None:
            self.thread.id = str(uuid.uuid4())
        model = self.entry_model if self.entry_model is not None else self.model()
        await sessions.save_session(self.db, self.agent, workspace, title, self.task, native_id,
                                    conversation=self.thread.id,
                                    model=model, effort=self.effort(),
                                    entry_choice=self.entry_choice if not fresh_from else None, fresh_from=fresh_from,
                                    awareness=task is None)
        if task:
            try:
                with self.db:
                    tasks.record(self.db, self.task, f"Started {self.name} session {native_id[:8]}")
            except sqlite3.Error:
                pass
        return native_id

    async def _start_edit_session(self, prompt, old):
        row = self.session_row()
        title = row["title"]
        workspace = self.run_folder()
        try:
            native_id = await asyncio.to_thread(self.adapter.fork_session, old, prompt.target.checkpoint,
                                                workspace, title)
        except ProtocolError as exc:
            raise edit.CannotGoBack(str(exc)) from None
        self._stopped_before_start()
        await sessions.save_session(self.db, self.agent, workspace, title, self.task, native_id,
                                    conversation=self.thread.id, model=self.entry_model or "",
                                    effort=self.entry_effort or "", fresh_from=old, awareness=False)
        return native_id

    async def send(self, prompt, *, permission_handler=None, token_usage=None, save_status=None, settings=None):
        """Run one interactive turn, log it, and yield its events. Raises ProtocolError before it
        starts (the message never reached the agent; the caller gives it back to the user)."""
        if self.sending:
            raise ProtocolError(BUSY)
        self.sending, self.stop_requested = True, False
        self.last_event_at = None
        path = self.path
        if isinstance(prompt, review.Request) and self.session is None:
            self.path = str(prompt.folder)
        try:
            if isinstance(prompt, edit.Send):
                if self.task is not None or not self.session or not self.thread.id:
                    raise edit.CannotGoBack("There is no sent message to edit in this entry.")
                old = self.session
                lock = sessions.SessionLock(self.db, old)
                lock.acquire()
                try:
                    self._refuse_outside_writer(old)
                    async with aclosing(self._send(prompt, permission_handler, token_usage, save_status, settings,
                                                   edit_from=old)) as stream:
                        async for event in stream:
                            yield event
                finally:
                    lock.release()
            elif isinstance(prompt, fresh.Send):
                if catchup.team_active(self.db, self.thread.id):
                    raise ProtocolError(fresh.TEAM_ONLY)
                if self.task is not None:
                    raise ProtocolError(fresh.CHAT_ONLY)
                if self.session is None or not self.thread.id:
                    raise ProtocolError(fresh.no_session(self.name))
                old = self.session
                lock = sessions.SessionLock(self.db, old)
                lock.acquire()
                try:
                    if sessions.fresh_sessions(self.db, self.thread.id).get(old, old) != old:
                        raise ProtocolError("This entry has moved to a fresh session in another window.")
                    self._refuse_outside_writer(old)
                    async with aclosing(self._send(prompt, permission_handler, token_usage, save_status, settings,
                                                   fresh_from=old)) as stream:
                        async for event in stream:
                            yield event
                finally:
                    lock.release()
            elif isinstance(prompt, (review.Request, review.Revision)):
                with review.cycle_lock(self.db, self.thread.id, prompt.root):
                    if getattr(prompt, "key_version", None) is not None:
                        current = review.KeyRow(prompt.source_id, review.last_result(self.db, prompt.source_id))
                        if current.version != prompt.key_version:
                            raise review.RowChanged(review.ROW_CHANGED)
                    if reason := review.stop_reason(self.db, self.thread.id, prompt.root):
                        raise ProtocolError(reason)
                    async with aclosing(self._send(prompt, permission_handler, token_usage, save_status, settings)) as stream:
                        async for event in stream:
                            yield event
            else:
                async for event in self._send(prompt, permission_handler, token_usage, save_status, settings):
                    yield event
        finally:
            self.path = path
            self.sending = False

    def _stopped_before_start(self):
        if self.stop_requested:
            raise StoppedBeforeStart("Stopped before it started: nothing was sent. Your message is back in "
                                     "the input.")

    async def _send(self, prompt, permission_handler, token_usage, save_status, settings, *, fresh_from=None,
                    edit_from=None):
        self._check_provider()
        await asyncio.to_thread(self.adapter.check_once, self.run_folder())
        adapter = self.adapter
        if self.status().state in ("did not answer", "cannot start") and \
                time.monotonic() - adapter.__dict__.get("_checked_at", 0) >= RECHECK_AFTER:
            # A broken or slow agent is not dead for the whole run: look again (not too often).
            await asyncio.to_thread(adapter.check_once, self.run_folder(), True)
        caps = self.check("sessions", "interactive")
        status = self.status()
        settings = settings or self.turn_settings()
        if status.state == "not logged in":
            raise ProtocolError(status.reason)
        await self._require_trust()
        if isinstance(prompt, review.Request) and review.job_active(self.db, self.thread.id):
            raise ProtocolError(review.CHAT_ONLY)
        waiting_id = getattr(prompt, "waiting_id", None)
        if isinstance(prompt, catchup.Send):
            waiting_owner = getattr(prompt, "waiting_owner", None)
            prompt = await prompt.prepare(self.db, self.thread.id, self.session)
            self._stopped_before_start()
            if isinstance(prompt, catchup.NothingToSend):
                yield prompt
                return
            if waiting_id:
                prompt.waiting_id, prompt.waiting_owner = waiting_id, waiting_owner
        if edit_from:
            native_id = await self._start_edit_session(prompt, edit_from)
            yield SessionStarted(native_id)
        elif fresh_from:
            names, pending, queued = prompt.context() if prompt.context else ({}, (), ())
            pack = await fresh.read(self.db, self.thread.id, fresh_from, prompt.name,
                                    names=names, pending=pending, waiting=queued)
            if catchup.team_active(self.db, self.thread.id):
                raise ProtocolError(fresh.TEAM_ONLY)
            prompt = fresh.Request(pack, prompt.words, sessions.context_of(self.db, fresh_from))
            self._stopped_before_start()
            native_id = await self._start_session(prompt, fresh_from=fresh_from)
            yield SessionStarted(native_id)
        else:
            if self.session is None:
                self.session, self.fresh = await self._start_session(prompt), True
                yield SessionStarted(self.session)
            native_id = self.session
        starting = bool(fresh_from) or self.fresh
        self._stopped_before_start()
        lock = sessions.SessionLock(self.db, native_id)
        lock.acquire()
        adapter = self.adapter
        plan = getattr(prompt, "plan", None) is not None    # /tasks: the plan prompt (it must answer JSON only)
        try:
            self._refuse_outside_writer(native_id)
            if not edit_from:
                starting = adapter.fresh(native_id, starting)
            if not fresh_from and not edit_from:
                self.fresh = starting
            await self._require_trust()  # again, as late as possible before the agent starts
            self._stopped_before_start()
            # After Esc, the agent's own record tells whether it received the message.
            before = (await asyncio.to_thread(adapter.record_size, native_id)
                      if adapter.session_record_supported else None)
            self._stopped_before_start()
            if isinstance(prompt, (review.Revision, review.Request)):
                if self.task is not None or review.job_active(self.db, self.thread.id):
                    raise ProtocolError(review.CHAT_ONLY)
                previous = review.last_result(self.db, prompt.source_id)
                if isinstance(prompt, review.Revision) and (
                        review.latest_id(self.db, self.thread.id, native_id) != prompt.source_id
                        or not previous or previous["reviewer_turn"] != prompt.reviewer_turn):
                    raise ProtocolError("The reply changed. Check its latest review.")
            prepared_quote = prompt.prepare(self.db) if isinstance(prompt, saved_find.Quote) else None
            ordinary = (self.observe_replies and self.task is None
                        and not isinstance(prompt, (review.Request, catchup.Request, fresh.Request))
                        and not isinstance(prompt, edit.Send)
                        and getattr(prompt, "plan", None) is None
                        and not getattr(prompt, "automatic", False))
            ordinary = ordinary and not catchup.team_active(self.db, self.thread.id)
            # "//compact" reaches the agent as its own slash command: text added after it would break it.
            native_command = str(prompt).lstrip().startswith("/")
            addition = (aware.prepare(self.db, self.thread.id, native_id, self.name, starting=starting)
                        if ordinary and not native_command else None)
            folder = self._session_workspace()
            conflict = plan and prompt.plan.get("evidence_conflict")
            catalog = (await asyncio.to_thread(skills.INDEX.load, folder)
                       if self.observe_replies and self.task is None else None)
            items = (knowledge.folder_entries(knowledge.entries(self.db), folder, adapter.process_path)
                     if catalog is not None or conflict else ())
            runs = knowledge.Runs(items) if items or ordinary else None
            message = prompt.words if fresh_from else getattr(prompt, "shown", str(prompt))
            hint, hint_why, retrieval = await skills.turn_guidance(
                self.db, folder, fresh_from or native_id, self.agent, message, catalog, items, adapter.process_path,
                ordinary=ordinary, handover=bool(fresh_from), conflict=conflict, native_command=native_command)
            config = None
            config_notice = ""
            if self.task is None and not plan and self.thread.id and not self.thread.id.startswith(sessions.JOB_THREAD):
                try:
                    previous = self.db.execute("""
                        SELECT e.payload FROM turn_events e JOIN turns t ON t.id=e.turn_id
                        WHERE t.conversation=? AND t.agent=? AND e.kind='config_snapshot'
                        ORDER BY t.started DESC, t.id DESC LIMIT 1
                    """, (self.thread.id, self.agent)).fetchone()
                    config = await asyncio.to_thread(trust.config_snapshot, adapter, folder)
                    config_notice = trust.config_notice(self.name, json.loads(previous[0])["files"] if previous else None,
                                                        config)
                except (OSError, sqlite3.Error, ValueError):
                    pass

            if ordinary and not native_command and not isinstance(prompt, review.Revision):
                addition = await aware.with_workers(self.db, native_id, addition)
            self._stopped_before_start()
            waking = isinstance(prompt, wake.Message)
            chat_turn = (ordinary and not isinstance(prompt, review.Revision) or waking) and self.task is None
            if waking and (not getattr(prompt, "can_send", lambda: True)()
                           or not wake.claim(self.db, self.thread.id, native_id, prompt)):
                raise wake.Skipped()
        except BaseException:
            lock.release()
            raise
        self._once = None                # a one-turn yes is used up
        notices = []
        warned = False

        def saved(log, error):
            nonlocal warned
            if self._recorder is not None and self._recorder.log is log:
                self.turn_id = log.turn_id
            notice = None
            if error is None:
                if warned:           # a short wait for another writer was never said, so nor is its end
                    warned = False
                    notice = events.Notice("saving works again", "xframe")
            elif not warned:
                warned = True
                reason = textsafe.one_line(redact.terminal(error), 80).rstrip(".")
                notice = events.Notice(f"xframe could not save this reply: {reason}. "
                                       "What you see is not in the saved chat.")
            if save_status is not None:
                save_status(log, error, notice)
            elif notice is not None:
                notices.append(notice)

        log = history.TurnLog(self.db, native_id, self.agent, self.task, on_save=saved)
        self.turn_id = log.turn_id
        if chat_turn:
            log.event("wake_context")
        relay = getattr(prompt, "relay", None)        # a message with another agent's reply attached
        reviewing = isinstance(prompt, review.Request)
        catching_up = isinstance(prompt, catchup.Request)
        # The plan prompt asks for JSON only: no style line. The supervisor's advice is talk to the
        # owner (a short report): his style line goes with it.
        advice = plan and prompt.plan.get("advice") is not None
        style = ("" if waking or reviewing or catching_up or fresh_from or prepared_quote is not None or (plan and not advice)
                 else simple_line(self.db))
        # What is stored as your message is your own words; the added style line is kept apart.
        item = getattr(prompt, "item", None)          # the attached reply: which turn it was (never sent twice)
        pack_request = catching_up or bool(fresh_from)
        earlier_turn = getattr(prompt, "earlier_turn", None)
        delivery = None
        user = dict(text=prompt.shown if pack_request or plan or reviewing or earlier_turn else str(prompt),
                    **({"edit_replaces": list(prompt.target.replaced_turns),
                        "edit_original": prompt.target.turn_id} if edit_from else {}),
                    **({"earlier_turn": earlier_turn} if earlier_turn else {}),
                    **({"automatic": True} if getattr(prompt, "automatic", False) else {}),
                    **({"wake": prompt.reason, "shown": wake.quiet(self.name, prompt.reason),
                        "workers_note": prompt.note.saved()} if waking else {}),
                    **({"review_root": prompt.root, "review_round": prompt.round,
                        "revision_of": prompt.source_id} if isinstance(prompt, review.Revision) else {}),
                    **({"review_turn": prompt.source_id} if reviewing else {}),
                    **({"pack_summary": prompt.summary} if pack_request else {}),
                    **({"memory_owner_words": prompt.original_words}
                       if pack_request and prompt.original_words != prompt.words else {}),
                    **({"catchup_turns": prompt.included, "catchup_left_out": prompt.left_out,
                        "catchup_prompt": str(prompt), "catchup_words": prompt.words} if catching_up else {}),
                    **({"fresh_divider": prompt.divider, "fresh_prompt": hint.append(prompt) if hint else str(prompt),
                        "fresh_words": prompt.words,
                        "fresh_turns": prompt.included, "fresh_left_out": prompt.left_out} if fresh_from else {}),
                    **({"shown": prompt.shown, "relay": relay} if relay else {}),
                    **({"relay_turn": item["id"]} if relay and isinstance(item, dict) and "id" in item else {}),
                    **({("advice" if prompt.plan.get("advice") is not None else "plan"): True} if plan else {}),
                    **({"style": style} if style else {}))
        if self.observe_replies and not ordinary:
            user["skill_ordinary"] = False
        if runs is not None:
            user["knowledge"] = runs.saved()
            if items:
                user["knowledge_stage"] = retrieval.stage

        if hint_why:
            user["skill_why"] = f"delivery was not confirmed · {hint_why}" if hint else hint_why
        user_seq = log.next_seq() if waiting_id else log.event("user", **user)
        config_seq = log.next_seq() if config is not None else None

        def record_delivery(delivered):
            nonlocal delivery
            delivery = delivered
            line = catchup.request_line(prompt, delivered, refreshing=bool(fresh_from))
            user.update(text=line, pack_delivered=delivered)
            save_additions()
            return catchup.Delivery(line, aware.saved_row({"pack_summary": prompt.summary, "pack_delivered": delivered}))

        sent = (prompt.wire if edit_from else prompt) if prepared_quote is None else prepared_quote
        if style:
            sent = f"{sent}\n\n{style}"
        if addition:
            sent = addition.append(sent)
        if hint:
            sent = hint.append(sent)
        observe = self.task is None and log.turn_id is not None and (
            self.observe_replies and not plan or bool(items))
        recorder = self._recorder = Recorder(log, command_details=observe)
        if addition:
            recorder.echoes.add(addition)
            recorder.aware_ids.update(addition.ids)
            recorder.aware_cue = addition.cue
        if hint:
            recorder.echoes.add_block(hint.block)
        if waking:
            recorder.echoes.add_block(str(prompt))
        accesses = skills.Accesses(folder, catalog.entries) if catalog is not None else None
        offer_sent = False
        hint_delivered = False
        awareness_fields = {}

        def save_additions():
            if runs is not None:
                # Offered from the moment the message goes out; taken back if it never arrived.
                runs.offered = hint.offered if hint and (offer_sent or hint_delivered) else ()
                user["knowledge"] = runs.saved(live=True)
                if rows := runs.sources(live=True):
                    user["knowledge_sources"] = rows
                else:
                    user.pop("knowledge_sources", None)
            if waiting_id:
                return
            log.event("user", replace_seq=user_seq, **user, **awareness_fields,
                      **(hint.saved() if hint_delivered else {}))

        def record_offer():
            nonlocal offer_sent
            offer_sent = True
            save_additions()

        observation = None
        book = None
        code, interrupted, done = None, False, None
        review_segments = []
        finished = False
        errors = 0
        stream = redact.Stream(adapter.output_secret(), already_clean=True)
        echoes = recorder.echoes
        error_texts = []
        limited_now = False
        not_sent = False
        context_seen = False
        reported_model = ""
        last_used = history.last_context_used(self.db, native_id)
        # A compaction saved after the last saved reading explains the next lower reading.
        compaction_reported = history.compacted_since_reading(self.db, native_id)
        seen_fall = False
        compacted_ids = set()
        try:
            self.turn_agent = self.agent
            if observe:
                observation = chat_evidence.FolderObservation(
                    Path(folder).resolve(), folder_snapshot.ignored_paths(self.db, sessions.state_dir()),
                    prompt.words if catching_up or fresh_from else getattr(prompt, "shown", str(prompt)),
                    reviewing=reviewing)
            # The lock handles are not passed down: the agent dies with XFRAME (parent-death
            # signal), and anything it leaves running in the background must not hold the lock.
            answered = False
            self.last_event_at = time.monotonic()
            if waiting_id:
                if log.turn_id is None:
                    raise ProtocolError("Could not save the hand-off. Your message is still waiting.")
                waiting.handing_over(self.db, prompt, native_id, before, sent, log.turn_id, user_seq, user)
            self.turn = adapter.send_message(native_id, starting, sent, folder, (),
                                             settings.model if caps.model else None,
                                             settings.effort if caps.effort else None)
            self.turn.turn_env[wake.TURN_ENV] = str(log.turn_id) if chat_turn and log.turn_id else ""
            if database := wake.database_path(self.db):
                self.turn.turn_env["XFRAME_FIND_DB"] = database
            if hint and hint.offered:
                self.turn.on_sent = record_offer
            self.turn.launch_options = self.launch_options(adapter, caps)
            if token_usage is not None:
                self.turn.token_usage = token_usage
            if hasattr(self.turn, "permission_handler"):
                self.turn.permission_handler = permission_handler
            if catching_up or fresh_from:
                yield prompt
            if config_notice:
                notice = events.Notice(config_notice, "xframe")
                recorder.add(notice)
                yield notice
            async for event in adapter.stream_events(self.turn):
                if waiting_id and self.turn.sent:
                    received = (isinstance(event, (events.Text, events.TextDelta, events.Tool)) or
                                isinstance(event, events.Done) and event.ok)
                    if isinstance(event, events.Exit):
                        received = await asyncio.to_thread(waiting.recorded, adapter, native_id, before,
                                                           waiting.digest(sent))
                    if received:
                        log.event("user", replace_seq=user_seq, waiting_id=waiting_id, **user)
                        waiting_id = None
                if log.deferred_memory and self.turn.sent:
                    log.deferred_memory = False
                    path = self.db.execute("PRAGMA database_list").fetchone()[2]
                    if path:
                        try:
                            await asyncio.to_thread(chat_memory.drain_file, path, self.thread.id)
                        except sqlite3.OperationalError:
                            pass  # The source event and its address are durable. Finish or the next read retries it.
                    else:
                        chat_memory.drain(self.db, self.thread.id)
                reached_on_stop = None
                if addition or hint and not hint_delivered:
                    if isinstance(event, events.Exit):
                        if event.interrupted:
                            reached_on_stop = await self._delivered(adapter, native_id, before)
                        reached = self.turn.sent if reached_on_stop is None else reached_on_stop
                    else:
                        reached = isinstance(event, (events.TextDelta, events.Text, events.Tool))
                    if addition and reached:
                        awareness_fields = addition.saved()
                        save_additions()
                        yield addition
                        addition = None
                    hint_reached = (isinstance(event, events.Exit) and reached_on_stop is True
                                    or not isinstance(event, events.Exit) and reached
                                    or isinstance(event, events.Done) and event.ok)
                    if hint and not hint_delivered and hint_reached:
                        hint_delivered = True
                        user["skill_why"] = hint_why
                        if hint.offered:
                            runs.offered = hint.offered
                            user["skill_why"] += " · knowledge: " + ", ".join(hint.offered)
                        save_additions()
                        yield hint
                self.last_event_at = time.monotonic()
                point = None
                if not plan and isinstance(event, events.TextDelta):
                    if not (safe := stream.feed(echoes.feed(event.text))):
                        continue
                    if safe is not event.text:
                        event = events.TextDelta(safe)
                elif not plan and isinstance(event, (events.Text, events.Tool, events.Steered,
                                                       events.Error, events.Exit)):
                    tail = echoes.end()
                    if rest := (stream.feed(tail) if tail else "") + stream.end():
                        delta = events.TextDelta(rest)
                        recorder.add(delta)
                        yield delta
                    if isinstance(event, events.Text):
                        text = redact.provider_key(echoes.strip(event.text), stream.secret)
                        event = events.Text(redact.terminal(text))
                if isinstance(event, events.Notice):
                    event = dataclasses.replace(event, text=redact.terminal(event.text))
                if isinstance(event, events.Error):
                    event = dataclasses.replace(event, text=redact.terminal(event.text),
                                                detail=redact.terminal(event.detail))
                if isinstance(event, events.Tool):
                    if accesses is not None and (keys := accesses.tool(event)):
                        log.event("skill_access", keys=keys)
                        if not hint_delivered and (names := accesses.names()):
                            user["skill_used"] = list(names)
                            log.event("user", replace_seq=user_seq, **user, **awareness_fields)
                    if runs is not None:
                        pending = event.id in runs.pending
                        if runs.tool(event) or pending != (event.id in runs.pending):
                            save_additions()
                        if runs.matched(event.id) and event.output:
                            event = dataclasses.replace(event, output="")
                    # Shell summaries are already masked by the adapter before folding or clipping.
                    def masked(value):
                        return redact.terminal(value) if value else value     # None and "" stay as they are

                    summary = event.summary if event.command else masked(event.summary)
                    event = dataclasses.replace(event, name=masked(event.name), summary=summary,
                                                output=masked(event.output))
                if observation is not None:
                    if isinstance(event, events.Tool):
                        observation.saw_tool(event)
                    elif isinstance(event, events.Hook):
                        observation.saw_hook(event)
                    elif isinstance(event, events.Exit):
                        observation.sent_at_ns = getattr(self.turn, "sent_at_ns", None)
                        observation.end()
                if isinstance(event, (events.TextDelta, events.Text, events.Tool)):
                    answered = True
                    if pack_request and delivery is None:
                        yield record_delivery(True)
                if isinstance(event, events.Exit) and event.interrupted:
                    delivered = (await self._delivered(adapter, native_id, before)
                                 if reached_on_stop is None else reached_on_stop)
                    event = dataclasses.replace(event, delivered=delivered)
                    if pack_request and delivery != delivered:
                        yield record_delivery(delivered)
                    if not delivered:
                        if offer_sent and not hint_delivered:
                            offer_sent = False
                            save_additions()
                        not_sent = True
                        text = ("The hand-over stopped before it was sent." if fresh_from else
                                "Review stopped before it was sent." if reviewing else
                                f"Stopped before {self.name} had your message: nothing was sent.")
                        notice = events.Notice(text, "xframe")
                    elif not answered:
                        notice = events.Notice(f"It reached {self.name} before the stop: {self.name} has your "
                                               f"message (it is in the conversation), so it is not put back in "
                                               f"the input.", "xframe")
                    else:
                        notice = None
                    if notice:
                        recorder.add(notice)
                        yield notice
                elif isinstance(event, events.Exit) and pack_request and delivery is None:
                    yield record_delivery(self.turn.sent)
                if isinstance(event, events.Model):
                    reported_model = event.name
                if isinstance(event, events.ContextWindow):
                    history.observe_context_window(self.db, self.agent, event.model, event.size)
                if isinstance(event, events.Compacted):
                    compaction_reported = True
                    if seen_fall:               # its lower reading came first and is already marked
                        seen_fall = False
                        continue
                    if event.boundary_id in compacted_ids:
                        continue
                    if event.boundary_id:
                        compacted_ids.add(event.boundary_id)
                    window = history.compaction_window(self.db, self.agent, reported_model)
                    event = compaction_notice(self.name, reported_model, event, window)
                if isinstance(event, events.Context):
                    if not compaction_reported and history.compaction_drop(last_used, event.used):
                        # The agent did not say it compacted, but the context it works from shrank.
                        seen = events.Notice(
                            f"Chat compacted here by {self.name} · about {last_used:,} → about {event.used:,} "
                            "tokens (seen from the context size)", "xframe",
                            {"trigger": "seen", "pre_tokens": last_used, "post_tokens": event.used,
                             "boundary_id": f"seen:{log.turn_id}:{event.used}", "model": reported_model,
                             "learn": False})
                        recorder.add(seen)
                        yield seen
                        seen_fall = True
                    else:
                        seen_fall = False
                    last_used, compaction_reported = event.used, False
                    point = history.compaction_point(self.db, self.agent, reported_model)
                    if history.compaction_warning_due(self.db, native_id, event.used, point):
                        notice = events.Notice(
                            f"This chat is close to where {self.name} compacts it "
                            f"(about {usage.tokens_short(point)}). After that the agent works from a summary.",
                            "xframe", {"warning": True})
                        recorder.add(notice)
                        yield notice
                    if event.size is None:
                        if point is not None:
                            recorder.add(event)
                        yield event
                        continue
                    context_seen = True
                    sessions.store_context(self.db, native_id, self.agent, event.used, event.size)
                if isinstance(event, events.Exit) and not context_seen and hasattr(adapter, "read_context"):
                    # Not in the stream (codex exec): the session's own record says it.
                    reading = await asyncio.to_thread(adapter.read_context, native_id)
                    if reading:
                        sessions.store_context(self.db, native_id, self.agent, *reading)
                        context = FinishedContext(*reading)
                        if fresh_from or event.interrupted:
                            recorder.add(context)
                        yield context
                if isinstance(event, events.Usage):
                    usage.store(self.db, self.agent, event.observations, "stream")
                    limited_now = limited_now or any(o["status"] in usage.LIMITED for o in event.observations)
                if isinstance(event, events.Error):
                    errors += 1
                    error_texts.append(f"{event.text} {event.detail}")
                    limit = limited_now and usage.limit_message(self.db, self.agent, self.name)
                    if limit and limit != event.text:      # this turn's stream said which limit, until when
                        event = events.Error(limit, detail=event.text)
                if isinstance(event, events.Exit) and errors and not limited_now and caps.usage:
                    # The stream did not say whether a limit was the cause; ask once, if the agent can tell.
                    observations = await asyncio.to_thread(adapter.read_usage, self.run_folder())
                    if observations:
                        usage.store(self.db, self.agent, observations, "app-server")
                    limit = len(observations or ()) and usage.limit_message(self.db, self.agent, self.name)
                    if limit:
                        recorder.add(events.Error(limit))
                        yield events.Error(limit)
                if reviewing and isinstance(event, events.Text):
                    # The recorder may split this answer around a steered message.
                    review_segments.append(event.text)
                if runs is not None and isinstance(event, events.Text):
                    runs.answer(event.text)
                if isinstance(event, events.Exit):
                    # The point an edit can go back to (the agent's own id for the end of this turn, known
                    # once its stream has ended). Written before the exit record, so "exit" stays the
                    # last record of a finished turn, as the readers of the record expect.
                    checkpoint = getattr(self.turn, "checkpoint", None)
                    if checkpoint:
                        log.event("native_checkpoint", id=checkpoint)
                recorder.add(event, point)
                if isinstance(event, events.Done):
                    done = event
                if isinstance(event, events.Exit):
                    code, interrupted = event.code, event.interrupted
                    result = history.outcome(code, interrupted, done)
                    if (offer_sent and not hint_delivered and not interrupted and result != "completed"
                            and not await self._delivered(adapter, native_id, before)):
                        offer_sent = False
                        save_additions()
                    if runs is not None and runs.settle() and not hint_delivered:
                        save_additions()
                    if hint_delivered:
                        hint = hint.finished(accesses, result == "completed")
                        if hint.offered:
                            hint = dataclasses.replace(hint, knowledge_runs=dict(runs.counts))
                        save_additions()
                        if (hint.kind != "reminder" or hint.offered) and (
                                hint.used is not None or hint.used_names or hint.knowledge_runs):
                            yield hint
                    if not fresh_from and not edit_from:
                        log.finish(code, result)
                        finished = True
                while notices:
                    yield notices.pop(0)
                yield event
            # Plain mode closes its event loop after each reply. Let a pending
            # receipt or finish write through while its retry timer can still run.
            if save_status is None and log.pending:
                log.retry(drain=True)
                while log.pending and log.lock_wait:
                    await asyncio.sleep(log.LOCK_RETRY_SECONDS)
        except (GeneratorExit, asyncio.CancelledError):
            interrupted = True      # XFRAME itself stopped the turn (closing, cancelled)
            raise
        finally:
            recorder.flush()
            if runs is not None and runs.settle():
                save_additions()
            # Saving this after the stream keeps the receive times of tool events intact.
            if config_seq is not None and self.turn is not None and self.turn.sent:
                log.event("config_snapshot", replace_seq=config_seq, files=config)
            if not finished and not fresh_from and not edit_from:
                log.finish(code, history.outcome(code, interrupted, done))
            if observation is not None and not log.error:
                try:
                    observation.sent_at_ns = getattr(self.turn, "sent_at_ns", None)
                    hook_stream = getattr(self.turn, "via", None) != "exec --json"
                    if items:
                        book = await observation.save(log, hook_stream=hook_stream, retrieval=runs)
                    else:
                        book = await observation.save(log, hook_stream=hook_stream)
                except asyncio.CancelledError:
                    if fresh_from:
                        interrupted = True
                except sqlite3.Error:
                    pass
            if items and not log.error:
                retrieval.record(log, hint_delivered and hint.offered, book)
                for item in items:
                    if isinstance(item, knowledge.CodeMap):
                        item.project.prepare()
            result = history.outcome(code, interrupted, done)
            if edit_from:
                if result == "completed" and log.finish(code, result, immediate=True):
                    actual = getattr(self.turn, "forked_session", None) or native_id
                    if actual != native_id:
                        sessions.rename_session(self.db, native_id, actual)
                    edit.mark_replaced(self.db, self.thread.id, prompt.target.replaced_turns, log.turn_id)
                    wake.move(self.db, edit_from, actual)
                    self.session, self.fresh = actual, False
                    sessions.set_entry(self.db, actual, model=self.entry_model, effort=self.entry_effort)
                else:
                    log.finish(code, "failed" if result == "completed" else result)
            elif fresh_from:
                # Decide once the reply and its evidence are done. Never switch the pane to a
                # candidate whose completed outcome was not saved.
                if result == "completed" and log.finish(code, result, immediate=True):
                    wake.move(self.db, fresh_from, native_id)
                    self.session, self.fresh = native_id, False
                    sessions.set_entry(self.db, native_id, model=self.entry_model, effort=self.entry_effort)
                else:
                    log.finish(code, "failed" if result == "completed" else result)
            if not interrupted:
                self.adapter.note_turn_result(error_texts, bool(done and done.ok and not error_texts))
            # From here on the id may exist. If it does not, an adapter that can tell
            # (adapter.retry) switches its session flag once on the next turn.
            if not fresh_from and not edit_from:
                self.fresh = self.fresh and not_sent     # a session that never got a message stays new
            self.turn = None
            self.turn_agent = None
            self._recorder = None
            lock.release()
            try:
                sessions.finish_session(self.db, native_id, code)
            except sqlite3.Error:
                pass
        while notices:
            yield notices.pop(0)
        verdict_result = None
        if reviewing and result == "completed" and log.turn_id is not None and not log.error:
            try:
                model = (reported_model or settings.shown[0]).partition(" · ")[0]
                answer = "\n\n".join(review_segments)
                verdict_result = review.record(log, prompt, self.agent, model, book, review.verdict_for(answer), answer)
            except sqlite3.Error as exc:
                yield events.Notice(f"History is not being saved: {exc}")
        if book and book["text"] and not log.error:
            yield chat_evidence.Recorded(book["text"])
        if ordinary and result == "completed" and not log.error:
            revised = isinstance(prompt, review.Revision)
            if (revised or review.eligible(book)) and not review.job_active(self.db, self.thread.id):
                root = prompt.root if revised else log.turn_id
                log.event("chat_review_offer", revision=revised, root=root)
                yield review.Offer(root, revised)
        if verdict_result and not log.error:
            yield review.Recorded(prompt.source_id, verdict_result)
        if fresh_from:
            yield fresh.Finished(self.session == native_id)
        elif edit_from:
            active = history.is_replaced(self.db, prompt.target.turn_id)
            refused = any("resume-session-at" in text or "unknown option" in text.lower()
                          or "fork-session" in text for text in error_texts)
            reason = (f"{self.name} cannot go back. Enter sends your new text as an ordinary message."
                      if refused else "")
            yield edit.Finished(active, edit.target_changes_row(prompt.target) if active else "",
                                reason, refused,
                                edit.fold_text(history.turn_events(self.db, prompt.target.turn_id)) if active else "")

    async def _delivered(self, adapter, native_id, before):
        """After an Esc: True when the agent has the message. Not handed over at all (Esc
        came before stdin or turn/start): False. Handed over: the agent's own record must
        hold it (measured with codex 0.167.0: after an Esc right after turn/start the record
        has the message but no new turn_context, so the message itself is looked for)."""
        if not self.turn.sent:
            return False
        if not adapter.session_record_supported:
            return True
        return await asyncio.to_thread(adapter.kept_message, native_id, self.turn.prompt, before or 0)

    async def refresh_usage(self, agent=None):
        """Read usage now for an agent that can report it without a turn. Returns True if read."""
        adapter = agents.get(agent or self.agent)
        if not adapter.detect():
            return False
        observations = await asyncio.to_thread(adapter.read_usage, self.run_folder())
        if not observations:
            return False
        db = self.db
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        deadline = time.monotonic() + timeout / 1000
        while True:
            # A background usage write must leave the screen free to handle keys.
            db.execute("PRAGMA busy_timeout=0")
            try:
                if usage.store(db, adapter.id, observations, "app-server"):
                    return True
            finally:
                db.execute(f"PRAGMA busy_timeout={timeout}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(0.25, remaining))

    def usage(self, agent=None):
        return usage.latest(self.db, agent or self.agent)

    async def steer(self, text):
        """(True, "") when the running turn took `text` mid-run (it reads it at its next step);
        (False, why) when it cannot: then the message goes after the reply, as before."""
        turn = self.turn
        if turn is None:
            return False, "no reply runs"
        style = simple_line(self.db)
        recorder = self._recorder
        addition = None
        if (recorder is not None and recorder.command_details
                and not getattr(text, "automatic", False) and not catchup.team_active(self.db, self.thread.id)):
            additions = [added for _, added in recorder.steers.values() if added]
            ids = recorder.aware_ids.union(*(added.ids for added in additions))
            cue = not recorder.aware_cue and not any(added.cue for added in additions)
            addition = aware.prepare(self.db, self.thread.id, self.session, self.name, cue=cue, already=ids)
        pending = recorder.sending_steer(text, addition) if recorder is not None else None
        sent = events.StyledSteer(str(text), style, awareness=addition) if style or addition else str(text)
        if getattr(text, "waiting_id", None) and recorder:
            offset = self.adapter.record_size(self.session) if self.adapter.session_record_supported else None
            fields = dict(text=str(text), mid=True, mid_order=pending)
            if getattr(text, "relay", None):
                fields.update(shown=text.shown, relay=text.relay)
            if style:
                fields["style"] = style
            if addition:
                fields.update(addition.saved())
            try:
                waiting.handing_over(self.db, text, self.session, offset, sent, recorder.log.turn_id,
                                     recorder.log.next_seq(), fields)
            except (ProtocolError, sqlite3.Error) as exc:
                recorder.steers.pop(pending, None)
                return False, str(exc)
        if await turn.steer(sent):
            return True, ""
        if pending is not None:
            recorder.steers.pop(pending, None)
        return False, getattr(turn, "steer_refusal", "") or ""

    def owner_interrupt(self):
        if self.turn is not None and self._recorder is not None and not self.turn.interrupted:
            self._recorder.log.event("owner_stop")
        return self.interrupt()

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

    def save_growing_reply(self):
        if self._recorder is not None:
            self._recorder.checkpoint()
            self._recorder.log.retry(drain=True)

    @property
    def busy(self):
        """From Enter until the turn has ended, including while its session is created."""
        return self.sending or self.turn is not None

    # -- native handoff -------------------------------------------------------
    def _check_provider(self):
        from agents.profiles import is_profile_id, launch_reason
        if is_profile_id(self.agent):
            reason = launch_reason(self.db, self.agent)
            if reason:
                raise ProtocolError(reason)

    async def prepare_native(self):
        """Reserve a session if needed. Returns (argv, cwd, lock); lock.before is how far
        the agent's own session record had got before the visit (None when there is none)."""
        if self.busy:
            raise ProtocolError(BUSY)
        self._check_provider()
        await asyncio.to_thread(self.adapter.check_once, self.run_folder())
        caps = self.check("sessions", "native")
        folder = self.run_folder()
        # Its own window is where the agent asks about the folder itself. Only when creating the
        # session first would make the agent record the folder as trusted without asking
        # (Codex in a repository), it is not opened.
        effect = self.adapter.trust_side_effect(folder) if self.session is None else None
        if effect and await self._off_loop(self.adapter.will_ask, folder):
            raise NeedsTrust(f"Not opened: {effect} Run {self.name} once in a terminal in this folder "
                             f"and answer it there; then it opens here.", folder, "effect")
        if self.session is None:
            self.session, self.fresh = await self._start_session(f"{self.name} session"), True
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
            settings = self.turn_settings()
            argv = self.adapter.open_native(self.session, self.fresh,
                                            settings.model if caps.model else None,
                                            settings.effort if caps.effort else None)
            argv[1:1] = self.launch_options(self.adapter, caps)
        except BaseException:
            lock.log.finish(None, "native")
            lock.release()
            raise
        return argv, self._session_workspace(), lock

    def finish_native(self, lock, code, seconds, ran=None, model=""):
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
        extra = {k: v for k, v in (("ran", ran), ("model", model or None)) if v is not None}
        lock.log.event("native", grew=grew, exit_code=code, **extra)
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
            if self.entry_choice:
                self.save_entry_choice()
        return grew, lock.log.error


class NeedsTrust(ProtocolError):
    """The folder carries agent config not approved yet (shown as a warning, not an error).
    .folder is the folder the agent would run in: /trust must act on that one."""

    def __init__(self, text, folder=None, state=None):
        super().__init__(text)
        self.folder = folder
        self.state = state


OK_STATES = ("clean", "xframe", "agent", "once")

# /simple: a standing style line added under every message xframe sends to an agent (never to the
# plan prompt, never in an agent's own window). Off unless switched on with /simple on or ctrl+s; you
# can set your own. It asks for: understood on the first read, the answer first, a bounded length.
SIMPLE_LINE = ("Talk like a normal person: friendly, a bit funny, emojis are fine. I must understand it the first "
               "time I read it: easy words, short sentences, and say what a thing is before you use its name (no "
               "short forms, labels or names I have not seen). Answer first, in one or two lines. Then only what I "
               "need to know or do next: about 8 short lines at most, unless I ask for something long (code, a "
               "full list, a plan). No walk-through of what you did and no list of everything you checked. Never "
               "leave out a failure, something not done, or a number or file name I need. If there is more to "
               "tell, say so in one last line.")


def simple_on(db):
    return sessions.setting(db, "simple") == "on" and not os.environ.get("XFRAME_NO_SIMPLE")


def simple_line(db):
    """The line added to a message now, or "" when /simple is off."""
    return (sessions.setting(db, "simple.line") or SIMPLE_LINE) if simple_on(db) else ""
RECHECK_AFTER = events.PROBE_RETRY_SECONDS          # seconds between checks of an agent that did not answer or could not start


class StoppedBeforeStart(ProtocolError):
    """Esc arrived before the agent's process existed: the turn never started."""


BUSY = "A reply is running. Press esc to stop it first."


def compaction_notice(name, model, event, window):
    before, after = event.pre_tokens, event.post_tokens
    if type(before) is not int or not 0 < before <= window:
        before = None
    if before is not None and type(after) is int and after >= before:
        before = None                       # a flat or growing pair gives no usable measurement
    if before is None or type(after) is not int or not 0 < after < before:
        after = None
    learn = bool(model) and event.trigger == "auto" and before is not None and (
        event.post_tokens is None or after is not None)
    label = {"auto": " (automatic)", "manual": " (manual)"}.get(event.trigger, "")
    line = f"Chat compacted here by {name}{label}"
    if after is not None:
        line += f" · {before:,} → about {after:,} tokens"
    elif before is not None:
        line += f" · {before:,} tokens before compaction"
    return events.Notice(line, "xframe", {"trigger": event.trigger, "pre_tokens": before, "post_tokens": after,
                                          "boundary_id": event.boundary_id, "model": model, "learn": learn})


def _text_checkpoint_worker(limit, parent):
    events.die_with_parent()
    if os.getppid() != parent:
        return
    text = sys.stdin.buffer.read().decode("utf-8", "surrogatepass")
    sys.stdout.write(Recorder.text_payload(text, limit, True))


async def _prepare_saved_text(text, limit):
    # Python's regular expressions hold the interpreter during large redactions.
    # A separate process keeps keystrokes moving while the checkpoint is prepared.
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c",
            "import sys; from workspace import _text_checkpoint_worker; "
            "_text_checkpoint_worker(int(sys.argv[1]), int(sys.argv[2]))",
            str(limit), str(os.getpid()), cwd=Path(__file__).resolve().parent,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return await asyncio.to_thread(Recorder.text_payload, text, limit, True)
    transfer = asyncio.create_task(process.communicate(text.encode("utf-8", "surrogatepass")))
    try:
        output, _ = await asyncio.shield(transfer)
    except asyncio.CancelledError:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        await transfer
        raise
    if process.returncode:
        return await asyncio.to_thread(Recorder.text_payload, text, limit, True)
    return output.decode("ascii")


class Recorder:
    """Turns the event stream into log rows: final text per segment, tool starts and ends."""
    TEXT_LIMIT = 1_000_000
    CHECKPOINT_SECONDS = 1
    BACKGROUND_TEXT = 64_000

    def __init__(self, log, command_details=False):
        self.log = log
        self.command_details = command_details
        self.buffer = []
        self.text_seq = None
        self.checkpoint_timer = None
        self.checkpoint_task = None
        self.saved_chunks = 0
        self.tools = {}
        self.dropped = None      # the answer it was writing when a mid-run message was read (kept once)
        self.steers = {}
        self.steer_order = 0
        self.aware_ids = set()
        self.aware_cue = False
        self.echoes = aware.EchoFilter()

    def sending_steer(self, text, addition):
        self.steer_order += 1
        self.steers[self.steer_order] = (text, addition)
        if addition:
            self.echoes.add(addition)
        return self.steer_order

    @staticmethod
    def text_payload(text, limit, partial=False):
        text = redact.terminal(text)
        truncated = len(text) > limit
        final_question = chat_memory.question(text) if truncated and not partial else ""
        if truncated:
            newline = text.rfind("\n", max(0, limit - 200), limit)
            end = newline + 1 if newline >= 0 else limit
            kept = text[:end]
            separator = "" if kept.endswith("\n") else "\n"
            text = f"{kept}{separator}cut here: {len(text) - end} more characters were not saved"
        payload = dict(text=text, truncated=truncated)
        if final_question:
            payload["final_question"] = final_question
        if partial:
            payload["partial"] = True
        return json.dumps(payload)

    def _cancel_checkpoint(self):
        if self.checkpoint_timer is not None:
            self.checkpoint_timer.cancel()
            self.checkpoint_timer = None
        if self.checkpoint_task is not None:
            self.checkpoint_task.cancel()
            self.checkpoint_task = None

    def _start_checkpoint(self):
        self.checkpoint_timer = None
        text = "".join(self.buffer)
        chunks = len(self.buffer)
        if len(text) < self.BACKGROUND_TEXT:
            self._write_checkpoint(self.text_payload(text, self.TEXT_LIMIT, True) if text.strip() else None, chunks)
        else:
            self.checkpoint_task = asyncio.create_task(self._prepare_checkpoint(text, chunks))

    async def _prepare_checkpoint(self, text, chunks):
        started = time.monotonic()
        data = await _prepare_saved_text(text, self.TEXT_LIMIT) if text.strip() else None
        self.checkpoint_task = None
        self._write_checkpoint(data, chunks)
        if len(self.buffer) > chunks:
            self._schedule_checkpoint(max(0, self.CHECKPOINT_SECONDS - (time.monotonic() - started)))

    def _write_checkpoint(self, data, chunks):
        if data is not None:
            self.log.text_event(data, self.text_seq)
        self.saved_chunks = chunks

    def _schedule_checkpoint(self, delay):
        if self.checkpoint_timer is None and self.checkpoint_task is None:
            self.checkpoint_timer = asyncio.get_running_loop().call_later(delay, self._start_checkpoint)

    def checkpoint(self):
        self._cancel_checkpoint()
        if len(self.buffer) > self.saved_chunks:
            text = "".join(self.buffer)
            self._write_checkpoint(self.text_payload(text, self.TEXT_LIMIT, True) if text.strip() else None,
                                   len(self.buffer))

    def flush(self):
        self.checkpoint()
        self._clear_segment()

    def _clear_segment(self):
        self.buffer = []
        self.text_seq = None
        self.saved_chunks = 0

    def add(self, event, point=None):
        log = self.log
        if isinstance(event, events.TextDelta):
            if self.text_seq is None:
                self.text_seq = log.next_seq()
            self.buffer.append(event.text)
            self._schedule_checkpoint(self.CHECKPOINT_SECONDS)
        elif isinstance(event, events.Text):
            dropped, self.dropped = self.dropped, None
            if dropped and event.text.strip() and (dropped.startswith(event.text.strip())
                                                   or event.text.strip().startswith(dropped)):
                self.flush()
                return            # Codex closing the answer it dropped: already kept (partial), once
            self._cancel_checkpoint()
            log.text_event(self.text_payload(event.text, self.TEXT_LIMIT), self.text_seq)
            self._clear_segment()
        elif isinstance(event, events.Tool):
            self.flush()
            seen = self.tools.setdefault(event.id, {"name": "", "summary": ""})
            seen["name"] = event.name or seen["name"]
            seen["summary"] = event.summary or seen["summary"]
            places = {}
            if event.mcp:
                seen["mcp"] = event.mcp
            if self.command_details:
                if event.command:
                    seen["shell"] = redact.command(event.command)
                if event.cwd:
                    seen["cwd"] = event.cwd
                if event.file_paths:
                    seen["paths"] = [{"path": path, "kind": kind} for path, kind in event.file_paths]
                places = {key: seen[key] for key in ("cwd", "paths", "shell", "mcp") if key in seen}
            if event.state == "running":
                fields = (seen["name"], seen["summary"], places)
                if fields != seen.get("logged"):
                    seen["logged"] = fields
                    timing = {"started": event.started} if self.command_details and event.started is not None else {}
                    log.event("tool_start", id=event.id, name=seen["name"], summary=seen["summary"],
                              **places, **timing)
            else:
                timing = {}
                if self.command_details:
                    timing = {name: value for name in ("exit_code", "started", "ended", "duration")
                              if (value := getattr(event, name)) is not None}
                if event.hook_blocked:
                    timing["hook_blocked"] = True
                output = "" if seen.get("mcp") else redact.terminal(event.output)
                cut = {"output_cut": True} if len(output) > 4000 else {}
                log.event("tool_end", id=event.id, name=seen["name"], summary=seen["summary"],
                          state=event.state, output=output[:4000], **cut, **places, **timing)
        elif isinstance(event, events.Hook):
            log.event("hook", event=event.event, tool=event.tool, tool_id=event.tool_id,
                      blocked=event.blocked, message=event.message, id=event.id)
        elif isinstance(event, events.Steered) and event.state == "read":
            self.dropped = "".join(self.buffer).strip() or None
            self.flush()                     # what it had written so far comes before it
            order = next((key for key, (text, _) in self.steers.items() if text == event.text), None)
            sent, addition = self.steers.pop(order, (event.text, None))
            fields = {"mid_order": order} if order is not None else {}
            if addition:
                self.aware_ids.update(addition.ids)
                self.aware_cue = self.aware_cue or addition.cue
                fields.update(addition.saved())
                event.awareness = addition.shown
            if relay := getattr(sent, "relay", None):
                fields.update(shown=sent.shown, relay=relay)
            if getattr(sent, "automatic", False):
                fields["automatic"] = True
            if event.style:
                fields["style"] = event.style
            log.event("user", waiting_id=getattr(sent, "waiting_id", None), text=event.text, mid=True, **fields)
        elif isinstance(event, events.Notice):
            if event.compaction is not None:
                if not event.compaction.get("warning"):
                    self.flush()
                log.event("notice", level=event.level, text=event.text, compaction=event.compaction)
            else:
                log.event("notice", level=event.level, text=event.text)
        elif isinstance(event, events.Error):
            log.event("error", text=event.text, detail=event.detail, **({"raw": event.raw} if event.raw else {}))
        elif isinstance(event, events.Usage):
            log.event("usage", windows=event.observations)
        elif isinstance(event, events.Context):
            payload = {"used": event.used, "size": event.size}
            if point is not None:
                payload["compaction_point"] = point
            log.event("context", **payload)     # that reply's own reading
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
