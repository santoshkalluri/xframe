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
    return f"Supervisor's advice: {advice['verdict']} · {advice['reason']}"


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

    def team_review_rows(self, card, task, attempt):
        report, mismatch, tampered, tokens = self.team_facts(task, attempt)
        worker = self.task_worker(task)
        for item in tampered or []:
            card.append("\n   ")
            card.append("! changed a test".ljust(26), style=ERROR)
            card.append(f"{item['file']} ({self.uses(item)}). ")
            card.append("Look before you trust this pass.", style=ERROR)
        label = f"{worker} reported"
        card.append("\n   ")
        card.append(label.ljust(26) if len(label) < 26 else label + "  ", style=agent_style(task["agent"]))
        if report is None or report.get("missing"):
            card.append("no report", style=WARN)
            card.append("   (it did not end with the three report lines)", style=DIM)
        else:
            card.append(f"tests run: {report['tests_run']} · all passed: {report['all_passed']} · "
                        f"done: {report['done']}")
            card.append("   (its own short report)", style=DIM)
        if mismatch:
            card.append("\n   ")
            card.append("does not match".ljust(26), style=ERROR)
            card.append(mismatch, style=ERROR)
        advice = self.advice_of(attempt)
        if advice is not None:
            self.advice_rows(card, advice, attempt)
        card.append("\n   " + "used".ljust(26))
        card.append(f"{worker} {tokens // 1000}k tokens" if tokens else f"{worker}: unknown",
                    style=PLAIN if tokens else DIM)
        if advice is not None and ("verdict" in advice or "tokens" in advice):
            used = advice.get("tokens")
            card.append(f"  ·  supervisor {used // 1000}k tokens" if used else "  ·  supervisor: unknown",
                        style=PLAIN if used else DIM)
        return bool(tampered)

    # -- T2: the supervisor's advice on a try ---------------------------------------------------------
    @staticmethod
    def advice_of(attempt):
        try:
            return json.loads(attempt["advice"]) if "advice" in attempt.keys() and attempt["advice"] else None
        except ValueError:
            return None

    def advice_rows(self, card, advice, attempt):
        card.append("\n   ")
        card.append("supervisor says".ljust(26), style=BOLD)
        if "verdict" in advice:
            room = max(30, (self.size.width or 100) - 3 - 26 - 12)
            card.append(advice["verdict"], style=ACCENT if advice["verdict"] == "accept" else WARN)
            # The reason: up to three lines, wrapped under itself.
            from ui.jobs import wrapped_after
            used = 3 + 26 + len(advice["verdict"]) + 3
            lines = wrapped_after(advice["reason"], used, max(60, (self.size.width or 100) - 20), indent=3 + 26)
            if len(lines) > 3:
                lines = lines[:2] + [lines[2][:-2].rstrip() + " …"]
            card.append(f" · {lines[0]}")
            for line in lines[1:]:
                card.append("\n" + line)
            card.append("   (advice)", style=DIM)
            if advice.get("note"):
                card.append("\n   " + " " * 26)
                card.append(f"its note for the worker: {one_line(advice['note'], room)}", style=DIM)
        elif "asking" in advice and attempt["id"] in self.advice_waiting:
            card.append("asking…", style=DIM)
            card.append("   (advice; you need not wait for it)", style=DIMMER)
        else:
            why = advice.get("none") or "xframe was closed before it came"
            card.append(f"no advice: {why}", style=DIM)
            card.append("   (decide without it)", style=DIMMER)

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

    async def ask_advice(self, task, attempt):
        """One supervisor turn in the supervisor's own entry of this chat. Never blocks the card:
        a busy supervisor, an error or no answer in time each just says so on it."""
        from ui.app import Outgoing
        team = self.job_team(self.jobs.job(task["job_id"]))
        key = self.supervisor_key(team)
        pane = self.panes.get(key)
        if pane is None or pane.replying or pane.ws.busy or pane.paused or key in self.windows \
                or any(a == key for a, _ in self.queue):
            self.jobs.set_advice(attempt["id"], {"none": "the supervisor was busy in this chat"})
            self.update_review_card(attempt["id"])
            return
        facts, words = self.advice_facts(task, attempt)
        outgoing = Outgoing(planning.advice_prompt(facts, words),
                            f"advice on task {self.position(task)} · try {attempt['number']}", None, None)
        outgoing.plan = {"text": "", "answer": "", "stream": "", "advice": attempt["id"]}
        self.jobs.set_advice(attempt["id"], {"asking": True})
        self.advice_waiting[attempt["id"]] = key
        self.set_timer(self.advice_seconds, functools.partial(self.advice_late, attempt["id"]))
        pane.pending = False
        await self.start_turn(outgoing, key)
        self.update_review_card(attempt["id"])

    def advice_late(self, attempt_id):
        key = self.advice_waiting.pop(attempt_id, None)
        if key is None:
            return
        self.jobs.set_advice(attempt_id, {"none": f"none came in {int(self.advice_seconds)} s"})
        pane = self.panes.get(key)
        if pane is not None and pane.replying:
            pane.ws.interrupt()                       # its turn stops; a late answer is not used
        self.update_review_card(attempt_id)

    async def advice_answered(self, pane, plan, clean_end):
        attempt_id = plan["advice"]
        if self.advice_waiting.pop(attempt_id, None) is None:
            return                                    # too late: the card already says so
        done = plan.get("done")
        tokens = ((done.tokens_in or 0) + (done.tokens_out or 0)) if done and (done.tokens_in or done.tokens_out) \
            else None
        answer = (plan["answer"] or plan["stream"]).strip()
        parsed = planning.parse_advice(answer) if clean_end else None
        if parsed is not None:
            advice = dict(parsed, tokens=tokens)
        else:
            advice = {"none": "its turn did not finish" if not clean_end else "its answer was not in the asked form",
                      "tokens": tokens}
        self.jobs.set_advice(attempt_id, advice)
        self.update_review_card(attempt_id)
        task = self.jobs.task(self.jobs.attempt(attempt_id)["task_id"])
        await self.add(Line("", Text(advice_said(answer) if parsed else f"No advice: {advice['none']}.", style=DIM)
                            + Text(f"  (on the task {self.position(task)} card)", style=DIMMER)))

    def update_review_card(self, attempt_id):
        """The review card of that try, drawn again in place (it may have scrolled up)."""
        from textual.widgets import Static
        lines = [line for line in self.review_lines.get(attempt_id, []) if line.is_attached]
        if not lines:
            return
        attempt = self.jobs.attempt(attempt_id)
        text = self.review_card(self.jobs.task(attempt["task_id"]), attempt)
        for line in lines:                            # every copy of the card in the chat
            line.text = text
            try:
                line.query_one(".main", Static).update(text)
            except Exception:                         # not composed yet: it draws line.text then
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
