"""Phase 2 on the screen: the plan card, the job panel, a try in the chat, the review and cut-off
cards and the /tasks door. It reads the store and calls the controller; every state change is
the store's (controller/store.py), which refuses what is not allowed. Mixed into XframeApp."""

import asyncio
import json
import time

from rich.text import Text
from textual.widgets import Static

import agents
import sessions
from agents import base as events
from controller import machines
from controller import plan as planning
from controller import schedule
from controller.run import TryRun
from controller.store import Refused, open_store
from textsafe import one_line, path_from_key, path_key
from ui.chooser import Choice, Picker
from ui.items import Line, OutsideSelection, Reply, ReplyBlock, ToolRow, agent_error, error_line, info_line, warn_line
from ui.theme import ACCENT, BOLD, DIM, DIMMER, ERROR, PLAIN, WARN, agent_style

BY = "you"                      # who approves, reviews and says "again" at this screen
PANEL_ROWS = 6
SHORT_SCREEN = 30               # fewer rows: the panel folds to its header and the active task


def hide_report(text):
    """The text without a team worker's three xframe-report lines (they stay in the stored text)."""
    from controller.run import REPORT_LINE
    return REPORT_LINE.sub("", text or "").rstrip()


def wrapped_after(text, used, room, indent=None):
    """A check command in full (he approves it): its first line fits in `room` after `used`
    cells, the others start at `indent` (default `used`). Never cut."""
    import textwrap
    indent = used if indent is None else indent
    lines = textwrap.wrap(one_line(text or ""), max(20 + used, room), initial_indent="x" * used,
                          subsequent_indent=" " * indent, break_on_hyphens=False) or ["x" * used]
    return [lines[0][used:]] + lines[1:]


def size_words(size):
    """1234567 -> "1.2 MB"."""
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if size < 1000 or unit == "TB":
            return f"{size} bytes" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1000


BUSY_SECONDS = 60     # he typed or sent a chat message this recently: the plan card does not take his keys


def card_line(text):
    """A card in the chat: each of its lines stays one line (cut with … when narrow)."""
    line = Line("", text)
    line.add_class("nowrap")
    return line


def wrapped(text, width):
    """A task's whole text as lines of at most `width` (never cut: he reads all of it)."""
    import textwrap
    return textwrap.wrap(one_line(text or ""), max(20, width)) or [""]


def title_lines(card, head, text, width, style=BOLD):
    """'◆ task 1 waits for you · <the whole task text>', wrapped under itself."""
    lines = wrapped(text, width - len(head) - 2)
    card.append(head + lines[0], style=style)
    for line in lines[1:]:
        card.append("\n" + " " * len(head) + line, style=style)


def plain_one(text, limit):
    return one_line(text or "", limit)


class JobPanel(OutsideSelection, Static):
    """The open job of this folder, above the input: a header and one row per task."""
    DEFAULT_CSS = "JobPanel { height: auto; width: 1fr; display: none; }"

    def render(self):
        return self.app.panel_text(self.size.width or self.app.size.width)


class Jobs:
    job_run = None              # the TryRun now running in this window
    panel_job = None            # the job whose panel is shown
    plan_wait = None            # the plan card waiting for Enter / e / Esc: {text, tasks, answer, agent}
    job_card = None             # (kind, task id) of the card waiting for the owner
    plan_asked_at = 0.0         # when the last plan was asked for

    # -- start ---------------------------------------------------------------------------
    def start_jobs(self):
        """At start: the store (a try left running by an xframe that is gone is cut off now),
        then this folder's open job: its panel and the card that waits, if any."""
        self.jobs = open_store(self.ws.db)
        self.jobs.listen(lambda heard: self.refresh_panel())
        self.run_worker(self.jobs_at_start(), group="jobs-start")

    async def jobs_at_start(self):
        job = self.open_job_here()
        if job is None:
            return
        self.panel_job = job["id"]
        self.refresh_panel()
        for task in self.jobs.tasks(job["id"]):
            if task["state"] == "interrupted":
                why = self.last_why(task["id"])
                if why in ("xframe stopped while it ran", "the run was abandoned"):
                    await self.add(Line("", Text(f"! xframe was closed while task {self.position(task)} was running "
                                                 f"({agents.name(task['agent'])}). Nothing was restarted.",
                                                 style=ERROR)))
                break
        if await self.show_waiting_card(job["id"], by_itself=True):
            self.set_timer(0.3, self.fit_welcome)

    def fit_welcome(self):
        """At start with a card under the welcome: the pixel logo is shown whole or not at all.
        When everything does not fit, the welcome takes its short form (no logo)."""
        welcome = self.welcome
        if welcome is None or not welcome.is_attached or self.transcript.max_scroll_y <= 0:
            return
        welcome.short = True
        welcome.refresh(layout=True)
        self.transcript.call_after_refresh(self.transcript.follow)

    def open_job_here(self):
        rows = [j for j in self.jobs.jobs() if j["state"] == "active" and j["workspace"] == path_key(self.ws.path)]
        return rows[-1] if rows else None

    def last_stop(self, task_id):
        """The payload of the task's last failed / cut-off event ({why, needs, ...})."""
        row = self.ws.db.execute("SELECT payload FROM job_events WHERE task_id=? AND kind IN "
                                 "('task.failed', 'task.interrupted') ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def last_why(self, task_id):
        return self.last_stop(task_id).get("why", "")

    def needs_you(self, task):
        """"trust" or "login" when the task's agent needs the owner before it can work, else ""."""
        return self.last_stop(task["id"]).get("needs", "") if task["state"] == "failed" else ""

    def needs_words(self, task):
        name = agents.name(task["agent"])
        keys = self.window_key_name(task["agent"])
        if self.needs_you(task) == "login":
            return (f"{name} is not logged in. Open {name} in its own window ({keys}), log in there, close it, "
                    f"then start the task again.")
        return (f"{name} has not been allowed to work in this folder yet. Open {name} in its own window ({keys}), "
                f"say yes there, close it, then start the task again.")

    def position(self, task):
        return next(n for n, t in enumerate(self.jobs.tasks(task["job_id"]), 1) if t["id"] == task["id"])

    # -- the panel -------------------------------------------------------------------------
    def refresh_panel(self):
        try:
            panel = self.query_one(JobPanel)
        except Exception:
            return
        job = self.jobs.job(self.panel_job) if self.panel_job else None
        panel.display = bool(job and job["state"] == "active")
        panel.refresh(layout=True)

    def task_note(self, task, tasks, positions, next_id):
        """(mark, mark style, words, words style) for one panel row."""
        state = task["state"]
        if state == "running":
            attempt = self.jobs.newest_attempt(task["id"])
            seconds = int(time.time() - attempt["started"]) if attempt else 0
            return "◐", WARN, f"working {seconds // 60}m {seconds % 60:02d}s", WARN
        if state == "awaiting_review":
            return "◆", BOLD, "waits for you", BOLD
        if state == "completed":
            return "✓", ACCENT, "accepted by you", ACCENT
        if state == "interrupted":
            return "!", ERROR, "cut off, not restarted", ERROR
        if state == "failed" and self.needs_you(task):
            return "!", WARN, "needs your OK" if self.needs_you(task) == "trust" else "needs you to log in", WARN
        if state == "failed":
            left = self.jobs.tries_used(task["id"]) < task["max_tries"]
            outcome = (self.jobs.newest_attempt(task["id"]) or {"outcome": ""})["outcome"]
            reason = {"timeout": "time limit", "crashed": "crashed"}.get(outcome, "rejected" if outcome == "ended"
                                                                          else "error")
            return "✗", ERROR, f"failed, {reason}" + ("" if left else ", no tries left"), ERROR
        if state == "cancelled":
            return "–", DIMMER, "cancelled", DIMMER
        waiting = [positions[n] for n in self.jobs.needs(task["id"])
                   if self.jobs.task(n)["state"] != "completed"]
        if state == "blocked":
            why = [f"task {positions[n]} {self.jobs.task(n)['state']}" for n in self.jobs.needs(task["id"])
                   if self.jobs.task(n)["state"] in ("failed", "cancelled")]
            return "·", DIMMER, f"locked: {', '.join(why)}", DIMMER
        if state == "pending" and waiting:
            word = "is" if len(waiting) == 1 else "are"
            return "·", DIMMER, f"locked until {', '.join(map(str, waiting))} {word} accepted", DIMMER
        if task["id"] == next_id:
            return "·", DIMMER, "next", DIMMER
        return "·", DIMMER, "waits its turn (one job per folder)", DIMMER

    def panel_text(self, width):
        out = Text(no_wrap=True, overflow="ellipsis")
        job = self.jobs.job(self.panel_job) if self.panel_job else None
        if job is None:
            return out
        tasks = self.jobs.tasks(job["id"])
        positions = {t["id"]: n for n, t in enumerate(tasks, 1)}
        accepted = sum(t["state"] == "completed" for t in tasks)
        team = self.job_team(job)
        left = f" ─ {'team' if team else 'job'} · {plain_one(job['description'], max(10, width - 40))} "
        right = f" {accepted} of {len(tasks)} accepted ─"
        out.append(left + "─" * max(1, width - 1 - len(left) - len(right)) + right, style=DIMMER)
        if team and self.size.height >= SHORT_SCREEN:
            agent, model = team["supervisor"]
            out.append("\n   supervisor  ", style=agent_style(agent))
            out.append(self.worker_label(agent, model).ljust(32), style=agent_style(agent))
            out.append("made the plan", style=DIMMER)
        # Nothing starts while a task works or waits for you: then the others wait their turn.
        busy = any(t["state"] in ("running", "awaiting_review") for t in tasks)
        next_id = None if busy or self.job_run else schedule.next_task(self.ws.db, job["id"])
        active = next((i for i, t in enumerate(tasks) if t["state"] in ("running", "awaiting_review",
                                                                        "interrupted")), None)
        if active is None:
            active = next((i for i, t in enumerate(tasks) if t["state"] not in ("completed", "cancelled")), 0)
        shown = list(range(len(tasks)))
        if self.size.height < SHORT_SCREEN:
            shown = [active]                                     # a short screen: the chat keeps its room
        elif len(tasks) > PANEL_ROWS:
            start = max(0, min(active - 2, len(tasks) - PANEL_ROWS))
            shown = list(range(start, start + PANEL_ROWS))
        text_width = min(48, max(len(plain_one(t["description"], 48)) for t in tasks) + 2)
        for index in shown:
            task = tasks[index]
            mark, mark_style, words, words_style = self.task_note(task, tasks, positions, next_id)
            out.append("\n   ")
            out.append(mark, style=mark_style)
            out.append(f" {index + 1}  ")
            out.append(plain_one(task["description"], text_width - 2).ljust(text_width))
            who = self.task_worker(task) if team else agents.name(task["agent"])
            out.append(who.ljust(32 if team else 14), style=agent_style(task["agent"]))
            out.append(words, style=words_style)
            used = self.jobs.tries_used(task["id"])
            if used > 1:
                out.append(f"   try {used} of {task['max_tries']}", style=DIMMER)
        hidden = len(tasks) - len(shown)
        if hidden and self.size.height >= SHORT_SCREEN:
            out.append(f"\n   … {hidden} more", style=DIMMER)
        return out

    # -- the plan ----------------------------------------------------------------------------
    async def start_plan(self, text, change=None, team=None):
        """/tasks <text>: the selected agent gets the plan prompt as a normal turn here. The band
        shows what you typed; the answer is not shown as a reply: the plan card is. A team plan
        (team: {"team", "workers"}): the supervisor also picks a worker per task, with a reason."""
        from ui.app import Outgoing
        folder = self.ws.path
        if team:
            prompt = planning.team_plan_prompt(text, team["workers"], folder)
            shown = f"/team {text}"
        else:
            prompt = planning.plan_prompt(text, agents.ids(), folder)
            shown = f"/tasks {text}"
        if change is not None:
            prompt += (f"\n\nYour previous list was:\n{change['answer']}\n\nChange it like this: {change['line']}\n"
                       f"Answer with the whole new list, in the same JSON form.")
            shown = change["line"]
        outgoing = Outgoing(prompt, shown, None, None)
        outgoing.plan = {"text": text, "answer": "", "stream": "", "team": team}
        self.plan_asked_at = time.time()          # his own /tasks line's keys do not count as busy
        self.plan_wait = None
        await self.route(outgoing)

    async def plan_answered(self, pane, plan, clean_end):
        if plan.get("advice") is not None:
            await self.advice_answered(pane, plan, clean_end)      # team mode: advice, not a list
            return
        answer = (plan["answer"] or plan["stream"]).strip()
        name = self.entry_name(pane.key)
        if not clean_end:
            await self.add(error_line(self.glyphs, f"{name} did not finish the list. Nothing was created."))
            return
        try:
            team = plan.get("team")
            tasks = planning.parse_plan(answer, agents.ids(), workers=team["workers"] if team else None)
        except planning.PlanError as exc:
            await self.add(error_line(self.glyphs, f"That is not a task list I can use: {exc} Nothing was created."))
            reply = Reply(streaming=False)
            await self.add(reply)
            await reply.finish(answer or "(no answer)")
            return
        self.plan_wait = {"text": plan["text"], "tasks": tasks, "answer": answer, "agent": pane.agent,
                          "team": team["team"] if team else None, "workers": team["workers"] if team else None}
        await self.add(card_line(self.plan_card()))
        if self.owner_busy(since=self.plan_asked_at):         # he went on with something else meanwhile
            await self.waits_line("the plan", ("plan",))
        else:
            self.open_plan_chooser()

    async def open_waiting(self):
        """/tasks or alt+t: the plan that waits, else the card that waits, else the jobs."""
        if self.plan_wait is not None:
            if not self.still_last(("plan",)):
                await self.add(card_line(self.plan_card()))
            self.open_plan_chooser()
            return
        await self.tasks_command("")

    def plan_card(self):
        wait = self.plan_wait
        if wait.get("team"):
            return self.team_plan_card()
        card = Text()
        card.append("● ", style=agent_style(wait["agent"]))
        card.append(agents.name(wait["agent"]), style=agent_style(wait["agent"]))
        card.append(f"   plan for \"{plain_one(wait['text'], 80)}\"")
        longest = max(len(one_line(t["description"])) for t in wait["tasks"])
        width = min(48, longest + 2)
        room = max(30, (self.size.width or 100) - 8)
        for number, task in enumerate(wait["tasks"], 1):
            after = f"(after {', '.join(str(a + 1) for a in task['after'])})" if task["after"] else ""
            if longest <= 46:                    # short tasks: one row each, as in the approved look
                card.append(f"\n  {number}  {one_line(task['description']).ljust(width)}{after.ljust(14)}")
            else:                                # real agents write sentences: all of it, wrapped
                lines = wrapped(task["description"], room)
                card.append(f"\n  {number}  {lines[0]}")
                for line in lines[1:]:
                    card.append(f"\n     {line}")
                card.append("\n     ")
            card.append(agents.name(task["agent"]).ljust(14), style=agent_style(task["agent"]))
            if longest > 46 and after:
                card.append(after.ljust(14))
            card.append("check: ", style=DIM)
            if task["check"]:                    # in full, wrapped: he approves these commands
                used = card.cell_len - card.plain.rfind("\n") - 1
                lines = wrapped_after(task["check"], used, room)
                card.append(lines[0], style=PLAIN)
                for line in lines[1:]:
                    card.append("\n" + line, style=PLAIN)
            else:
                card.append("none", style=DIMMER)
        checks = sum(1 for t in wait["tasks"] if t["check"])
        allows = f"this also allows the {checks} check command{'s' if checks != 1 else ''}" if checks \
            else "there are no check commands"
        card.append(f"\n  Enter start ({allows})  ·  e edit  ·  Esc drop", style=DIM)
        return card

    def open_plan_chooser(self):
        team = bool(self.plan_wait and self.plan_wait.get("team"))
        rows = [Choice("start", [("start", PLAIN), ("enter", DIMMER), ("creates the job; the first task starts", DIM)]),
                Choice("edit", [("edit", PLAIN), ("e", DIMMER), ("say in one line what to change", DIM)])]
        if team:
            rows.append(Choice("worker", [("change a worker", PLAIN), ("w", DIMMER), ("pick another worker for a task",
                                                                                     DIM)]))
        rows.append(Choice("drop", [("drop", PLAIN), ("esc", DIMMER), ("nothing is created", DIM)]))
        self.open_chooser(Picker("job-plan", "the supervisor made this list" if team else "the agent made this list",
                                 rows, keys={"e": "edit", **({"w": "worker"} if team else {})}, on_escape="drop"))

    # -- running tries ----------------------------------------------------------------------
    async def job_next(self, job_id):
        """After an approval or an accept: the scheduler starts the next task, if one may start.
        The approved list is the authorisation; nothing else starts by itself."""
        job = self.jobs.job(job_id)
        self.refresh_panel()
        if job["state"] == "done":
            tasks = self.jobs.tasks(job_id)
            accepted = sum(t["state"] == "completed" for t in tasks)
            line = Text(f"✓ job done · {accepted} of {len(tasks)} accepted by you.", style=ACCENT + BOLD)
            line.append(f"  {self.job_tokens_words(job_id)}", style=DIM)
            await self.add(Line("", line))
            await self.close_supervisor(job)
            return
        if self.job_run is not None:
            return
        task_id = schedule.next_task(self.ws.db, job_id)
        if task_id is not None:
            self.run_worker(self.run_job_task(task_id), group="job-try")

    async def run_job_task(self, task_id):
        store, g = self.jobs, self.glyphs
        task = store.task(task_id)
        agent, name = task["agent"], agents.name(task["agent"])
        runner = TryRun(store, task_id)
        self.job_run = runner
        header = Text()
        header.append("● ", style=agent_style(agent))
        header.append(name, style=agent_style(agent))
        header.append(f" · task {self.position(task)} · try {store.tries_used(task_id) + 1}", style=DIM)
        await self.add(Line("", header))
        block = ReplyBlock(agent, g)
        await self.transcript.mount(block)
        self.last_item = block
        reply, rows, done, model = None, {}, None, ""
        # A team worker's three report lines are kept in the stored text; the card's own
        # "reported" row shows them, so the reply as drawn leaves them out.
        drawn = hide_report if self.job_team(store.job(task["job_id"])) else (lambda text: text)
        stream = runner.events()
        try:
            async for event in stream:
                if isinstance(event, events.TextDelta):
                    if reply is None or not reply.streaming:
                        reply = Reply(streaming=True)
                        await block.mount(reply)
                    await reply.write(event.text)
                elif isinstance(event, events.Text):
                    if reply is not None and reply.streaming and event.text.startswith(reply.source[:40]):
                        await reply.finish(drawn(event.text))
                    else:
                        if reply is not None and reply.streaming:
                            await reply.finish(drawn(reply.source))
                        reply = Reply(streaming=False)
                        await block.mount(reply)
                        await reply.finish(drawn(event.text))
                elif isinstance(event, events.Tool):
                    if reply is not None and reply.streaming:
                        await reply.finish(drawn(reply.source))
                    row = rows.get(event.id)
                    if row is None:
                        row = rows[event.id] = ToolRow(event, g)
                        await block.mount(row)
                    row.apply(event)
                elif isinstance(event, events.Error):
                    await block.mount(agent_error(g, event.text, event.detail, agent))
                elif isinstance(event, events.Notice):
                    await block.mount(warn_line(g, event.text) if event.level == "warn" else info_line(g, event.text))
                elif isinstance(event, events.Model):
                    model = one_line(event.name, 60)
                elif isinstance(event, events.Done):
                    done = event
                elif isinstance(event, events.Exit):
                    if reply is not None and reply.streaming:
                        await reply.finish(drawn(reply.source))
                    for row in rows.values():
                        row.stop()
                    from ui.app import turn_end
                    line = turn_end(g, name, event.seconds, event.tools, event.interrupted, done, agent=agent,
                                    model=model, failed=event.code not in (0, None))
                    if line is not None:
                        await block.mount(line)
                self.transcript.call_after_refresh(self.transcript.follow)
                self.refresh_status()
        except Refused as exc:
            await self.add(error_line(g, str(exc)))
        except Exception as exc:          # keep the app alive; the try is ended by the runner
            if not self.leaving:
                await self.add(error_line(g, f"The try failed inside XFRAME: {exc.__class__.__name__}",
                                          one_line(exc, 300)))
        finally:
            await stream.aclose()          # a cancelled worker (leaving) still ends the try
            self.job_run = None
        if self.leaving:
            return
        if block.is_attached and not block.children:
            await block.remove()
        self.refresh_panel()
        if runner.outcome is not None:
            await self.show_card(task_id, by_itself=True)   # its choices never open by themselves

    def job_stop_now(self):
        """Leaving or Esc: stop the running try the way a turn is stopped. Returns its turn."""
        run = self.job_run
        if run is None or run.ws is None:
            return None
        turn = run.ws.turn
        run.stop()
        return turn

    # -- cards -------------------------------------------------------------------------------
    async def show_waiting_card(self, job_id, by_itself=False):
        for task in self.jobs.tasks(job_id):
            if task["state"] in ("awaiting_review", "interrupted", "failed"):
                await self.show_card(task["id"], by_itself=by_itself)
                return True
        return False

    def owner_busy(self, since=0.0):
        """He is busy (a plan card that arrives must not take his keys): text in the input, a
        question or a list open, Tab + arrows on, a chat reply of his still running (not a job's
        own turn), or he typed / sent a chat message in the last BUSY_SECONDS since `since`."""
        if self.composer.text or self.ask is not None or self.chooser.is_open or self.switch_mode:
            return True
        if any(p.replying and not p.job_turn for p in self.panes.values()):
            return True
        last = max(self.owner_typed_at, self.owner_sent_at)
        return last >= since and time.time() - last < BUSY_SECONDS

    async def waits_line(self, what, key):
        """Under a card whose choices did not open: how he opens them when he wants. key: what it
        is for (("task", id) or ("plan",)), so opening it right away does not repeat the card."""
        line = Line("", Text(f"{what} waits for you · /tasks or alt+t when you are ready", style=DIM))
        await self.add(line)
        self.waits = (key, line)

    def still_last(self, key):
        """The card for `key` and its waits line are still the last thing in the chat: opening its
        choices needs no second copy of the card (the waits line goes: it is answered)."""
        waits = getattr(self, "waits", None)
        if waits is None or waits[0] != key or self.last_item is not waits[1] or not waits[1].is_attached:
            return False
        waits[1].remove()
        self.waits = None
        return True

    async def show_card(self, task_id, by_itself=False):
        """The task's card. by_itself (a try ended, a restart found it): the card is said in the
        chat but its choices never open by themselves (he may be chatting); /tasks or alt+t opens
        them. Asked for (/tasks, alt+t, the job's list): its choices open."""
        task = self.jobs.task(task_id)
        if not by_itself and self.still_last(("task", task_id)):
            if task["state"] == "awaiting_review":
                self.open_review_chooser(task)
            elif task["state"] in ("interrupted", "failed"):
                self.open_stopped_chooser(task)
            return
        if task["state"] == "awaiting_review":
            attempt = self.jobs.newest_attempt(task_id)
            line = card_line(self.review_card(task, attempt))
            await self.add(line)
            self.review_lines.setdefault(attempt["id"], []).append(line)   # every copy: the advice fills it in
            if by_itself:
                await self.waits_line(f"task {self.position(task)}", ("task", task_id))
            else:
                self.open_review_chooser(task)
            if self.job_team(self.jobs.job(task["job_id"])) and self.advice_of(attempt) is None:
                await self.ask_advice(task, attempt)
        elif task["state"] in ("interrupted", "failed"):
            await self.add(card_line(self.stopped_card(task)))
            if by_itself:
                await self.waits_line(f"task {self.position(task)}", ("task", task_id))
            else:
                self.open_stopped_chooser(task)

    def try_facts(self, attempt):
        rows = self.jobs.evidence(attempt["id"])
        claim = next((r["summary"] for r in rows if r["kind"] == "claim"), "")
        check = next((r for r in rows if r["kind"] == "check"), None)
        not_run = any(r["kind"] == "note" and "was not run" in r["summary"] for r in rows)
        files = [r["location"] for r in rows if r["kind"] == "file"]
        more = next((r["summary"] for r in rows if r["kind"] == "note" and "more changed files" in r["summary"]), "")
        return claim, check, not_run, files, more

    def review_card(self, task, attempt=None):
        attempt = attempt or self.jobs.newest_attempt(task["id"])
        claim, check, not_run, files, more = self.try_facts(attempt)
        name = agents.name(task["agent"])
        card = Text()
        title_lines(card, f"◆ task {self.position(task)} waits for you · ", task["description"], self.size.width)
        card.append("\n   ")
        card.append(f"{name} said".ljust(26), style=agent_style(task["agent"]))
        claim = hide_report(claim)                       # its report lines have their own row
        card.append(plain_one(claim, max(20, self.size.width - 3 - 26 - 30)) or "(nothing)")
        card.append("   (a claim, not checked)", style=DIM)
        card.append("\n   " + "xframe saw".ljust(26))
        if check is not None:
            head = check["summary"].splitlines()[0]
            card.append(f"{plain_one(task['check_command'], 50)}  →  ")
            card.append(head, style=ACCENT if head == "exit 0" else ERROR)
            card.append("   (xframe ran it)", style=DIM)
        elif not_run:
            card.append("not run: this check command was not approved", style=WARN)
        else:
            card.append("no check command", style=DIM)
        card.append("\n   " + "changed while it ran".ljust(26))
        if files:
            card.append(", ".join(files[:4]) + (f" and {len(files) - 4} more" if len(files) > 4 else ""))
            if more:
                card.append(f"  ({more})", style=DIMMER)
        else:
            card.append("no file changed", style=DIM)
        if self.job_team(self.jobs.job(task["job_id"])):
            self.team_review_rows(card, task, attempt)
        self.machine_rows(card, attempt)
        return card

    def review_again(self, task_id):
        """The card's choices again, when its task still waits for you."""
        task = self.jobs.task(task_id)
        if task is not None and task["state"] == "awaiting_review":
            self.open_review_chooser(task)

    def open_review_chooser(self, task):
        used, most = self.jobs.tries_used(task["id"]), task["max_tries"]
        attempt = self.jobs.newest_attempt(task["id"])
        reject = (f"reject and try again (try {used + 1} of {most})" if used < most
                  else "reject (no tries left: it is marked failed)")
        tampered = bool(attempt["tampered"] and json.loads(attempt["tampered"])) if "tampered" in attempt.keys() else False
        rows = [Choice(("accept", task["id"], attempt["id"]), [("accept anyway" if tampered else "accept", PLAIN),
                                                               ("a", DIMMER)]),
                Choice(("reject", task["id"], attempt["id"]), [(reject, PLAIN), ("r", DIMMER)]),
                Choice(("view", task["id"], attempt["id"]), [("view the work", PLAIN), ("v", DIMMER)])]
        rows += self.machine_choices(task, attempt)
        for earlier in self.jobs.attempts(task["id"])[:-1]:
            rows.append(Choice(("view", task["id"], earlier["id"]),
                               [(f"view try {earlier['number']}", PLAIN), (earlier["outcome"], DIMMER)]))
        rows.append(Choice(("door",), [("all jobs", DIM), ("/tasks list", DIMMER)]))
        self.job_card = ("review", task["id"])
        self.open_chooser(Picker("job-review", f"task {self.position(task)}: your call", rows,
                                 keys={"a": rows[0].value, "r": rows[1].value, "v": rows[2].value},
                                 on_escape=("leave",)))

    def stopped_card(self, task):
        name = agents.name(task["agent"])
        attempt = self.jobs.newest_attempt(task["id"])
        card = Text()
        if task["state"] == "interrupted":
            title_lines(card, f"! task {self.position(task)} was cut off · ", task["description"], self.size.width)
            card.append(f"\n   {name} may have changed files before it stopped. xframe does not start it again "
                        f"by itself.")
        elif self.needs_you(task):
            title_lines(card, f"! task {self.position(task)} needs you · ", task["description"], self.size.width)
            card.append(f"\n   {self.needs_words(task)}")
        else:
            outcome = attempt["outcome"] if attempt else ""
            why = {"crashed": f"{name} stopped unexpectedly (it crashed).",
                   "timeout": f"It hit the time limit ({task['max_seconds'] // 60} min): xframe stopped it.",
                   "ended": "You rejected it."}.get(outcome, self.last_why(task["id"]) or f"{name} reported an error.")
            title_lines(card, f"✗ task {self.position(task)} failed · ", task["description"], self.size.width)
            card.append(f"\n   {why}")
            if self.jobs.tries_used(task["id"]) >= task["max_tries"]:
                card.append("\n   No tries left: it stays failed and the tasks after it stay locked.", style=ERROR)
        if attempt is not None:
            self.machine_rows(card, attempt)
        return card

    # -- containers and VMs a try left running (controller/machines.py) ------------------------
    @staticmethod
    def machines_of(attempt):
        try:
            return json.loads(attempt["machines"]) if attempt is not None and "machines" in attempt.keys() \
                and attempt["machines"] else []
        except ValueError:
            return []

    def disk_lines(self, out, attempt):
        """How much disk the try used ("about": the whole filesystem counts) and its biggest new files."""
        try:
            disk = json.loads(attempt["disk"]) if "disk" in attempt.keys() and attempt["disk"] else None
        except ValueError:
            disk = None
        if not disk:
            return
        out.append("\n\ndisk", style=BOLD)
        out.append(" (free space on this folder's disk before and after the try; other programs count too)",
                   style=DIM)
        before, after = disk.get("free_before"), disk.get("free_after")
        if before is None or after is None:
            out.append("\n   unknown: the free space could not be read", style=DIM)
        else:
            used = before - after
            out.append(f"\n   about {size_words(abs(used))} {'used' if used >= 0 else 'freed'}" +
                       f"   ({size_words(before)} free before, {size_words(after)} after)")
        new = disk.get("new") or []
        out.append("\n   biggest new files in the job folder: " if new else "\n   no new files in the job folder",
                   style=PLAIN if new else DIM)
        for path, size in new:
            out.append(f"\n      {size_words(size).rjust(8)}  {path}")
        if new:
            out.append("\n   xframe never deletes a file.", style=DIM)

    def machine_rows(self, card, attempt):
        items = self.machines_of(attempt)
        if not items:
            return
        card.append("\n   ")
        card.append("left running".ljust(26), style=WARN)
        for n, item in enumerate(items):
            card.append(", " if n else "")
            card.append(f"{item['kind']} {item['name']} ({item['tool']})")
            state = item.get("state")
            if state:
                card.append(f": {state}", style=ACCENT if state == "stopped" else DIM)
        if any(not item.get("state") for item in items):
            card.append("   (not running before this try; stop it below, or keep it)", style=DIM)

    def machine_choices(self, task, attempt):
        items = self.machines_of(attempt)
        open_ones = [(n, item) for n, item in enumerate(items) if not item.get("state")]
        rows = [Choice(("machine", task["id"], attempt["id"], n, "stop"),
                       [(f"stop the {item['tool']} {item['kind']} {item['name']}", PLAIN),
                        ("", DIMMER), ("it was not running before this try", DIM)]) for n, item in open_ones]
        if open_ones:
            rows.append(Choice(("machine", task["id"], attempt["id"], -1, "keep"),
                               [("keep " + ("them" if len(open_ones) > 1 else "it") + " running", PLAIN),
                                ("", DIMMER), ("xframe will not ask again", DIM)]))
        return rows

    async def machine_choice(self, value):
        _, task_id, attempt_id, index, what = value
        store = self.jobs
        items = self.machines_of(store.attempt(attempt_id))
        if what == "keep":
            for n, item in enumerate(items):
                if not item.get("state"):
                    store.set_machine(attempt_id, n, "kept running")
            await self.note("They keep running." if sum(not i.get("state") for i in items) > 1 else "It keeps running.")
        else:
            ok, words = await asyncio.to_thread(machines.stop, items[index])
            store.set_machine(attempt_id, index, "stopped" if ok else "could not stop")
            await self.add(info_line(self.glyphs, words) if ok else warn_line(self.glyphs, words))
        self.update_review_card(attempt_id)
        task = store.task(task_id)
        if task["state"] == "awaiting_review":
            self.open_review_chooser(task)
        elif task["state"] in ("interrupted", "failed"):
            self.open_stopped_chooser(task)

    def open_stopped_chooser(self, task):
        used, most = self.jobs.tries_used(task["id"]), task["max_tries"]
        rows = []
        if used < most:
            rows.append(Choice(("again", task["id"]), [("start it again", PLAIN), ("s", DIMMER),
                                                         (f"try {used + 1} of {most}", DIM)]))
        attempt = self.jobs.newest_attempt(task["id"])
        if attempt is not None:
            rows.append(Choice(("view", task["id"], attempt["id"]), [("view the work", PLAIN), ("v", DIMMER)]))
            rows += self.machine_choices(task, attempt)
        rows.append(Choice(("leave", task["id"]), [("leave it for now", PLAIN), ("l", DIMMER)]))
        keys = {"l": rows[-1].value, **({"s": rows[0].value} if used < most else {}),
                **({"v": ("view", task["id"], attempt["id"])} if attempt is not None else {})}
        self.job_card = ("stopped", task["id"])
        self.open_chooser(Picker("job-stopped", f"task {self.position(task)}: your call", rows, keys=keys,
                                 on_escape=("leave", task["id"])))

    async def view_work(self, task_id, attempt_id):
        task, attempt = self.jobs.task(task_id), self.jobs.attempt(attempt_id)
        name = agents.name(task["agent"])
        claim, check, not_run, files, more = self.try_facts(attempt)
        out = Text()
        title_lines(out, f"task {self.position(task)} · try {attempt['number']} · ", task["description"],
                    self.size.width)
        out.append("\n\nfiles changed", style=BOLD)
        out.append(" (xframe saw them change while it ran; it cannot say who changed them)", style=DIM)
        for path in files or ["none"]:
            out.append(f"\n   {path}")
        notes = [e["summary"] for e in self.jobs.evidence(attempt["id"]) if e["kind"] == "note"]
        if any("git listed what changed" in n for n in notes):
            out.append("\n   Changes deep inside folders git does not track can be missed (the folder has too many "
                       "files to look at each, so git listed the changes).", style=DIM)
        if any("Hidden folders at the top of your home folder" in n for n in notes):
            out.append("\n   Hidden folders at the top of your home folder (.codex, .semgrep, ...) are left out: they "
                       "are other programs' own folders.", style=DIM)
        if more:
            out.append(f"\n   {more}", style=DIMMER)
        self.disk_lines(out, attempt)
        out.append("\n\ncheck command, run by xframe", style=BOLD)
        if check is not None:
            out.append(f"   {task['check_command']}")
            lines = check["summary"].splitlines()
            out.append(f"\n   {lines[0]}", style=ACCENT if lines[0] == "exit 0" else ERROR)
            for line in lines[1:][-12:]:
                out.append(f"\n   {one_line(line, 200)}", style=DIM)
        else:
            out.append("   " + ("not run: not approved" if not_run else "none"), style=DIM)
        out.append(f"\n\nwhat {name} did", style=BOLD)
        out.append(" (xframe saw this in its event stream)", style=DIM)
        did = []
        if attempt["turn_id"]:
            for kind, payload in self.ws.db.execute("SELECT kind, payload FROM turn_events WHERE turn_id=? AND "
                                                    "kind='tool_end' ORDER BY seq", (attempt["turn_id"],)):
                data = json.loads(payload)
                did.append(f"{data.get('name', '')} {data.get('summary', '')} ({data.get('state', '')})")
        for line in did or ["nothing it reported"]:
            out.append(f"\n   {one_line(line, 200)}")
        if self.job_team(self.jobs.job(task["job_id"])):
            self.team_view_lines(out, task, attempt)
        out.append(f"\n\nwhat {name} said", style=BOLD)
        out.append(" (a claim, not checked)", style=DIM)
        claim = hide_report(claim)                       # its report lines are shown above
        out.append(f"\n   \"{plain_one(claim, 400)}\"" if claim else "\n   nothing")
        await self.add(Line("", out))
        if task["state"] == "awaiting_review":
            self.open_review_chooser(task)
        elif task["state"] in ("interrupted", "failed"):
            self.open_stopped_chooser(task)

    # -- the owner's choices -----------------------------------------------------------------
    async def job_picked(self, kind, value):
        store = self.jobs
        try:
            if kind in ("job-review", "job-stopped") and value[0] == "machine":
                await self.machine_choice(value)
            elif kind.startswith("team-"):
                await self.team_picked(kind, value)
            elif kind == "job-plan":
                await self.plan_choice(value)
            elif kind == "job-review":
                action = value[0]
                if action == "door":
                    self.open_chooser(self.jobs_picker())
                elif action == "accept":
                    task = store.task(value[1])
                    store.accept(value[1], value[2], by=BY)
                    self.job_card = None
                    await self.add(Line("", Text(f"✓ task {self.position(task)} accepted by you.", style=ACCENT)))
                    await self.job_next(task["job_id"])
                elif action == "reject":
                    task = store.task(value[1])
                    advice = self.advice_of(store.attempt(value[2])) or {}
                    if advice.get("note"):                   # team mode: the supervisor's note, his to change
                        self.start_ask("job-reject", f"The supervisor's note is filled in: change or clear it; it goes "
                                                     f"to {agents.name(task['agent'])} with the next try. enter rejects, "
                                                     f"esc keeps it waiting", value[1:])
                        self.composer.set_value(advice["note"])
                    else:
                        self.start_ask("job-reject", f"Why? One line (optional); it goes to {agents.name(task['agent'])} "
                                                     f"with the next try. enter rejects, esc keeps it waiting", value[1:])
                elif action == "view":
                    await self.view_work(value[1], value[2])
                elif action == "leave":
                    await self.note("It keeps waiting for you; the panel shows it; /tasks brings the card back.")
            elif kind == "job-tries":
                await self.view_work(value[1], value[2])
            elif kind == "job-stopped" and value[0] == "view":
                await self.view_work(value[1], value[2])
            elif kind == "job-stopped":
                action, task_id = value
                task = store.task(task_id)
                if action == "again":
                    store.again(task_id, by=BY)
                    self.job_card = None
                    await self.note(f"Started again by you (try {store.tries_used(task_id) + 1} of "
                                    f"{task['max_tries']}; the earlier try is kept).")
                    await self.job_next(task["job_id"])
                else:
                    await self.note("Left as it is. It stays in /tasks until you come back.")
            elif kind == "jobs":
                await self.door_picked(value)
            elif kind == "job-actions":
                await self.job_action(value)
            elif kind == "job-change":
                field, task_id = value
                if field == "agent":
                    self.open_chooser(Picker("job-agent", "which agent", [
                        Choice((task_id, key), [(agents.name(key), agent_style(key))]) for key in agents.ids()]))
                else:
                    self.start_ask(f"job-{field}", f"New {'text' if field == 'text' else 'check command'} for "
                                                   f"this task (one line); esc cancels", task_id)
            elif kind == "job-agent":
                store.change_task(value[0], by=BY, agent=value[1])
                await self.note(f"It goes to {agents.name(value[1])} now.")
            elif kind == "job-allow":
                if value[0] == "yes":
                    store.approve_check(value[1], by=BY)
                    await self.note("Allowed: xframe runs it after the task's next try.")
                else:
                    await self.note("Not allowed: it is not run until you allow it (open the job in /tasks).")
        except Refused as exc:
            await self.add(error_line(self.glyphs, str(exc)))
        self.refresh_panel()

    async def plan_choice(self, value):
        wait = self.plan_wait
        if wait is None:
            return
        if value == "drop":
            self.plan_wait = None
            await self.add(Line("", Text("List dropped. Nothing ran.", style=DIM)))
        elif value == "worker":
            self.open_wtask()
        elif value == "edit":
            self.start_ask("job-edit", f"What should change in the list? One line; {agents.name(wait['agent'])} "
                                       f"answers with a new list. esc cancels")
        else:
            self.plan_wait = None
            job_id = self.jobs.create_job(wait["text"], self.ws.path, wait["tasks"], by=BY, team=wait.get("team"))
            self.jobs.approve_job(job_id, by=BY)
            checks = sum(1 for t in wait["tasks"] if t["check"])
            await self.add(Line("", Text(f"✓ You approved the list and its {checks} check command"
                                         f"{'s' if checks != 1 else ''}.", style=ACCENT)))
            self.panel_job = job_id
            await self.job_next(job_id)

    async def job_answered(self, ask, value):
        store = self.jobs
        try:
            if ask.kind == "team-new":
                if value:
                    await self.start_team(value)
                else:
                    await self.note("Nothing entered; no team job was started.")
            elif ask.kind == "team-note":
                agent, model = ask.context
                sessions.set_setting(self.ws.db, f"team.note:{agent}|{model}", one_line(value, 120))
                await self.note(f"Note for {self.worker_label(agent, model)}: {value or '(none)'}")
            elif ask.kind == "job-new":
                if value:
                    await self.start_plan(value)
                else:
                    await self.note("Nothing entered; no job was started.")
            elif ask.kind == "job-edit":
                wait = self.plan_wait
                if not value or wait is None:
                    await self.note("Nothing changed: the list is as it was (Enter starts it, Esc drops it).")
                    if wait is not None:
                        self.open_plan_chooser()
                    return
                self.select(next((k for k in self.panes if self.panes[k].agent == wait["agent"]), self.current))
                await self.start_plan(wait["text"], change={"answer": wait["answer"], "line": value},
                                      team={"team": wait["team"], "workers": wait["workers"]} if wait.get("team") else None)
            elif ask.kind == "job-reject":
                task_id, attempt_id = ask.context
                task = store.task(task_id)
                store.reject(task_id, attempt_id, by=BY, note=value)
                self.job_card = None
                position, name = self.position(task), agents.name(task["agent"])
                if store.tries_used(task_id) >= task["max_tries"]:
                    await self.add(Line("", Text(f"✗ task {position} rejected. No tries left: it is marked failed "
                                                 f"and the tasks after it stay locked.", style=ERROR)))
                    return
                store.again(task_id, by=BY)
                line = Text(f"✗ task {position} rejected by you.", style=ERROR)
                line.append(f" Sent back to {name} (try {store.tries_used(task_id) + 1} of {task['max_tries']}). "
                            f"The first try is kept.")
                await self.add(Line("", line))
                await self.job_next(task["job_id"])
            elif ask.kind in ("job-text", "job-check"):
                if not value:
                    await self.note("Nothing entered; nothing changed.")
                    return
                field = "description" if ask.kind == "job-text" else "check_command"
                store.change_task(ask.context, by=BY, **{field: value})
                if field == "check_command":
                    self.open_chooser(Picker("job-allow", f"allow xframe to run: {plain_one(value, 60)}", [
                        Choice(("yes", ask.context), [("allow it", PLAIN), ("it runs after each try", DIM)]),
                        Choice(("no", ask.context), [("not now", PLAIN), ("it is not run", DIM)])]))
                else:
                    await self.note("Changed.")
            elif ask.kind == "job-add":
                if value:
                    store.add_task(ask.context, value, self.pane.agent, by=BY)
                    await self.note(f"Added for {self.entry_name(self.current)} (change it in /tasks).")
                    await self.job_next(ask.context)
        except Refused as exc:
            await self.add(error_line(self.glyphs, str(exc)))
        self.refresh_panel()

    # -- /tasks --------------------------------------------------------------------------------
    async def tasks_command(self, argument):
        if argument:
            await self.start_plan(argument)
            return
        if self.plan_wait is not None:
            await self.open_waiting()                         # the plan that waits for him
            return
        job = self.open_job_here()
        if job is not None and self.job_run is None and any(
                t["state"] in ("awaiting_review", "interrupted", "failed") for t in self.jobs.tasks(job["id"])):
            self.panel_job = job["id"]
            self.refresh_panel()
            await self.show_waiting_card(job["id"])           # the card that waits comes back
            return
        self.open_chooser(self.jobs_picker())

    def jobs_picker(self, team=False):
        """/tasks: "+ new job", the jobs, then the old job cards under their own heading. /team:
        "+ new team job" first."""
        import tasks as cards
        from ui.items import left_cut, task_look
        from workspace import tilde
        rows = [Choice(("new",), [("+ new job", PLAIN), ("", DIMMER), ("asks for one line; the selected agent "
                                                                         "makes the list", DIM), ("", DIM)])]
        if team:
            rows.insert(0, Choice(("newteam",), [("+ new team job", PLAIN), ("", DIMMER),
                                                 ("a supervisor plans and picks a worker per task", DIM), ("", DIM)]))
        for job in reversed(self.jobs.jobs()):
            tasks = self.jobs.tasks(job["id"])
            accepted = sum(t["state"] == "completed" for t in tasks)
            folder = path_from_key(job["workspace"])
            waits = any(t["state"] in ("awaiting_review", "interrupted", "failed") for t in tasks)
            state = "waits for you" if waits and job["state"] == "active" else job["state"]
            rows.append(Choice(("job", job["id"]), [
                (state, BOLD if waits else DIM), (plain_one(job["description"], 120), PLAIN),
                (f"{accepted} of {len(tasks)} accepted", DIM),
                ("" if folder == self.ws.path else left_cut(tilde(folder), 40, self.glyphs.ellipsis), DIMMER)],
                name_column=1))
        old = cards.listing(self.ws.db)
        if old:
            rows.append(Choice(None, [("job cards (from before jobs)", DIM)], enabled=False))
            for row in old:
                label, style = task_look(row["state"])
                rows.append(Choice(("card", row["id"]), [(label, style), (plain_one(row["objective"], 120), PLAIN),
                                                         (agents.name(row["agent"]), DIM), (f"#{row['id']}", DIMMER)],
                                   name_column=1))
        return Picker("jobs", "jobs", rows)

    async def door_picked(self, value):
        if value[0] == "newteam":
            self.start_ask("team-new", "What is the job? One line (a leading / is plain text here); then you pick "
                                       "the supervisor and who may work. esc cancels")
        elif value[0] == "new":
            self.start_ask("job-new", f"What is the job? One line (a leading / is plain text here); "
                                      f"{self.entry_name(self.current)} makes the list. esc cancels")
        elif value[0] == "card":
            await self.show_task(value[1])
        elif value[0] == "job":
            job = self.jobs.job(value[1])
            self.panel_job = job["id"]
            self.refresh_panel()
            self.open_chooser(self.job_actions(job))

    def job_actions(self, job):
        rows = []
        waiting = next((t for t in self.jobs.tasks(job["id"]) if t["state"] in ("awaiting_review", "interrupted",
                                                                                "failed")), None)
        if job["state"] == "active" and self.job_run is None and waiting is not None:
            rows.append(Choice(("card", waiting["id"]), [(f"the card that waits · task {self.position(waiting)}",
                                                           BOLD), ("your call", DIM)]))
        if job["state"] == "active" and self.job_run is None and schedule.next_task(self.ws.db, job["id"]):
            rows.append(Choice(("next", job["id"]), [("start the next task", PLAIN)]))
        if job["state"] in ("draft", "active"):
            for task in self.jobs.tasks(job["id"]):
                if task["state"] in ("running", "completed", "cancelled"):
                    continue
                label = f"task {self.position(task)} · {plain_one(task['description'], 50)}"
                rows.append(Choice(("change", task["id"]), [(f"change {label}", PLAIN), ("text, agent or check", DIM)]))
                rows.append(Choice(("cancel", task["id"]), [(f"cancel {label}", PLAIN)]))
            rows.append(Choice(("add", job["id"]), [("add a task", PLAIN), ("one line", DIM)]))
        for task in self.jobs.tasks(job["id"]):            # every task that ran, accepted ones too
            tries = self.jobs.attempts(task["id"])
            if tries:
                rows.append(Choice(("view", task["id"]), [
                    (f"view the work · task {self.position(task)} · {plain_one(task['description'], 50)}", PLAIN),
                    (f"{len(tries)} tr{'ies' if len(tries) != 1 else 'y'}", DIM)]))
        rows.append(Choice(("back",), [("back", PLAIN)]))
        return Picker("job-actions", f"job · {plain_one(job['description'], 60)} · {self.job_tokens_words(job['id'])}",
                      rows)

    def job_tokens_words(self, job_id):
        """"312k tokens used by its tries and advice" (+ how many are unknown; never guessed)."""
        total, unknown = self.jobs.job_tokens(job_id)
        words = (f"{total // 1000}k" if total >= 1000 else str(total)) + " tokens used by its tries"
        words += " and advice" if self.job_team(self.jobs.job(job_id)) else ""
        if unknown:
            words += f" (+ {unknown} unknown: the agent did not say)"
        return words

    async def job_action(self, value):
        action = value[0]
        if action == "card":
            await self.show_card(value[1])
        elif action == "next":
            await self.job_next(value[1])
        elif action == "change":
            self.open_chooser(Picker("job-change", "change what", [
                Choice(("text", value[1]), [("its text", PLAIN)]),
                Choice(("agent", value[1]), [("its agent", PLAIN)]),
                Choice(("check", value[1]), [("its check command", PLAIN), ("a changed one asks for its own yes",
                                                                             DIM)])]))
        elif action == "cancel":
            task = self.jobs.task(value[1])
            self.jobs.cancel_task(value[1], by=BY)
            await self.note(f"Task {self.position(task)} cancelled.")
            await self.job_next(task["job_id"])
        elif action == "add":
            self.start_ask("job-add", "The new task, one line; it goes to the selected agent. esc cancels", value[1])
        elif action == "view":
            tries = self.jobs.attempts(value[1])
            if len(tries) == 1:
                await self.view_work(value[1], tries[0]["id"])
            else:
                self.open_chooser(Picker("job-tries", "which try", [
                    Choice(("view", value[1], t["id"]), [(f"try {t['number']}", PLAIN), (t["outcome"], DIM)])
                    for t in reversed(tries)]))
