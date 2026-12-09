"""Tasks, benchmark trials, and model/effort choices: actions that use the same overlay.

Mixed into XframeApp; uses its add/note/open_chooser/ask plumbing.
"""

import argparse
import asyncio
from datetime import datetime
import json
import time

from rich.text import Text

import bench
import catchup
import fresh
import tasks
import agents
import review
import redact
import textsafe
from textsafe import clean, one_line
from ui.chooser import Choice, Picker
from ui.providers import ProviderMenu
from ui.items import Line, error_line, left_cut, reply_from_text, task_look
from ui.theme import ACCENT_BOLD, BOLD, DIM, DIMMER, ERROR_BOLD, PLAIN
from workspace import relative_time, tilde


def short_stamp(stamp):
    try:
        return datetime.fromisoformat(stamp).strftime("%b %d %H:%M")
    except ValueError:
        return stamp[:16]


class Actions(ProviderMenu):
    # -- dispatch -------------------------------------------------------------
    async def extra_command(self, name, argument):
        if name == "/review":
            self.start_review(argument)
            return True
        if name == "/catchup":
            await self.catchup_command(argument)
            return True
        if name == "/providers":
            self.action_providers()
            return True
        if name == "/task":
            if argument:
                await self.create_task(argument)
            else:
                self.start_ask("task", f"What should {self.ws.name} do? "
                                       "enter creates the task, esc cancels")
            return True
        if name == "/tasks":
            await self.tasks_command(argument)
            return True
        if name == "/benchmark":
            self.open_chooser(self.bench_picker())
            return True
        if name == "/model":
            caps = self.ws.agent_info()
            if not caps.model:
                await self.note(caps.refusal("model"))
            elif argument:
                await self.set_model(argument)
            else:
                self.open_chooser(self.model_picker())
            return True
        if name == "/effort":
            caps = self.ws.agent_info()
            if not caps.effort:
                await self.note(caps.refusal("effort"))
            elif argument:
                await self.set_effort(argument)
            else:
                self.open_chooser(self.effort_picker())
            return True
        return False

    def start_ask(self, kind, placeholder, context=None):
        from ui.app import Ask
        self.ask = Ask(kind, placeholder, context)
        # Enter already took the command or picker query. New keys may be the answer.
        self.update_placeholder()
        self.refresh_status()

    async def ask_answered(self, ask, value):
        if ask.kind == "provider-field":
            await self.provider_answer(ask.context, value)
            return
        if ask.kind.startswith("job-") or ask.kind.startswith("team-"):
            await self.job_answered(ask, value)       # an empty answer means something there
            return
        if not value:
            await self.note("Nothing entered; cancelled.")
            return
        if ask.kind == "task":
            await self.create_task(value)
        elif ask.kind == "note":
            tasks.add_note(self.ws.db, ask.context, value)
            await self.show_task(ask.context)
        elif ask.kind == "review":
            tasks.finish(self.ws.db, ask.context, value)
            if self.ws.task == ask.context:
                self.ws.task = None
            await self.show_task(ask.context)
        elif ask.kind == "model":
            await self.set_model(value)

    async def extra_picked(self, kind, value, picker):
        if kind == "review-partner":
            turn_id, target = value
            self.start_review("", choice=target, expected=turn_id)
        elif kind == "provider-permission":
            answer, allowed = value
            if not answer.done():
                answer.set_result(allowed)
        elif kind in ("providers", "provider-runtime"):
            await self.provider_picked(kind, value)
        elif kind == "jobs" or kind.startswith("job-") or kind.startswith("team-"):
            await self.job_picked(kind, value)
        elif kind == "tasks":
            if value == "new":
                self.start_ask("task", "What is the job? One line (a leading / is plain text here); "
                                       "enter creates the task, esc cancels")
            else:
                await self.show_task(value)
        elif kind == "task-actions":
            await self.task_action(*value)
        elif kind == "bench":
            await self.bench_open(value)
        elif kind in ("bench-predict", "bench-answer", "bench-quote"):
            await self.bench_step(kind, value, picker)
        elif kind == "model":
            if value is None:
                self.start_ask("model", f"Model name for {self.ws.name}, "
                                        "as its --model option takes it")
            else:
                await self.set_model(value)
        elif kind == "effort":
            await self.set_effort(value)

    def catchup_context(self):
        names = {pane.ws.session: self.entry_name(key) for key, pane in self.panes.items() if pane.ws.session}
        # Leave a reply out until its change record has been saved as well as its exit.
        pending = {pane.ws.turn_id for pane in self.panes.values() if pane.ws.turn is not None}
        return names, pending

    async def catchup_command(self, argument):
        words = catchup.send_words(argument)
        if argument != "show" and words is None:
            await self.note(catchup.USAGE)
            return
        if self.terminal_mode or self.ws.task is not None or catchup.team_active(self.ws.db, self.thread.id):
            if words:
                self.return_to_input(words)
            await self.note(catchup.CHAT_ONLY)
            return
        writer = self.pane
        if words is not None:
            await self.route(catchup.Send(words, self.entry_name(writer.key), self.catchup_context),
                             writer.key)
            return
        conversation = self.thread.id
        names, pending = self.catchup_context()
        pack = await catchup.read(writer.ws.db, conversation, writer.ws.session, self.entry_name(writer.key),
                                  names=names, pending=pending, show_awareness=True,
                                  build=review.catchup_display)
        if self.thread.id == conversation and self.panes.get(writer.key) is writer:
            if catchup.team_active(writer.ws.db, conversation):
                await self.note(catchup.CHAT_ONLY)
            else:
                await self.add(Line("", Text(pack)))   # the display text ends as a send would

    def fresh_context(self):
        names, pending = self.catchup_context()
        return names, pending, tuple(fresh.waiting_lines(self.queue, self.entry_name))

    async def fresh_command(self, argument, key, *, typed=None):
        pane = self.panes.get(key)
        if pane is None:
            return
        ws = pane.ws
        name = self.entry_name(key)
        if catchup.team_active(ws.db, ws.thread.id):
            await self.note(fresh.TEAM_ONLY)
            return
        if self.terminal_mode or ws.task is not None or (pane.replying and pane.job_turn):
            await self.note(fresh.CHAT_ONLY)
            return
        if pane.replying or ws.busy or key in self.windows or pane.closing is not None \
                or any(target == key for target, _ in self.queue):
            await self.note(fresh.busy(name))
            return
        if not ws.session or not ws.thread.id:
            await self.note(fresh.no_session(name))
            return
        if argument == "show":
            conversation, session = ws.thread.id, ws.session
            names, pending, waiting = self.fresh_context()
            pack = await fresh.read(ws.db, conversation, session, name,
                                    names=names, pending=pending, waiting=waiting)
            if self.thread.id == conversation and self.panes.get(key) is pane:
                if catchup.team_active(ws.db, conversation):
                    await self.note(fresh.TEAM_ONLY)
                else:
                    await self.add(Line("", Text(pack.text)))
            return
        self.owner_sent_at = time.time()
        pane.he_chatted = True
        pane.pending = False
        pane.last_used = time.monotonic()
        await self.start_turn(fresh.Send(argument, name, self.fresh_context, typed=typed), key)

    def start_review(self, argument, *, choice=None, expected=None, key_version=None):
        # A second press while the packet is still being built starts it again. That is not a cancel:
        # saying "nothing was sent" just before the send would be false.
        token = self.review_build = object()

        async def build():
            try:
                if self.review_build is token:
                    await self.review_command(argument, choice=choice, expected=expected, token=token,
                                              key_version=key_version)
            finally:
                if self.review_build is token:
                    self.review_build = None

        self.run_worker(build())

    def cancel_review(self):
        if self.review_build is None:
            return False
        self.review_build = None
        self.run_worker(self.note("/review cancelled; nothing was sent.", tight=True))
        return True

    async def close_chat_review(self, root):
        message = review.close(self.ws.db, self.thread.id, root)
        if message == review.CLOSED:
            self.drop_review_hints(("review-step", root), ("review-offer", root))
            closed = review.chain_row(self.ws.db, self.thread.id, root)
            await self.mark_review_closed(closed[2], json.loads(closed[1]))
            self.refresh_review_count()
            self.show_open_questions()
        await self.note(message, tight=True)

    async def review_command(self, argument, *, token, choice=None, expected=None, key_version=None):
        if self.terminal_mode or self.ws.task is not None or review.job_active(self.ws.db, self.thread.id):
            await self.note(review.CHAT_ONLY)
            return
        if argument.casefold() == "done" and isinstance(self.pane.turn_prompt, review.Request) and self.pane.replying:
            await self.note(review.REVIEW_WORKING, tight=True)
            return
        if root := review.close_target(argument):
            await self.close_chat_review(root)
            return
        writer = self.pane
        if argument.casefold() in ("revise", "done"):
            followed = review.reviewer_source(self.ws.db, writer.ws.session)
            if followed:
                turn, session, result = followed
                if argument.casefold() == "done":
                    await self.close_chat_review(result.get("root", turn))
                    return
                writer = next((p for p in self.panes.values() if p.ws.session == session), None)
                if writer is None:
                    await self.note("The writer's entry is closed.")
                    return
                expected = turn
        source_key = writer.key
        source_name = self.entry_name(source_key)
        if writer.replying or writer.ws.busy:
            await self.note(f"{source_name} is still replying.")
            return
        conversation = self.thread.id
        source = review.latest(writer.ws.db, conversation, writer.ws.run_folder(), writer.ws.session)
        if source is None:
            await self.note(review.NO_REPLY)
            return
        if expected is not None and source.id != expected:
            await self.note("The last reply changed. Run /review again.")
            return
        if argument.casefold() == "done":
            await self.close_chat_review(source.root)
            return
        if argument.casefold() == "revise":
            if message := review.revision(writer.ws.db, source):
                if source_key in self.windows or writer.closing or any(key == source_key for key, _ in self.queue):
                    await self.note(f"{source_name} is busy.")
                    return
                self.review_build = None
                message.key_version = key_version
                await self.start_turn(message, source_key)
            else:
                await self.note("No revision is waiting on this reply.")
            return
        if argument.casefold() != "show" and (reason := review.stop_reason(writer.ws.db, conversation, source.root)):
            await self.note(reason)
            return
        if argument.casefold() == "show":
            text = await asyncio.to_thread(review.pack, source)
            if self.review_build is token and self.thread.id == conversation and self.panes.get(source_key) is writer:
                self.review_build = None
                if review.job_active(writer.ws.db, conversation):
                    await self.note(review.CHAT_ONLY)
                else:
                    await self.add(Line("", Text(text)))
            return

        named_writer = argument and review.named(argument, source.agent, source_key, source_name)
        if named_writer and self.review_partner_for(source_key) == source_key:
            argument, choice = "", source_key
        fresh_writer = (not argument and (choice == source_key or
                        choice is None and self.review_partner_for(source_key) == source_key))
        open_partner = choice and choice not in self.panes and choice in agents.ids()
        if fresh_writer or open_partner:
            if len(self.panes) >= self.MAX_ENTRIES:
                await self.note("Close an unused entry to make room for a fresh reviewer.")
                return
            if open_partner:
                self.make_pane(choice, choice)
            else:
                choice = self.new_entry_key(source.agent)
                self.make_pane(choice, source.agent, model=writer.ws.entry_model, effort=writer.ws.entry_effort)
        available = [key for key, p in self.panes.items() if key != source_key and review.available(p.ws, p.agent)]
        if argument:
            if argument.casefold().lstrip("/") == source_name.casefold():
                await self.note(review.SAME_SESSION)
                return
            matches = [key for key in available if review.named(argument, self.agent_of(key), key, self.entry_name(key))]
            if not matches:
                same = review.named(argument, source.agent, source_key, source_name)
                await self.note(review.SAME_SESSION if same else
                                f"No open agent named {one_line(redact.terminal(argument), 60)}.")
                return
        elif choice is not None:
            matches = [choice] if choice in available else []
        else:
            partners = self.relay_partners(self.relay_replies(), current=source_key)
            matches = [key for key in partners if key in available] or available
        if not matches:
            await self.note(review.NO_AGENT)
            return

        target = self.relay_partner(matches) if not argument else matches[0] if len(matches) == 1 else None
        if target is None:
            choices = [Choice((source.id, key), [(self.entry_name(key), PLAIN)]) for key in matches]
            self.open_chooser(Picker("review-partner", f"Choose a reviewer for {source_name}'s reply", choices))
            return

        pane = self.panes[target]
        reviewer_name = self.entry_name(target)
        def busy():
            return (pane.replying or pane.ws.busy or target in self.windows or pane.closing is not None
                    or any(key == target for key, _ in self.queue))

        if busy():
            await self.note(f"{reviewer_name} is busy. No review was sent.")
            return
        if await self.provider_blocked(pane) or self.review_build is not token:
            return
        if pane.ws.session and await self.check_needs(target):
            return
        if self.review_build is not token:
            return
        pack = await asyncio.to_thread(review.pack, source)
        if (self.review_build is not token or self.thread.id != conversation
                or self.current != source_key or self.panes.get(source_key) is not writer):
            return
        if review.job_active(writer.ws.db, conversation):
            await self.note(review.CHAT_ONLY)
            return
        if self.panes.get(target) is not pane:
            await self.note(review.NO_AGENT)
            return
        if busy():
            await self.note(f"{reviewer_name} is busy. No review was sent.")
            return
        if writer.replying or writer.ws.busy:
            await self.note(f"{source_name} is still replying.")
            return
        current = review.latest(writer.ws.db, conversation, writer.ws.run_folder(), writer.ws.session)
        if current is None or current.id != source.id:
            await self.note("The last reply changed. Run /review again.")
            return
        pane.pending = False
        pane.last_used = time.monotonic()
        self.review_build = None
        if source.skipped:
            await self.note(source.skipped)
        request = review.Request(pack, source, source_name, reviewer_name)
        request.key_version = key_version
        await self.start_turn(request, target)

    # -- tasks ----------------------------------------------------------------
    async def create_task(self, objective):
        task_id = tasks.create(self.ws.db, objective, self.ws.path, self.ws.agent)
        await self.show_task(task_id)

    def tasks_picker(self):
        """/tasks: one door. "+ new task" first (asks for one line), then the tasks."""
        choices = [Choice("new", [("+ new task", PLAIN), ("", DIMMER), ("asks for one line: what the job is", DIM),
                                  ("", DIM), ("", DIMMER), ("", DIMMER)], name_column=0)]
        for row in tasks.listing(self.ws.db):
            label, style = task_look(row["state"])
            last = tasks.last_activity(self.ws.db, row["id"])
            folder = textsafe.path_from_key(row["workspace"])
            where = "" if folder == self.ws.path else left_cut(tilde(folder), 40, self.glyphs.ellipsis)
            choices.append(Choice(row["id"], [
                (label, style),
                (f"#{row['id']}", DIMMER),
                (one_line(row["objective"], 200), PLAIN),
                (agents.name(row["agent"]), DIM),
                (relative_time(last) if last else "", DIMMER),
                (where, DIMMER)],                    # the folder it runs in, when not this one
                search=row["workspace"], name_column=2))
        return Picker("tasks", "tasks", choices)

    async def show_task(self, task_id):
        task = tasks.get(self.ws.db, task_id)
        if task is None:
            await self.add(error_line(self.glyphs, f"Task #{task_id} no longer exists."))
            return
        g = self.glyphs
        label, style = task_look(task["state"])
        text = Text()
        text.append(f"task #{task_id}", style=BOLD)
        text.append(f"  {label}", style=style)
        text.append(f"  {g.dot}  {agents.name(task['agent'])}", style=DIM)
        linked = tasks.linked_session(self.ws.db, task_id)
        if linked:
            text.append(f"  {g.dot}  session {linked['native_id'][:8]}", style=DIMMER)
        text.append("\n")
        text.append(clean(task["objective"]))
        for event in tasks.events(self.ws.db, task_id):
            text.append("\n")
            text.append(f"{short_stamp(event['stamp']):<14}", style=DIMMER)
            text.append(clean(event["message"]), style=DIM)
        await self.add(Line(g.bar, text, glyph_style=DIMMER))
        self.open_chooser(self.task_actions(task))

    def task_actions(self, task):
        task_id = task["id"]
        name = agents.name(task["agent"])
        rows = []
        if task["state"] not in tasks.FINISHED:
            linked = tasks.linked_session(self.ws.db, task_id)
            rows.append(Choice(("open", task_id), [(f"open in {name}", PLAIN),
                                                   ("go back to its chat" if linked
                                                    else "starts a new chat and sends the task text as the "
                                                         "first message", DIM)]))
            rows.append(Choice(("note", task_id), [("add a note", PLAIN), ("progress or what is left", DIM)]))
            rows.append(Choice(("finish", task_id), [("finish", PLAIN), ("close it with a review line", DIM)]))
            for other in agents.ids():
                if other != task["agent"]:
                    rows.append(Choice(("assign", task_id, other), [(f"assign to {agents.name(other)}", PLAIN),
                                                                    ("change the agent", DIM)]))
        else:
            rows.append(Choice(("reopen", task_id), [("reopen", PLAIN), ("mark it open again", DIM)]))
        rows.append(Choice(("back",), [("back", PLAIN), ("close this list", DIM)]))
        return Picker("task-actions", f"task #{task_id}", rows)

    async def task_action(self, action, task_id=None, extra=None):
        if action == "back":
            return
        if action == "note":
            self.start_ask("note", f"Note for task #{task_id}; enter saves, esc cancels", task_id)
        elif action == "finish":
            self.start_ask("review", f"Review line for task #{task_id} (a leading / is plain text here); "
                                     "enter closes it, esc cancels", task_id)
        elif action == "reopen":
            tasks.reopen(self.ws.db, task_id)
            await self.show_task(task_id)
        elif action == "assign":
            tasks.assign(self.ws.db, task_id, extra)
            await self.show_task(task_id)
        elif action == "open":
            await self.open_task(task_id)

    async def open_task(self, task_id):
        task = tasks.get(self.ws.db, task_id)
        pane = self.panes.get(task["agent"], self.pane)
        if self.running or self.queue:
            await self.note("A reply is running or messages wait: opening a task waits until they are "
                            "done. Press esc to stop or take them back first.")
            return
        linked = tasks.linked_session(self.ws.db, task_id)
        with self.ws.db:
            tasks.record(self.ws.db, task_id, f"Opened in {agents.name(task['agent'])}")
        if linked:
            await self.resume_session(linked["native_id"])
        else:
            await self.new_conversation()             # a fresh conversation in this window
            self.select(pane.key)                     # the task's agent
            self.ws.task = task_id
            self.update_placeholder()
            await self.start_turn(tasks.prompt(self.ws.db, task_id), pane.key)
            return
        self.update_placeholder()

    # -- model and effort -----------------------------------------------------
    def model_picker(self):
        info = self.ws.agent_info()
        current = (self.ws.entry_model if self.ws.entry_model is not None else self.ws.model()) or ""
        default = self.default_choice("model")
        adapter = self.ws.adapter
        selected = 0
        rows = [Choice("", [("Default", PLAIN), (adapter.model_label(default), DIM),
                            ("current" if not current else "", DIMMER)])]
        values = adapter.model_rows(info.model_aliases)          # the adapter's ordered models
        for value in values:
            here = value == current or adapter.same_model(value, current)
            rows.append(Choice(value, [(adapter.model_label(value), PLAIN), ("", DIM),
                                       ("current" if here else "", DIMMER)],
                               search=value))
            if here:
                selected = len(rows) - 1
        if current and not any(value == current or adapter.same_model(value, current) for value in values):
            rows.append(Choice(current, [(adapter.model_label(current), PLAIN), ("", DIM), ("current", DIMMER)],
                               search=current))
            selected = len(rows) - 1
        rows.append(Choice(None, [("other" + self.glyphs.ellipsis, PLAIN), ("type a model name", DIM), ("", DIMMER)]))
        return Picker("model", f"model for {info.name}", rows, initial=selected)

    def default_choice(self, what):
        """What "Default" means when XFRAME can read it (the agent's own setting), else plainly
        that it is the agent's own setting: "fable", "your Claude Code setting"."""
        model, effort, _ = self.ws.model_defaults()
        return (model if what == "model" else effort) or f"your {self.ws.name} setting"

    def effort_picker(self):
        info = self.ws.agent_info()
        current = self.ws.effort() or ""
        rows = [Choice("", [("Default", PLAIN), (self.default_choice("effort"), DIM),
                            ("current" if not current else "", DIMMER)])]
        for level in self.ws.adapter.effort_levels_for(self.next_model()[0] or None, info):
            rows.append(Choice(level, [(level, PLAIN), ("current" if level == current else "", DIMMER)]))
        return Picker("effort", f"effort for {info.name}", rows)

    async def set_model(self, value):
        """/model: the model of the entry you are in changes; it keeps its session and what was
        said. The next message uses it; the lines under earlier replies keep the model of then.
        (Tab+Up/Down still steps to another entry next to it.) If another entry of this agent
        already has that model, that entry is selected instead: two entries never share a model."""
        value = one_line(value, 120)
        if value and not all(c.isalnum() or c in "-_.:/[]@" for c in value):
            await self.add(error_line(self.glyphs, f"Not a model name: {value!r}"), local=True)
            return
        pane = self.pane
        if (pane.ws.entry_model or "") == value:
            await self.note(f"{self.entry_name(self.current)} already uses {value or 'its default model'}.", local=True)
            return
        existing = self.entry_for(pane.agent, value)
        if existing is not None and existing != self.current:
            self.select(existing)
            name = self.entry_name(existing)
            if self.ws.session:
                await self.note(f"{name} already runs that model here: selected it (it has its own session). "
                                "Close it first (/close) to give this chat that model instead.", local=True)
            else:
                await self.note(f"{name} is already open here: selected it. "
                                "Close it first (/close) to give this entry that model instead.", local=True)
            return
        self.stamp_draft()
        pane.ws.set_model(value)                     # the same entry and session, another model
        self.remember_entries()
        self.remember_target()
        self.update_attachment_target()
        self.update_placeholder()
        self.refresh_status()
        await self.note(f"Model for this chat with {agents.name(pane.agent)}: "
                        f"{self.ws.adapter.model_label(value) if value else 'default'}, from your next message "
                        f"(same session: it remembers the chat).", local=True)

    async def set_effort(self, value):
        # The levels the chosen model supports (Codex says so per model), not every level.
        levels = self.ws.adapter.effort_levels_for(self.next_model()[0] or None, self.ws.agent_info())
        if value and value not in levels:
            await self.add(error_line(self.glyphs, f"{value!r} is not one of {', '.join(levels)}"), local=True)
            return
        self.stamp_draft()
        self.ws.set_effort(value)
        self.remember_entries()
        self.remember_target()
        self.refresh_status()
        await self.note(f"Effort for {self.entry_name(self.current)}: {value or 'default'}, from your next message.",
                        local=True)

    # -- benchmark ------------------------------------------------------------
    def bench_picker(self):
        bench.initialize(self.ws.db)
        rows = [Choice(("new", "a"), [("new trial", PLAIN), ("case A", DIM), ("", DIMMER), ("", DIMMER)]),
                Choice(("new", "b"), [("new trial", PLAIN), ("case B", DIM), ("", DIMMER), ("", DIMMER)])]
        for run in bench.runs(self.ws.db):
            stamp = time.strftime("%b %d %H:%M", time.localtime(run["started"]))
            rows.append(Choice(("open", run["id"]), [(run["id"][:8], DIMMER), (f"case {run['case_id'].upper()}", DIM),
                                                     (run["stage"], PLAIN), (stamp, DIMMER)],
                               search=run["agent"] + " " + run["config"]))
        rows.insert(2, Choice(("compare",), [("compare trials", PLAIN), ("by fixture and configuration", DIM)]))
        return Picker("bench", "benchmark trials", rows)

    async def bench_open(self, value):
        if value[0] == "compare":
            await self.add(Line("", Text(bench.comparison_text(bench.comparisons(self.ws.db)), style=PLAIN)))
            return
        if value[0] == "new":
            with self.ws.db:
                self.ws.db.execute("BEGIN IMMEDIATE")
                run_id = bench.start(self.ws.db, argparse.Namespace(case=value[1], agent="manual",
                                                                    config="source-only"))["run_id"]
        else:
            run_id = value[1]
        await self.bench_show(run_id, packet=True)

    def bench_run(self, run_id):
        return self.ws.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()

    async def bench_show(self, run_id, packet=False):
        run = self.bench_run(run_id)
        data = bench.report(run)
        g = self.glyphs
        head = Text()
        head.append(f"trial {run_id[:8]}", style=BOLD)
        head.append(f"  case {run['case_id'].upper()}  {g.dot}  {run['stage']}", style=DIM)
        await self.add(Line(g.bar, head, glyph_style=DIMMER))
        if packet:
            parts = [data["packet"]["task"]]
            for name, source in data["packet"]["files"].items():
                parts.append(f"**{name}**\n\n```python\n{source.rstrip()}\n```")
            await self.add(reply_from_text("\n\n".join(parts)))
        if data.get("evidence"):
            await self.bench_output(data)
        if data.get("scores"):
            await self.bench_scores(data)
        if run["stage"] in ("predict", "submit") and bench.runtime_owned(self.ws.db, run_id):
            await self.note("Runtime trial · awaiting a recorded result.")
        elif run["stage"] == "predict":
            self.flow = {"run": run_id, "stage": "predict"}
            self.open_chooser(Picker("bench-predict", "your prediction: which colour will the worker return?",
                                     [Choice(c, [(c, PLAIN)]) for c in bench.COLORS]))
        elif run["stage"] == "submit":
            self.flow = {"run": run_id, "stage": "submit"}
            self.open_chooser(Picker("bench-answer", "which colour did the worker return after the change?",
                                     [Choice(c, [(c, PLAIN)]) for c in bench.COLORS]))
        elif run["stage"] == "invalid":
            await self.add(error_line(g, "The fixture output did not match the benchmark. "
                                         "This trial cannot be scored."))
        elif run["stage"] in ("failed", "interrupted"):
            import local_trial
            turns = local_trial.turns(self.ws.db, run_id)
            reason = turns[-1]["error"] if turns else ""
            await self.add(error_line(g, f"Runtime trial {run['stage']}.", reason or "No final score was recorded."))

    async def bench_output(self, data):
        evidence = data["evidence"]
        output = evidence["stdout"].rstrip() + ("\n" + evidence["stderr"].rstrip() if evidence["stderr"] else "")
        text = (f"recorded output of scenario.py (exit {evidence['exit_code']}, "
                f"{evidence['seconds']:.2f}s)\n\n```\n{output}\n```")
        if data["stage"] == "submit":
            text += "\n\n" + bench.FOLLOWUP
        await self.add(reply_from_text(text))

    async def bench_scores(self, data):
        """One plain sentence per score: what was said, what was observed."""
        g = self.glyphs
        scores = data["scores"]
        lines = (data.get("evidence") or {}).get("stdout", "").splitlines()
        returned = next((line.split("=", 1)[1] for line in lines if line.startswith("worker.after=")), "?")
        quote = data.get("quote") or ""
        rows = [
            ("prediction", scores["prediction_correct"],
             f"said {data.get('prediction')}, the worker returned {returned}"),
            ("final answer", scores["observed_answer_correct"],
             f"said {data.get('answer')}, the worker returned {returned}"),
            ("citation", scores["citation_supports_answer"],
             f"cited {json.dumps(quote)}" if quote else "no line cited"),
        ]
        words = {"prediction": ("correct", "wrong"), "final answer": ("correct", "wrong"),
                 "citation": ("supports the answer", "does not support the answer")}
        text = Text()
        for index, (name, passed, detail) in enumerate(rows):
            if index:
                text.append("\n")
            text.append((g.ok if passed else g.fail) + " ", style=ACCENT_BOLD if passed else ERROR_BOLD)
            text.append(f"{name:<14}", style=PLAIN)
            text.append(words[name][0 if passed else 1], style=BOLD)
            text.append(f"  {g.dash}  {detail}", style=DIM)
        await self.add(Line("", text))

    async def bench_step(self, kind, value, picker):
        flow = self.flow or {}
        run_id = flow.get("run")
        if not run_id:
            return
        if kind == "bench-predict":
            result = bench.step(self.ws.db, run_id, "predict", bench.observe,
                                argparse.Namespace(prediction=value))
            if result is None:
                await self.note("This trial changed in another window; showing it as it is now.")
                await self.bench_show(run_id)
                return
            await self.note(f"prediction {value}")
            await self.bench_show(run_id)
        elif kind == "bench-answer":
            flow["answer"] = value
            lines = json.loads(self.bench_run(run_id)["evidence"])["stdout"].splitlines()
            rows = [Choice(line, [(line, PLAIN)]) for line in lines]
            rows.append(Choice("", [("no citation", DIM)]))
            self.open_chooser(Picker("bench-quote", "which output line supports your answer?", rows))
        elif kind == "bench-quote":
            result = bench.step(self.ws.db, run_id, "submit", bench.submit,
                                argparse.Namespace(answer=flow.get("answer"), quote=value))
            if result is None:
                await self.note("This trial changed in another window; showing it as it is now.")
                self.flow = None
                await self.bench_show(run_id)
                return
            self.flow = None
            await self.bench_scores(bench.report(self.bench_run(run_id)))
