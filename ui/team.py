"""Team mode: a supervisor plans and picks a worker (agent + model) per task, with a reason;
xframe runs each task on its worker, reads the worker's short report and compares it with its own
check, and says when a try changed an existing test file a frozen check uses. After each try the
supervisor gives one piece of advice (accept or reject, why, a note for the worker). The owner
decides everything. Mixed into XframeApp, next to Jobs (ui/jobs.py)."""

import functools
import json

from rich.text import Text

import agents
import sessions
from controller import plan as planning
from textsafe import one_line
from ui.chooser import Choice, Picker
from ui.items import Line
from ui.theme import ACCENT, BOLD, DIM, DIMMER, ERROR, PLAIN, WARN, agent_style

ENOUGH = 5            # /team record says nothing about a model with fewer tries than this


def advice_said(text):
    """What a reopened chat shows for a supervisor's advice turn instead of its raw answer."""
    advice = planning.parse_advice(text)
    if advice is None:
        return "No usable advice was given (its answer was not in the asked form)."
    return f"Supervisor: {one_line(advice['reason'], 300) or advice['verdict']} (advises {advice['verdict']})"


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
            models = [""] + [m for m in adapter.model_rows(info.model_aliases) if m]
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
        key = self.entry_with(agent, model)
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
                card.append("none", style=DIMMER)
        checks = sum(1 for t in wait["tasks"] if t["check"])
        card.append("\n  Enter start  ·  e edit  ·  w change a worker  ·  Esc drop", style=DIM)
        if checks:
            card.append(f"\n  Enter also freezes the {checks} check{'s' if checks != 1 else ''}: a worker that changes "
                        f"an existing test file a check uses gets a \"changed a test\" line.", style=WARN)
        return card

    # -- the review card ----------------------------------------------------------------------------
    def team_facts(self, task, attempt):
        """(report or None, mismatch text or "", tampered list or None, tokens) for a team try."""
        report = json.loads(attempt["report"]) if attempt["report"] else None
        tampered = json.loads(attempt["tampered"]) if attempt["tampered"] else None
        check = next((e for e in self.jobs.evidence(attempt["id"]) if e["kind"] == "check"), None)
        mismatch = ""
        if report and not report.get("missing") and check is not None and report["all_passed"] in ("yes", "no"):
            head = check["summary"].splitlines()[0]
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
                 f"worker: {self.task_worker(task)}, try {attempt['number']} of {task['max_tries']}"]
        if check is not None:
            facts.append(f"check run by xframe: {task['check_command']} -> {check['summary'].splitlines()[0]}")
        else:
            facts.append("check: not run (not approved)" if not_run else "check: there is no check command")
        facts.append(f"changed files: {', '.join(files[:10])}{' (and more)' if more or len(files) > 10 else ''}"
                     if files else "changed files: none")
        for item in tampered or []:
            facts.append(f"a test file was changed: {item['file']} ({self.uses(item)}); this pass may not mean much")
        if not tampered:
            facts.append("no test file a check uses was changed")
        if report is None or report.get("missing"):
            facts.append("the worker gave no report")
        else:
            facts.append(f"the worker's report: tests run {report['tests_run']}, all passed {report['all_passed']}, "
                         f"done {report['done']}")
        if mismatch:
            facts.append(f"does not match: {mismatch}")
        return facts, claim

    async def close_supervisor(self, job):
        """A team job is done: its supervisor's entry closes by itself (as /close does; its chat
        stays saved). Not while it answers, not when it is the only entry, never one it would make."""
        team = self.job_team(job)
        if not team:
            return
        agent, model = team["supervisor"]
        key = next((k for k, p in self.panes.items()
                    if p.agent == agent and (p.ws.entry_model or "") == (model or "")), None)
        if key is None or len(self.panes) <= 1:
            return
        pane = self.panes[key]
        if pane.replying or pane.ws.busy or key in self.windows or any(a == key for a, _ in self.queue):
            await self.note(f"The supervisor ({self.entry_name(key)}) stays open: it is still busy. /close closes it.")
            return
        await self.close_entry(key, why="the team job is done, so its supervisor is closed")

    def supervisor_key(self, team):
        agent, model = team["supervisor"]
        for key, pane in self.panes.items():
            if pane.agent == agent and (pane.ws.entry_model or "") == (model or ""):
                return key
        return self.entry_with(agent, model)

    def owner_asked(self, task, attempt):
        """[(the try it was sent with, his words)]: every note the owner gave when he rejected an
        earlier try of this task, in order. They are part of the task now."""
        numbers = {a["id"]: a["number"] for a in self.jobs.attempts(task["id"])}
        return [(numbers[r["attempt_id"]] + 1, r["note"]) for r in self.jobs.reviews(task["id"])
                if r["decision"] == "reject" and r["note"].strip() and numbers.get(r["attempt_id"], 1e9) < attempt["number"]]

    async def ask_advice(self, task, attempt):
        """One supervisor turn in the supervisor's own session (it made the plan), run quietly: its
        answer is a short report to the owner plus two strict lines xframe reads and hides. Never
        blocks the task: a busy supervisor, an error, a broken answer or no answer in time each give
        xframe's own line instead."""
        from ui.app import Outgoing
        team = self.job_team(self.jobs.job(task["job_id"]))
        key = self.supervisor_key(team)
        pane = self.panes.get(key)
        if pane is None or pane.replying or pane.ws.busy or pane.paused or key in self.windows \
                or any(a == key for a, _ in self.queue):
            self.jobs.set_advice(attempt["id"], {"none": "the supervisor was busy in this chat"})
            await self.advice_done(attempt["id"])
            return
        facts, words = self.advice_facts(task, attempt)
        outgoing = Outgoing(planning.advice_prompt(facts, words, asked=self.owner_asked(task, attempt)),
                            f"advice on task {self.position(task)} · try {attempt['number']}", None, None)
        outgoing.plan = {"text": "", "answer": "", "stream": "", "advice": attempt["id"]}
        self.jobs.set_advice(attempt["id"], {"asking": True})
        self.advice_waiting[attempt["id"]] = key
        pane.pending = False
        self.set_timer(self.advice_seconds, functools.partial(self.advice_late, attempt["id"]))
        self.run_worker(self.run_advice(pane, outgoing, attempt["id"]), group=f"advice-{attempt['id']}")

    async def run_advice(self, pane, outgoing, attempt_id):
        """The advice turn: nothing of it is drawn while it runs (the pending line says it)."""
        from agents import base as events
        answer, stream, done, clean = "", "", None, False
        try:
            async for event in pane.ws.send(outgoing):
                if isinstance(event, events.TextDelta):
                    stream += event.text
                elif isinstance(event, events.Text):
                    answer, stream = event.text, ""
                elif isinstance(event, events.Done):
                    done = event
                elif isinstance(event, events.Exit):
                    clean = event.code == 0 and not event.interrupted and done is not None and done.ok
        except Exception:                             # it never reached the agent, or broke: no advice
            clean = False
        if self.advice_waiting.pop(attempt_id, None) is not None:     # not too late
            tokens = ((done.tokens_in or 0) + (done.tokens_out or 0)) if done and (done.tokens_in or done.tokens_out) \
                else None
            text = (answer or stream).strip()
            parsed = planning.parse_advice(text) if clean else None
            self.jobs.set_advice(attempt_id, dict(parsed, tokens=tokens) if parsed else
                                 {"none": "its turn did not finish" if not clean else "its answer was not in the asked "
                                  "form", "tokens": tokens})
            await self.advice_done(attempt_id)
        await self.send_next()                        # messages that waited for the supervisor go now

    def advice_late(self, attempt_id):
        key = self.advice_waiting.pop(attempt_id, None)
        if key is None:
            return
        self.jobs.set_advice(attempt_id, {"none": f"none came in {int(self.advice_seconds)} s"})
        pane = self.panes.get(key)
        if pane is not None and pane.ws.busy:
            pane.ws.interrupt()                       # its turn stops; a late answer is not used
        self.run_worker(self.advice_done(attempt_id))

    async def advice_done(self, attempt_id):
        """The pending line becomes the supervisor's words, or xframe's own line when there is no
        advice. The task's menu still opens only on his key."""
        attempt = self.jobs.attempt(attempt_id)
        task = self.jobs.task(attempt["task_id"])
        pending = self.advice_pending.pop(attempt_id, None)
        if task["state"] != "awaiting_review":
            if pending is not None and pending.is_attached:
                await pending.remove()                # he decided meanwhile: nothing to say any more
            return
        advice = self.advice_of(attempt) or {}
        if "verdict" in advice:
            await self.say_advice(task, attempt, after=pending)
        else:
            await self.say_ended(task, attempt, team=True, after=pending)

    async def say_advice(self, task, attempt, after=None):
        """● Supervisor   <its short report>  · xframe's red line when the facts disagree · the hint."""
        advice = self.advice_of(attempt)
        agent, model = self.job_team(self.jobs.job(task["job_id"]))["supervisor"]
        from ui.jobs import card_line, wrap_cells
        head = "● Supervisor   "
        said = Text()
        said.append(head, style=agent_style(agent))
        # Its words, wrapped under their own column (measured in screen columns). The emoji
        # variation selector goes: "⚠️" is drawn one column wide by some terminals but counted two.
        report = [line.strip() for line in (advice.get("reason") or "").replace("\ufe0f", "").splitlines()
                  if line.strip()] or [f"I say {advice['verdict']}."]
        room = max(20, (self.size.width or 100) - 6 - len(head))
        lines = [part for line in report for part in wrap_cells(line, room)]
        said.append(lines[0])
        for line in lines[1:]:
            said.append("\n" + " " * len(head) + line)
        widgets = [card_line(said)]
        state, red = self.try_verdict(task, attempt)
        if advice["verdict"] == "accept" and (state == "failed" or red):
            words = (["the check FAILED"] if state == "failed" else []) + red
            widgets.append(Line("", Text("xframe: " + " · ".join(words), style=ERROR), tight=True))
        widgets.append(Line("", Text("Alt+T: accept or reject", style=DIM), tight=True))
        await self.put(widgets, after)
        self.waits = (("task", task["id"]), widgets[-1])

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
        out.append("\n\ntests the checks use", style=BOLD)
        if tampered:
            for item in tampered:
                out.append(f"\n   ! changed a test: {item['file']} ({self.uses(item)}). Look before you trust this pass.",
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
            check = self.ws.db.execute("SELECT summary FROM evidence WHERE attempt_id=? AND kind='check'",
                                       (attempt_id,)).fetchone()
            if check is None:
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
            passed = check[0].splitlines()[0] == "exit 0"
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
