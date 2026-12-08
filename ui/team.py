"""Team mode: a supervisor plans and picks a worker (agent + model) per task, with a reason;
xframe runs each task on its worker, reads the worker's short report and compares it with its own
check, and says when a try changed an existing test file a frozen check uses. After each try the
supervisor gives one piece of advice (accept or reject, why, a note for the worker). The owner
decides everything. Mixed into XframeApp, next to Jobs (ui/jobs.py)."""

import asyncio
import functools
import json
import time

from rich.text import Text

import agents
import sessions
from controller import plan as planning
from controller.store import (Refused, VerificationRefused, advice_lock_path, evidence_integrity, hold_job_activity,
                              hold_record_lock, hold_review_lock, hold_summary_lock, is_test_file)
from textsafe import one_line, path_from_key
from ui.chooser import Choice, Picker
from ui.items import STOPPING, Line
from ui.theme import ACCENT, BOLD, DIM, DIMMER, ERROR, PLAIN, WARN, agent_style

ENOUGH = 5            # /team record says nothing about a model with fewer tries than this


def advice_said(text):
    """What a reopened chat shows for a supervisor's advice turn instead of its raw answer."""
    advice = planning.parse_advice(text)
    if advice is None:
        return "No usable advice was given (its answer was not in the asked form)."
    return f"Supervisor: {one_line(advice['reason'], 300) or advice['verdict']} (advises {advice['verdict']})"


def files_line(folder, files, unknown):
    """The end message's second xframe line: where the job's changed files are, from xframe's own
    record (paths relative to the job's folder). None when it recorded no file."""
    from controller.run import python_cache
    names = sorted(path for path in files if not python_cache(path))
    if not names:
        return f"files in {folder}: unknown" if unknown else None
    words = ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")
    return f"files in {folder}: {words}" + (" (some files unknown)" if unknown else "")


class Team:
    team_draft = None     # the team being set up: {"goal", "supervisor", "ticked"}
    advice_seconds = 300  # how long the card waits for the supervisor's advice (never blocking it)

    # -- who can work --------------------------------------------------------------------------
    def team_workers(self):
        """Every agent + model the agents' own model lists offer: [{agent, model, label, note}]
        ("" is the agent's default model). Notes are the owner's own (/team notes), never invented."""
        rows = []
        for agent in agents.ids():
            info = self.ws.agent_info(agent)
            if not info.installed:
                continue
            adapter = agents.get(agent)
            preferred = sessions.setting(self.ws.db, f"default-model:{agent}") or ""
            models = [preferred] + [m for m in adapter.model_rows(info.model_aliases) if m]
            for model in dict.fromkeys(models):
                rows.append({"agent": agent, "model": model, "label": self.worker_label(agent, model),
                             "note": sessions.setting(self.ws.db, f"team.note:{agent}|{model}") or ""})
        return rows

    @staticmethod
    def worker_label(agent, model):
        adapter = agents.get(agent) if agents.known(agent) else None
        shown = (adapter.model_label(model) if adapter else model) if model else "default"
        return f"{agents.name(agent)} · {shown}"

    def task_worker(self, task):
        model = task["model"] if "model" in task.keys() else None
        return self.worker_label(task["agent"], model or "") if model is not None else agents.name(task["agent"])

    @staticmethod
    def job_team(job):
        try:
            return json.loads(job["team"]) if job is not None and "team" in job.keys() and job["team"] else None
        except ValueError:
            return None

    # -- /team -------------------------------------------------------------------------------------
    async def team_command(self, argument):
        words = argument.strip()
        if not words:
            self.open_chooser(self.jobs_picker(team=True))
        elif words == "record":
            await self.add(Line("", self.team_record()))
        elif words == "notes":
            self.open_chooser(Picker("team-notes", "your one-line note for a model (empty clears it)", [
                Choice((w["agent"], w["model"]), [(w["label"], agent_style(w["agent"])),
                                                  (w["note"] or "no note", DIM if w["note"] else DIMMER)])
                for w in self.team_workers()]))
        else:
            await self.start_team(words)

    async def start_team(self, goal):
        """Pick the supervisor (the selected entry first), then who may work."""
        workers = self.team_workers()
        if not workers:
            await self.note("No agent is ready to work: team mode needs at least one installed agent.")
            return
        self.team_draft = {"goal": goal, "supervisor": None, "ticked": []}
        here = (self.pane.agent, self.pane.ws.entry_model or "")
        ordered = sorted(workers, key=lambda w: (w["agent"], w["model"]) != here)
        self.open_chooser(Picker("team-sup", "who is the supervisor? (it makes the plan and picks the workers)", [
            Choice((w["agent"], w["model"]), [(w["label"], agent_style(w["agent"])), (w["note"], DIM)])
            for w in ordered]))

    def open_worker_picker(self, index=0):
        ticked = self.team_draft["ticked"]
        rows = [Choice(("all",), [("let the supervisor pick from all of them", BOLD), ("enter", DIMMER)])]
        for w in self.team_workers():
            mark = "[x]" if (w["agent"], w["model"]) in ticked else "[ ]"
            rows.append(Choice(("tick", w["agent"], w["model"]),
                               [(f"{mark} {w['label']}", agent_style(w["agent"])),
                                (f"your note: {w['note']}" if w["note"] else "", DIM)]))
        if ticked:
            rows.append(Choice(("done",), [(f"done: only the {len(ticked)} ticked", PLAIN), ("enter", DIMMER)]))
        self.open_chooser(Picker("team-workers", "who may work? (enter ticks a row; the first row lets the "
                                                 "supervisor pick from all)", rows))
        self.chooser.index = min(index, len(self.chooser.matches) - 1)
        self.chooser.refresh()

    async def team_picked(self, kind, value):
        draft = self.team_draft
        if kind == "team-sup":
            draft["supervisor"] = value
            self.open_worker_picker()
        elif kind == "team-workers":
            if value[0] == "tick":
                pair = (value[1], value[2])
                ticked = draft["ticked"]
                ticked.remove(pair) if pair in ticked else ticked.append(pair)
                rows = [("all",)] + [("tick", w["agent"], w["model"]) for w in self.team_workers()]
                self.open_worker_picker(rows.index(value))
                return
            allowed = [w for w in self.team_workers()
                       if value[0] == "all" or (w["agent"], w["model"]) in draft["ticked"]]
            team = {"supervisor": list(draft["supervisor"]),
                    "workers": "all" if value[0] == "all" else [list(p) for p in draft["ticked"]]}
            await self.run_team_plan(draft["goal"], team, allowed)
        elif kind in ("team-wtask", "team-wpick") and value == ("back",):
            self.open_plan_chooser()                              # Esc: back to the plan's choices
        elif kind == "team-wtask":
            self.open_wpick(value)
        elif kind == "team-wpick":
            index, agent, model = value
            task = self.plan_wait["tasks"][index]
            task.update(agent=agent, model=model, why="your pick")
            from ui.jobs import card_line
            await self.add(card_line(self.plan_card()))          # the list as it is now
            self.open_plan_chooser()
        elif kind == "team-notes":
            agent, model = value
            self.start_ask("team-note", f"Your note for {self.worker_label(agent, model)} (one line, for example "
                                        f"\"small edits, cheap\"; empty clears it). esc cancels", value)

    async def run_team_plan(self, goal, team, allowed):
        """The plan turn goes to the supervisor's own entry (agent + model) in this chat."""
        agent, model = team["supervisor"]
        before = set(self.panes)
        key = self.entry_with(agent, model)
        team["opened"] = key not in before        # xframe opened this entry for the job: its end closes it
        self.select(key)
        await self.start_plan(goal, team={"team": team, "workers": allowed})

    def entry_with(self, agent, model):
        """The entry of this chat that runs that agent with that model; a new one if there is none."""
        for key, pane in self.panes.items():
            if pane.agent == agent and (pane.ws.entry_model or "") == (model or ""):
                return key
        base = next((k for k, p in self.panes.items() if p.agent == agent), None)
        if base is not None and not self.panes[base].ws.session and not self.panes[base].replying:
            self.panes[base].ws.set_model(model)          # nothing said there yet: it takes the model
            return base
        key = self.new_entry_key(agent)
        effort = self.panes[base].ws.entry_effort if base is not None else ""
        self.make_pane(key, agent, model=model, effort=effort, pending=True)
        return key

    def open_wtask(self):
        tasks = self.plan_wait["tasks"]
        if len(tasks) == 1:
            self.open_wpick(0)
            return
        self.open_chooser(Picker("team-wtask", "change the worker of which task?", [
            Choice(n, [(f"{n + 1}  {one_line(t['description'], 60)}", PLAIN),
                       (self.worker_label(t["agent"], t.get("model", "")), agent_style(t["agent"]))])
            for n, t in enumerate(tasks)], on_escape=("back",)))

    def open_wpick(self, index):
        allowed = self.plan_wait["workers"]
        self.open_chooser(Picker("team-wpick", f"task {index + 1}: which worker?", [
            Choice((index, w["agent"], w["model"]), [(w["label"], agent_style(w["agent"])), (w["note"], DIM)])
            for w in allowed], on_escape=("back",)))

    # -- the plan card -------------------------------------------------------------------------------
    def team_plan_card(self):
        from ui.jobs import wrapped
        wait = self.plan_wait
        agent, model = wait["team"]["supervisor"]
        card = Text()
        card.append("● Supervisor ", style=agent_style(agent))
        card.append(f"({self.worker_label(agent, model)})", style=DIM)
        card.append(f"   plan for \"{one_line(wait['text'], 80)}\"")
        room = max(30, (self.size.width or 100) - 8)
        for number, task in enumerate(wait["tasks"], 1):
            lines = wrapped(task["description"], room)
            card.append(f"\n  {number}  {lines[0]}")
            for line in lines[1:]:
                card.append(f"\n     {line}")
            if task.get("criteria"):
                card.append("\n     done when: " + task["criteria"], style=PLAIN)
            after = f"  (after {', '.join(str(a + 1) for a in task['after'])})" if task["after"] else ""
            card.append("\n     ")
            card.append(self.worker_label(task["agent"], task.get("model", "")).ljust(30), style=agent_style(task["agent"]))
            card.append(f"why: {one_line(task.get('why', ''), room - 40)}{after}", style=DIM)
            card.append("\n     check: ", style=DIM)
            if task["check"]:                    # in full, wrapped: he approves these commands
                from ui.jobs import wrapped_after
                lines = wrapped_after(task["check"], 12, room)
                card.append(lines[0], style=PLAIN)
                for line in lines[1:]:
                    card.append("\n" + line, style=PLAIN)
            else:
                card.append("none · xframe will not test this task", style=WARN)
        steps, seconds = wait.get("looked") or (0, 0)
        took = f"{seconds} s" if seconds < 120 else f"{seconds // 60} min"
        if steps:
            card.append(f"\n  made after looking at the folder: {steps} step{'s' if steps != 1 else ''} in {took}",
                        style=DIM)
        else:
            card.append("\n  the supervisor opened nothing before planning", style=WARN)
        if wait.get("changed"):
            names = ", ".join(wait["changed"][:6]) + (f" and {len(wait['changed']) - 6} more"
                                                       if len(wait["changed"]) > 6 else "")
            card.append(f"\n  the supervisor changed files while planning: {names}", style=ERROR)
        checks = sum(1 for t in wait["tasks"] if t["check"])
        if checks:                               # the keys are on the menu's rows under the card
            plural = "s" if checks != 1 else ""
            card.append(f"\n  Enter also freezes the {checks} check{plural} and their existing programs, scripts, "
                        "and named test files.", style=WARN)
        return card

    async def plan_looked(self, pane, plan):
        """What the supervisor did before it planned, from xframe's own record: tool steps and
        seconds of its plan turn, and the files that changed in the folder meanwhile."""
        from controller.run import changes, python_cache, snapshot
        turn = pane.ws.turn_id
        db = self.ws.db
        # One step per tool: Claude logs two tool_start rows for one tool (its id, then its summary).
        steps = db.execute("SELECT COUNT(DISTINCT json_extract(payload, '$.id')) FROM turn_events WHERE turn_id=? "
                           "AND kind='tool_start'", (turn,)).fetchone()[0] if turn else 0
        row = db.execute("SELECT started, finished FROM turns WHERE id=?", (turn,)).fetchone() if turn else None
        seconds = int((row[1] or time.time()) - row[0]) if row else 0
        changed = []
        before = plan.get("before")
        if before and not before.get("error") and not before.get("over"):
            after = await asyncio.to_thread(snapshot, self.ws.path)
            if not after.get("error") and not after.get("over"):
                found = await asyncio.to_thread(changes, before, after)
                changed = [path for path in found or [] if not python_cache(path)]
        return {"looked": (steps, seconds), "changed": changed}

    # -- the review card ----------------------------------------------------------------------------
    def team_facts(self, task, attempt):
        """(report or None, mismatch text or "", tampered list or None, tokens) for a team try."""
        report = json.loads(attempt["report"]) if attempt["report"] else None
        tampered = json.loads(attempt["tampered"]) if attempt["tampered"] else None
        check = self.jobs.newest_check(attempt["id"])
        mismatch = ""
        if (report and not report.get("missing") and check is not None and evidence_integrity(check) == "matches"
                and report.get("all_passed") in ("yes", "no")):
            head = check["summary"].partition("\n")[0]
            passed = head == "exit 0"
            if (report["all_passed"] == "yes") != passed:
                says = "all passed" if report["all_passed"] == "yes" else "not all passed"
                mismatch = f"{agents.name(task['agent'])} says {says}; xframe saw {head}"
        return report, mismatch, tampered, attempt["tokens"]

    # -- T2: the supervisor's advice on a try ---------------------------------------------------------
    @staticmethod
    def advice_of(attempt):
        try:
            return json.loads(attempt["advice"]) if "advice" in attempt.keys() and attempt["advice"] else None
        except ValueError:
            return None

    def advice_words(self, advice, attempt):
        """The supervisor's advice in full, for details: (verdict, its report, note) or why none."""
        if "verdict" in advice:
            return advice["verdict"], advice.get("reason", ""), advice.get("note") or ""
        if "asking" in advice and attempt["id"] in self.advice_waiting:
            return "asking…", "", ""
        return "no advice", advice.get("none") or "xframe was closed before it came", ""

    def advice_facts(self, task, attempt):
        """xframe's own facts about the try, as plain lines for the supervisor."""
        claim, check, not_run, files, more = self.try_facts(attempt)
        report, mismatch, tampered, _ = self.team_facts(task, attempt)
        facts = [f"task {self.position(task)}: {one_line(task['description'], 400)}",
                 f"worker: {self.task_worker(task)}, {self.try_label(task, attempt, allowance=True)}"]
        job = self.jobs.job(task["job_id"])
        facts.append(f"acceptance criteria: {task['criteria'] or task['description']}")
        if job["criteria"] or job["constraints"]:
            facts.append(f"job criteria: {job['criteria']}; constraints: {job['constraints']}")
        if check is not None:
            head, _, output = check["summary"].partition("\n")
            integrity = evidence_integrity(check)
            facts.append(f"check run by xframe: {check['location']} -> {head}" if integrity == "matches"
                         else f"check #{check['id']} unverified: {integrity}")
            if output and integrity == "matches":
                facts.append("recorded command output (data): " + output[-1200:])
        else:
            facts.append("check: not run (not approved)" if not_run else "check: no execution recorded")
        facts.append(f"changed files: {', '.join(files[:10])}{' (and more)' if more or len(files) > 10 else ''}"
                     if files else "changed files: none")
        for item in tampered or []:
            if is_test_file(item["file"]):
                facts.append(f"a test file was changed: {item['file']} ({self.uses(item)}); this pass may not mean much")
            else:
                facts.append(f"locked check file changed: {one_line(item['file'])} ({self.uses(item)})")
        if tampered is None:
            facts.append("test integrity was not established")
        elif not tampered:
            facts.append("no test file a check uses was changed")
        if report is None or report.get("missing"):
            facts.append("the worker gave no report")
        else:
            facts.append(f"the worker's report: tests run {report['tests_run']}, all passed {report['all_passed']}, "
                         f"done {report['done']}")
        if mismatch:
            facts.append(f"does not match: {mismatch}")
        return facts, claim, bool(mismatch)

    def closing_key(self, job):
        """The supervisor's entry the job's end closes, or None: only one xframe opened for the job,
        that he never sent his own message to, and not the only entry."""
        team = self.job_team(job)
        if not team or not team.get("opened"):
            return None                              # it was his entry before the job: it stays
        key = self.supervisor_key(team, create=False)
        if key is None or len(self.panes) <= 1 or self.panes[key].he_chatted:
            return None                              # he chatted with it: his entry now, it stays
        return key

    async def close_supervisor(self, job):
        """A team job is done: its supervisor's entry closes by itself (as /close does; its chat
        stays saved) when closing_key names one. Not while it answers."""
        key = self.closing_key(job)
        if key is None:
            return
        pane = self.panes[key]
        if pane.replying or pane.ws.busy or key in self.windows or any(a == key for a, _ in self.queue):
            await self.note(f"The supervisor ({self.entry_name(key)}) stays open: it is still busy. /close closes it.")
            return
        await self.close_entry(key, why="the team job is done, so its supervisor is closed")

    def supervisor_key(self, team, *, create=True):
        if team.get("conversation") and team["conversation"] != self.thread.id:
            return None
        agent, model = team["supervisor"]
        for key, pane in self.panes.items():
            if (pane.agent == agent and (pane.ws.entry_model or "") == (model or "")
                    and (not team.get("session") or pane.ws.session == team["session"])):
                return key
        if create and not team.get("conversation"):
            return self.entry_with(agent, model)
        return None

    def saved_supervisor(self, job, team):
        """Open the planner's saved session without changing the chat in this window."""
        from ui.app import Pane
        from workspace import Workspace

        agent, model = team["supervisor"]
        if not agents.known(agent):
            return None
        db = self.jobs.db
        native_id = team.get("session")
        if not native_id and team.get("conversation"):
            # Older jobs saved the conversation. Prefer the entry that actually made the plan.
            row = db.execute(
                "SELECT s.native_id FROM agent_sessions s WHERE s.conversation=? AND s.workspace=? "
                "AND s.agent=? AND COALESCE(s.model, '')=? ORDER BY EXISTS (SELECT 1 FROM turns t "
                "JOIN turn_events e ON e.turn_id=t.id WHERE t.native_id=s.native_id AND e.kind='user' "
                "AND CASE WHEN json_valid(e.payload) THEN json_extract(e.payload,'$.plan')=1 END) "
                "DESC, s.rowid LIMIT 1",
                (team["conversation"], job["workspace"], agent, model or "")).fetchone()
            native_id = row[0] if row else None
        ws = Workspace(db, path_from_key(job["workspace"]))
        ws.agent, ws.entry_model, ws.entry_effort = agent, model or "", ""
        ws.thread.id = team.get("conversation")
        if native_id:
            row = sessions.get_session(db, native_id)
            if row is None or row["agent"] != agent or row["workspace"] != job["workspace"]:
                return None
            ws.session = ws.adapter.resume_session(native_id)
            ws.entry_effort = row["effort"] or ""
            ws.thread.id = row["conversation"] or native_id
        return Pane(agent, ws)

    def owner_asked(self, task, attempt):
        """[(the try it was sent with, his words)]: every note the owner gave when he rejected an
        earlier try of this task, in order. They are part of the task now."""
        numbers = {a["id"]: a["number"] for a in self.jobs.attempts(task["id"])}
        return [(numbers[r["attempt_id"]] + 1, r["note"]) for r in self.jobs.reviews(task["id"])
                if r["decision"] == "reject" and r["by"] not in self.jobs.REVIEWERS
                and r["note"].strip() and numbers.get(r["attempt_id"], 1e9) < attempt["number"]]

    async def ask_advice(self, task, attempt):
        """One supervisor turn in the supervisor's own session (it made the plan), run quietly: its
        answer is a short report to the owner plus two strict lines xframe reads and hides. Never
        blocks the task: a busy supervisor, an error, a broken answer or no answer in time each give
        xframe's own line instead."""
        from ui.app import Outgoing
        team = self.job_team(self.jobs.job(task["job_id"]))
        key = self.supervisor_key(team)
        facts, words, conflict = self.advice_facts(task, attempt)
        outgoing = Outgoing(planning.advice_prompt(facts, words, asked=self.owner_asked(task, attempt)),
                            f"advice on task {self.position(task)} · try {attempt['number']}", None, None)
        outgoing.plan = {"text": "", "answer": "", "stream": "", "advice": attempt["id"], "evidence_conflict": conflict}
        self.run_worker(self.run_advice(key, outgoing, attempt["id"], task["job_id"]), group=f"advice-{attempt['id']}")

    def supervisor_busy(self, key):
        """Its entry answers his chat (or has his messages waiting, its window open, its line paused)."""
        pane = self.panes.get(key)
        return pane is not None and (pane.replying or pane.ws.busy or pane.paused or key in self.windows
                                     or any(a == key for a, _ in self.queue))

    async def supervisor_free(self, key, job_id):
        """A supervisor turn waits until its entry is free: he may be chatting with it. The job's
        line says so meanwhile. Returns the entry's pane (None when it was closed)."""
        job = self.jobs.job(job_id)
        local = self.panes.get(key)
        if local is not None and local.ws.run_folder() != path_from_key(job["workspace"]):
            local = None
        pane = local or self.saved_supervisor(job, self.job_team(job))

        def busy():
            return pane is not None and ((local is not None and self.supervisor_busy(key))
                                         or (pane.ws.session and sessions.database_lock_held(
                                             self.jobs.db, pane.ws.session)))

        if busy():
            self.supervisor_waits.add(job_id)
            self.job_lines_update()
            self.refresh_panel()
            try:
                while busy() and self.job_can_work(job_id):
                    await asyncio.sleep(0.3)
            finally:
                self.supervisor_waits.discard(job_id)
                self.job_lines_update()
                self.refresh_panel()
        if local is not None and self.panes.get(key) is not local:
            return None
        return pane if self.job_can_work(job_id) else None

    def job_can_work(self, job_id):
        return (not self.leaving and job_id not in self.closing_jobs and self.jobs.job(job_id)["state"] == "active"
                and not self.jobs.close_requested(job_id))

    async def quiet_turn(self, pane, outgoing):
        """A turn xframe asks of the supervisor in its own session, run quietly (nothing of it is
        drawn): (its answer, its Done event or None, whether it ended cleanly)."""
        from agents import base as events
        from skills import Added
        retrieval = None
        answer, stream, done, clean = "", "", None, False
        job_id = (getattr(outgoing, "plan", None) or {}).get("job_id")
        activity = None
        if job_id is not None:
            activity = hold_job_activity(self.jobs.db, job_id)
            if not self.job_can_work(job_id):
                activity.close()
                return answer, done, clean
            self.supervisor_turns.setdefault(job_id, set()).add(pane.ws)
        pane.auto_send_refused = False
        try:
            async for event in pane.ws.send(outgoing):
                if isinstance(event, Added) and event.offered:
                    retrieval = event
                elif isinstance(event, events.TextDelta):
                    stream += event.text
                elif isinstance(event, events.Text):
                    answer, stream = event.text, ""
                elif isinstance(event, events.Done):
                    done = event
                elif isinstance(event, events.Exit):
                    clean = event.code == 0 and not event.interrupted and done is not None and done.ok
        except Exception:                             # it never reached the agent, or broke
            clean = False
        finally:
            if activity is not None:
                active = self.supervisor_turns[job_id]
                active.discard(pane.ws)
                if not active:
                    self.supervisor_turns.pop(job_id)
                activity.close()
            if getattr(pane, "stopping", False):
                pane.stopping = False
                self.refresh_status()
        if retrieval:
            await self.note(retrieval.shown, in_turn=pane)
        return (answer or stream).strip(), done, clean

    def advice_stopping(self, attempt_id):
        entry = self.advice_waiting.get(attempt_id)
        pane = self.panes.get(entry) if isinstance(entry, str) else entry
        return pane is not None and pane.stopping

    @staticmethod
    def turn_tokens(done):
        if done is None or (done.tokens_in is None and done.tokens_out is None):
            return None
        return (done.tokens_in or 0) + (done.tokens_out or 0)

    async def run_advice(self, key, outgoing, attempt_id, job_id):
        """The advice turn, once the supervisor's entry is free: nothing of it is drawn while it runs
        (the job's line says it)."""
        pane = await self.supervisor_free(key, job_id)
        if not self.job_can_work(job_id):
            self.advice_pending.pop(attempt_id, None)
            return
        if pane is None or self.leaving:
            if not self.leaving:
                self.jobs.set_advice(attempt_id, {"none": "the supervisor's entry was closed"})
                await self.advice_done(attempt_id)
            return
        # Keep ownership of the advice record even before and after the send's session lock.
        try:
            lock = hold_record_lock(advice_lock_path(self.jobs.db, attempt_id))
        except BlockingIOError:
            self.advice_pending.pop(attempt_id, None)
            return
        with lock:
            if self.jobs.attempt(attempt_id)["advice"] is not None:
                self.advice_pending.pop(attempt_id, None)
                return
            # No await between the wait above and the send: his next message cannot slip in between.
            self.jobs.set_advice(attempt_id, {"asking": True})
            self.advice_waiting[attempt_id] = key if self.panes.get(key) is pane else pane
            outgoing.plan["job_id"] = job_id
            pane.pending = False
            self.set_timer(self.advice_seconds, functools.partial(self.advice_late, attempt_id))
            text, done, clean = await self.quiet_turn(pane, outgoing)
            answered = self.advice_waiting.pop(attempt_id, None) is not None
            if answered:
                tokens = self.turn_tokens(done)
                parsed = planning.parse_advice(text) if clean else None
                self.jobs.set_advice(attempt_id, dict(parsed, tokens=tokens) if parsed else
                                     {"none": "its turn did not finish" if not clean else "its answer was not in the "
                                      "asked form", "tokens": tokens})
        if answered:
            self.advice_pending.pop(attempt_id, None)
        if answered and self.job_can_work(job_id):
            await self.advice_done(attempt_id)
        await self.send_next()                        # messages that waited for the supervisor go now

    def advice_late(self, attempt_id):
        entry = self.advice_waiting.pop(attempt_id, None)
        if entry is None:
            return
        self.jobs.set_advice(attempt_id, {"none": f"none came in {int(self.advice_seconds)} s", "tokens": None})
        pane = self.panes.get(entry) if isinstance(entry, str) else entry
        if pane is not None and pane.ws.busy:
            pane.ws.interrupt()                       # its turn stops; a late answer is not used
        self.run_worker(self.advice_done(attempt_id))

    async def advice_done(self, attempt_id):
        """The advice is in (or not): xframe acts on it (see act_on_advice)."""
        attempt = self.jobs.attempt(attempt_id)
        task = self.jobs.task(attempt["task_id"])
        self.advice_pending.pop(attempt_id, None)
        self.job_lines_update()
        if task["state"] != "awaiting_review":
            return                                    # he decided meanwhile: nothing to say any more
        await self.act_on_advice(task, attempt)

    async def wait_for_owner_review(self, task, attempt):
        while self.job_can_work(task["job_id"]):
            self.jobs._review_target(task["id"], attempt["id"])
            try:
                return hold_review_lock(self.jobs.db, attempt["id"])
            except BlockingIOError:
                await asyncio.sleep(0.1)
        raise Refused("The job is closing.")

    async def act_on_advice(self, task, attempt, after=None):
        """The supervisor accepts or rejects the try itself; xframe's facts are the hard limit.
        accept, nothing blocking: completed (by the supervisor), the job goes on. accept but the
        check failed or a test file the check uses was changed: xframe blocks it, back to the
        worker with that reason. reject: back to the worker with its note. He is asked only when
        the tries are used up, or the advice could not be read. The chat gets one quiet line."""
        store, n = self.jobs, self.position(task)
        if not self.job_can_work(task["job_id"]):
            return
        self.owner_needs.pop(task["id"], None)
        advice = self.advice_of(attempt) or {}
        verdict = advice.get("verdict")
        if verdict == "accept":
            try:
                while True:
                    # Wait without the folder lock. Check again just before saving the verdict.
                    (await self.wait_for_owner_review(task, attempt)).close()
                    try:
                        await store.accept_async(
                            task["id"], attempt["id"], by="supervisor",
                            review_lock=functools.partial(hold_review_lock, store.db, attempt["id"]))
                    except BlockingIOError:
                        await asyncio.sleep(0.1)
                    else:
                        break
            except VerificationRefused as exc:
                why = exc.reason
                if exc.status == "unverified":
                    await self.needs_owner(task, attempt, f"Task {n} needs your review: {why}.", after, by_xframe=True)
                    return
            except Refused as exc:
                if not self.job_can_work(task["job_id"]):
                    return
                task = store.task(task["id"])
                if task["state"] == "awaiting_review" and store.newest_attempt(task["id"])["id"] == attempt["id"]:
                    await self.needs_owner(task, attempt, str(exc), after, by_xframe=True)
                elif task["state"] == "completed":
                    await self.job_next(task["job_id"])  # an owner accept during the re-check may have freed work
                return
            else:
                await self.job_next(task["job_id"])
                return
            note, by = f"xframe blocked the accept: {why}", "xframe"
        elif verdict == "reject":
            note, by = advice.get("note") or one_line(advice.get("reason") or "", 300) or "the supervisor sent it back", \
                "supervisor"
        else:
            await self.needs_owner(task, attempt, f"the supervisor's advice on task {n} could not be read "
                                                  f"({advice.get('none') or 'no answer'}).", after, by_xframe=True)
            return
        try:
            lock = await self.wait_for_owner_review(task, attempt)
        except Refused:
            return
        with lock, store._tx():
            store._review_target(task["id"], attempt["id"])
            if by == "xframe":
                store.block_accept(task["id"], attempt["id"], why)
            tries = store.tries_used(task["id"])
            if tries < task["max_tries"]:
                store.reject(task["id"], attempt["id"], by=by, note=note)
                store.again(task["id"], by=by)
        if tries < task["max_tries"]:
            await self.job_next(task["job_id"])
            return
        words = (f"Boss, one thing needs you. xframe blocked my accept of task {n} ({why}) and its {tries} tries are "
                 f"used up." if by == "xframe" else
                 f"Boss, one thing needs you. Task {n} is still not right after {tries} tries: {one_line(note, 200)}")
        await self.needs_owner(task, attempt, words, after)

    # -- the running job: ONE line in the chat, updated where it is ---------------------------------
    @staticmethod
    def took(seconds):
        return f"{seconds} s" if seconds < 60 else f"{seconds // 60}m {seconds % 60:02d}s"

    def job_line_text(self, job_id):
        """"◐ team job · task 2 of 3 · try 1 · Claude Code · sonnet working 0m 12s" while it runs;
        "● team job · 3 tasks · worked for 1m 40s" once every task is completed."""
        store = self.jobs
        job = store.job(job_id)
        tasks = store.tasks(job_id)
        team = self.job_team(job)
        text = Text()
        total = f"{len(tasks)} task{'s' if len(tasks) != 1 else ''}"
        waits = " · waiting for the supervisor (busy in your chat)"
        if job["state"] == "cancelled":
            text.append("● ", style=agent_style(team["supervisor"][0]))
            text.append(f"team job · {total} · closed by you", style=DIM)
        elif job["state"] != "active" or self.all_accepted(job):
            text.append("● ", style=agent_style(team["supervisor"][0]))
            text.append(f"team job · {total} · worked for {self.took(store.worked_seconds(job_id))}", style=DIM)
            if job_id in self.supervisor_waits:
                text.append(waits, style=DIM)
            elif job_id in self.end_writing:
                pane = self.panes.get(self.supervisor_key(team))
                text.append(f" · {STOPPING}" if pane is not None and pane.stopping
                            else " · the supervisor is writing its summary …", style=DIM)
        else:
            text.append("◐ ", style=WARN)
            task = next((t for t in tasks if t["state"] in ("running", "awaiting_review", "interrupted", "failed")),
                        None)
            if task is None:
                text.append(f"team job · {total}", style=DIM)
            else:
                attempt = store.newest_attempt(task["id"])
                label = self.try_label(task, attempt) if attempt else "try 1"
                words = f"team job · task {self.position(task)} of {len(tasks)} · {label}"
                if task["state"] == "running" and attempt is not None:
                    words += f" · {self.task_worker(task)}"
                    if self.job_stopping is not None and task["id"] == self.job_stopping.task_id:
                        words += f" {STOPPING}"
                    else:
                        seconds = int(time.time() - attempt["started"])
                        words += f" working {seconds // 60}m {seconds % 60:02d}s"
                        words += self.step_tail(words)
                elif task["state"] == "awaiting_review" and job_id in self.supervisor_waits:
                    words += waits
                elif task["state"] == "awaiting_review" and attempt is not None and attempt["id"] in self.advice_pending:
                    words += f" · {STOPPING}" if self.advice_stopping(attempt["id"]) else " · the supervisor is looking at it …"
                elif task["state"] == "awaiting_review":
                    words += " · waits for you"
                else:
                    hit = self.token_stop(task, attempt) if task["state"] == "interrupted" else None
                    words += f" · stopped at token limit ({hit['total']:,} tokens)" if hit else " · stopped"
                if task["state"] == "awaiting_review" and attempt is not None and attempt["tampered"]:
                    locked = [one_line(item["file"]) for item in json.loads(attempt["tampered"])
                              if not is_test_file(item["file"])]
                    if locked:
                        words += " · locked check file changed: " + ", ".join(locked)
                text.append(words, style=DIM)
        for words in self.job_closed.get(job_id, []):
            text.append(f" · {words[0].lower() + words[1:].rstrip('.')}", style=DIM)
        return text

    # -- watching the worker: a team try's steps, never in the chat -----------------------------------
    try_steps = None      # {tool id: [name, summary, state]} of the running team try, in order
    watch_job = None      # the job whose worker's steps the panel shows (off by default)

    def try_step(self, event):
        """A tool event of the running try: a new step, or its row again by id (Claude sends each
        tool's start twice; its end has the same id). The job's line is updated by the caller."""
        if self.try_steps is None:
            self.try_steps = {}
        row = self.try_steps.setdefault(event.id, [event.name or "tool", event.summary, event.state])
        row[0], row[1] = event.name or row[0], event.summary or row[1]
        if row[2] != "denied":                   # a denial is final, as on the chat's tool rows
            row[2] = event.state
        if self.watch_job is not None:
            self.refresh_panel()

    def step_tail(self, words):
        """" · Edit index.html": the running try's newest step after the job's line (`words`), cut
        so that the line stays one line at this width. Nothing before the first step."""
        from rich.cells import cell_len
        from ui.items import cut
        if not self.try_steps:
            return ""
        name, summary, _ = list(self.try_steps.values())[-1]
        room = (self.size.width or 100) - 6 - cell_len(words) - 2 - 3      # "◐ " before, " · " here
        if room < 8:
            return ""
        return " · " + cut(one_line(f"{name} {summary or ''}"), room)

    def with_watch_row(self, picker, job_id=None):
        """Alt+T or /tasks while a team try runs: "watch the worker" (or "stop watching") is the
        menu's first row (w), "stop the task" the second (s, as Esc), "stop the whole job" the
        third (x). job_id: a job's own menu, only for the running job."""
        run = self.job_run
        if run is None:
            return picker
        job = self.jobs.job(self.jobs.task(run.task_id)["job_id"])
        if not self.job_team(job) or job_id not in (None, job["id"]):
            return picker
        on = self.watch_job == job["id"]
        cells = [("stop watching" if on else "watch the worker", PLAIN), ("w", DIMMER),
                 ("" if on else "its steps, live, in the panel", DIM)]
        tail = [("", DIM)] if picker.kind == "jobs" else []
        row = Choice(("watch", job["id"]), cells + tail)
        stop = Choice(("stop", job["id"]), [("stop the task", PLAIN), ("s", DIMMER),
                                            ("the worker is cut off; you can start it again or close the job", DIM)]
                      + tail)
        whole = Choice(("stopjob", job["id"]), [("stop the whole job", PLAIN), ("x", DIMMER),
                                                ("the worker is cut off and the job is closed; nothing is deleted",
                                                 DIM)] + tail)
        picker.choices[0:0] = [row, stop, whole]
        picker.keys = {**picker.keys, "w": row.value, "s": stop.value, "x": whole.value}
        return picker

    async def stop_whole_job(self, job_id):
        await self.close_job_now(job_id)

    def toggle_watch(self, job_id):
        """On: the panel shows the worker's last steps under its task row for the rest of the job
        (each task's try in turn). Nothing is said in the chat."""
        self.watch_job = None if self.watch_job == job_id else job_id
        self.panel_job = job_id
        self.refresh_panel()

    WATCH_STEPS = 5

    def panel_with_steps(self, width):
        """The panel (panel_text) with the running try's last steps under its task row, while he
        watches: ✓ done, ✗ failed, ◐ running; one line each. Fewer (never under 2) when the panel
        would take more than two fifths of the screen."""
        out = self.panel_text(width)
        run, steps = self.job_run, self.try_steps
        if run is None or not steps or self.watch_job is None or self.watch_job != self.panel_job:
            return out
        task = self.jobs.task(run.task_id)
        if task["job_id"] != self.watch_job or task["state"] != "running":
            return out
        lines = out.plain.split("\n")
        mark = f"   ◐ {self.position(task)}  "
        row = next((i for i, line in enumerate(lines) if line.startswith(mark)), None)
        if row is None:
            return out
        count = max(2, min(self.WATCH_STEPS, (self.size.height or 32) * 2 // 5 - len(lines)))
        shown = list(steps.values())[-count:]
        name_width = max(len(one_line(name)) for name, _, _ in shown)
        block = Text()
        for name, summary, state in shown:
            glyph, style = {"running": ("◐", WARN), "ok": ("✓", DIM)}.get(state, ("✗", ERROR))
            block.append("\n          ")
            block.append(glyph, style=style)
            block.append(" " + one_line(name).ljust(name_width), style=PLAIN if state == "ok" else BOLD)
            if summary:
                block.append("  " + one_line(summary, 300), style=DIM)
        at = sum(len(line) + 1 for line in lines[:row + 1]) - 1               # the end of the task's row
        joined = out[:at] + block + out[at:]
        joined.no_wrap, joined.overflow = True, "ellipsis"
        return joined

    async def job_line(self, job_id):
        """The job's one line: made at the bottom the first time (and again for tasks added after
        the job's end message), then updated where it is."""
        line = self.job_lines.get(job_id)
        if line is None or not line.is_attached:
            line = Line("", self.job_line_text(job_id))
            self.job_lines[job_id] = line
            await self.add(line, mutable=True)
            return
        self.job_lines_update()

    def job_lines_update(self):
        from textual.widgets import Static
        for job_id, line in list(self.job_lines.items()):
            if not line.is_attached:
                continue
            try:
                line.text = self.job_line_text(job_id)
                line.query_one(".main", Static).update(line.text)
            except Exception:
                pass

    def supervisor_said(self, agent, words):
        """● Supervisor   <words>, wrapped under their own column (screen columns; the emoji
        variation selector goes: "⚠️" is drawn one column wide by some terminals but counted two)."""
        from ui.jobs import card_line, wrap_cells
        head = "● Supervisor   "
        said = Text()
        said.append(head, style=agent_style(agent))
        report = [line.strip() for line in (words or "").replace("\ufe0f", "").splitlines() if line.strip()] or [""]
        room = max(20, (self.size.width or 100) - 6 - len(head))
        lines = [part for line in report for part in wrap_cells(line, room)]
        said.append(lines[0])
        for line in lines[1:]:
            said.append("\n" + " " * len(head) + line)
        return card_line(said)

    def xframe_said(self, words, style=PLAIN):
        """▪ xframe       <its own facts>, wrapped under their column."""
        from ui.jobs import card_line, wrap_cells
        head = "▪ xframe       "
        line = Text()
        line.append(head, style=BOLD)
        room = max(20, (self.size.width or 100) - 6 - len(head))
        parts = wrap_cells(words, room)
        line.append(parts[0], style=style)
        for part in parts[1:]:
            line.append("\n" + " " * len(head) + part, style=style)
        return card_line(line)

    async def needs_owner(self, task, attempt, words, after=None, by_xframe=False):
        """Something is off: he is asked (the task's menu opens on alt+t, as always). With someone
        else: one line waits for its turn (see tell); Alt+T shows it in full above its menu."""
        self.owner_needs[task["id"]] = (words, by_xframe)
        self.job_lines_update()
        team = self.job_team(self.jobs.job(task["job_id"]))
        task_id = task["id"]

        async def full():
            await self.show_needs(self.jobs.task(task_id), after)

        async def short():
            await self.short_line(team, "One thing needs you.", ("task", task_id, "line"), by_xframe)
        since = self.jobs.job(task["job_id"])["created"]      # what he typed before the job does not count
        await self.tell(self.supervisor_entry(team), full, short, since=since,
                        still=lambda: self.jobs.task(task_id)["state"] == "awaiting_review"
                        and task_id in self.owner_needs and not self.still_last(("task", task_id))
                        and not (self.chooser.is_open and self.job_card == ("review", task_id)))

    async def show_needs(self, task, after=None):
        words, by_xframe = self.owner_needs[task["id"]]
        agent, _ = self.job_team(self.jobs.job(task["job_id"]))["supervisor"]
        widgets = [self.xframe_said(f"one thing needs you: {words}", style=WARN) if by_xframe
                   else self.supervisor_said(agent, words)]
        widgets.append(Line("", Text("Alt+T: accept or reject", style=DIM), tight=True))
        await self.put_task_review(task, self.jobs.newest_attempt(task["id"]), widgets, after)

    async def short_line(self, team, words, key, by_xframe=False):
        """● Supervisor   Job done: 2 tasks. / ▪ xframe       One thing needs you. + Alt+T: see it."""
        said = Text()
        if by_xframe:
            said.append("▪ xframe       ", style=BOLD)
        else:
            said.append("● Supervisor   ", style=agent_style(team["supervisor"][0]))
        said.append(words)
        line = Line("", said)
        hint = Line("", Text("Alt+T: see it", style=DIM), tight=True)
        await self.add(line, mutable=True)
        await self.add(hint, mutable=True)
        self.remember_waits(key, [line, hint])

    def supervisor_entry(self, team):
        """The supervisor's entry in this chat (never made here), or None."""
        agent, model = team["supervisor"]
        return next((k for k, p in self.panes.items()
                     if p.agent == agent and (p.ws.entry_model or "") == (model or "")), None)

    # -- the whole job: one message at the end ------------------------------------------------------
    def all_accepted(self, job):
        tasks = self.jobs.tasks(job["id"])
        return bool(tasks) and job["state"] == "active" and all(t["state"] == "completed" for t in tasks)

    def end_facts(self, job, current=...):
        """(xframe's own numbers for the whole job, as one line; facts for the supervisor's turn;
        the line naming the files the tries changed, or None)."""
        from controller.run import FOLDER_MARK
        store = self.jobs
        tasks = store.tasks(job["id"])
        passed = unchecked = failed = tampered = accepted = 0
        files, unknown_files = set(), False
        tries = 0
        facts = []
        for n, task in enumerate(tasks, 1):
            attempts = store.attempts(task["id"])
            tries += len(attempts)
            attempt = attempts[-1] if attempts else None
            state, reason = store.team_verification(task, attempt, current)
            passed += state == "passed"
            unchecked += state in ("unverified", "stale")
            failed += state == "failed"
            tampered += state == "tampered"
            progress = task["state"].replace("_", " ")
            if task["state"] == "interrupted" and self.token_stop(task, attempt):
                progress = "stopped at token limit"
            if task["state"] == "completed":
                accepted += 1
                reviewer = store.accepted_by(task["id"])
                if reviewer:
                    who = {"supervisor": "the supervisor", "you": "the owner", "owner": "the owner",
                           "user": "the owner"}.get(reviewer, reviewer)
                    progress = f"accepted by {who}"
            verification = f"{state} {reason}" if state == "passed" else (
                f"{state} ({one_line(reason, 300)})" if reason else state)
            facts.append(f"task {n}: {one_line(task['description'], 200)} · {progress} · verification {verification}")
            for attempt_row in attempts:
                rows = store.evidence(attempt_row["id"])
                unknown_files |= any(r["kind"] == "file" and evidence_integrity(r) != "matches" for r in rows)
                files |= {r["location"] + ("/" if r["summary"].startswith(FOLDER_MARK) else "")   # a folder: "site/"
                          for r in rows if r["kind"] == "file" and r["source"] == "xframe_saw" and r["location"]
                          and evidence_integrity(r) == "matches"}
                unknown_files |= (not attempt_row["disk"] or any(r["kind"] == "note" and (
                    "not compared" in r["summary"] or "not listed" in r["summary"]) for r in rows))
                recorded = [f"{'re-check' if r['recheck'] else 'check'} #{r['id']} "
                            f"{one_line(r['location'] or '(command unknown)', 300)}"
                            + (f" → {one_line(r['summary'].partition(chr(10))[0], 100)}"
                               if evidence_integrity(r) == "matches" else f" · unverified ({evidence_integrity(r)})")
                            for r in rows if r["kind"] == "check" and r["source"] == "xframe_saw"]
                outcome = self.attempt_outcome(task, attempt_row)
                facts.append(f"  try {attempt_row['number']} (#{attempt_row['id']}) · {outcome} · "
                             + ("; ".join(recorded) if recorded else "no XFRAME check recorded"))
        blocked = store.blocked_accepts(job["id"])
        checks = [f"{passed} check{'s' if passed != 1 else ''} passed"]
        if unchecked:
            checks.append(f"{unchecked} unverified")
        if failed:
            checks.append(f"{failed} failed")
        if tampered:
            checks.append(f"{tampered} with changed check files")
        total, unknown = store.job_tokens(job["id"])
        tokens = f"{total // 1000}k tokens" if total >= 1000 else f"{total} tokens"
        if unknown:
            tokens += f" (+ {unknown} unknown)"
        count = str(accepted) if accepted == len(tasks) else f"{accepted} of {len(tasks)}"
        words = " · ".join([f"{count} task{'s' if len(tasks) != 1 else ''} accepted", ", ".join(checks),
                            f"{tries} tr{'ies' if tries != 1 else 'y'}",
                            f"{blocked} accept{'s' if blocked != 1 else ''} blocked",
                            (f"{len(files)}+ files changed (some unknown)" if unknown_files and files else
                             "files changed: unknown" if unknown_files else
                             f"{len(files)} file{'s' if len(files) != 1 else ''} changed"),
                            tokens + " recorded for workers and reviews"])
        facts.append(f"accepts xframe blocked: {blocked}")
        return words, facts, files_line(path_from_key(job["workspace"]), files, unknown_files)

    async def job_end(self, job, by_itself=True, *, at_start=False):
        """Every task accepted: one message for the whole job. One task: the supervisor's words
        are that task's report. More: one quiet turn for its words. Its menu opens on alt+t."""
        job_id = job["id"]
        if not self.job_can_work(job_id) or job_id in self.end_writing:
            return
        job = self.jobs.job(job_id)
        tasks = self.jobs.tasks(job_id)
        summary = json.loads(job["summary"]) if job["summary"] else None
        if summary is None or summary.get("tasks") != len(tasks):
            if len(tasks) == 1:
                attempt = self.jobs.newest_attempt(tasks[0]["id"])
                advice = (self.advice_of(attempt) or {}) if attempt else {}
                summary = {"words": advice.get("reason", "") if "verdict" in advice else "", "tasks": 1}
                self.jobs.set_summary(job["id"], summary)
            else:
                try:
                    lock = hold_summary_lock(self.jobs.db, job_id)
                except BlockingIOError:
                    return
                job = self.jobs.job(job_id)              # another window may just have saved it
                summary = json.loads(job["summary"]) if job["summary"] else None
                if summary is None or summary.get("tasks") != len(tasks):
                    self.end_writing.add(job_id)
                    self.job_lines_update()
                    self.run_worker(self.end_turn(job_id, lock), group=f"end-{job_id}")
                    return
                lock.close()
        self.job_lines_update()
        if not by_itself:
            await self.say_end(self.jobs.job(job["id"]), reviewing=True)
            self.open_end_menu(job["id"])
        elif at_start and not self.owner_busy(job["created"]):
            # The saved card reopens even when the supervisor's entry isn't in this window.
            await self.say_end(self.jobs.job(job["id"]))
        else:
            await self.tell_end(job["id"])

    async def tell_end(self, job_id):
        """The job's end message, or (he is with someone else) one line that waits for its turn."""
        team = self.job_team(self.jobs.job(job_id))
        count = len(self.jobs.tasks(job_id))

        async def full():
            await self.say_end(self.jobs.job(job_id))

        async def short():
            await self.short_line(team, f"Job done: {count} task{'s' if count != 1 else ''}.", ("end", job_id, "line"))
        since = self.jobs.job(job_id)["created"]               # what he typed before the job does not count
        await self.tell(self.supervisor_entry(team), full, short, since=since,
                        still=lambda: self.all_accepted(self.jobs.job(job_id)) and not self.still_last(("end", job_id))
                        and not (self.chooser.is_open and self.job_card == ("end", job_id)))

    async def end_turn(self, job_id, lock):
        try:
            with lock:
                await self.write_end(job_id)
        finally:
            self.end_writing.discard(job_id)
            self.job_lines_update()
        if self.job_can_work(job_id):
            await self.tell_end(job_id)

    async def write_end(self, job_id):
        from ui.app import Outgoing
        job = self.jobs.job(job_id)
        key = self.supervisor_key(self.job_team(job))
        pane = await self.supervisor_free(key, job_id)          # it waits while he chats with it
        words = ""
        if not self.job_can_work(job_id):
            return
        if pane is not None:
            _, facts, _ = self.end_facts(job)
            outgoing = Outgoing(planning.end_prompt(job["description"], facts), "the job's summary", None, None)
            outgoing.plan = {"text": "", "answer": "", "stream": "", "advice": "end", "job_id": job_id}
            try:                                     # never waits forever: the same limit as advice
                text, done, clean = await asyncio.wait_for(self.quiet_turn(pane, outgoing), self.advice_seconds)
            except asyncio.TimeoutError:
                text, clean = "", False
            if clean and text:
                words = text[:planning.REPORT_CHARS]
            await self.send_next()
        if self.job_can_work(job_id):
            self.jobs.set_summary(job_id, {"words": words, "tasks": len(self.jobs.tasks(job_id))})

    def end_worker_answer(self, tasks):
        task = tasks[-1]
        return self.worker_answer(task, self.jobs.newest_attempt(task["id"]),
                                  f" · task {len(tasks)} of {len(tasks)}" if len(tasks) > 1 else "")

    async def say_end(self, job, after=None, reviewing=False):
        summary = json.loads(job["summary"]) if job["summary"] else {}
        agent, _ = self.job_team(job)["supervisor"]
        numbers, _, where = self.end_facts(job)
        widgets = []
        if summary.get("words"):
            widgets.append(self.supervisor_said(agent, summary["words"]))
        else:
            numbers += " · the supervisor gave no summary"
        widgets.append(self.xframe_said(numbers))
        if where:
            widgets.append(self.xframe_said(where))
        tasks = self.jobs.tasks(job["id"])
        if tasks and (len(tasks) == 1 or reviewing):
            widgets.append(self.end_worker_answer(tasks))
        # Keep the warning beside the approval even when the worker's answer fills the chat.
        cap = self.jobs.worker_limit(job["id"])
        if cap is not None:
            total, _ = self.jobs.job_tokens(job["id"])
            if total >= cap:
                opening = "over" if total > cap else "at"
                widgets.append(self.xframe_said(f"This job is {opening} its worker token limit: "
                                               f"{total:,} used · limit {cap:,}.", style=WARN))
        widgets.append(Line("", Text("Alt+T: accept or reject", style=DIM), tight=True))
        await self.put(widgets, after)
        self.remember_waits(("end", job["id"]), widgets)

    def open_end_menu(self, job_id):
        closes = self.closing_key(self.jobs.job(job_id)) is not None
        rows = [Choice(("end-accept", job_id), [("accept", PLAIN), ("a", DIMMER),
                                                ("the job is done; the supervisor is closed" if closes else
                                                 "the job is done", DIM)]),
                Choice(("end-reject", job_id), [("reject: tell the supervisor what to fix", PLAIN), ("r", DIMMER),
                                                ("it adds tasks for your words", DIM)]),
                Choice(("end-details", job_id), [("details (check it yourself)", PLAIN), ("v", DIMMER),
                                                 ("each task's tries", DIM)])]
        self.job_card = ("end", job_id)
        self.open_chooser(Picker("job-end", "the job: your call", rows,
                                 keys={"a": rows[0].value, "r": rows[1].value, "v": rows[2].value}))

    async def show_end(self, job_id):
        """/tasks or alt+t on a job whose tasks are all accepted: its end message and menu."""
        self.panel_job = job_id
        self.refresh_panel()
        if not self.still_last(("end", job_id)):
            await self.job_end(self.jobs.job(job_id), by_itself=False)
            return
        widgets = self.waits[1]
        if not any(w.has_class("worker-answer") for w in widgets):
            answer = self.end_worker_answer(self.jobs.tasks(job_id))
            await self.transcript.mount(answer, before=widgets[-1])
            widgets.insert(-1, answer)
            self.transcript.call_after_refresh(self.transcript.follow)
        self.open_end_menu(job_id)

    async def end_picked(self, value):
        action, job_id = value
        store = self.jobs
        if action == "end-accept":
            job = store.finish_job(job_id, by="you")
            self.job_card = None
            await self.job_next(job_id)
        elif action == "end-reject":
            self.start_ask("job-end-reject", "What is wrong? One line; the supervisor adds tasks for it. esc brings "
                                             "the menu back", job_id)
        else:
            rows = []
            for n, task in enumerate(store.tasks(job_id), 1):
                for attempt in store.attempts(task["id"]):
                    rows.append(Choice(("view", task["id"], attempt["id"]),
                                       [(f"task {n} · try {attempt['number']} · {one_line(task['description'], 60)}",
                                         PLAIN), (self.attempt_outcome(task, attempt), DIMMER)]))
            self.open_chooser(Picker("job-tries", "details: which try?", rows))

    async def end_rejected(self, job_id, said):
        """His words on the whole job: one quiet supervisor turn answers with tasks to ADD; they run
        the same way, then the end message comes again."""
        from ui.app import Outgoing
        store = self.jobs
        job = store.job(job_id)
        team = self.job_team(job)
        key = self.supervisor_key(team)
        allowed = [w for w in self.team_workers() if team["workers"] == "all"
                   or [w["agent"], w["model"]] in team["workers"]]
        done = [one_line(t["description"], 200) for t in store.tasks(job_id)]
        pending = Line("", Text("the supervisor is adding tasks for your words …", style=DIM))
        await self.add(pending, mutable=True)
        if self.supervisor_busy(key):
            pending.text = Text("the supervisor is adding tasks for your words … · waiting for the supervisor (busy "
                                "in your chat)", style=DIM)
            self.refresh_line(pending)
        pane = await self.supervisor_free(key, job_id)            # it waits while he chats with it
        if not self.job_can_work(job_id):
            await pending.remove()
            return
        if pane is None:
            await self.put([Line("", Text("The supervisor's entry was closed: no task was added. The job still waits "
                                          "for you (alt+t).", style=WARN))], pending)
            return
        pending.text = Text("the supervisor is adding tasks for your words …", style=DIM)
        self.refresh_line(pending)
        outgoing = Outgoing(planning.team_add_prompt(job["description"], said, done, allowed,
                                                     path_from_key(job["workspace"])),
                            f"/team {said}", None, None)
        outgoing.plan = {"text": "", "answer": "", "stream": "", "job_id": job_id}
        text, _, clean = await self.quiet_turn(pane, outgoing)
        await self.send_next()
        if not self.job_can_work(job_id):
            await pending.remove()
            return
        try:
            if not clean:
                raise planning.PlanError("its turn did not finish.")
            tasks = planning.parse_plan(text, agents.ids(), workers=allowed)
        except planning.PlanError as exc:
            await self.put([Line("", Text(f"The supervisor added no task for your words: {exc} The job still waits "
                                          f"for you (alt+t).", style=WARN))], pending)
            return
        if self.plan_wait is not None:
            await self.put([Line("", Text("Another plan is waiting. Reopen this job to request additions again.",
                                         style=WARN))], pending)
            return
        self.plan_wait = {"text": said, "tasks": tasks, "answer": text, "agent": team["supervisor"][0],
                          "team": team, "workers": allowed, "extend_job": job_id, "previous_count": len(done)}
        await pending.remove()
        await self.show_plan_card()
        self.open_plan_chooser()

    @staticmethod
    def refresh_line(line):
        from textual.widgets import Static
        try:
            line.query_one(".main", Static).update(line.text)
        except Exception:
            pass

    @staticmethod
    def uses(item):
        return "its own check uses it" if item["own"] else f"the check of task {item['task']} uses it"

    def team_view_lines(self, out, task, attempt):
        report, mismatch, tampered, tokens = self.team_facts(task, attempt)
        out.append("\n\nthe worker's report", style=BOLD)
        out.append(" (its own words, compared with what xframe saw)", style=DIM)
        if report is None or report.get("missing"):
            out.append("\n   no report", style=WARN)
        else:
            out.append(f"\n   tests run: {report['tests_run']} · all passed: {report['all_passed']} · "
                       f"done: {report['done']}")
        if mismatch:
            out.append(f"\n   does not match: {mismatch}", style=ERROR)
        out.append("\n\nfiles the checks use", style=BOLD)
        if tampered:
            for item in tampered:
                if is_test_file(item["file"]):
                    out.append(f"\n   ! changed a test: {item['file']} ({self.uses(item)}). Look before you trust this pass.",
                               style=ERROR)
                else:
                    out.append(f"\n   ! locked check file changed: {one_line(item['file'])} ({self.uses(item)}).",
                               style=ERROR)
        elif tampered is None:
            out.append("\n   not compared for this try", style=DIM)
        else:
            out.append("\n   no test file a check uses was changed")
        out.append("\n   xframe only knows the files a check command names; anything else a check reads is not known "
                   "to it.", style=DIM)
        advice = self.advice_of(attempt)
        out.append("\n\nthe supervisor's reply", style=BOLD)
        out.append(" (advice only: you decide)", style=DIM)
        if advice is None:
            out.append("\n   not asked", style=DIM)
        else:
            verdict, reply, note = self.advice_words(advice, attempt)
            out.append(f"\n   advises {verdict}" if verdict in ("accept", "reject") else f"\n   {verdict}",
                       style=ACCENT if verdict == "accept" else WARN if verdict == "reject" else DIM)
            for line in (reply or "").splitlines():
                if line.strip():
                    out.append(f"\n   {line.strip()}", style=PLAIN if verdict in ("accept", "reject") else DIM)
            if note:
                out.append(f"\n   its note for the worker: {note}", style=DIM)

    # -- /team record --------------------------------------------------------------------------------
    def team_record(self):
        """Per agent + model, from the owner's own team tries that had a check: matched, did not
        match, tampered, no report. Plain counts; no ranking."""
        counts = {}
        rows = self.ws.db.execute(
            "SELECT a.id, a.report, a.tampered, t.agent, t.model FROM attempts a JOIN job_tasks t ON t.id = a.task_id "
            "JOIN jobs j ON j.id = t.job_id WHERE j.team IS NOT NULL AND a.outcome != 'running'").fetchall()
        for attempt_id, report, tampered, agent, model in rows:
            check = self.jobs.newest_check(attempt_id)
            if check is None or evidence_integrity(check) != "matches":
                continue                                  # only tries xframe checked count
            entry = counts.setdefault((agent, model or ""), {"tries": 0, "matched": 0, "not": 0, "tampered": 0,
                                                             "none": 0})
            entry["tries"] += 1
            report = json.loads(report) if report else None
            if tampered and json.loads(tampered):
                entry["tampered"] += 1
            if not report or report.get("missing") or report["all_passed"] not in ("yes", "no"):
                entry["none"] += 1
                continue
            passed = check["summary"].partition("\n")[0] == "exit 0"
            entry["matched" if (report["all_passed"] == "yes") == passed else "not"] += 1
        out = Text()
        out.append("the workers' reports against what xframe saw", style=BOLD)
        out.append("   (only team tries that had a check)", style=DIM)
        if not counts:
            out.append("\n   no team tries with a check yet", style=DIM)
        for (agent, model), c in sorted(counts.items(), key=lambda item: self.worker_label(*item[0])):
            out.append("\n   ")
            out.append(self.worker_label(agent, model).ljust(32), style=agent_style(agent))
            out.append(f"{c['tries']:>3} tr{'ies' if c['tries'] != 1 else 'y'}   ")
            if c["tries"] < ENOUGH:
                out.append("not enough tries yet to say anything", style=DIM)
                continue
            out.append(f"matched {c['matched']}   ")
            out.append(f"did not match {c['not']}", style=ERROR if c["not"] else PLAIN)
            out.append(f"   changed tests {c['tampered']}", style=ERROR if c["tampered"] else PLAIN)
            out.append(f"   no report {c['none']}", style=WARN if c["none"] else PLAIN)
        out.append("\n   Plain counts, not a ranking: easy and hard tasks are not the same.", style=DIM)
        return out
