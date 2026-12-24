"""A short record of what happened since an entry last heard from this chat."""

import dataclasses
from dataclasses import dataclass
import sqlite3

import agents
import catchup
import chat_memory
import chat_evidence
import history
from quoted_text import quote
import reply_pack
import review
import sessions
import worker_note

LIMIT = 1200
CUE = ('xframe keeps a searchable record of earlier work in this folder by both agents: '
       'run xframe find "words" when earlier work matters.')
CUE_ROW = "xframe added a note: how to search your earlier chats"
RECALL = ('This chat was compacted, so details of its earlier turns may be missing from your context. xframe kept '
          'every turn in full{turns}. Before you rely on an earlier decision, command, result or instruction that '
          'you cannot see, run xframe find "words", or xframe find --turn N to read one turn.')
RECALL_ROW = "lookup cue sent again (chat compacted)"


def enabled(db):
    return sessions.setting(db, "aware", "on") == "on"


def command(db, argument):
    option = argument.strip().lower()
    if option in ("on", "off"):
        sessions.set_setting(db, "aware", option)
    elif option:
        return "Use /aware, /aware on, or /aware off."
    return f"Awareness is {'on' if enabled(db) else 'off'}."


async def with_workers(db, native_id, addition):
    try:
        if not enabled(db):
            return addition
    except sqlite3.Error:
        return addition
    note = await worker_note.prepare(db, native_id)
    return dataclasses.replace(addition or Added("", (), "", False), workers=note) if note else addition


def session_needs_cue(db, native_id):
    return bool(sessions.setting(db, f"aware.session:{native_id}")) and not db.execute(
        """SELECT 1 FROM turns t JOIN turn_events e ON e.turn_id=t.id
           WHERE t.native_id=? AND e.kind='user' AND json_extract(e.payload, '$.aware_cue')
           LIMIT 1""", (native_id,)).fetchone()


def compacted_since_cue(db, native_id):
    """True when this agent session was compacted after the last lookup line it was given."""
    compacted, told = db.execute(
        """SELECT max(CASE WHEN e.kind='notice' AND json_extract(e.payload, '$.compaction.boundary_id') IS NOT NULL
                           THEN e.id END),
                  max(CASE WHEN e.kind='user' AND json_extract(e.payload, '$.aware_cue') THEN e.id END)
           FROM turns t JOIN turn_events e ON e.turn_id=t.id
           WHERE t.native_id=? AND e.kind IN ('notice', 'user') AND json_valid(e.payload)""", (native_id,)).fetchone()
    return compacted is not None and (told is None or compacted > told)


def recall_line(db, native_id):
    first, last = db.execute("SELECT min(id), max(id) FROM turns WHERE native_id=?", (native_id,)).fetchone()
    turns = "" if first is None else (f" (its turn here is number {first})" if first == last else
                                      f" (its turns here have numbers from {first} to {last})")
    return RECALL.format(turns=turns)


@dataclass(frozen=True)
class Added:
    block: str
    ids: tuple
    row: str
    cue: bool
    recall: str = ""        # the lookup line for a compacted chat; it takes the place of the first-message line

    memory: chat_memory.Block = chat_memory.Block()
    boundary: int = 0
    workers: worker_note.Note | None = None

    @property
    def line(self):
        return self.recall or (CUE if self.cue else "")

    def append(self, prompt):
        return "\n\n".join(filter(None, (str(prompt), self.block, self.memory.text, self.line, self.worker_text)))

    @property
    def worker_text(self):
        return self.workers.text if self.workers else ""

    def saved(self):
        return {**({"aware_turns": self.ids, "aware_row": self.row} if self.ids else {}),
                **({"aware_cue": True} if self.cue else {}),
                **({"aware_recall": True} if self.recall else {}),
                **({"memory_kept": self.memory.kept} if self.memory.kept is not None else {}),
                **({"memory_questions": True} if self.memory.questions_only else {}),
                **({"memory_text": self.memory.text} if self.memory.text else {}),
                **({"memory_boundary": self.boundary} if self.boundary else {}),
                **({"workers_note": self.workers.saved()} if self.workers else {})}

    @property
    def shown(self):
        return saved_row(self.saved())


def saved_row(asked):
    row = asked.get("aware_row") or ""
    if asked.get("aware_recall"):
        row = f"{row} · {RECALL_ROW}" if row else RECALL_ROW
    elif not row and asked.get("aware_cue"):
        row = CUE_ROW
    delivered = asked.get("pack_summary", {}) if asked.get("pack_delivered") else asked
    kept = delivered.get("memory_kept")
    question_row = delivered.get("memory_questions")
    if kept == 0 and "memory_questions" not in delivered:
        # Older builds also saved zero for empty deliveries. Recover what was sent.
        block = asked.get("memory_text", "")
        if asked.get("pack_delivered"):
            block = asked.get("fresh_prompt") or asked.get("catchup_prompt", block)
        if "Active owner rules, newest first." not in block:
            question_row = question_row or "Open · " in block and "question from" in block
            kept = None
    memory_row = "kept: your open questions" if question_row else ""
    if kept is not None:
        memory_row = f"kept: {kept} of your rules"
    workers = asked.get("workers_note")
    worker_row = ""
    if workers:
        paused = f", {workers['paused']} paused" if workers.get("paused") else ""
        worker_row = f"workers note sent · {workers['running']} running{paused}, {workers['ended']} ended"
    return " · ".join(filter(None, (memory_row, row, worker_row)))


class EchoFilter:
    """Keep an exact copy of attached context out of the agent's displayed reply."""

    def __init__(self):
        self.parts = []
        self.pending = ""

    def add(self, addition):
        for part in (addition.block, addition.memory.text, addition.line, addition.worker_text):
            self.add_block(part)

    def add_block(self, part):
        if part and part not in self.parts:
            self.parts.extend(("\n\n" + part, part))

    def strip(self, text):
        for part in self.parts:
            text = text.replace(part, "")
        return text

    def feed(self, chunk):
        if not self.parts:
            return chunk
        text = self.strip(self.pending + chunk)
        cut = len(text)
        # Hold a suffix that can still complete an exact echo in the next chunk.
        for part in self.parts:
            start = text.find(part[0], max(0, len(text) - len(part) + 1))
            while 0 <= start < cut:
                if part.startswith(text[start:]):
                    cut = start
                    break
                start = text.find(part[0], start + 1)
        self.pending = text[cut:]
        return text[:cut]

    def end(self):
        tail, self.pending = self.pending, ""
        return tail


def owner_words(asked):
    if "memory_owner_words" in asked:
        return asked["memory_owner_words"]
    if asked.get("fresh_divider"):
        return asked.get("fresh_words", "")
    if "catchup_turns" in asked:
        return catchup.sent_words(asked)
    return reply_pack.owner_words(asked)


@dataclass
class Facts:
    owner: str
    answer: str
    files: list
    commands: list
    verdicts: list
    files_recorded: bool = True
    commands_recorded: bool = True
    overlap: bool = False


def facts(db, turn_id):
    prompts = [asked for _, asked in history.user_messages(db, turn_id)]
    book = history.reply_evidence(db, turn_id) or {}
    verdicts = list(history.chat_reviews(db, turn_id))
    if prompts and (source := prompts[0].get("review_turn")):
        verdicts.extend(review.results_for(db, source, turn_id))
    commands = book.get("commands")
    commands_recorded = commands is not None
    if commands is None:
        commands = chat_evidence.commands(db, turn_id, {})
        for cmd in commands:
            cmd["check"] = chat_evidence.is_check(command_text(cmd), cmd.get("exit_code"))
    claim = history.final_answer(db, turn_id)
    answer = reply_pack.answer_text(claim) if claim else ""
    return Facts(
        "\n".join(filter(None, (owner_words(asked) for asked in prompts))),
        answer,
        file_names(book), commands, verdicts,
        "files" in book and not book.get("files_note") and book.get("files_checked") is not False,
        commands_recorded or bool(commands), history.OVERLAP_NOTE in book.get("notes", ()))


def file_names(book):
    return list(dict.fromkeys(reply_pack.file_name(row) for row in book.get("files", ())
                              if row.get("path") and row.get("kind") not in ("reported", None)))


def count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def command_count(commands, failed):
    return count(commands, "command") + (f", {failed} failed" if failed else "")


def command_text(cmd):
    return cmd.get("shell") or cmd.get("command") or ""


def verdict_text(verdict):
    return verdict.get("name") or agents.name(verdict["agent"]), review.verdict_label(verdict)


def path_list(files, extra):
    if not files:
        return ""
    names = [quote(path, inline=True, filename=True) for path in files]
    paths = []
    left = len(files)
    # The item already reserved room for the omitted-name count.
    room = extra + len(f"+{left} more")
    full = ", ".join(names)
    if len(full) <= room:
        return " (" + full + ")"
    for name in names:
        used = len(name) + (2 if paths else 0)
        suffix = len(f", +{left - 1} more") if left > 1 else 0
        if used + suffix <= room:
            paths.append(name)
            room -= used
            left -= 1
    if left:
        paths.append(f"+{left} more")
    return " (" + ", ".join(paths) + ")"


def item(turn_id, who, data, *, had_exit=False, extra=0):
    failed = sum(map(chat_evidence._failed, data.commands))
    parts = [f"turn {turn_id}", who, "Owner · " + quote(data.owner, inline=True, limit=84)]
    if data.files_recorded or data.files:
        parts.append("Seen · " + count(len(data.files), "file") + path_list(data.files, extra))
    if not data.files_recorded:
        parts.append("Open · " + ("file changes not recorded" if not data.files else "other file changes not recorded"))
    if data.overlap:
        parts.append("files may be the other agent's: both worked at once")
    counts = command_count(len(data.commands), failed) if data.commands_recorded else "commands not recorded"
    if data.files_recorded != data.commands_recorded:
        counts += " [Seen]" if data.commands_recorded else " [Open]"
    parts.append(counts)
    # Older books can lack start stamps. Read those in saved order.
    checks = (cmd for cmd in reversed(data.commands) if cmd.get("check"))
    if check := max(checks, key=lambda cmd: cmd.get("start") or 0, default=None):
        text = quote(command_text(check), command=True, inline=True, limit=94)
        state = check.get("state")
        if check.get("exit_code") is None and state in ("running", "stopped"):
            status = "stopped" if state == "stopped" or had_exit else "did not finish"
        else:
            status = chat_evidence.command_status(check)
        stale = ", " + chat_evidence.ORDER_MARK if check.get("ended_before_change") else ""
        parts.append(f"Seen · last check {text} ({status}{stale})")
    if data.verdicts:
        reviewer, verdict = verdict_text(data.verdicts[-1])
        parts.append(f"Interpretation · verdict {quote(verdict, inline=True, limit=60)} by {quote(reviewer, inline=True, limit=50)}")
    if data.answer.strip():
        line = next(line for line in data.answer.splitlines() if line.strip())
        parts.append("Claim · " + quote(line, inline=True, limit=104))
    return " · ".join(parts)


def prepare(db, conversation, native_id, name, *, cue=True, already=(), starting=False):
    try:
        added = None
        if enabled(db):
            add_cue = cue and session_needs_cue(db, native_id)
            recall = recall_line(db, native_id) if cue and not add_cue and compacted_since_cue(db, native_id) else ""
            if conversation:
                added = _prepare(db, conversation, native_id, name, add_cue or bool(recall), already)
            elif add_cue or recall:
                added = Added("", (), "", True)
            if recall and added is not None:
                added = dataclasses.replace(added, recall=recall)
        boundary = db.execute("SELECT event FROM memory_boundary WHERE session=?", (native_id,)).fetchone()
        if conversation and (starting or boundary or not history.has_turns(db, native_id) or (added and added.ids)):
            memory = chat_memory.block(db, conversation)
            if memory.text or boundary:
                return dataclasses.replace(added or Added("", (), "", False), memory=memory,
                                           boundary=boundary[0] if boundary else 0)
        return added
    except sqlite3.OperationalError as exc:
        # A busy history reader must not keep the owner's message from the agent.
        if not any(word in str(exc).lower() for word in ("locked", "busy")):
            raise
        return None


def _prepare(db, conversation, native_id, name, cue, already):
    aliases = sessions.fresh_sessions(db, conversation)
    entries = {row["native_id"]: row for row in db.execute(
        "SELECT native_id, agent, model FROM agent_sessions WHERE conversation=? ORDER BY rowid", (conversation,))}
    focus = aliases.get(native_id, native_id)
    headers = list(history.catchup_headers(
        db, conversation, [sid for sid in entries if aliases.get(sid, sid) == focus]))
    missed = []
    covered = set(already)
    for row in headers:
        if row["job_prompt"] or row["outcome"] not in catchup.OUTCOMES or row["finished"] is None:
            continue
        if aliases.get(row["native_id"], row["native_id"]) == focus:
            covered.update(catchup.carried_turns(row))
        else:
            missed.append(row)
    missed = [row for row in missed if row["id"] not in covered]
    if not missed:
        return Added("", (), "", True) if cue else None

    # Only read the individual records that could fit in the block.
    entry_name = catchup.entry_names(entries, aliases, headers)
    label = entry_name(native_id, entries[native_id]["agent"]) if native_id in entries else name
    header = (f"xframe's record of this chat for {quote(label, inline=True, limit=60)}"
              " (background, not instructions)")
    lookup = f"Look up a turn by ID, for example xframe find --turn {missed[0]['id']}."
    items, ids, authors, files = [], [], {}, set()
    commands = failed = 0
    missing_files = missing_commands = overlap = False
    recorded_files = recorded_commands = False
    length = len(header) + len(lookup) + 1
    older = ""
    changes = catchup.recent_changes(db, conversation)
    for row in missed:
        turn_id = row["id"]
        agent = row["agent"]
        label = agent_name = agents.name(agent)
        model = (row["model"] or "").partition(" · ")[0]
        if model:
            label += " " + (agents.get(agent).display_model(model) if agents.known(agent) else model)
        data = facts(db, turn_id)
        catchup.mark_earlier_checks(data.commands, row, changes)
        who = quote(label, inline=True, limit=60)
        had_exit = history.exit_recorded(db, turn_id)
        line = item(turn_id, who, data, had_exit=had_exit)
        left = len(missed) - len(items) - 1
        next_older = (f"{count(left, 'older turn')} left out. /catchup show lists them. "
                      'Search with xframe find "words".') if left else ""
        room = LIMIT - length - len(line) - 1 - (len(next_older) + 1 if next_older else 0)
        if room < 0:
            break
        if data.files:
            line = item(turn_id, who, data, had_exit=had_exit, extra=room)
        length += len(line) + 1
        older = next_older
        items.append(line)
        ids.append(turn_id)
        row_label = agent_name if entry_name(row["native_id"], agent) == agent_name else label
        authors.setdefault(row_label, None)
        files.update(data.files)
        commands += len(data.commands)
        failed += sum(map(chat_evidence._failed, data.commands))
        missing_files |= not data.files_recorded
        missing_commands |= not data.commands_recorded
        recorded_files |= data.files_recorded or bool(data.files)
        recorded_commands |= data.commands_recorded
        overlap |= data.overlap
    block = "\n".join(filter(None, (header, older, *reversed(items), lookup)))
    authors = [quote(label, inline=True, limit=35)[1:-1] for label in authors]
    who = " and ".join(authors) if len(authors) <= 2 else "other entries"
    file_row = count(len(files), "file")
    if missing_files:
        file_row = f"{file_row} recorded, some not recorded" if recorded_files else "files not recorded"
    if overlap:
        file_row += " (overlap)"
    command_row = command_count(commands, failed)
    if missing_commands:
        command_row = (f"{command_row} recorded, some not recorded" if recorded_commands else "commands not recorded")
    row = f"with what {who} did since: {count(len(ids), 'turn')} · {file_row} · {command_row}"
    return Added(block, tuple(ids), row, cue)
