"""Phase 2 on the screen: the plan card, the job panel, a try in the chat, the review and cut-off
cards and the /tasks door. It reads the store and calls the controller; every state change is
the store's (controller/store.py), which refuses what is not allowed. Mixed into XframeApp."""

import asyncio
import json
import signal
import time

from rich.cells import cell_len
from rich.text import Text
from textual.widgets import Static

import agents
import redact
import sessions
from agents import base as events
from agents.keeper import GRACE
from controller.check_process import kill_check
from controller import machines, memory
from controller import plan as planning
from controller import schedule
from controller.run import TryRun
from controller.store import (AlreadyRunning, FolderOccupied, Refused, evidence_integrity, hold_folder_lock,
                              hold_job_activity, hold_review_lock, is_test_file, open_store, recover)
from textsafe import one_line, path_from_key
from ui.chooser import Choice, Picker, cell_pad
from ui.items import STOPPING, Line, OutsideSelection, Reply, ReplyBlock, ReplyText, ToolState, item_row, agent_error, error_line, info_line, warn_line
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


def wrap_cells(text, room):
    """Words in lines of at most `room` screen columns (an emoji takes two); never cut."""
    lines, line = [], ""
    for word in text.split():
        while cell_len(word) > room:                     # longer than a line: broken by columns
            head = ""
            for char in word:
                if cell_len(head + char) > room:
                    break
                head += char
            if line:
                lines.append(line)
                line = ""
            lines.append(head)
            word = word[len(head):]
        if line and cell_len(line + " " + word) > room:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}" if line else word
    if line:
        lines.append(line)
    return lines or [""]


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
        return self.app.panel_with_steps(self.size.width or self.app.size.width)


class Jobs:
    job_run = None              # the TryRun now running in this window
    job_stopping = None         # the TryRun whose stop has been requested from the keyboard
    panel_job = None            # the job whose panel is shown
    plan_wait = None            # the plan card waiting for Enter / e / Esc: {text, tasks, answer, agent}
    job_card = None             # (kind, task id) of the card waiting for the owner
    plan_asked_at = 0.0         # when the last plan was asked for
    closing_jobs = frozenset() # XframeApp provides a per-window set

    # -- start ---------------------------------------------------------------------------
    def start_jobs(self):
        """At start: the store (a try left running by an xframe that is gone is cut off now),
        then this folder's open job: its panel and the card that waits, if any."""
        self.jobs = open_store(self.ws.db)
        self.home_job_id = None                 # the fallback when no active job is selected
        self.queued_retries = {}
        self.open_job_here()
        self.token_stops_shown = set()
        self.worker_limit_notes_shown = set()
        self.refresh_job_facts()               # recovery can change what the welcome should say

        def update(heard):
            self.refresh_panel()
            if any(event["kind"].startswith(("task.", "job.")) for event in heard):
                self.refresh_job_facts()

        self.jobs.listen(update)
        self.run_worker(self.jobs_at_start(), group="jobs-start")

    async def jobs_at_start(self):
        job = self.open_job_here()
        if job is None:
            return
        if self.jobs.close_requested(job["id"]):
            await self.close_job_now(job["id"])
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
        elif self.job_team(job) and self.all_accepted(job):
            await self.job_end(job, at_start=True)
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
        if self.home_job_id is None:
            job = self.jobs.active_job_in(self.ws.path)
            if job is not None:
                self.home_job_id = job["id"]
            return job
        job = self.jobs.job(self.home_job_id)
        return job if job is not None and job["state"] == "active" else None

    def last_stop(self, task_id):
        """The payload of the task's last failed / cut-off event ({why, needs, ...})."""
        row = self.ws.db.execute("SELECT payload FROM job_events WHERE task_id=? AND kind IN "
                                 "('task.failed', 'task.interrupted') ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def last_why(self, task_id):
        return self.last_stop(task_id).get("why", "")

    def token_stop(self, task, attempt=None):
        if attempt is None:
            attempt = self.jobs.newest_attempt(task["id"])
        if attempt is not None and attempt["outcome"] == "interrupted":
            return self.jobs.worker_limit_hit(task["job_id"], attempt["id"])
        return None

    def worker_limit_words(self, task, attempt):
        notice = self.jobs.worker_limit_notice(task["job_id"], attempt["id"])
        if notice is None:
            return ""
        cap, total = notice["cap"], notice["total"]
        if notice["blocked"]:
            opening = "This job is over" if total > cap else "This job has reached"
            words = f"{opening} its worker token limit: {total:,} used · limit {cap:,}. "
        else:
            words = f"Xframe asked the worker to stop at the previous limit of {cap:,} tokens. "
        if notice["finished_after_stop"]:
            words += "The try finished after xframe asked it to stop. "
            extra = notice["after_stop"]
            if extra:
                words += f"It reported {extra:,} more tokens after the stop request. "
        if notice["blocked"]:
            words += ("The next task waits until you turn off the limit because some token use is unknown."
                      if notice.get("unknown") else "The next task waits until you raise the limit or turn it off.")
        return words.rstrip()

    def try_label(self, task, attempt=None, *, allowance=False):
        if attempt is None:
            latest = self.jobs.newest_attempt(task["id"])
            number = latest["number"] + 1 if latest is not None else 1
        else:
            number = attempt["number"]
        continued = self.jobs.prior_token_stops(task["id"], number) if number > 1 else 0
        if continued:
            label = f"try {number}"
            if attempt is not None:
                label += f" · continued {continued} time{'s' if continued != 1 else ''} after a token stop"
            return label
        return f"try {number}" + (f" of {task['max_tries']}" if allowance else "")

    def attempt_outcome(self, task, attempt):
        return "stopped at token limit" if self.token_stop(task, attempt) else attempt["outcome"]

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
            if self.job_stopping is not None and task["id"] == self.job_stopping.task_id:
                return "◐", WARN, STOPPING, WARN
            attempt = self.jobs.newest_attempt(task["id"])
            seconds = int(time.time() - attempt["started"]) if attempt else 0
            return "◐", WARN, f"working {seconds // 60}m {seconds % 60:02d}s", WARN
        if state == "awaiting_review":
            attempt = self.jobs.newest_attempt(task["id"])
            if attempt is not None and attempt["id"] in self.advice_pending:     # a team try: not his turn yet
                if self.advice_stopping(attempt["id"]):
                    return "◐", WARN, STOPPING, WARN
                return "◐", WARN, ("waiting for the supervisor" if task["job_id"] in self.supervisor_waits
                                   else "the supervisor looks at it"), WARN
            return "◆", BOLD, "waits for you", BOLD
        if state == "completed":
            by = self.jobs.accepted_by(task["id"])
            return "✓", ACCENT, "accepted by the supervisor" if by == "supervisor" else "accepted by you", ACCENT
        if state == "interrupted":
            hit = self.token_stop(task)
            if hit:
                return "!", WARN, f"stopped at token limit · {hit['total']:,} tokens", WARN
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
        if task["id"] in self.queued_retries:
            why = schedule.worker_wait(self.ws.db, task["job_id"])
            return "·", DIMMER, f"retry waits: {why}" if why else "retry queued", DIMMER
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
            who = self.task_worker(task) if team else agents.name(task["agent"])
            room = max(4, width - 9 - len(str(index + 1)) - cell_len(words))
            name_width = min(32 if team else 14, max(2, room // 2), max(cell_len(who) + 2, room - text_width))
            title_width = max(2, min(text_width, room - name_width))
            out.append(cell_pad(one_line(task["description"]), title_width - 1, "…") + " ")
            out.append(cell_pad(who, name_width - 1, "…") + " ", style=agent_style(task["agent"]))
            out.append(words, style=words_style)
            used = self.jobs.tries_used(task["id"])
            if used > 1:
                out.append(f"   {self.try_label(task, self.jobs.newest_attempt(task['id']), allowance=True)}",
                           style=DIMMER)
            if team:
                back = sum(r["decision"] == "reject" for r in self.jobs.reviews(task["id"]))
                if back:
                    out.append(f"   sent back {back}×", style=DIMMER)
                attempt = self.jobs.newest_attempt(task["id"]) if task["state"] == "completed" else None
                red = self.try_verdict(task, attempt)[1] if attempt is not None else []
                if red:                              # accepted, but xframe saw something he should know
                    out.append(f"   xframe: {', '.join(red)}", style=ERROR)
        hidden = len(tasks) - len(shown)
        if hidden and self.size.height >= SHORT_SCREEN:
            out.append(f"\n   … {hidden} more", style=DIMMER)
        reasons = self.jobs.blocked_reasons(job["id"]) if team else []
        if reasons:
            counts = {why: reasons.count(why) for why in reasons}
            why = (reasons[0] if len(counts) == 1 else
                   ", ".join(f"{why} ({n})" for why, n in counts.items()))
            out.append(f"\n   ▪ xframe blocked {len(reasons)} accept{'s' if len(reasons) != 1 else ''}: {why} "
                       f"→ back to the worker", style=ERROR)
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
        self.plan_asked_at = time.time()
        if team:                                  # what the folder was before the supervisor looked at it
            from controller.run import snapshot
            outgoing.plan["before"] = await asyncio.to_thread(snapshot, folder)          # his own /tasks line's keys do not count as busy
        self.plan_wait = None
        await self.route(outgoing)

    async def plan_answered(self, pane, plan, clean_end):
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
            await self.add(reply, mutable=True)
            await reply.finish(redact.terminal(answer) or "(no answer)")
            self.transcript.archive(reply, item_row(reply))
            return
        self.plan_wait = {"text": plan["text"], "tasks": tasks, "answer": answer, "agent": pane.agent,
                          "conversation": pane.ws.thread.id,
                          "team": dict(team["team"], session=pane.ws.session,
                                       conversation=pane.ws.thread.id) if team else None,
                          "workers": team["workers"] if team else None}
        if team:
            self.plan_wait.update(await self.plan_looked(pane, plan))
            wait = self.plan_wait

            async def card():
                await self.show_plan_card()
                self.open_plan_chooser()
            await self.tell(pane.key, card, self.plan_ready_line, since=self.plan_asked_at,
                            still=lambda: self.plan_wait is wait and not self.still_last(("plan", "card"))
                            and not (self.chooser.is_open and self.chooser.picker.kind == "job-plan"))
            return
        if self.owner_busy(since=self.plan_asked_at):         # he went on with something else meanwhile
            await self.plan_ready_line()                       # one line; the card only when he opens it
        else:
            await self.show_plan_card()
            self.open_plan_chooser()

    async def plan_ready_line(self):
        """● Supervisor   Plan ready: 3 tasks. / Alt+T: see the plan and start it."""
        wait = self.plan_wait
        who = "Supervisor" if wait.get("team") else agents.name(wait["agent"])
        count = len(wait["tasks"])
        said = Text()
        said.append(f"● {who}   ", style=agent_style(wait["agent"]))
        said.append("Plan ready: one task. One agent is enough." if wait.get("team") and count == 1 else
                    f"Plan ready: {count} task{'s' if count != 1 else ''}.")
        unchecked = sum(1 for t in wait["tasks"] if not t["check"])
        if wait.get("team") and unchecked:       # xframe will not test those tasks
            said.append(" It has no check." if count == 1 else f" {unchecked} without a check.", style=WARN)
        hint = Line("", Text("Alt+T: see the plan and start it", style=DIM), tight=True)
        line = Line("", said)
        await self.add(line, mutable=True)
        await self.add(hint, mutable=True)
        self.remember_waits(("plan", "line"), [line, hint])

    async def show_plan_card(self):
        line = card_line(self.plan_card())
        await self.add(line, mutable=True)
        self.remember_waits(("plan", "card"), [line])

    async def open_waiting(self):
        """/tasks or alt+t: the plan that waits, else the card that waits, else the jobs. The plan
        card is added right above its menu, unless it is still the last thing in the chat."""
        if self.plan_wait is not None:
            if not self.still_last(("plan", "card")):
                await self.show_plan_card()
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
        if checks:                               # the keys are on the menu's rows under the card
            card.append(f"\n  Starting it also allows the {checks} check command{'s' if checks != 1 else ''}.", style=DIM)
        return card

    def open_plan_chooser(self):
        team = bool(self.plan_wait and self.plan_wait.get("team"))
        if self.plan_wait and self.plan_wait.get("extend_job"):
            self.open_chooser(Picker("job-plan", "additional tasks and checks", [
                Choice("start", [("approve additions and start", PLAIN), ("enter", DIMMER)]),
                Choice("drop", [("drop additions", PLAIN), ("d", DIMMER)])], keys={"d": "drop"}))
            return
        rows = [Choice("start", [("start", PLAIN), ("enter", DIMMER), ("creates the job; the first task starts", DIM)]),
                Choice("edit", [("edit", PLAIN), ("e", DIMMER), ("say in one line what to change", DIM)])]
        if team:
            rows.append(Choice("worker", [("change a worker", PLAIN), ("w", DIMMER), ("pick another worker for a task",
                                                                                     DIM)]))
        rows.append(Choice("drop", [("drop", PLAIN), ("d", DIMMER), ("the plan is thrown away; nothing is created", DIM)]))
        # Esc only closes the menu: the plan keeps waiting (alt+t or /tasks opens it again).
        self.open_chooser(Picker("job-plan", "the supervisor made this list" if team else "the agent made this list",
                                 rows, keys={"e": "edit", "d": "drop", **({"w": "worker"} if team else {})}))

    # -- running tries ----------------------------------------------------------------------
    async def job_next(self, job_id):
        """After an approval or an accept: the scheduler starts the next task, if one may start.
        The approved list is the authorisation; nothing else starts by itself."""
        if job_id in self.closing_jobs or self.jobs.close_requested(job_id):
            return
        job = self.jobs.job(job_id)
        self.refresh_panel()
        if self.job_team(job) and self.all_accepted(job):
            await self.job_end(job)                  # one message for the whole job; it waits for him
            return
        self.job_lines_update()
        if job["state"] == "done":
            tasks = self.jobs.tasks(job_id)
            accepted = sum(t["state"] == "completed" for t in tasks)
            cancelled = sum(t["state"] == "cancelled" for t in tasks)
            if cancelled:
                line = Text(f"Job closed · {accepted} of {len(tasks)} accepted · {cancelled} cancelled.", style=BOLD)
            elif self.job_team(job):
                line = Text("✓ job done · accepted by you.", style=ACCENT + BOLD)
            else:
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

    def poll_queued_retries(self):
        if self.leaving or self.job_run is not None:
            return
        for task_id in list(self.queued_retries):
            task = self.jobs.task(task_id)
            if task["state"] != "ready" or not self.job_can_work(task["job_id"]):
                self.queued_retries.pop(task_id)
            elif schedule.next_task(self.ws.db, task["job_id"], task_id=task_id) is not None:
                # A review can still be re-checking this folder after the owner sent the retry.
                try:
                    hold_folder_lock(path_from_key(self.jobs.job(task["job_id"])["workspace"])).close()
                except AlreadyRunning:
                    continue
                except Refused:
                    pass                      # the runner reports a folder lock error in the chat
                self.run_worker(self.run_job_task(task_id), group="job-try")
                return

    async def retry_started(self, task, runner):
        if runner.attempt_id is None or task["id"] not in self.queued_retries:
            return
        receipt = self.queued_retries.pop(task["id"])
        if receipt is None:
            return
        hit, label = receipt
        if hit:
            await self.note("Continuing the same session. The token stop left your tries available.")
        else:
            await self.note(f"Started again by you ({label}. The earlier try is kept.)")

    async def try_refused(self, task_id, exc):
        if isinstance(exc, AlreadyRunning) and task_id in self.queued_retries:
            return                   # a different window took the slot before the try started
        self.queued_retries.pop(task_id, None)
        await self.add(error_line(self.glyphs, str(exc)))

    async def run_job_task(self, task_id):
        if self.job_run is not None:
            return
        store, g = self.jobs, self.glyphs
        task = store.task(task_id)
        job_id = task["job_id"]
        if self.job_team(store.job(job_id)):
            await self.run_quiet_task(task_id)     # a team job: one line per try, the chat stays quiet
            return
        agent, name = task["agent"], agents.name(task["agent"])
        runner = TryRun(store, task_id)
        self.job_run = runner
        header = Text()
        header.append("● ", style=agent_style(agent))
        header.append(name, style=agent_style(agent))
        header.append(f" · task {self.position(task)} · {self.try_label(task)}", style=DIM)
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
                if task_id in self.queued_retries:
                    await self.retry_started(task, runner)
                if isinstance(event, events.TextDelta):
                    if reply is None or not reply.streaming:
                        reply = ReplyText(streaming=True)
                        block.insert_row(reply.row)
                    await reply.write(event.text)
                elif isinstance(event, events.Text):
                    if reply is not None and reply.streaming and event.text.startswith(reply.source[:40]):
                        await reply.finish(drawn(event.text), block=block)
                    else:
                        if reply is not None and reply.streaming:
                            await reply.finish(drawn(reply.source), block=block)
                        reply = ReplyText(source=drawn(event.text))
                        block.insert_row(reply.row)
                elif isinstance(event, events.Tool):
                    if reply is not None and reply.streaming:
                        await reply.finish(drawn(reply.source), block=block)
                    row = rows.get(event.id)
                    if row is None:
                        row = rows[event.id] = ToolState(event, g)
                        block.insert_row(row.row)
                    row.apply(event)
                    block.refresh(layout=True)
                elif isinstance(event, events.Error):
                    await block.add_item(agent_error(g, event.text, event.detail, agent))
                elif isinstance(event, events.Notice):
                    await block.add_item(warn_line(g, event.text) if event.level == "warn" else info_line(g, event.text))
                elif isinstance(event, events.Model):
                    model = one_line(event.name, 60)
                elif isinstance(event, events.Done):
                    done = event
                elif isinstance(event, events.Exit):
                    if reply is not None and reply.streaming:
                        await reply.finish(drawn(reply.source), block=block)
                    for row in rows.values():
                        row.seal()
                    from ui.app import turn_end
                    line = turn_end(g, name, event.seconds, event.tools, event.interrupted, done, agent=agent,
                                    model=model, failed=event.code not in (0, None))
                    if line is not None:
                        await block.add_item(line)
                self.transcript.call_after_refresh(self.transcript.follow)
                self.refresh_status()
        except Refused as exc:
            await self.try_refused(task_id, exc)
        except Exception as exc:          # keep the app alive; the try is ended by the runner
            self.queued_retries.pop(task_id, None)
            if not self.leaving:
                await self.add(error_line(g, f"The try failed inside XFRAME: {exc.__class__.__name__}",
                                          one_line(exc, 300)))
        finally:
            await stream.aclose()          # a cancelled worker (leaving) still ends the try
            self.job_run = None
            self.job_stopping = None
        if self.leaving or store.close_requested(job_id) or store.job(job_id)["state"] == "cancelled":
            return
        if block.is_attached:
            if block.rows.entries:
                self.transcript.archive(block, block.archive_row())
            else:
                await self.transcript.discard(block)
        self.refresh_panel()
        if runner.outcome is not None:
            await self.show_card(task_id, by_itself=True)   # its choices never open by themselves

    async def run_quiet_task(self, task_id):
        """A team job's try: nothing of it in the chat but the job's ONE line, updated where it is
        ("◐ team job · task 2 of 3 · try 1 · Claude Code · sonnet working 0m 12s"). The worker's
        words are in details; what happened to each task is in the panel."""
        store, g = self.jobs, self.glyphs
        task = store.task(task_id)
        job_id = task["job_id"]
        runner = TryRun(store, task_id)
        self.job_run = runner
        self.try_steps = {}                       # the try's tool steps (ui/team.py try_step)
        await self.job_line(job_id)
        stream = runner.events()
        try:
            async for event in stream:
                if task_id in self.queued_retries:
                    await self.retry_started(task, runner)
                if isinstance(event, events.Tool):
                    self.try_step(event)
                if isinstance(event, events.Notice) and "leftover program" in event.text:
                    self.job_closed.setdefault(job_id, []).append(event.text)    # on the job's line
                if not isinstance(event, (events.TextDelta, events.Text)):
                    self.job_lines_update()          # its try, its state, its seconds
                self.refresh_status()
        except Refused as exc:
            await self.try_refused(task_id, exc)
        except Exception as exc:          # keep the app alive; the try is ended by the runner
            self.queued_retries.pop(task_id, None)
            if not self.leaving:
                await self.add(error_line(g, f"The try failed inside XFRAME: {exc.__class__.__name__}",
                                          one_line(exc, 300)))
        finally:
            await stream.aclose()
            self.job_run = None
            self.job_stopping = None
            self.try_steps = {}
        if self.leaving or store.close_requested(job_id) or store.job(job_id)["state"] == "cancelled":
            return
        self.refresh_panel()
        self.job_lines_update()                   # "stopped" (or what comes next), no step, no clock
        self.refresh_status()                     # its "esc stop the task" hint goes
        if runner.outcome is not None:
            await self.show_card(task_id, by_itself=True)

    def job_stop_now(self, show_stopping=False):
        """Leaving or Esc: stop the running try the way a turn is stopped. Returns its turn."""
        run = self.job_run
        if run is None:
            return None
        turn = run.ws.turn if run.ws is not None else None
        run.stop()
        if show_stopping:
            self.job_stopping = run
            self.refresh_panel()
            self.job_lines_update()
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

    def with_someone_else(self, key, since=0.0):
        """He is with someone else: busy (owner_busy), another entry selected than `key` (the
        supervisor's), or an agent's own window open. Then a team message waits for its turn."""
        return self.owner_busy(since) or self.current != key or bool(self.windows)

    async def tell(self, key, full, short, since=0.0, still=lambda: True):
        """The one place a team message (a plan, the job's end, "one thing needs you") is said.
        He is not with someone else: full() now. He is: short() (one line + "Alt+T: see it"), but
        only after his chat reply that streams has ended, and only if it is still needed then."""
        if not self.with_someone_else(key, since):
            await full()
            return

        async def later():
            while any(p.replying and not p.job_turn for p in self.panes.values()) and not self.leaving:
                await asyncio.sleep(0.2)               # never inside his exchange with the other model
            if not self.leaving and still():
                await short()
        self.run_worker(later(), group="tell")

    def remember_waits(self, key, widgets):
        previous = getattr(self, "waits", None)
        if previous is not None:
            for widget in previous[1]:
                if widget not in widgets and widget.parent is self.transcript:
                    self.transcript.archive(widget, item_row(widget))
        self.waits = (key, widgets)

    def still_last(self, key):
        """What was said for `key` (its lines) is still what the chat shows last: its menu opens
        right under it with no second copy. Anything shown below it (a reply, a running one too)
        means it is said again."""
        waits = getattr(self, "waits", None)
        if waits is None or waits[0] != key or not all(w.is_attached for w in waits[1]):
            return False
        return self.transcript.last_visible_widget() is waits[1][-1]

    def keep_waiting_last(self):
        """While a plan's or a task's menu is open, nothing comes between it and what it is about:
        a reply that finishes (and moves to the bottom) or a new turn puts those lines back last."""
        if not self.chooser.is_open:
            return
        kind = self.chooser.picker.kind
        waits = getattr(self, "waits", None)
        if waits is None or not (kind == "job-plan" and waits[0] == ("plan", "card") or
                                 kind in ("job-review", "job-stopped") and self.job_card is not None
                                 and waits[0] == ("task", self.job_card[1]) or
                                 kind == "job-end" and self.job_card is not None
                                 and waits[0] == ("end", self.job_card[1])):
            return
        transcript = self.transcript
        if not all(w.is_attached and w.parent is transcript for w in waits[1]):
            return
        if transcript.last_visible_widget() is waits[1][-1]:
            return
        for widget in waits[1]:
            transcript.move_to_end(transcript.rows.mounted[widget])
        transcript.call_after_refresh(lambda: (transcript.scroll_end(animate=False), transcript.follow(True)))

    async def show_card(self, task_id, by_itself=False):
        """A task's try ended (by_itself) or he asked for it (/tasks, alt+t, the job's list). It is
        said in the chat: a normal job gets one xframe line; a team job gets the supervisor's short
        report (and xframe's red line when the facts disagree). Its menu never opens by itself; when
        he asks, it opens."""
        task = self.jobs.task(task_id)
        if not by_itself:
            self.panel_job = task["job_id"]
            self.refresh_panel()
        attempt = self.jobs.newest_attempt(task_id)
        key = ("task", task_id)
        if not by_itself and self.still_last(key):
            await self.open_task_menu(task)
            return
        if attempt is not None and not self.token_stop(task, attempt) and attempt["id"] not in self.worker_limit_notes_shown:
            words = self.worker_limit_words(task, attempt)
            if words:
                self.worker_limit_notes_shown.add(attempt["id"])
                await self.note(words)
        if task["state"] == "awaiting_review":
            team = self.job_team(self.jobs.job(task["job_id"]))
            advice = self.advice_of(attempt) if team else None
            if team and by_itself and advice and "asking" not in advice:
                await self.act_on_advice(task, attempt)    # (again, after a restart) it decides, xframe limits
                return
            elif team and advice is None and by_itself:
                self.advice_pending[attempt["id"]] = True   # the advice is on its way: the job's line says it
                self.job_lines_update()
                self.refresh_panel()
                await self.ask_advice(task, attempt)
            elif team and not by_itself and task_id in self.owner_needs:
                await self.show_needs(task)                # "one thing needs you" in full, above its menu
            else:
                await self.say_ended(task, attempt, team=bool(team))
        elif task["state"] in ("interrupted", "failed"):
            hit = self.token_stop(task, attempt)
            if hit:
                if attempt["id"] in self.token_stops_shown:
                    if not by_itself:
                        await self.open_task_menu(task)
                    return
                self.token_stops_shown.add(attempt["id"])
            card = card_line(self.stopped_card(task, hit))
            await self.add(card, mutable=True)
            widgets = [card]
            if not hit:
                hint = Line("", Text("Alt+T: start it again or close this job", style=DIM), tight=True)
                await self.add(hint, mutable=True)
                widgets.append(hint)
            self.remember_waits(key, widgets)
        else:
            return
        if not by_itself:
            await self.open_task_menu(task)

    async def open_task_menu(self, task):
        if task["state"] == "awaiting_review":
            await self.open_review_chooser(task)
        elif task["state"] in ("interrupted", "failed"):
            self.open_stopped_chooser(task)

    def try_verdict(self, task, attempt, current=...):
        """xframe's own facts about a try (never the worker's words): (check, red). check is
        "passed", "failed", "none" or "not approved"; red names what else is wrong."""
        claim, check, not_run, files, more = self.try_facts(attempt)
        if check is None:
            state = "not approved" if not_run else "none"
        elif evidence_integrity(check) != "matches":
            state = "unverified"
        else:
            state = "passed" if check["summary"].partition("\n")[0] == "exit 0" else "failed"
        if state in ("passed", "failed") and task["state"] == "awaiting_review":
            freshness, _ = self.jobs.check_freshness(attempt, check, current)
            if freshness == "stale":
                state = freshness
            elif freshness == "unverified" and state == "passed":
                state = "unknown workspace"
        red = []
        if self.job_team(self.jobs.job(task["job_id"])):
            report, mismatch, tampered, _ = self.team_facts(task, attempt)
            if mismatch:
                red.append("the worker said it passed" if report["all_passed"] == "yes" else "the worker said it failed")
            if tampered:
                state = "tampered"
            red += [f"{'changed a test' if is_test_file(item['file']) else 'locked check file changed'}: "
                    f"{one_line(item['file'])}" for item in tampered or []]
        left = [m for m in self.machines_of(attempt) if not m.get("state")]
        if left:
            kinds = sorted({m["kind"] for m in left})
            red.append(f"{len(left)} {kinds[0]}s left running" if len(left) > 1 and len(kinds) == 1
                       else f"a {' and a '.join(kinds)} left running")
        return state, sorted(red, key=len)

    def ended_line(self, task, attempt, marks=True, hint=True, current=...):
        """✅ task 1 ended · xframe's check passed · Alt+T: accept or reject (and its red facts)."""
        state, red = self.try_verdict(task, attempt, current)
        bad = state in ("failed", "tampered") or bool(red)
        mark = ("⚠ " if bad else "✅ " if state == "passed" else "◆ ") if marks else ("⚠ " if bad else "")
        line = Text(f"{mark}task {self.position(task)} ended · ")
        words = {"passed": "xframe's check passed", "failed": "xframe's check FAILED",
                 "unverified": "check record integrity unverified", "tampered": "xframe's check was tampered with",
                 "stale": "the files changed after the check",
                 "unknown workspace": "xframe could not tell whether the files changed after the check",
                 "none": "not checked (no check command)",
                 "not approved": "not checked (the check command was not approved)"}[state]
        line.append(words, style=ERROR if bad else PLAIN)
        for item in red:
            line.append(" · ")
            line.append(item, style=ERROR)
        if hint:
            line.append(" · Alt+T: accept or reject", style=DIM)
        return line

    def worker_answer(self, task, attempt, label=""):
        claim = self.jobs._row("SELECT summary FROM evidence WHERE attempt_id=? AND kind='claim' "
                               "AND source='agent_said' ORDER BY id DESC LIMIT 1",
                               (attempt["id"],)) if attempt is not None else None
        claim = claim["summary"] if claim is not None else ""
        answer = hide_report(claim)
        line = Text(f"Worker · {self.task_worker(task)}{label}\n", style=BOLD)
        line.append(answer or "No final message was recorded.", style=PLAIN if answer else DIM)
        return Line("", line).add_class("worker-answer")

    async def put_task_review(self, task, attempt, widgets, after=None):
        """Show the worker's saved answer before the review decision and controls."""
        widgets = [self.worker_answer(task, attempt), *widgets]
        await self.put(widgets, after)
        self.remember_waits(("task", task["id"]), widgets)

    async def say_ended(self, task, attempt, team=False, after=None):
        """A normal job (or a team job without the supervisor's words): one xframe line."""
        current = await self.review_workspace(attempt)
        if team:                                         # the supervisor did not answer: xframe says it
            widgets = [Line("", self.ended_line(task, attempt, marks=False, hint=False, current=current)),
                       Line("", Text("Alt+T: accept or reject", style=DIM), tight=True)]
        else:
            widgets = [Line("", self.ended_line(task, attempt, current=current))]
        await self.put_task_review(task, attempt, widgets, after)

    async def put(self, widgets, after=None):
        """Add widgets to the chat, at the end or in place of `after` (which goes)."""
        if after is None or not after.is_attached:
            for widget in widgets:
                await self.add(widget, mutable=True)
            return
        await self.transcript.mount_all(widgets, after=after)
        if self.last_item is after:
            self.last_item = widgets[-1]
        await after.remove()
        self.transcript.call_after_refresh(self.transcript.follow)   # a longer reply stays in view

    def try_facts(self, attempt):
        rows = self.jobs.evidence(attempt["id"])
        claim = next((r["summary"] for r in rows if r["kind"] == "claim"), "")
        check = self.jobs.newest_check(attempt["id"])
        not_run = any(r["kind"] == "note" and "was not run" in r["summary"] for r in rows)
        files = [r["location"] for r in rows if r["kind"] == "file"]
        more = next((r["summary"] for r in rows if r["kind"] == "note" and "more changed files" in r["summary"]), "")
        return claim, check, not_run, files, more

    def review_again(self, task_id):
        """The card's choices again, when its task still waits for you."""
        task = self.jobs.task(task_id)
        if task is not None and task["state"] == "awaiting_review":
            self.run_worker(self.open_review_chooser(task))

    async def review_workspace(self, attempt):
        check = self.jobs.newest_check(attempt["id"])
        if check and check["checked_workspace"]:
            return await self.jobs.look_at_workspace(attempt["workspace"])
        return None

    async def open_review_chooser(self, task):
        """accept (anyway) · reject: tell … what to fix · details (check it yourself) · the rest."""
        used, most = self.jobs.tries_used(task["id"]), task["max_tries"]
        attempt = self.jobs.newest_attempt(task["id"])
        team = self.job_team(self.jobs.job(task["job_id"]))
        current = await self.review_workspace(attempt)
        if self.jobs.task(task["id"])["state"] != "awaiting_review" or (
                self.jobs.newest_attempt(task["id"])["id"] != attempt["id"]):
            return
        state, red = self.try_verdict(task, attempt, current)
        advice = (self.advice_of(attempt) or {}) if team else {}
        anyway = (state in ("failed", "unknown workspace") or bool(red) or advice.get("verdict") == "reject"
                  or (team and self.jobs.supervisor_gate(task, attempt, recorded=True)[0] != "passed"))
        check = self.jobs.newest_check(attempt["id"])
        recheck = state == "stale" or (check and check["recheck"] and state != "passed")
        who = "the supervisor" if team else "it"
        reject = ([(f"reject: tell {who} what to fix", PLAIN), ("r", DIMMER), (self.try_label(task, allowance=True), DIM)]
                  if used < most else [("reject: no tries left, it is marked failed", PLAIN), ("r", DIMMER), ("", DIM)])
        rows = [Choice(("accept", task["id"], attempt["id"]),
                       [("accept anyway" if anyway and not recheck else "accept", PLAIN),
                        ("a", DIMMER), ("the re-check must pass" if recheck else "", DIM)]),
                Choice(("reject", task["id"], attempt["id"]), reject),
                Choice(("view", task["id"], attempt["id"]), [("details (check it yourself)", PLAIN), ("v", DIMMER),
                                                             ("", DIM)])]
        rows += self.machine_choices(task, attempt)
        for earlier in self.jobs.attempts(task["id"])[:-1]:
            rows.append(Choice(("view", task["id"], earlier["id"]),
                               [(f"details of try {earlier['number']}", PLAIN),
                                (self.attempt_outcome(task, earlier), DIMMER), ("", DIM)]))
        rows.append(Choice(("door",), [("all jobs", DIM), ("/tasks list", DIMMER), ("", DIM)]))
        self.job_card = ("review", task["id"])
        warning = {"stale": " · the files changed after the check",
                   "unknown workspace": " · xframe could not tell whether the files changed after the check"}
        title = f"task {self.position(task)}: your call · {self.try_label(task, attempt)}{warning.get(state, '')}"
        self.open_chooser(Picker("job-review", title, rows,
                                 keys={"a": rows[0].value, "r": rows[1].value, "v": rows[2].value},
                                 on_escape=("leave",)))

    def stopped_card(self, task, hit=None):
        name = agents.name(task["agent"])
        attempt = self.jobs.newest_attempt(task["id"])
        card = Text()
        if hit:
            title_lines(card, f"! task {self.position(task)} stopped at the worker token limit · ",
                        task["description"], self.size.width)
            card.append("\n   " + self.try_label(task, attempt), style=DIM)
            saved = attempt["tokens"]
            card.append(f"\n   {hit['total']:,} tokens reported at the stop (limit {hit['cap']:,}).")
            if saved is not None:
                card.append(f" This try recorded {saved:,} tokens.")
            words = self.worker_limit_words(task, attempt)
            if words:
                card.append("\n   " + words, style=WARN)
            card.append("\n   Raise the limit or set it to 0 in /team, then press Alt+T to continue the same session.")
        elif task["state"] == "interrupted":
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
        task = store.task(task_id)
        if task["state"] == "awaiting_review":
            await self.open_review_chooser(task)
        elif task["state"] in ("interrupted", "failed"):
            self.open_stopped_chooser(task)

    def open_stopped_chooser(self, task):
        """Start again (s), view details (v), leave (l or Esc), or close the job (c)."""
        used, most = self.jobs.tries_used(task["id"]), task["max_tries"]
        rows, keys = [], {}
        attempt = self.jobs.newest_attempt(task["id"])
        hit = self.token_stop(task, attempt) if task["state"] == "interrupted" else None
        if used < most:
            rows.append(Choice(("again", task["id"]), [("continue in the same session" if hit else "start it again",
                                                        PLAIN), ("s", DIMMER),
                                                         (self.try_label(task, allowance=True), DIM)]))
            keys["s"] = rows[-1].value
        if hit:
            rows.append(Choice(("limit", task["job_id"]), [("worker token limit", PLAIN)]))
        if attempt is not None:
            rows.append(Choice(("view", task["id"], attempt["id"]), [("details", PLAIN), ("v", DIMMER), ("", DIM)]))
            keys["v"] = rows[-1].value
            rows += self.machine_choices(task, attempt)
        rows.append(Choice(("leave", task["id"]), [("leave the card", PLAIN), ("l", DIMMER)]))
        keys["l"] = rows[-1].value
        rows.append(Choice(("close", task["id"]), [("close this job: it will not ask again", PLAIN), ("c", DIMMER),
                                                    ("nothing is deleted", DIM)]))
        keys["c"] = rows[-1].value
        self.job_card = ("stopped", task["id"])
        self.open_chooser(Picker("job-stopped", f"task {self.position(task)}: your call", rows, keys=keys))

    def poll_job_stops(self):
        """A close requested in a second window also reaches the window doing the work."""
        active = set(self.supervisor_turns)
        if self.job_run is not None:
            active.add(self.jobs.task(self.job_run.task_id)["job_id"])
        for attempt_id in self.jobs.check_processes:
            active.add(self.jobs.task(self.jobs.attempt(attempt_id)["task_id"])["job_id"])
        for job_id in active - self.closing_jobs:
            if self.jobs.close_requested(job_id) and self.jobs.job(job_id)["state"] == "active":
                self.run_worker(self.close_job_now(job_id), group=f"close-job-{job_id}", exclusive=True)

    async def close_job_now(self, job_id):
        """Stop this job's work before saving and showing it as closed."""
        if job_id in self.closing_jobs:
            return
        if not self.jobs.request_close(job_id):
            return
        self.closing_jobs.add(job_id)
        run = self.job_run
        if run is not None and self.jobs.task(run.task_id)["job_id"] != job_id:
            run = None
        deadline = time.monotonic() + GRACE
        workspaces = list(self.supervisor_turns.get(job_id, ()))
        local = run is not None or bool(workspaces)
        try:
            if run is not None:
                self.job_stop_now(show_stopping=True)
            for ws in workspaces:
                ws.interrupt()
            for attempt_id, process in self.jobs.check_processes.items():
                attempt = self.jobs.attempt(attempt_id)
                if self.jobs.task(attempt["task_id"])["job_id"] == job_id:
                    local = True
                    kill_check(process.pid)
            while self.jobs.job(job_id)["state"] in ("draft", "active"):
                try:
                    activity = hold_job_activity(self.jobs.db, job_id, exclusive=True)
                except BlockingIOError:
                    activity = None
                if activity is not None:
                    with activity:
                        if any(t["state"] == "running" for t in self.jobs.tasks(job_id)):
                            recover(self.jobs)    # the other window may have died while stopping
                        if self.jobs.job(job_id)["state"] != "cancelled":
                            self.jobs.close_job(job_id, by=BY)
                    break
                if local and time.monotonic() >= deadline:
                    workspaces = list(self.supervisor_turns.get(job_id, ()))
                    if run is not None and run.ws is not None and self.job_run is run:
                        workspaces.append(run.ws)
                    for ws in workspaces:
                        process = getattr(ws.turn, "process", None)
                        if process is not None and process.returncode is None:
                            events.kill_group(process.pid, signal.SIGKILL)
                    self.jobs.close_job(job_id, by=BY, stopped_attempt=run.attempt_id if run is not None else None)
                    break
                if time.monotonic() >= deadline + GRACE:
                    await self.note(f"Job #{job_id} is still stopping in another window.")
                    return
                await asyncio.sleep(0.025)
            job = self.jobs.job(job_id)
        finally:
            self.closing_jobs.discard(job_id)
        if job["state"] != "cancelled":
            return
        self.job_card = None
        if self.plan_wait and self.plan_wait.get("extend_job") == job_id:
            self.plan_wait = None
        if self.panel_job == job_id:
            self.panel_job = None
            self.refresh_panel()
        await self.add(Line("", Text("Job closed by you. Nothing was deleted. It will not ask again.", style=DIM)))
        self.job_lines_update()                   # "● team job · … · closed by you"
        await self.close_supervisor(job)

    async def view_work(self, task_id, attempt_id):
        task, attempt = self.jobs.task(task_id), self.jobs.attempt(attempt_id)
        name = agents.name(task["agent"])
        claim, check, not_run, files, more = self.try_facts(attempt)
        out = Text()
        title_lines(out, f"task {self.position(task)} · {self.try_label(task, attempt)} · ", task["description"],
                    self.size.width)
        hit = self.token_stop(task, attempt)
        if hit:
            saved = attempt["tokens"]
            count = f" · {saved:,} tokens in this try" if saved is not None else ""
            out.append(f"\n   Stopped at the worker token limit{count}.", style=WARN)
        words = self.worker_limit_words(task, attempt)
        if words:
            out.append("\n   " + words, style=WARN)
        notes = [e["summary"] for e in self.jobs.evidence(attempt["id"]) if e["kind"] == "note"]
        missing = self.jobs.changed_files_status(attempt, notes)
        if missing:
            out.append("\n\n" + missing, style=DIM)
        else:
            out.append("\n\nfiles changed", style=BOLD)
            out.append(" (xframe saw them change while it ran; it cannot say who changed them)", style=DIM)
        for path in files or ([] if missing else ["none"]):
            out.append(f"\n   {path}")
        if any("git listed what changed" in n for n in notes):
            out.append("\n   Changes deep inside folders git does not track can be missed (the folder has too many "
                       "files to look at each, so git listed the changes).", style=DIM)
        if any("Hidden folders at the top of your home folder" in n for n in notes):
            out.append("\n   Hidden folders at the top of your home folder (.codex, .semgrep, ...) are left out: they "
                       "are other programs' own folders.", style=DIM)
        if more:
            out.append(f"\n   {more}", style=DIMMER)
        self.disk_lines(out, attempt)
        machines_left = self.machines_of(attempt)
        if machines_left:
            out.append("\n\nleft running", style=BOLD)
            out.append(" (containers and VMs that were not running before this try)", style=DIM)
            for item in machines_left:
                out.append(f"\n   {item['kind']} {item['name']} ({item['tool']})" +
                           (f": {item['state']}" if item.get("state") else ": still running (stop or keep it in the menu)"))
        out.append("\n\nused", style=BOLD)
        out.append(" (tokens, as the agents reported them)", style=DIM)
        team = self.job_team(self.jobs.job(task["job_id"]))
        worker = self.task_worker(task) if team else name
        count = attempt["tokens"]
        token_words = ("unknown" if count is None else f"{count:,} tokens" if hit or count < 1000
                       else f"{count // 1000}k tokens")
        out.append(f"\n   {worker}: {token_words}")
        advice = (self.advice_of(attempt) or {}) if team else {}
        if "verdict" in advice or "tokens" in advice:
            out.append("\n   supervisor: " + (f"{advice['tokens'] // 1000}k tokens" if advice.get("tokens") else "unknown"))
        out.append("\n\ncheck command, run by xframe", style=BOLD)
        if check is not None:
            out.append(f"   {check['location'] or 'command not recorded'}")
            lines = check["summary"].splitlines() or ["No recorded output"]
            integrity = evidence_integrity(check)
            kind = "re-check" if check["recheck"] else "record"
            out.append(f"\n   {lines[0]} · {kind} #{check['id']} · SHA-256 {integrity}",
                       style=ACCENT if lines[0] == "exit 0" and integrity == "matches" else WARN)
            if lines[0] == "exit 0" and integrity == "matches" and task["state"] == "awaiting_review":
                current = await self.review_workspace(attempt)
                _, reason = self.jobs.check_freshness(attempt, check, current)
                if reason:
                    out.append(f"\n   {reason}", style=WARN)
            for line in lines[1:][-12:]:
                out.append(f"\n   {one_line(line, 200)}", style=DIM)
        else:
            tampered = json.loads(attempt["tampered"] or "[]")
            check_words = ("not run: a locked check file changed" if any(item["own"] for item in tampered)
                           else "not run: not approved" if not_run else "none")
            out.append("   " + check_words, style=DIM)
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
        lines = [line for line in claim.splitlines() if line.strip()]
        for line in lines or ["nothing"]:                # all of what it said, as it said it
            out.append(f"\n   {line}", style=PLAIN if lines else DIM)
        await self.add(Line("", out))
        if task["state"] == "awaiting_review":
            await self.open_review_chooser(task)
        elif task["state"] in ("interrupted", "failed"):
            self.open_stopped_chooser(task)

    # -- the owner's choices -----------------------------------------------------------------
    async def job_picked(self, kind, value):
        store = self.jobs
        try:
            if kind == "job-end":
                await self.end_picked(value)
            elif kind in ("job-review", "job-stopped") and value[0] == "machine":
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
                    await store.accept_async(value[1], value[2], by=BY)
                    self.job_card = None
                    await self.add(Line("", Text(f"✓ task {self.position(task)} accepted by you.", style=ACCENT)))
                    await self.job_next(task["job_id"])
                elif action == "reject":
                    task = store.task(value[1])
                    advice = self.advice_of(store.attempt(value[2])) or {}
                    if store.tries_used(task["id"]) >= task["max_tries"]:
                        ask = "What is wrong? One line. No tries are left: it is marked failed. esc brings the menu back"
                    else:
                        ask = ("What is wrong? One line; the worker continues with your words in its next try. "
                               "esc brings the menu back")
                    try:
                        lock = hold_review_lock(store.db, value[2])
                    except BlockingIOError:
                        raise Refused("This try is already being reviewed.") from None
                    try:
                        store._review_target(*value[1:])
                        self.start_ask("job-reject", ask, value[1:])
                    except BaseException:
                        lock.close()
                        raise
                    self.ask.review_lock = lock
                    if advice.get("note"):                   # team mode: the supervisor's note, his to change
                        self.composer.set_value(advice["note"])
                elif action == "view":
                    await self.view_work(value[1], value[2])
                elif action == "leave":
                    await self.note("It keeps waiting for you; the panel shows it; /tasks brings the card back.")
            elif kind == "job-tries":
                await self.view_work(value[1], value[2])
            elif kind == "job-stopped" and value[0] == "view":
                await self.view_work(value[1], value[2])
            elif kind == "job-stopped" and value[0] == "limit":
                await self.job_action(value)
            elif kind == "job-stopped":
                action, task_id = value
                task = store.task(task_id)
                if action == "close":
                    await self.close_job_now(task["job_id"])
                elif action == "leave":
                    self.job_card = None
                    await self.note("It keeps waiting for you; the panel shows it; /tasks brings the card back.")
                elif action == "again":
                    hit = self.token_stop(task) if task["state"] == "interrupted" else None
                    store.again(task_id, by=BY)
                    self.job_card = None
                    self.queued_retries[task_id] = (hit, self.try_label(task, allowance=True))
                    why = schedule.worker_wait(self.ws.db, task["job_id"])
                    if why or self.job_run is not None:
                        await self.note(f"Retry waits: {why or 'this window is already running a task'}. "
                                        "It will start when a worker slot frees.")
                    self.poll_queued_retries()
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
                                       f"answers with a new list. esc brings the plan's menu back")
        else:
            self.plan_wait = None
            if wait.get("extend_job"):
                job_id = wait["extend_job"]
                self.jobs.approve_additions(job_id, wait["tasks"], wait["previous_count"], BY)
                self.job_lines.pop(job_id, None)
            else:
                try:
                    with self.jobs._tx():
                        job_id = self.jobs.create_job(wait["text"], self.ws.path, wait["tasks"],
                                                      by=BY, team=wait.get("team"), conversation=wait.get("conversation"))
                        self.jobs.approve_job(job_id, by=BY)
                except FolderOccupied as exc:
                    await self.add(Line("", Text(str(exc), style=PLAIN)))
                    return
                self.home_job_id = job_id
            checks = sum(1 for t in wait["tasks"] if t["check"])
            await self.add(Line("", Text(f"✓ You approved the list and its {checks} check command"
                                         f"{'s' if checks != 1 else ''}.", style=ACCENT)))
            self.panel_job = job_id
            await self.job_next(job_id)

    async def job_answered(self, ask, value):
        store = self.jobs
        try:
            if ask.kind == "job-end-reject":
                if not value:
                    await self.note("Nothing entered: the job still waits for you.")
                    self.open_end_menu(ask.context)
                else:
                    await self.end_rejected(ask.context, value)
            elif ask.kind == "team-new":
                if value:
                    await self.start_team(value)
                else:
                    await self.note("Nothing entered; no team job was started.")
            elif ask.kind == "team-note":
                agent, model = ask.context
                sessions.set_setting(self.ws.db, f"team.note:{agent}|{model}", one_line(value, 120))
                await self.note(f"Note for {self.worker_label(agent, model)}: {value or '(none)'}")
            elif ask.kind == "job-decision":
                job_id, previous = ask.context
                decision = memory.record_decision(store, job_id, value, supersedes=previous)
                await self.note(f"Saved decision #{decision}. Workers receive it on their next try.")
                self.open_memory(job_id)
            elif ask.kind == "job-limit":
                if not value.isascii() or not value.isdecimal() or len(value) > 19:
                    raise Refused("Enter a whole number of tokens. Use 0 to turn off the limit.")
                cap = int(value)
                store.set_worker_limit(ask.context, cap)
                words = f"Worker token limit saved at {cap:,} tokens." if cap else "Worker token limit turned off."
                if any(t["state"] == "interrupted" and self.token_stop(t) for t in store.tasks(ask.context)):
                    await self.note(f"{words} Press Alt+T to continue the stopped task.")
                else:
                    await self.note(f"{words} Use ‘start the next task’ when ready.")
            elif ask.kind == "job-new":
                if value:
                    await self.start_plan(value)
                else:
                    await self.note("Nothing entered; no job was started.")
            elif ask.kind == "job-edit":
                wait = self.plan_wait
                if not value or wait is None:
                    await self.note("Nothing changed: the plan is as it was.")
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
                position = self.position(task)
                if store.tries_used(task_id) >= task["max_tries"]:
                    await self.add(Line("", Text(f"✗ task {position} rejected. No tries left: it is marked failed "
                                                 f"and the tasks after it stay locked.", style=ERROR)))
                    return
                store.again(task_id, by=BY)
                tries = self.try_label(task, allowance=True)
                line = Text(f"✗ task {position} rejected by you · ", style=ERROR)
                line.append(f"sent to the worker: \"{one_line(value, 200)}\" · {tries}" if value
                            else f"sent back to the worker · {tries}")
                await self.add(Line("", line))
                self.queued_retries[task_id] = None
                self.poll_queued_retries()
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
        job = self.jobs.job(self.panel_job) if self.panel_job is not None else None
        if job is None or job["state"] != "active":
            job = self.open_job_here()
        if job is not None and self.job_run is None and any(
                t["state"] in ("awaiting_review", "interrupted", "failed") for t in self.jobs.tasks(job["id"])):
            self.panel_job = job["id"]
            self.refresh_panel()
            await self.show_waiting_card(job["id"])           # the card that waits comes back
            return
        if job is not None and self.job_run is None and self.job_team(job) and self.all_accepted(job):
            await self.show_end(job["id"])                    # the whole job waits for him
            return
        self.open_chooser(self.with_watch_row(self.jobs_picker()))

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
        for job in self.jobs.listed_jobs():
            folder = path_from_key(job["workspace"])
            waits = job["waits"]
            state = ("waits for you" if waits and job["state"] == "active" else
                     "closed by you" if job["state"] == "cancelled" else job["state"])
            rows.append(Choice(("job", job["id"]), [
                (state, BOLD if waits else DIM), (plain_one(job["description"], 120), PLAIN),
                (f"{job['accepted']} of {job['total']} accepted", DIM),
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
        if self.ws.db.execute("SELECT 1 FROM jobs WHERE archived IS NOT NULL LIMIT 1").fetchone():
            rows.append(Choice(("archived",), [("archived jobs", PLAIN), ("inspect or restore", DIM)]))
        return Picker("jobs", "jobs", rows)

    async def door_picked(self, value):
        if value[0] == "archived":
            rows = [Choice(("job", j["id"]), [(j["description"], PLAIN), (j["state"], DIM)])
                    for j in reversed(self.jobs.jobs(archived=True))]
            self.open_chooser(Picker("jobs", "Archived jobs", rows))
        elif value[0] == "newteam":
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
            self.open_chooser(self.with_watch_row(self.job_actions(job), job["id"]))
        elif value[0] == "watch":
            self.toggle_watch(value[1])
        elif value[0] == "stop":
            self.job_stop_now()                   # as Esc does
        elif value[0] == "stopjob":
            await self.stop_whole_job(value[1])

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
            if job["state"] == "active":
                rows.append(Choice(("close", job["id"]), [("close this job: it will not ask again", PLAIN),
                                                          ("nothing is deleted", DIM)]))
        if self.job_team(job):
            rows.append(Choice(("memory", job["id"]), [("project memory", PLAIN), ("decisions and worker handovers", DIM)]))
            rows.append(Choice(("evidence", job["id"]), [("evidence records", PLAIN), ("commands, files and claims", DIM)]))
            rows.append(Choice(("report", job["id"]), [("job status report", PLAIN), ("tasks and recorded checks", DIM)]))
            if job["state"] in ("draft", "active"):
                cap = self.jobs.worker_limit(job["id"])
                rows.append(Choice(("limit", job["id"]), [("worker token limit", PLAIN),
                                                            (f"{cap} tokens" if cap else "off", DIM)]))
        for task in self.jobs.tasks(job["id"]):            # every task that ran, accepted ones too
            tries = self.jobs.attempts(task["id"])
            if tries:
                rows.append(Choice(("view", task["id"]), [
                    (f"view the work · task {self.position(task)} · {plain_one(task['description'], 50)}", PLAIN),
                    (f"{len(tries)} tr{'ies' if len(tries) != 1 else 'y'}", DIM)]))
        if job["state"] in ("done", "cancelled"):
            label = "restore to job list" if job["archived"] else "archive this job"
            rows.append(Choice(("archive", job["id"], not bool(job["archived"])), [(label, PLAIN)]))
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

    def open_memory(self, job_id):
        rows = [Choice(("handover", job_id, None), [("project handover", PLAIN)])]
        if self.jobs.job(job_id)["state"] in ("draft", "active"):
            rows.append(Choice(("decision", job_id, None), [("record a decision", PLAIN)]))
            for decision in memory.active_decisions(self.jobs, job_id):
                rows.append(Choice(("decision", job_id, decision["id"]),
                                   [(f"replace decision #{decision['id']} · {decision['text']}", PLAIN)]))
        for task in self.jobs.tasks(job_id):
            rows.append(Choice(("handover", job_id, task["id"]),
                               [(f"worker handover · task {self.position(task)} · {task['description']}", PLAIN)]))
        self.open_chooser(Picker("job-actions", f"Project memory · job #{job_id}", rows))

    def open_evidence(self, job_id, before=None):
        records = self.jobs.recent_evidence(job_id, before)
        rows = [Choice(("record", job_id, r["id"]), [
            (f"#{r['id']} {r['kind']} · {one_line(r['location'] or r['summary'], 100)}", PLAIN),
            (r["source"].replace("_", " "), DIM)]) for r in records[:12]]
        if len(records) > 12:
            rows.append(Choice(("evidence", job_id, records[11]["id"]), [("older records", PLAIN)]))
        self.open_chooser(Picker("job-actions", f"Evidence · job #{job_id}", rows, empty="No records for this job yet"))

    async def job_action(self, value):
        action = value[0]
        if action == "memory":
            self.open_memory(value[1])
        elif action == "archive":
            self.jobs.archive_job(value[1], value[2])
            await self.note(f"Job #{value[1]} " + ("archived." if value[2] else "restored to the job list."))
            self.open_chooser(self.jobs_picker(team=True))
        elif action == "limit":
            hints = dict.fromkeys(agents.get(t["agent"]).worker_usage if agents.known(t["agent"])
                                  else "checked when the try ends" for t in self.jobs.tasks(value[1]))
            await self.note(". ".join(hints) + ".")
            await self.note("If a try or supervisor review gives no token count, the next task waits until you "
                            "turn off the limit.")
            self.start_ask("job-limit", "Worker token limit · 0 turns off", value[1])
        elif action == "decision":
            self.start_ask("job-decision", "Decision for future worker tries · Enter saves · Esc cancels", value[1:])
        elif action == "handover":
            handover = memory.handover(self.jobs, value[1], value[2])
            title = "Worker handover" if value[2] is not None else "Project handover"
            out = Text(f"{title} · job #{value[1]}\n", style=BOLD)
            out.append(handover, style=PLAIN)
            await self.add(Line("", out))
        elif action == "evidence":
            self.open_evidence(*value[1:])
        elif action == "record":
            row = self.jobs.evidence_record(*value[1:])
            if row is None:
                raise Refused("This evidence record is missing.")
            integrity = evidence_integrity(row)
            title = f"Evidence #{row['id']} · {row['kind']} · {row['source'].replace('_', ' ')}"
            out = Text(title, style=BOLD)
            stamp = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(row["stamp"]))
            out.append(f"\n{stamp} · job #{row['job_id']} · task #{row['task_id']} · try #{row['attempt_id']}")
            out.append(f"\nRecord SHA-256 · {integrity}", style=ACCENT if integrity == "matches" else WARN)
            if row["record_digest"]:
                out.append(f"\n{row['record_digest']}", style=DIM)
            if row["location"]:
                out.append(f"\n{row['location']}", style=PLAIN)
            if row["hash"]:
                out.append(f"\nFile hash · {row['hash']}", style=DIM)
            out.append(f"\n{row['summary']}", style=PLAIN)
            await self.add(Line("", out))
        elif action == "report":
            job = self.jobs.job(value[1])
            current = (await self.jobs.look_at_workspace(job["workspace"])
                       if any(task["state"] == "awaiting_review" for task in self.jobs.tasks(job["id"])) else None)
            counts, facts, where = self.end_facts(job, current)
            text = Text(f"Job {job['id']} · {one_line(job['description'], 200)} · {job['state']}", style=BOLD)
            text.append(f"\n{counts}", style=PLAIN)
            for fact in facts:
                text.append(f"\n{fact}", style=PLAIN)
            if where:
                text.append(f"\n{where}", style=DIM)
            await self.add(Line("", text))
        elif action == "watch":
            self.toggle_watch(value[1])
        elif action == "stop":
            self.job_stop_now()                   # as Esc does
        elif action == "stopjob":
            await self.stop_whole_job(value[1])
        elif action == "card":
            await self.show_card(value[1])
        elif action == "next":
            await self.job_next(value[1])
        elif action == "close":
            await self.close_job_now(value[1])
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
