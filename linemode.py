"""Plain line mode for TERM=dumb or when Textual is not installed.

One input loop. Commands take their argument on the same line, so there
are no menus: /claude or /codex (one command per agent), /resume 3f2a9c1e.
"""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import aclosing, contextmanager, nullcontext
from hashlib import sha256
import json
import os
import re
import signal
import sqlite3
import shutil
import sys
import termios
import threading
import time

import agents
from agents import setup
from agents import base as events
import chat_memory
import aware
import catchup
import chat_evidence
import fresh
import edit
import history
import knowledge
import redact
import reply_structure
import review
import saved_find
import sessions
import skills
import usage
import wake
import waiting
import build_update
from sessions import ProtocolError
from textsafe import clean, one_line, out, stored
from version import VERSION
from workspace import SessionStarted, Workspace, relative_time, tilde

HELP = f"""  /new               start a new chat
  /AGENT             switch agent: {{agents}}
  /model [NAME]      list models, or choose one by its shown name or value
  /sessions          list saved chats
  /find WORDS        search saved turns. Quote a phrase to match its punctuation.
  /find "Q317: pane is busy"
  /find file:ui/app.py by:codex
  /find open N       open a numbered result. Use since:YYYY-MM-DD or chat:here to filter.
  /find attach 1     attach result 1 to your next message. /find attach off removes it.
  /compact-at        show limits, or set one (150k, claude 150k, codex off)
  /tool-cap          show or set the Codex tool-result cap (500 to 10,000 tokens, or off)
  /usage             show plan usage and credits
  /machine           show free disk and memory, and which program is using them
  /workers [NAME]    worker runs outside the chats: what each ran, what changed, who looked at whom
  /metrics           show saved chat metrics for this folder and all folders
  /evidence [N]      show what xframe saw in the last reply, or N replies back (1 = last)
  /evidence structure [N]  show changed code and check timing for this entry's reply
  /evidence structure earlier  list finished replies in this entry
                     {reply_structure.LEADS}
                     {reply_structure.PROOF}
  /review [AGENT]   ask another agent to check the selected entry's last finished ordinary reply
  /review revise    send the review points to the writer
  /review done      close the review yourself
  /review show      show the review request without sending it
  /constraints      list rules, add WORDS, drop ID or mark a question answered TURN
  /aware [on|off]   show or set automatic chat awareness
  /wake            list this chat's pending worker wakes
  /wake off        cancel this chat's pending wakes
  /skills           list skills, named and used counts, and cue totals
  /skills on|off|why  set additions or explain the last decision
  /skills block|unblock|pin|unpin NAME  manage skills for this folder (up to three pins)
  /setup            check agent installation and sign-in
  /knowledge        list commands offered to the agent and their run counts
  /knowledge add NAME | COMMAND | WHEN [| CATEGORY]  register a command with QUERY for the query
                    categories: methodology, technical, historical, session, source
  /knowledge queries NAME  show the last five saved queries
  /knowledge remove NAME  remove a command
  /knowledge on|off [NAME]  switch cues globally or one command in this folder
                    Name a skill with /skill-name or “use the NAME skill”.
                    Task messages can get a skill cue or an instruction reminder.
  /catchup show     show turns xframe has not sent this agent
  /catchup send     send those turns, with your message if given
  /fresh show       preview the selected agent's hand-over
  /fresh [message]  start a fresh session in this chat and send the hand-over
  /edit             edit your last sent message to the selected entry
  /resume ID         resume by id prefix
  /native            open the agent's own terminal on this conversation
  /trust             what this folder would load and whether each agent trusts it
  /restart           reload xframe and keep this chat
  /exit              leave

Plain line mode
  /evidence earlier lists recent replies by number. Open one with /evidence N.
  /evidence all prints the usage for /evidence N. Use /evidence N for the full list.
  /evidence mcp and /evidence hooks open those groups.
  The terminal editor supports long lines.
  With redirected output, the terminal can limit typed lines.
  With bracketed paste, pasted lines form one draft. Press Enter to send it.
  Without bracketed paste, each Enter or pasted line break sends or runs one line.
  There is no waiting list or 20-message limit.
  Lines typed during a reply run in order when it ends.
  In the terminal editor, Ctrl+C stops a reply and keeps entered lines.
  /resume continues the chat without printing its old turns. The full screen shows them."""


LINE_COMMANDS = {"/constraints", "/setup", "/new", "/help", "/model", "/sessions", "/find", "/compact-at", "/tool-cap", "/usage", "/machine", "/workers", "/metrics", "/evidence", "/review", "/catchup", "/fresh", "/edit", "/aware", "/wake", "/wake off", "/skills", "/knowledge", "/resume",
                 "/native", "/trust", "/restart", "/exit", "/quit", "/agent", "/agents"}


def show(event):
    if isinstance(event, events.TextDelta):
        out(event.text, end="", flush=True)
    elif isinstance(event, events.Text):
        out()
    elif isinstance(event, events.Tool):
        if event.state != "running" or event.summary:
            state = "blocked by your hook" if event.hook_blocked else event.state
            out(f"\n  [{state}] {event.name} {one_line(event.summary, 100)}".rstrip())
        if event.state == "error" and event.output.strip():
            for line in clean(event.output).splitlines()[:3]:
                out("      " + line)
    elif isinstance(event, events.Notice):
        out(f"\n  {'warning: ' if event.level == 'warn' else ''}{event.text}")
    elif isinstance(event, (chat_evidence.Recorded, review.Recorded)):
        out(f"  {event.text}")
    elif isinstance(event, events.Error):
        out(f"\n  error: {event.text}")
        if event.detail:
            out("      " + event.detail.replace("\n", "\n      "))
    elif isinstance(event, events.Exit):
        out(f"\n  ({'interrupted, ' if event.interrupted else ''}{event.seconds:.1f}s)")


async def turn(ws, prompt):
    ws.observe_replies = True
    with owner_interrupt(ws):
        return await _show_turn(ws, prompt)


@contextmanager
def owner_interrupt(ws):
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGINT)
    loop.add_signal_handler(signal.SIGINT, ws.owner_interrupt)
    try:
        yield
    finally:
        loop.remove_signal_handler(signal.SIGINT)
        signal.signal(signal.SIGINT, previous)


async def _show_turn(ws, prompt):
    streamed = False
    commands_only = not (sys.stdin.isatty() and sys.stdout.isatty())
    request = prompt if isinstance(prompt, review.Request) else None
    quote_line = getattr(prompt, "earlier_turn", "")
    empty = None
    edited = None
    pending_hint = None
    wake_heading = isinstance(prompt, wake.Message)
    async with aclosing(ws.send(prompt)) as stream:
        async for event in stream:
            if wake_heading:
                out("  " + wake.quiet(ws.name, prompt.reason), flush=True)
                wake_heading = False
            if isinstance(event, SessionStarted):
                continue
            if quote_line:
                out("  " + quote_line)
                quote_line = ""
            if isinstance(event, (catchup.Request, fresh.Request)):
                if isinstance(event, fresh.Request):
                    out(event.divider)
                continue
            if isinstance(event, aware.Added):
                out("  " + event.shown)
                continue
            if isinstance(event, skills.Added):
                if event.used is None and not event.knowledge_runs:
                    pending_hint = event
                else:
                    out("\n  " + event.shown)
                    pending_hint = None
                continue
            if isinstance(event, catchup.Delivery):
                out(event.line)
                if event.memory_row:
                    out("  " + event.memory_row)
                continue
            if isinstance(event, fresh.Finished):
                if not event.active:
                    out(fresh.previous(prompt.name))
                continue
            if isinstance(event, edit.Finished):
                edited = event
                if event.fold:
                    out("  " + event.fold)
                if event.row:
                    out("  " + event.row)
                if event.reason:
                    out("  " + event.reason)
                elif not event.active:
                    out("  The edited session was not kept. Your old message is unchanged.")
                continue
            if isinstance(event, catchup.NothingToSend):
                empty = event
                continue
            if isinstance(event, review.Offer):
                agent = review.reviewer_for(ws.agent, [key for key in agents.ids() if review.available(ws, key)])
                ws.thread.shown_reviews[ws.turn_id] = review.KeyRow(ws.turn_id).version
                out("  " + review.offer_text(ws.agent, agent, event.revision, plain=commands_only))
                continue
            if isinstance(event, review.Recorded):
                ws.thread.shown_reviews[event.source_id] = review.KeyRow(event.source_id, event.result).version
                show(event)
                if line := review.next_step(event.result, plain=commands_only):
                    out("  " + line)
                for line in chat_memory.question_lines(ws.db, ws.thread.id):
                    out(line)
                continue
            if request is not None:
                out(request.shown)
                request = None
            if isinstance(event, events.TextDelta):
                streamed = True
            if isinstance(event, events.Text):
                if not streamed:
                    out(event.text, end="")
                streamed = False
            show(event)
    if pending_hint:
        out("\n  " + pending_hint.shown)
    for request in wake.pending(ws.db, ws.thread.id):
        if request["turn_id"] == ws.turn_id:
            out("  " + wake.pending_line(request, ws.name), flush=True)
    return edited or empty


@contextmanager
def fresh_escape(ws):
    """Let Esc stop a plain-mode hand-over while stdin is in canonical mode."""
    if not sys.stdin.isatty():
        yield
        return
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    settings = termios.tcgetattr(fd)
    settings[3] |= termios.NOFLSH
    settings[6][termios.VQUIT] = b"\x1b"
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGQUIT)
    loop.add_signal_handler(signal.SIGQUIT, ws.owner_interrupt)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, settings)
        yield
    finally:
        loop.remove_signal_handler(signal.SIGQUIT)
        signal.signal(signal.SIGQUIT, previous)
        try:
            termios.tcsetattr(fd, termios.TCSANOW, original)
        except termios.error:
            pass


async def fresh_command(ws, argument, reader=None):
    if catchup.team_active(ws.db, ws.thread.id):
        out(fresh.TEAM_ONLY)
    elif ws.task is not None:
        out(fresh.CHAT_ONLY)
    elif not ws.session or not ws.thread.id:
        out(fresh.no_session(ws.name))
    elif argument == "show":
        pack = await fresh.read(ws.db, ws.thread.id, ws.session, ws.name)
        if catchup.team_active(ws.db, ws.thread.id):
            out(fresh.TEAM_ONLY)
        else:
            out(pack.text, tab=None)
    else:
        try:
            handover = fresh.Send(argument, ws.name)
            if reader:
                await reader.collect(turn(ws, handover), escape=ws.owner_interrupt)
            else:
                with fresh_escape(ws):
                    await turn(ws, handover)
        except ProtocolError as exc:
            out(str(exc))
            if str(exc) != fresh.TEAM_ONLY:
                out(fresh.previous(ws.name))


def send(ws, prompt, run_async=asyncio.run):
    try:
        return run_async(turn(ws, prompt))
    except KeyboardInterrupt:
        ws.interrupt()
        out("\n  interrupted")


def input_line(draft):
    readline = sys.modules.get("readline")
    if draft:
        import readline
        readline.set_startup_hook(lambda: readline.insert_text(clean(draft)))
    length = readline.get_current_history_length() if readline is not None else 0
    try:
        line = input("> ")
    finally:
        if draft:
            readline.set_startup_hook()
    if readline is not None and saved_find.command(line) is not None:
        end = readline.get_current_history_length()
        if end > length and readline.get_history_item(end) == line:
            readline.remove_history_item(end - 1)
    return line


def plain_prompt(wire, typed, item):
    if not item:
        return waiting.Outgoing(wire, typed)
    if item.get("quote"):
        return saved_find.Quote(wire, typed, item)
    return waiting.Outgoing(waiting.relay_prompt(wire, item), typed, agents.name(item["agent"]), item)


def return_catchup_words(ws, words, reason):
    ws.remember(words)
    if sys.stdin.isatty() and sys.stdout.isatty():
        if reason:
            out(f"{reason} and your message is back in the input.")
        return words
    if reason:
        out(f"{reason} and your message is in the input history.")
    return ""


def show_review_row(ws, row, *, plain):
    if row.result:
        out("  " + review.display_line(row.result))
        if step := review.next_step(row.result, plain=plain):
            out("  " + step)
    else:
        agent = review.reviewer_for(ws.agent, [key for key in agents.ids() if review.available(ws, key)])
        out("  " + review.offer_text(ws.agent, agent, row.offer.get("revision"), plain=plain))
    ws.thread.shown_reviews[row.turn] = row.version


def close_review(ws, root):
    message = review.close(ws.db, ws.thread.id, root)
    if message == review.CLOSED:
        _, payload, source = review.chain_row(ws.db, ws.thread.id, root)
        result = json.loads(payload)
        ws.thread.shown_reviews[source] = review.KeyRow(source, result).version
    out("  " + message)


async def review_command(ws, argument, *, expected=None, key_version=None):
    if ws.task is not None or review.job_active(ws.db, ws.thread.id):
        out("  " + review.CHAT_ONLY)
        return
    if not ws.thread.id:
        out(f"No chat is open for {redact.terminal(ws.name)}.")
        return
    if ws.busy:
        out(f"  {ws.name} is still replying.")
        return
    if root := review.close_target(argument):
        close_review(ws, root)
        return
    if argument.casefold() in ("revise", "done") and (followed := review.reviewer_source(ws.db, ws.session)):
        expected, writer_session, result = followed
        if argument.casefold() == "done":
            close_review(ws, result.get("root", expected))
            return
        if sessions.setting(ws.db, f"closed:{writer_session}"):
            out("  The writer's entry is closed.")
            return
        writer = Workspace(ws.db, ws.run_folder())
        writer.resume(writer_session)
        writer.thread = ws.thread
        ws = writer
    source = review.latest(ws.db, ws.thread.id, ws.run_folder(), ws.session)
    if source is None:
        out("  " + review.NO_REPLY)
        return
    if argument.casefold() == "done":
        close_review(ws, source.root)
        return
    if expected is not None and expected != source.id:
        out("  The writer has a newer reply.")
        return
    if argument.casefold() == "revise":
        if message := review.revision(ws.db, source):
            message.key_version = key_version
            await turn(ws, message)
        else:
            out("  No revision is waiting on this reply.")
        return
    if argument.casefold() != "show" and (reason := review.stop_reason(ws.db, ws.thread.id, source.root)):
        out("  " + reason)
        return
    if argument.casefold() == "show":
        pack = await asyncio.to_thread(review.pack, source)
        if review.job_active(ws.db, ws.thread.id):
            out("  " + review.CHAT_ONLY)
        else:
            out(pack, tab=None)
        return
    automatic_choice = not argument
    if automatic_choice:
        argument = review.reviewer_for(source.agent, [key for key in agents.ids() if review.available(ws, key)])
    matches = [agent for agent in agents.ids() if review.named(argument, agent)]
    if len(matches) != 1:
        out(f"  No open agent named {one_line(redact.terminal(argument), 60)}.")
        return
    agent = matches[0]
    if agent == source.agent and not automatic_choice and any(
            review.available(ws, key) for key in agents.ids() if key != source.agent):
        out("  " + review.SAME_SESSION)
        return
    rows = ws.db.execute("SELECT native_id FROM agent_sessions WHERE conversation=? AND agent=? "
                         "ORDER BY updated DESC", (ws.thread.id, agent))
    rows = list(rows)
    session = first_open_session(ws.db, ws.thread.id, rows) if agent != source.agent else None
    closed = rows or sessions.setting(ws.db, f"closed-unused:{ws.thread.id}:{agent}")
    if (not automatic_choice and agent != source.agent and session is None and closed) or not review.available(ws, agent):
        out(f"  No open agent named {one_line(redact.terminal(argument), 60)}.")
        return
    pack = await asyncio.to_thread(review.pack, source)
    if review.job_active(ws.db, ws.thread.id):
        out("  " + review.CHAT_ONLY)
        return
    if session and sessions.setting(ws.db, f"closed:{session}"):
        out(f"  No open agent named {one_line(redact.terminal(argument), 60)}.")
        return
    reviewer = Workspace(ws.db, source.folder)
    if session:
        reviewer.resume(session)
    else:
        reviewer.agent = agent
    reviewer.thread = ws.thread
    request = review.Request(pack, source, agents.name(source.agent), reviewer.name)
    request.key_version = key_version
    if source.skipped:
        out("  " + source.skipped)
    try:
        await turn(reviewer, request)
    except asyncio.CancelledError:
        reviewer.interrupt()
        raise


def trust(ws, folder=None):
    """/trust: what this folder would load for each agent and whether the agent's own record
    trusts it. It asks nothing and changes nothing: each agent asks in its own terminal."""
    import trust as trust_mod
    folder = trust_mod.real(folder or ws.run_folder())
    for key, asks, names in ws.trust_facts(folder):
        said = {False: "trusts this folder", True: "will ask in its own terminal (/native)",
                None: "not known"}[asks]
        loads = f"loads {', '.join(names[:4])}" + (f" and {len(names) - 4} more" if len(names) > 4 else "") \
            if names else "loads nothing from here"
        out(f"  {agents.name(key)}: {said} - {loads}")
    out(f"  {folder} - nothing was changed")


def select_first_ready(ws, facts):
    ready = [row["id"] for row in facts if row["state"] == "ready"]
    native = next((key for key in ready if key in setup.INSTALL), None)
    if native and ws.agent not in ready and ws.agent in setup.INSTALL:
        ws.set_agent(native)
        out(f"  agent: {ws.name}")
    return bool(ready)


def check_agents(ws):
    """Login and model facts for each agent (line mode has no background: it waits once)."""
    out("  checking agents...", end="", flush=True)
    facts = setup.inspect(ws)
    out("\r" + " " * 22 + "\r", end="")
    if not select_first_ready(ws, facts):
        out(setup.text(facts))
        return False
    for key in agents.ids():
        status = ws.status(key)
        location = f" · found in {setup.short_path(os.path.dirname(status.path))}" if status.outside_path else ""
        out(f"  {status.name} {status.version}  {status.state}{location}"
              + (f": {status.reason}" if status.reason and status.state != "ready" else ""))
    return True


def _line_model_rows(ws):
    adapter = ws.adapter
    database = ws.db.execute("PRAGMA database_list").fetchone()[2]
    source = adapter.executable, os.environ.get("CLAUDE_CONFIG_DIR"), database
    if getattr(adapter, "_line_models_source", None) != source:
        if hasattr(adapter, "alias_seen"):
            rows = ws.db.execute("SELECT key, value FROM settings WHERE key LIKE ?",
                                 (f"alias-model:{adapter.id}:%",)).fetchall()
            adapter.alias_seen = {key.split(":", 2)[2]: value for key, value in rows}
        if hasattr(adapter, "scan_versions"):
            adapter.known_versions = adapter.scan_versions()
        adapter._line_models_source = source
    info = ws.agent_info()
    values = adapter.model_rows(info.model_aliases)
    current = (ws.entry_model if ws.entry_model is not None
               else sessions.setting(ws.db, f"model:{ws.agent}")) or ""
    rows = [("", "Default")]
    rows.extend((value, adapter.model_label(value)) for value in values)
    if current and not any(value == current or adapter.same_model(value, current) for value in values):
        rows.append((current, adapter.model_label(current)))
    return rows, current


def _line_model_score(query, label, value):
    query = query.casefold().lstrip("/")
    name = label.casefold()
    search = str(value).casefold()
    if query == search:
        return 600
    if search.startswith(query):
        return 500
    if name.startswith(query):
        return 500
    if query in name:
        return 400 - name.index(query)
    words = (name + " " + search).replace("/", " ").replace("-", " ").replace("_", " ").split()
    if any(word.startswith(query) for word in words):
        return 300
    if " " in query and query in " ".join(words):
        return 250
    position = 0
    for char in query:
        position = name.find(char, position)
        if position < 0:
            return None
        position += 1
    return 100 - position


def model_command(ws, argument):
    caps = ws.agent_info()
    if not caps.model:
        out("  " + caps.refusal("model"))
        return
    rows, current = _line_model_rows(ws)
    if not argument:
        default, _, _ = ws.model_defaults()
        for value, label in rows:
            detail = ("  " + (ws.adapter.model_label(default) if default else
                               f"your {ws.name} setting")) if not value else ""
            here = not current if not value else value == current or ws.adapter.same_model(value, current)
            out(f"  {label}{detail}" + ("  current" if here else ""))
        out("  other...  type a model name")
        return
    matches = [(-score, order, value) for order, (value, label) in enumerate(rows)
               if (score := _line_model_score(argument, label, value)) is not None]
    if not matches:
        out(f"  No model matches {argument!r}; unchanged.")
        return
    _, _, value = min(matches)
    ws.set_model(value)
    save_selection(ws)
    label = ws.adapter.model_label(value) if value else "default"
    out(f"  Model for this chat with {ws.name}: {label}, from your next message "
        f"(same session: it remembers the chat).")


async def show_usage(ws):
    for caps in ws.agents():
        if not caps.usage:
            continue
        await ws.refresh_usage(caps.id)
        status = ws.status(caps.id)
        left = usage.shows_left(caps.id)
        rows = usage.report_rows(status.usage)
        if not rows:
            out(f"  {status.name}  {status.usage_note or 'no reading yet'}")
        for row in rows:
            if row.get("reset"):
                words = "reset, no reading since"
            else:
                words = "limit reached" if usage.reached(row) else usage.percent_text(row["percent"], left)
                if when := usage.when_text(row["resets_at"]):
                    words += f" · resets {when}"
            out(f"  {status.name}  {usage.window_word(row['window'])} {words}")
        if credits := usage.plan_credits(ws.db, status):
            out(f"  {status.name}  credits {credits}")
    if limits := ws.compact_values():
        out(f"  compact at  {limits}")
    if cap := ws.tool_cap_label():
        out(f"  tool cap    Codex {cap}")


def first_open_session(db, conversation, rows):
    aliases = sessions.fresh_sessions(db, conversation)
    return next((sid for (sid,) in rows if aliases.get(sid, sid) == sid
                 and not sessions.setting(db, f"closed:{sid}")), None)


def save_selection(ws):
    if ws.thread.id:
        model = ws.entry_model if ws.entry_model is not None else ws.starting_model(ws.agent)
        target = [ws.session, ws.entry_choice, ws.agent, model or "", ws.effort() or ""]
        sessions.set_setting(ws.db, f"chat.target:{ws.thread.id}", json.dumps(target))


def resume_selected(ws, row):
    """The id names an entry, as its /sessions row shows: that entry opens and becomes the chat's
    saved recipient, with its saved model when it was the recipient already. An id whose entry
    is closed or was replaced opens the chat on its saved recipient."""
    db = ws.db
    conversation = row["conversation"] or row["native_id"]
    target = sessions.setting(db, f"chat.target:{conversation}") or ""
    try:
        target = json.loads(target)
    except ValueError:
        pass  # Older versions saved a bare session id or choice key.
    named = row["native_id"]
    if (sessions.fresh_sessions(db, conversation).get(named, named) == named
            and not sessions.setting(db, f"closed:{named}")):
        ws.resume(named)
        if (isinstance(target, list) and len(target) == 5 and target[0] == named
                and all(isinstance(value, str) for value in target[3:])):
            ws.entry_model, ws.entry_effort = target[3], target[4]
        save_selection(ws)
        return
    unused, options = None, None
    if isinstance(target, list) and len(target) == 5:
        sid, choice, agent, model, effort = target
        if isinstance(agent, str) and all(isinstance(value, str) for value in (model, effort)):
            options = model, effort
            if sid is None:
                unused = choice, agent, model, effort
        target = sid
    if isinstance(target, str) and target:
        sid = sessions.fresh_sessions(db, conversation).get(target, target)
        if sessions.conversation_of(db, sid) == conversation and not sessions.setting(db, f"closed:{sid}"):
            ws.resume(sid)
            if options is not None:
                ws.entry_model, ws.entry_effort = options
            return
        unused = next((entry for entry in sessions.unused_entries(db, conversation) if entry[0] == target), None)
    if unused is not None and agents.known(unused[1]):
        choice, agent, model, effort = unused
        if choice is None or not sessions.setting(db, choice):
            rows = db.execute("SELECT native_id FROM agent_sessions WHERE conversation=? AND agent=? "
                              "AND model=? ORDER BY updated DESC", (conversation, agent, model))
            if sid := first_open_session(db, conversation, rows):
                ws.resume(sid)
                ws.entry_model, ws.entry_effort = model, effort
                return
        ws.new_conversation()
        ws.set_agent(agent)
        ws.thread.id = conversation
        ws.entry_choice, ws.entry_model, ws.entry_effort = choice, model, effort
    else:
        ws.resume(row["native_id"])


def show_structure(ws, argument):
    if argument == "earlier":
        replies = history.evidence_replies(ws.db, ws.thread.id, limit=5, native_id=ws.session) if ws.session else []
        out("  Use /evidence structure N (1 = last reply in this entry).")
        for number, reply in enumerate(replies, 1):
            out(f"  {number}  {one_line(redact.terminal(reply['prompt'] or ''), 80)}")
        return
    if argument and (not argument.isdecimal() or len(argument) >= 10):
        out("  Use /evidence structure, /evidence structure N or /evidence structure earlier.")
        return
    number = int(argument or "1")
    replies = history.evidence_replies(ws.db, ws.thread.id, limit=number, native_id=ws.session) if ws.session else []
    if not 1 <= number <= len(replies):
        out("  No finished reply at that position in this entry.")
        return

    def leave(signum, _):
        raise SystemExit(128 + signum)

    handlers = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGHUP, signal.SIGTERM):
                if signal.getsignal(signum) == signal.SIG_DFL:
                    handlers[signum] = signal.signal(signum, leave)
        sections = reply_structure.for_reply(ws.db, replies[number - 1]["id"], ws.run_folder())
    except KeyboardInterrupt:
        out("\n  interrupted")
        return
    finally:
        for signum, handler in handlers.items():
            signal.signal(signum, handler)
    for title, rows in sections:
        out("  " + title)
        for label, value in rows:
            out(f"    {label + '  ' if label else ''}{value}")


def recover_turns(db, conversation=None):
    try:
        with db:
            count = history.recover_running_turns(db, conversation)
    except sqlite3.Error:
        return  # A later resume can retry a recovery the database did not accept.
    for _ in range(count):
        out("  " + history.TURN_NEVER_FINISHED)


def find_command(ws, argument, hits):
    words = argument.split()
    if words[:1] == ["attach"]:
        slot, draft = find_draft(ws)
        pick = words[1] if len(words) == 2 else ""
        if pick == "off":
            saved = draft.get("attachment")
            if saved is None or not saved.get("quote"):
                out("  No earlier turn is attached.")
            elif save_find_attachment(ws, slot, draft, None):
                out("  Earlier turn removed.")
            return hits
        number = int(pick) if re.fullmatch(r"[0-9]{1,3}", pick) else 0
        if not 1 <= number <= len(hits):
            out("  Give a number from the last /find list.")
            return hits
        item = saved_find.attachment(ws.db, hits[number - 1])
        if save_find_attachment(ws, slot, draft, item):
            out(f"  Attached earlier turn · {saved_find.quote_label(item, short=True)} · {saved_find.quote_size(item)}")
        return hits
    if match := re.fullmatch(r"open(?:\s+(\d{1,3}))?", argument):
        number = int(match[1]) if match[1] else 0
        if not 1 <= number <= len(hits):
            out("  Give a number from the last /find list.")
            return hits
        hit = hits[number - 1]
        chat, row = saved_find.saved_turn(ws.db, hit)
        if row is None:
            out("  " + saved_find.UNAVAILABLE)
            return hits
        entries = saved_find.chat_entries(ws.db, chat)
        open_ids = [entry["session"] for entry in entries]
        aliases = sessions.fresh_sessions(ws.db, hit.conversation)
        target = sessions.setting(ws.db, f"chat.target:{hit.conversation}")
        if target:
            try:
                target = json.loads(target)
            except ValueError:
                pass  # Older chats store a bare session id.
        _, draft = find_draft(ws, conversation=hit.conversation)
        for choice in (draft.get("recipient"), target, chat["last_session"], *open_ids):
            if isinstance(choice, str):
                sid = aliases.get(choice, choice)
                if sid in open_ids:
                    ws.resume(sid, remember=False)
                    break
            elif isinstance(choice, list) and len(choice) == 5:
                sid, unused, agent, model, effort = choice
                sid = aliases.get(sid, sid) if isinstance(sid, str) else None
                if sid in open_ids:
                    ws.resume(sid, remember=False)
                    break
                matching = next((entry["session"] for entry in entries
                                 if entry["agent"] == agent and entry["model"] == model), None)
                if matching:
                    ws.resume(matching, remember=False)
                    break
                if not sid and isinstance(agent, str) and agents.known(agent) and not (
                        getattr(agents.get(agent), "retired", False)
                        or sessions.setting(ws.db, f"closed-unused:{hit.conversation}:{agent}")):
                    ws.new_conversation()
                    ws.thread.id = hit.conversation
                    ws.agent, ws.entry_choice, ws.entry_model, ws.entry_effort = agent, unused, model, effort
                    break
        model = f" {ws.entry_model}" if ws.entry_model else ""
        out(f"  Opened {hit.chat_name} · {hit.date} · agent: {ws.name}{model}")
        out(f"  Find match · {hit.speaker} · {hit.snippet}")
        if hit.replaced:
            out("  replaced by an edit")
        label = saved_find.entry_labels(ws.db, chat, {hit.native_id: (row["agent"], row["model"])})
        for source in saved_find.sources(ws.db, hit.turn_id, label[hit.native_id], show_attachment=True):
            if source.speaker:
                out(f"  {source.speaker}")
            out(source.text)
        return hits
    try:
        query = saved_find.parse(argument)
    except ValueError as exc:
        out(f"  {exc}")
        return []
    if not query.terms:
        for line in saved_find.HELP:
            out("  " + line)
        return []
    cancelled = threading.Event()
    try:
        database = saved_find.source_database(ws.db)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="find") as worker:
            scan = worker.submit(saved_find.scan, database, query, ws.thread.id, cancelled)
            try:
                results = scan.result()
            except KeyboardInterrupt:
                cancelled.set()
                out("\n  Search cancelled.")
                return []
    except sqlite3.Error:
        out("  Could not read the saved turns. Try /find again.")
        return []
    out("  " + results.heading)
    for number, hit in enumerate(results.hits, 1):
        out(f"  {number}. {hit.label}\n     {hit.snippet}")
    return results.hits


def find_draft(ws, *, conversation=None):
    conversation = conversation or ws.thread.id
    if conversation:
        slot = f"draft:chat:{conversation}"
    else:
        slot = "draft:folder:" + sha256(os.fsencode(ws.path)).hexdigest()
    value = sessions.draft_original(ws.db, slot, sessions.setting(ws.db, slot))
    try:
        draft = json.loads(value) if value else {}
    except ValueError:
        draft = {}
    return slot, draft


def save_find_attachment(ws, slot, draft, item):
    draft = {"text": "", "parked": [], **draft, "attachment": item}
    value = (json.dumps(stored(redact.deep(draft)))
             if any(draft[key] for key in ("text", "parked", "attachment")) else None)
    if sessions.write_draft(ws.db, slot, value, original=json.dumps(draft) if ws.thread.id or draft["text"] else None):
        return True
    out("  Could not save the earlier turn attachment. Try again.")
    return False


def run(db, *, restart=None):
    from line_input import TerminalInput
    import watch_service
    watch_service.start_in_background()
    reader = TerminalInput() if sys.stdin.isatty() and sys.stdout.isatty() else None
    window = waiting.Window(db)
    update = build_update.BuildUpdate(notify=None if reader else lambda row: out("\n  " + row, flush=True))

    def leave(signum, _frame):
        raise SystemExit(128 + signum)

    handlers = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGTERM, signal.SIGHUP):
                handlers[number] = signal.signal(number, leave)
        with reader.mode() if reader else nullcontext():
            _run_lines(db, reader, window, update, restart)
    finally:
        update.close()
        try:
            if reader:
                reader.flush_edit()
        finally:
            window.close()
            for number, handler in handlers.items():
                signal.signal(number, handler)


def _run_lines(db, reader, window, update, restart):
    def run_async(operation):
        async def run_with_wakes():
            loop = asyncio.get_running_loop()
            tick = None

            def look():
                nonlocal tick
                poll_wakes()
                tick = loop.call_later(.5, look)

            tick = loop.call_soon(look)
            try:
                return await (reader.collect(operation) if reader else operation)
            finally:
                tick.cancel()

        return asyncio.run(run_with_wakes())

    def send_line(prompt):
        nonlocal wake_read, next_wake
        try:
            return send(ws, prompt, run_async)
        finally:
            wake_read = None
            wake_messages.clear()
            if next_wake:
                next_wake = time.monotonic()
            update.check_soon()

    ws = Workspace(db)
    selected = {}
    hits = []
    draft = ""
    out(f"XFRAME {VERSION}  {tilde(ws.path)}  agent: {ws.name}  (/help)", flush=True)
    recover_turns(db)
    waiting_for_setup = not check_agents(ws)
    recovered = []
    next_agent = None
    editing = None
    wake_opened = time.time()
    wake_chat = None
    wake_read = None
    next_wake = 0
    wake_messages = []
    wake_recipient = None

    def wake_name(request):
        return agents.name(request["agent"])

    def poll_wakes():
        nonlocal wake_chat, wake_read, next_wake
        if wake_chat != ws.thread.id:
            wake_chat = ws.thread.id
            wake_read, next_wake = None, 0
            wake_messages.clear()
            window.show_chat(wake_chat, wake_opened)
        if wake_read is not None and wake_read.done():
            wake_messages[:] = wake_read.result()
            wake_read = None
        if wake_read is None and time.monotonic() >= next_wake and wake_chat:
            first = next_wake == 0
            next_wake = time.monotonic() + wake.SECONDS
            path = wake.database_path(db)
            future = wake_read = Future()
            chat, opened = wake_chat, wake_opened
            threading.Thread(target=lambda: future.set_result(wake.scan(path, chat, opened, first=first)),
                             daemon=True, name="chat-wakes").start()

    def take_wake(ready=True):
        poll_wakes()
        if not (ready and wake_messages) or recovered or editing is not None or find_draft(ws)[1].get("attachment"):
            return None
        live = {request["token"] for request in wake.pending(db, wake_chat)}
        while wake_messages:
            if (message := wake_messages.pop(0)).token in live:
                return message
        return None

    def send_wake(message):
        nonlocal wake_recipient
        recipient = Workspace(db, ws.path)
        try:
            recipient.resume(message.native_id, remember=False)
            wake_recipient = recipient
            if reader:
                message.can_send = lambda: not reader.draft_waiting()
            send(recipient, message, run_async)
        except ProtocolError:
            pass        # changed, busy in another window or unable to start; it stays pending if unclaimed
        finally:
            wake_recipient = None
            update.check_soon()

    def read_stream(draft):
        if draft or not wake_chat:
            return input_line(draft)
        line = Future()

        def read():
            try:
                line.set_result(input_line(draft))
            except BaseException as exc:
                line.set_exception(exc)

        threading.Thread(target=read, daemon=True, name="line-input").start()
        while True:
            try:
                return line.result(timeout=.1)
            except TimeoutError:
                if (message := take_wake()) is not None and not line.done():
                    send_wake(message)

    def target():
        if next_agent and next_agent != ws.agent:
            rows = db.execute("SELECT native_id FROM agent_sessions WHERE conversation=? AND agent=? "
                              "ORDER BY updated DESC", (ws.thread.id, next_agent))
            return [first_open_session(db, ws.thread.id, rows), None, next_agent, "", ""]
        return [ws.session, ws.entry_choice, ws.agent, ws.entry_model, ws.entry_effort]

    def enter_line(words):
        nonlocal next_agent
        command = words.strip().partition(" ")[0]
        if command == "/restart":  # Enter was pressed while a reply was printing.
            out("  " + build_update.BUSY, flush=True)
            return None
        if editing is not None:
            return words
        if command in agents.commands(LINE_COMMANDS):
            next_agent = agents.commands(LINE_COMMANDS)[command]
        if not words.strip() or command.startswith("/") and not command.startswith("//"):
            return words
        slot, saved = find_draft(ws)
        item = saved.get("attachment")
        wire = words.lstrip()[1:] if command.startswith("//") else words
        msg = plain_prompt(wire, words, item)
        try:
            return window.put(ws, target(), msg, clear_draft=(slot, sessions.setting(db, slot)))
        except (ProtocolError, sqlite3.Error) as exc:
            out(f"Could not save your waiting message. Your draft is still here. {exc}")
            reader.keys.appendleft(("restore", words))
            return None

    def edit_line(words):
        if ws.task is not None or saved_find.command(words):
            return
        slot, saved = find_draft(ws)
        if words == saved.get("text", ""):
            return
        saved.update(text=words, recipient=target())
        save_find_attachment(ws, slot, saved, saved.get("attachment"))

    def open_waiting():
        nonlocal recovered
        recovered = window.open(ws.thread.id)
        if elsewhere := window.elsewhere(ws.thread.id):
            out(f"  {elsewhere} waiting in another window")
        if recovered:
            out(waiting.banner(len(recovered)))
            for dest, msg in recovered:
                state = "delivery unconfirmed · " if msg.uncertain else ""
                out(f"  {agents.name(dest[2])}  {state}{one_line(redact.terminal(msg.shown), 90)}")
        return find_draft(ws)[1].get("text", "")

    def select_target(dest):
        if not dest:
            return
        if dest[0]:
            ws.resume(dest[0])
        else:
            chat = ws.thread.id
            ws.set_agent(dest[2])
            ws.thread.id = chat
            ws.entry_choice, ws.entry_model, ws.entry_effort = dest[1], dest[3], dest[4]

    def recover_draft():
        nonlocal recovered, editing
        if editing is not None:
            editing = None
            return ""
        if recovered:
            reader.flush_edit()
            slot, previous = find_draft(ws)
            saved = window.to_draft(slot, previous, recovered)
            if saved is None:
                out("Could not save your draft. Your messages are still waiting.")
                return
            recovered = []
            select_target(saved.get("recipient"))
            return saved["text"]
        if not reader.draft_text and (request := wake.cancel_due(db, ws.thread.id)):
            out(f"\n  Wake for {wake_name(request)} canceled.", flush=True)

    def recall_parked():
        if ws.busy:
            return
        slot, saved = find_draft(ws)
        if saved.get("parked") and not saved.get("attachment"):
            words, item = saved["parked"].pop(0)
            dest = saved["parked_targets"].pop(0) if saved.get("parked_targets") else None
            saved.update(text=words, attachment=item, recipient=dest)
            if save_find_attachment(ws, slot, saved, item):
                select_target(dest)
                return words

    if reader:
        reader.on_parked = recall_parked
        reader.collecting = lambda: ws.busy or wake_recipient is not None and wake_recipient.busy
        reader.on_enter, reader.on_edit, reader.on_escape = enter_line, edit_line, recover_draft
    if restart is not None and "entry" in restart:
        try:
            if restart["entry"][2] not in agents.ids():
                raise ValueError("an entry of an agent this build does not have")
            ws.thread.id = restart.get("chat")
            select_target(restart["entry"])
            ws.entry_model, ws.entry_effort = restart["entry"][3:]
            out("  " + build_update.RESTARTED, flush=True)
        except Exception:               # handed over by another build in a shape this one cannot use
            out("  restarted · the chat could not be reopened here, /sessions has it", flush=True)
    elif chat := window.latest(ws.path):
        row = db.execute("SELECT native_id FROM agent_sessions WHERE conversation=? ORDER BY updated DESC LIMIT 1",
                         (chat,)).fetchone()
        if row:
            ws.resume(row[0])
        else:
            ws.thread.id = chat
    draft = open_waiting()
    import machine_watch
    machine = machine_watch.monitor(ws.path)

    waiting_alerts = []

    def machine_look():
        try:
            alerts = machine.tick()
        except Exception:
            alerts = []
        for alert in alerts:
            waiting_alerts.append(alert)
            if alert.mine:
                machine_watch.notice(alert)
        return alerts

    def machine_watcher():
        # Plain mode cannot write into a line that is being typed. While it waits at the prompt (or a
        # reply runs) a warning rings the bell and sends the desktop notice at once; its row is printed
        # before the next prompt.
        while True:
            time.sleep(10)
            if machine_look():
                try:
                    sys.stderr.write("\a")
                    sys.stderr.flush()
                except OSError:
                    pass

    def machine_words():
        """The rows the machine watch has to say, before the next prompt."""
        if machine:
            machine_look()
        while waiting_alerts:
            out(f"! {waiting_alerts.pop(0).text}")

    if machine:
        threading.Thread(target=machine_watcher, daemon=True, name="machine-watch").start()

    update_said = False

    def update_notice():
        nonlocal update_said
        if not update_said and (row := update.notice):
            update_said = True
            return row

    while True:
        try:
            machine_words()
            poll_wakes()
            entry = (reader.read(draft, notice=update_notice if update.program else None,
                                 idle=take_wake if wake_chat else None)
                     if reader else read_stream(draft))
            if isinstance(entry, wake.Message):
                send_wake(entry)
                continue
            draft = ""
        except (EOFError, KeyboardInterrupt):
            out()
            return
        if not reader and sys.stdin.isatty() and len(entry.encode(
                sys.stdin.encoding or "utf-8", sys.stdin.errors or "replace")) == 4095:
            out("  Warning: this line may have been cut by the terminal.")
        expected_review = key_version = None
        if reader and entry is reader.REVIEW:
            row = (review.key_row(db, ws.thread.id, ws.session)
                   if ws.session and ws.task is None and not review.job_active(db, ws.thread.id) else None)
            if row and ws.thread.shown_reviews.get(row.turn) != row.version:
                show_review_row(ws, row, plain=False)
                out("  " + review.ROW_CHANGED)
                continue
            if not row or row.action is None:
                out("  No review action is waiting on this reply.")
                continue
            expected_review, key_version = row.turn, row.version
            entry = "/review " + row.action
        typed = entry
        entry = entry.strip()
        if search := saved_find.command(entry):
            command, argument = "/find", search[0]
        else:
            command, _, argument = entry.partition(" ")
            argument = argument.strip()
        known_command = command in LINE_COMMANDS or command in agents.commands(LINE_COMMANDS)
        if editing is not None and not known_command:
            target_edit = editing
            editing = None
            if typed == target_edit.words:
                out("  Your message is unchanged. Nothing was sent.")
                continue
            try:
                result = send_line(edit.Send(typed, edit.with_changes(db, target_edit)))
                if isinstance(result, edit.Finished) and result.ordinary:
                    draft = typed
            except edit.CannotGoBack as exc:
                out("  " + str(exc))
                draft = typed
            continue
        if recovered and not getattr(typed, "waiting_id", None) and not entry.lstrip().startswith("/"):
            edit_line(typed)
            dest, msg = recovered[0]
            try:
                select_target(dest)
                send_line(msg)
            except ProtocolError as exc:
                out(str(exc))
            if not db.execute("SELECT 1 FROM waiting_messages WHERE id=?", (msg.waiting_id,)).fetchone():
                recovered.pop(0)
            if recovered:
                out(waiting.banner(len(recovered)))
            draft = typed
            continue
        try:
            if getattr(typed, "waiting_id", None):
                send_line(typed)
                continue
            if reader and (command in LINE_COMMANDS or command in agents.commands(LINE_COMMANDS)):
                slot, saved = find_draft(ws)
                previous = saved.get("text", "")
                if previous.lstrip().startswith("/") and typed.startswith(previous):
                    saved["text"] = ""
                    save_find_attachment(ws, slot, saved, saved.get("attachment"))
            if command in ("/exit", "/quit"):
                return
            if command == "/restart":
                if recovered or (reader and any(getattr(line, "waiting_id", None) for line in reader.lines)):
                    out("  " + build_update.BUSY)
                    continue
                update.ready.wait()
                state = {"chat": ws.thread.id,
                         "entry": [ws.session, ws.entry_choice, ws.agent, ws.entry_model, ws.entry_effort]}
                with reader.mode(False) if reader else nullcontext():
                    try:
                        update.restart(state)
                    except OSError:
                        pass
                out("  " + build_update.FAILED)
            elif command == "/help":
                out(HELP.replace("{agents}", "  ".join(agents.commands(LINE_COMMANDS))))
            elif command == "/wake":
                for words in wake.command(db, ws.thread.id, argument, wake_name):
                    out("  " + words)
            elif command == "/model":
                model_command(ws, argument)
            elif command == "/setup":
                facts = setup.inspect(ws)
                out(setup.text(facts))
            elif command == "/new":
                window.leave()
                ws.new_conversation()
                wake_opened = time.time()
                draft = find_draft(ws)[1].get("text", "")
                recovered.clear()
                selected.clear()
                out(f"  new chat with {ws.name}")
            elif command in ("/agent", "/agents"):
                out(f"  {command} is gone: switch agents with " + " or ".join(agents.commands(LINE_COMMANDS)))
            elif command in agents.commands(LINE_COMMANDS):
                key = agents.commands(LINE_COMMANDS)[command]
                status = ws.status(key)
                if status.state in ("not installed", "not logged in", "cannot start"):
                    out(f"  not switched: {agents.name(key)} is {status.state}"
                        + (f" ({status.reason})" if status.reason else ""))
                else:
                    if key != ws.agent:
                        conversation = ws.thread.id if ws.task is None else None
                        if conversation and ws.session:
                            selected[ws.agent] = ws.session
                        ws.set_agent(key)
                        ws.entry_model = ws.entry_effort = None
                        if conversation:
                            ws.thread.id = conversation
                            rows = db.execute("SELECT native_id FROM agent_sessions WHERE conversation=? AND agent=? "
                                              "AND task_id IS NULL ORDER BY native_id=? DESC, updated DESC, rowid DESC",
                                              (conversation, key, selected.get(key)))
                            session = first_open_session(db, conversation, rows)
                            if session is not None:
                                ws.resume(session)
                            else:
                                choice = next((row for row in sessions.unused_entries(db, conversation)
                                               if row[1] == key), None)
                                if choice is not None:
                                    ws.entry_choice, _, ws.entry_model, ws.entry_effort = choice
                    next_agent = None
                    save_selection(ws)
                    out(f"  agent: {ws.name}")
            elif command == "/sessions":
                counts = review.open_counts(db)
                for row in ws.all_sessions()[:20]:
                    name = sessions.conversation_name(ws.db, row["conversation"] or row["native_id"])
                    label = review.open_label(counts.get(row["conversation"] or row["native_id"]))
                    out(f"  {row['native_id'][:8]}  {agents.name(row['agent']):<12} "
                          f"{one_line(name, 50):<50}  {relative_time(row['updated'])}" + (" · " + label if label else ""))
            elif command == "/find":
                previous = ws.thread.id
                hits = find_command(ws, argument, hits)
                if ws.thread.id != previous:
                    window.leave()
                    draft = open_waiting()
                    selected.clear()
                    wake_opened = time.time()
            elif command == "/compact-at":
                out(run_async(ws.compact_at(argument)))
            elif command == "/tool-cap":
                out(ws.tool_cap(argument))
            elif command == "/metrics":
                import metrics
                out(metrics.render(metrics.report(db, ws.run_folder())))
            elif command == "/machine":
                out(machine.report() if machine else "No machine readings here.")
            elif command == "/workers":
                import worker_book
                try:
                    out(worker_book.show(db.execute("PRAGMA database_list").fetchone()[2], argument, seconds=8.0,
                                         width=shutil.get_terminal_size().columns if sys.stdout.isatty() else None))
                except Exception:
                    out("xframe cannot read the worker book.")
            elif command == "/usage":
                run_async(show_usage(ws))
            elif command == "/resume":
                matches = [r for r in ws.all_sessions() if argument and r["native_id"].startswith(argument)]
                if len(matches) != 1:
                    out("  give a unique id prefix from /sessions")
                else:
                    previous = ws.thread.id
                    resume_selected(ws, matches[0])
                    if ws.thread.id != previous:
                        window.leave()
                        selected.clear()
                        wake_opened = time.time()
                    recover_turns(db, ws.thread.id)
                    draft = open_waiting()
                    name = sessions.conversation_name(ws.db, ws.thread.id)
                    count = len(history.conversation_turns(db, ws.thread.id))
                    turns = "1 saved turn. The full screen shows it." if count == 1 else (
                        f"{count} saved turns. The full screen shows them.")
                    out(f"  resumed {ws.name}: {one_line(name, 60)}. {turns}")
                    opened = list(review.open_reviews(db, ws.thread.id))
                    if label := review.open_label(len(opened)):
                        out("  " + label)
                    shown = set()
                    for _, root, _ in opened:
                        _, payload, source = review.chain_row(db, ws.thread.id, root)
                        result = json.loads(payload)
                        show_review_row(ws, review.KeyRow(source, result), plain=not reader)
                        shown.add(source)
                    selected_row = review.key_row(db, ws.thread.id, ws.session)
                    if selected_row and selected_row.turn not in shown and not review.job_active(db, ws.thread.id):
                        show_review_row(ws, selected_row, plain=not reader)
                    for line in chat_memory.question_lines(db, ws.thread.id, actions=True):
                        out(line)
                    if sessions.fresh_was_cut(db, ws.thread.id, ws.session):
                        out(fresh.previous(ws.name))
            elif command == "/evidence":
                topic, _, position = argument.partition(" ")
                if topic == "structure":
                    show_structure(ws, position.strip())
                elif argument in ("", "mcp", "hooks") or argument.isdecimal() and len(argument) < 10:
                    if argument.isdecimal():
                        number = int(argument)
                        replies = (history.evidence_replies(db, ws.thread.id, limit=number, native_id=ws.session,
                                                            entry_history=True, finished_only=False) if ws.session else [])
                        turn_id = replies[number - 1]["id"] if 1 <= number <= len(replies) else None
                    else:
                        turn_id = review.latest_id(db, ws.thread.id, ws.session, include_unfinished=True)
                    if turn_id is not None:
                        group = topic if topic in ("mcp", "hooks") else None
                        for title, rows in chat_evidence.saved_details(db, turn_id, group=group,
                                                                       expand=argument.isdecimal()):
                            out("  " + title)
                            for label, value in rows:
                                out(f"    {label}  {value}")
                        if not group:
                            for line in review.lines(db, turn_id, history.evidence_review_events(db, turn_id)):
                                out("  " + line)
                    else:
                        out("  No reply at that position.")
                else:
                    out("  Use /evidence or /evidence N (1 = last reply).")
                    if argument == "earlier":
                        replies = (history.evidence_replies(db, ws.thread.id, limit=5, native_id=ws.session,
                                                            entry_history=True, finished_only=False) if ws.session else [])
                        for number, reply in enumerate(replies, 1):
                            label = chat_evidence.outcome_label(reply["outcome"])
                            prompt = one_line(redact.terminal(reply["prompt"] or ""), 80)
                            out(f"  {number}  {prompt}" + (f" · {label}" if label else ""))
            elif command == "/review":
                try:
                    run_async(review_command(ws, argument, expected=expected_review, key_version=key_version))
                except review.RowChanged:
                    show_review_row(ws, review.key_row(db, ws.thread.id, ws.session), plain=not reader)
                    out("  " + review.ROW_CHANGED)
                except KeyboardInterrupt:
                    out("\n  interrupted")
                finally:
                    update.check_soon()
            elif command == "/constraints":
                out(run_async(ws.constraints(argument)))
            elif command == "/aware":
                out(aware.command(db, argument))
            elif command == "/skills":
                out(run_async(skills.command(db, ws.run_folder(), argument)))
            elif command == "/knowledge":
                text, _ = knowledge.command(db, ws.run_folder(), argument, ws.adapter.process_path)
                out(text)
            elif command == "/catchup":
                words = catchup.send_words(argument)
                if argument != "show" and words is None:
                    out(catchup.USAGE)
                elif ws.task is not None or catchup.team_active(db, ws.thread.id):
                    if words:
                        draft = return_catchup_words(ws, words, None)
                    out(catchup.CHAT_ONLY)
                elif words is not None:
                    result = (send_line(catchup.Send(words, ws.name)) if ws.thread.id else
                              catchup.NothingToSend(f"No chat is open for {redact.terminal(ws.name)}."))
                    if isinstance(result, catchup.NothingToSend):
                        if result.text == catchup.CHAT_ONLY:
                            if words:
                                draft = return_catchup_words(ws, words, None)
                            out(result.text)
                        elif words:
                            draft = return_catchup_words(ws, words, catchup.EMPTY_WITH_WORDS)
                        else:
                            out(result.text)
                elif not ws.thread.id:
                    out(f"No chat is open for {redact.terminal(ws.name)}.")
                else:
                    preview = catchup.load(db, ws.thread.id, ws.session, ws.name, show_awareness=True)
                    out(review.catchup_display(preview), tab=None)
            elif command == "/fresh":
                try:
                    asyncio.run(fresh_command(ws, argument, reader))
                except KeyboardInterrupt:
                    out("\n" + fresh.previous(ws.name))
                finally:
                    update.check_soon()
            elif command == "/edit":
                try:
                    editing = edit.latest(db, ws.thread.id, ws.session)
                except edit.CannotGoBack as exc:
                    out("  " + str(exc))
                else:
                    draft = editing.words
                    out(f"  editing your last message to {ws.name} · enter sends the new text · "
                        "esc keeps the old one")
            elif command == "/trust":
                trust(ws)
            elif command == "/native":
                argv, cwd, lock = run_async(ws.prepare_native())
                started = time.monotonic()
                with reader.mode(False) if reader else nullcontext():
                    code, tail = sessions.run_native(argv, cwd, tuple(h.fileno() for h in lock.handles),
                                                     echo_stderr=False)
                seconds = time.monotonic() - started
                grew, _ = ws.finish_native(lock, code, seconds)
                if code and (detail := sessions.native_error_tail(tail)):
                    out("  " + detail.replace("\n", "\n  "))
                what = "continued in" if grew else "opened"
                out(f"  {what} {agents.name(ws.agent)}'s terminal, exit {code}, {seconds:.0f}s"
                      + (", nothing was sent" if grew is False else ""))
                from agents.base import closed_line
                if closed_line(sessions.last_closed):
                    out("  " + closed_line(sessions.last_closed))
                run_async(ws.ensure_checked(ws.agent, True))      # it may have logged in or out there
            elif (command.startswith("/") and not ("/" in command[1:] or "." in command or "~" in command)
                  and not run_async(skills.known_slash(ws.run_folder(), command))):
                out(f"  {command} is not a command (/help lists them); start with // to send it as a message")
            else:
                if waiting_for_setup:
                    facts = [setup.fact(ws.status(key)) for key in agents.ids()]
                    waiting_for_setup = not select_first_ready(ws, facts)
                slot, saved = find_draft(ws)
                item = saved.get("attachment")
                sent = typed.lstrip()[1:] if entry.startswith("//") else typed
                if item:
                    send_line(plain_prompt(sent, typed, item))
                    latest_slot, latest = find_draft(ws)
                    if latest.get("attachment") == item:
                        if latest.get("text") == typed:
                            latest["text"] = ""
                        save_find_attachment(ws, latest_slot, latest, None)
                    continue
                if entry:
                    edit_line("")
                    send_line(sent)
        except ProtocolError as exc:
            from workspace import NeedsTrust
            if isinstance(exc, NeedsTrust) and exc.state == "ask":
                out(f"  {exc} Type /native to open its own terminal and answer it there, then send "
                    f"your message again (it was not sent).")
            else:
                out(f"  {str(exc).replace('ctrl+t', '/native').replace(' Answer below.', '')}")
            if isinstance(exc, saved_find.QuoteUnavailable) and command != "/find":
                draft = typed
            if command == "/catchup" and words:
                draft = return_catchup_words(ws, words, "Nothing was sent")
