"""Build and send the same catch-up text for a chat entry."""

import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sqlite3

import agents
import chat_memory
import chat_evidence
import history
import reply_pack
import reply_places
import review
import sessions
from textsafe import one_line, path_from_key

INTRO = ("xframe catch-up: what happened in this chat that xframe has not sent you. Built by xframe from its "
         "own records. The other agent's own words are marked as its account.")
USAGE = "Use /catchup show."
CHAT_ONLY = "/catchup is for chat replies."
EMPTY_WITH_WORDS = "There is nothing to catch up on"
ENDING = "Read this catch-up and answer in two or three lines about what you understood. Change nothing."
OWNER_ENDING = "\n\nWhat to do now\n"

PACK_LIMIT = 40_000
RUNNING_LIMIT = 1_000
TURNS_LIMIT = 2_000
OWNER_LIMIT = 7_000
COMMANDS_LIMIT = 9_000
COMMAND_COUNT = 60
REVIEWS_LIMIT = 2_000
ANSWER_LIMIT = 4_000
FILES_BUDGET = PACK_LIMIT - (RUNNING_LIMIT + TURNS_LIMIT + OWNER_LIMIT + COMMANDS_LIMIT
                            + REVIEWS_LIMIT + ANSWER_LIMIT + 1_000)  # room for headings and the introduction
FILES_LIMIT = FILES_BUDGET
OUTCOMES = {"completed": "finished", "interrupted": "stopped", "failed": "failed", "crashed": "failed"}


@dataclass
class Preview:
    focus: str
    running: list = field(default_factory=list)
    unfinished: list = field(default_factory=list)
    turns: list = field(default_factory=list)
    included: list[int] = field(default_factory=list)
    left_out: list[int] = field(default_factory=list)
    messages: list = field(default_factory=list)
    books: list = field(default_factory=list)
    commands: list = field(default_factory=list)
    reviews: dict = field(default_factory=dict)
    missing_books: int = 0
    closed_entries: list = field(default_factory=list)
    overlap: bool = False
    answer: dict | None = None
    accounts: dict = field(default_factory=dict)
    unfinished_reviews: list = field(default_factory=list)
    memory: chat_memory.Block = chat_memory.Block()


@dataclass(frozen=True)
class Pack:
    text: str
    focus: str
    included: tuple[int, ...] = ()
    left_out: tuple[int, ...] = ()
    running: tuple[str, ...] = ()
    counts: tuple[int, int, int] = (0, 0, 0)
    cut: bool = False
    memory: chat_memory.Block = chat_memory.Block()

    @property
    def sendable(self):
        return bool(self.included or self.memory.text)

    @property
    def preview(self):
        return self.text + "\n\n" + ENDING if self.sendable else self.text


@dataclass(frozen=True)
class NothingToSend:
    text: str


def team_active(db, conversation):
    if not conversation or not db.execute("SELECT 1 FROM pragma_table_info('jobs') WHERE name='team'").fetchone():
        return False
    return db.execute(
        "SELECT 1 FROM jobs WHERE state='active' "
        "AND CASE WHEN json_valid(team) THEN json_extract(team, '$.conversation') END = ? LIMIT 1",
        (conversation,)).fetchone() is not None


def send_words(argument):
    """Return the owner's words (possibly empty), or None for another subcommand."""
    parts = argument.split(maxsplit=1)
    if not parts or parts[0] != "send":
        return None
    return parts[1] if len(parts) == 2 else ""


class Send(str):
    """A waiting message whose pack is built when its turn starts."""
    def __new__(cls, words, name, context=None, *, typed=None):
        request = super().__new__(cls, typed if typed is not None else f"/catchup send {words}".rstrip())
        request.typed = str(request)
        request.words, request.name, request.context = words, name, context
        request.shown = _short(f"catch-up to {name}", words)
        return request

    async def prepare(self, db, conversation, session):
        if team_active(db, conversation):
            return NothingToSend(CHAT_ONLY)
        names, pending = self.context() if self.context else ({}, ())
        pack = await read(db, conversation, session, self.name, names=names, pending=pending)
        if team_active(db, conversation):
            return NothingToSend(CHAT_ONLY)
        if not pack.sendable:
            return NothingToSend(pack.text)
        return Request(pack, self.words)


class Request(str):
    """The prepared prompt with the short line and the turn IDs it covers."""
    def __new__(cls, pack, words):
        words = reply_pack.safe(words)
        original_words = words
        if words:
            words = words_to_send(pack, words)
            text = pack.text + OWNER_ENDING + words
        else:
            text = pack.preview
        request = super().__new__(cls, text)
        request.included, request.left_out, request.words = pack.included, pack.left_out, words
        request.summary = summary_fields(pack)
        request.original_words = original_words
        if words != original_words:
            request.summary["cut"] = True
        request.shown = request_line(request, None)
        return request


def words_to_send(pack, words):
    room = min(OWNER_LIMIT, PACK_LIMIT - len(pack.text) - len(OWNER_ENDING))
    return reply_pack.bounded_owner(words, room)


@dataclass(frozen=True)
class Delivery:
    line: str
    memory_row: str = ""


def _short(label, words):
    return one_line(reply_pack.safe(f"{label} · {words}" if words else label))


def counts_text(counts):
    return " · ".join(f"{count} {noun}{'' if count == 1 else 's'}"
                      for count, noun in zip(counts, ("turn", "file", "command")))


def left_out_line(count):
    return f"{count} older turn{'s' if count != 1 else ''} left out"


def summary_fields(pack):
    return dict(focus=pack.focus, counts=pack.counts, older=len(pack.left_out),
                cut=pack.cut, running=pack.running, memory_kept=pack.memory.kept,
                memory_questions=pack.memory.questions_only)


class ShortLine(str):
    def __new__(cls, fields, words, *, refreshing=False, delivered=None):
        focus = fields["focus"]
        if refreshing:
            title = f"fresh session for {focus}" if delivered else f"fresh hand-over to {focus}"
            narrow_title = f"fresh {focus}"
        else:
            title = f"catch-up sent to {focus}" if delivered else f"catch-up to {focus}"
            narrow_title = f"catch-up {focus}"
        if delivered is False:
            title += ", not sent"
            narrow_title = f"fresh to {focus}, not sent" if refreshing else title
        counts = fields["counts"]
        notices = []
        if fields["older"]:
            notices.append(left_out_line(fields["older"]))
        if fields["cut"]:
            notices.append("cut to fit")
        running = fields["running"]
        names = [", ".join(running) + " still replying"] if running else []
        abbreviated_counts = " ".join(f"{count}{unit}" for count, unit in zip(counts, "tfc"))
        full = " · ".join([f"{title}: {counts_text(counts)}", *notices, *names])
        # Each narrower version keeps the counts and both limit notices ahead of the owner.
        short = [f"{narrow_title}: {abbreviated_counts}", *notices]
        compact = [f"{title}: {abbreviated_counts}", *notices]
        alternatives = [full, " · ".join([*compact, *names]), " · ".join([*short, *names])]
        if len(running) > 1:
            alternatives.append(" · ".join([*short, f"{len(running)} still replying"]))
        label = "fresh" if refreshing else "catch-up"
        if delivered is False:
            label += ", not sent"
        smallest = [f"{label}: {abbreviated_counts}", *notices]
        if delivered is False:
            alternatives.append(" · ".join(compact))
        if names:
            alternatives.append(" · ".join([*smallest, *names]))
            alternatives.append(" · ".join([*smallest, f"{len(running)} still replying"]))
        alternatives.append(" · ".join(smallest))
        line = super().__new__(cls, _short(full, words))
        line.labels = alternatives
        line.words = words
        return line

    def fit(self, width):
        from rich.cells import cell_len
        label = next((label for label in self.labels if cell_len(label) <= width), self.labels[-1])
        return _short(label, self.words if cell_len(label) + 5 <= width else "")


def request_line(request, delivered, *, refreshing=False):
    return ShortLine(request.summary, request.words, refreshing=refreshing, delivered=delivered)


def saved_line(asked, logged):
    """Draw saved sends, including older stops whose delivery was recorded in a notice."""
    shown = asked.get("text", "")
    refreshing = bool(asked.get("fresh_divider"))
    if not refreshing and "catchup_turns" not in asked:
        return shown
    words = asked.get("fresh_words", "") if refreshing else sent_words(asked)
    if fields := asked.get("pack_summary"):
        return ShortLine(fields, words, refreshing=refreshing, delivered=asked.get("pack_delivered"))

    # Earlier builds saved a sentence instead of fields. Recover the counts and notices from it.
    match = re.match(r"(?:fresh session for |catch-up sent to )(.+?): (\d+) turns? · (\d+) files? · "
                     r"(\d+) commands?(.*)", shown)
    if not match:
        return shown
    focus, turns, files, commands, suffix = match.groups()
    if words:
        suffix = suffix.removesuffix(" · " + one_line(reply_pack.safe(words)))
    notices = [] if refreshing else suffix.split(" · ")[1:]
    older = next((int(m[1]) for notice in notices if (m := re.fullmatch(r"(\d+) older turns? left out", notice))), 0)
    running = [notice.removesuffix(" is still replying, that turn is not included") for notice in notices
               if notice.endswith(" is still replying, that turn is not included")]
    delivery_notices = [data.get("text", "") for kind, data in logged if kind == "notice"]
    delivered = not any((notice.startswith("Stopped before ") and "nothing was sent." in notice)
                        or notice == "The hand-over stopped before it was sent." for notice in delivery_notices)
    fields = dict(focus=focus, counts=(int(turns), int(files), int(commands)), older=older,
                  cut="cut to fit" in notices, running=running)
    return ShortLine(fields, words, refreshing=refreshing, delivered=delivered)


def sent_words(asked):
    if "catchup_words" in asked:
        return asked["catchup_words"]
    # Older sends saved the whole prompt and its one-line summary. Use the summary
    # to identify the owner's ending even if the heading appears inside the prompt.
    prompt = asked.get("catchup_prompt", "")
    shown = asked.get("text", "")
    end = len(prompt)
    while (end := prompt.rfind(OWNER_ENDING, 0, end)) >= 0:
        words = prompt[end + len(OWNER_ENDING):]
        if shown.endswith(" · " + one_line(reply_pack.safe(words))):
            return words
    return ""


def carried_turns(row):
    for field in ("carried_turns", "omitted_turns", "aware_turns"):
        if row[field]:
            yield from json.loads(row[field])


def entry_names(entries, aliases, turns, names=None):
    """Give each active entry its saved label, including numbered duplicates."""
    active = {sid: row for sid, row in entries.items() if aliases.get(sid, sid) == sid}
    counts = Counter(row["agent"] for row in active.values())
    names = names or {}

    def base_name(session, agent):
        label = agents.name(agent)
        shown = names.get(session)
        if shown and (shown != label or counts[agent] <= 1):
            return reply_pack.safe(shown)
        if counts[agent] > 1:
            entry = entries.get(session)
            model = entry["model"] if entry else None
            if model and agents.known(agent):
                model = agents.get(agent).model_label(model)
            label += f" {model or 'default'}"
        return reply_pack.safe(label)

    appeared = dict.fromkeys(aliases.get(row["native_id"], row["native_id"])
                             for row in sorted(turns, key=lambda row: (row["started"], row["id"])))
    labels = {sid: base_name(sid, active[sid]["agent"]) for sid in dict.fromkeys([*appeared, *active])
              if sid in active}
    copies, numbered = Counter(labels.values()), Counter()
    for session, label in labels.items():
        if copies[label] > 1:
            numbered[label] += 1
            labels[session] = f"{label} ({numbered[label]})"

    def entry_name(session, agent):
        session = aliases.get(session, session)
        return labels[session] if session in labels else base_name(session, agent)

    return entry_name


def recent_changes(db, conversation):
    """Lower bounds on observed changes. A command needs a change outside its own reply."""
    return db.execute("""
        SELECT t.id, max(t.started, coalesce(max(CASE WHEN json_extract(f.value,'$.kind')!='removed'
               THEN json_extract(f.value,'$.ctime_ns') / 1000000000 END), t.started)) AS changed
        FROM turns t JOIN turn_events e ON e.turn_id=t.id, json_each(e.payload,'$.files') f
        WHERE (t.conversation=? OR (t.conversation IS NULL AND t.native_id IN
               (SELECT native_id FROM agent_sessions WHERE conversation=?)))
        AND t.task_id IS NULL AND e.kind='chat_evidence' AND json_valid(e.payload)
        AND json_extract(f.value,'$.kind') NOT IN ('reported','')
        GROUP BY t.id ORDER BY changed DESC LIMIT 2
        """, (conversation, conversation)).fetchall()


def mark_earlier_checks(commands, turn, changes):
    last_change = next((stamp for source, stamp in changes if source != turn["id"]), None)
    if last_change is None:
        return
    for command in commands:
        end = command.get("end") or turn["finished"]
        # Claude Code reports no exit code: its saved state "ok" is the pass.
        passed = command.get("exit_code") == 0 or command.get("exit_code") is None and command.get("state") == "ok"
        if (command.get("check") and passed and command.get("foreground") is not False
                and end is not None and max(turn["started"], end) < last_change):
            command["ended_before_change"] = True


def load(db, conversation, native_id, name, *, names=None, pending=(), whole=False, show_awareness=False):
    """Read the saved records on the caller's SQLite thread. The file look happens in pack()."""
    preview = Preview(reply_pack.safe(name))
    if not conversation:
        return preview
    entries = {row["native_id"]: row for row in db.execute(
        "SELECT native_id, agent, model, workspace FROM agent_sessions WHERE conversation=? ORDER BY rowid",
        (conversation,))}
    aliases = sessions.fresh_sessions(db, conversation)
    focus = aliases.get(native_id, native_id)
    focus_sessions = [sid for sid in entries if aliases.get(sid, sid) == focus]
    turns = list(history.catchup_headers(db, conversation, focus_sessions))
    entry_name = entry_names(entries, aliases, turns, names)
    preview.memory = chat_memory.block(db, conversation, {sid: entry_name(sid, entry["agent"])
                                                         for sid, entry in entries.items()})
    if native_id in entries:
        preview.focus = entry_name(native_id, entries[native_id]["agent"])

    # Read details only for the recent turns that fit, plus active owner words for a hand-over.
    missed, running, unfinished, latest = [], {}, {}, {}
    covered = set()
    unfinished_turns = []
    for row in turns:
        session = aliases.get(row["native_id"], row["native_id"])
        if row["job_prompt"] or row["outcome"] not in {*OUTCOMES, "running"}:
            continue
        live = row["id"] in pending
        incomplete = live or row["finished"] is None or row["outcome"] == "running"
        who = entry_name(session, row["agent"])
        if whole:
            order = (row["started"], row["id"])
            if session not in latest or order > latest[session][0]:
                status = "still replying" if live else OUTCOMES.get(row["outcome"], "did not finish")
                latest[session] = (order, who, status)
            if incomplete:
                unfinished_turns.append((row, who))
        if not whole and session == focus:
            if not incomplete:
                covered.update(carried_turns(row))
        elif live:
            running.setdefault(session, who)
        elif incomplete:
            unfinished.setdefault(session, who)
        else:
            missed.append(row)
    preview.running = list(reversed(running.values()))
    preview.unfinished = list(reversed(unfinished.values()))

    missed = [row for row in missed if row["id"] not in covered]
    kept = []
    room = TURNS_LIMIT + 1  # the first line needs no preceding newline
    for row in missed:
        turn_id, session = row["id"], row["native_id"]
        prompts = list(history.user_messages(db, turn_id))
        first = prompts[0][1] if prompts else {}
        who = entry_name(session, row["agent"])
        ended = OUTCOMES[row["outcome"]]
        finished = row["finished"]
        request = first.get("review_turn")
        result = None
        if request:
            results = list(review.results_for(db, request, turn_id))
            result = results[-1] if results else None
            lines = [(row["started"], turn_id, f"review request to {who}: {ended}")]
            if result or history.final_answer(db, turn_id):
                lines.append((finished, turn_id, f"{who}'s review: {review.verdict_label(result)} · {ended}"))
        else:
            if first.get("fresh_divider"):
                label = f"fresh session for {who}"
                if first.get("pack_delivered") is False:
                    label = f"fresh hand-over to {who}, not sent"
            elif "catchup_turns" in first:
                label = f"catch-up sent to {who}"
                if first.get("pack_delivered") is False:
                    label = f"catch-up to {who}, not sent"
            else:
                label = who
            line = f"{label}: {ended}"
            lines = [(finished, turn_id, line)]
        lines = [(stamp, tid, one_line(reply_pack.safe(line))) for stamp, tid, line in lines]
        size = sum(len(line) + 1 for _, _, line in lines)
        if size > room and kept:
            break
        room -= size
        kept.append((row, prompts, who, request, result, lines))
        if room <= 0:
            break
    preview.left_out = [row["id"] for row in missed[len(kept):]]

    changes = recent_changes(db, conversation)
    newest_ordinary = None
    review_sources = {}
    for row, prompts, who, request, verdict, lines in reversed(kept):
        turn_id, session = row["id"], row["native_id"]
        preview.included.append(turn_id)
        preview.turns.extend(lines)
        for result in history.chat_reviews(db, turn_id):
            preview.reviews[result["reviewer_turn"]] = result
            review_sources[result["reviewer_turn"]] = session
        if verdict:
            preview.reviews[turn_id] = verdict
        if not request:
            newest_ordinary = turn_id
        preview.messages.extend(_messages(prompts, who, show_awareness=show_awareness))

        if whole and turn_id not in pending and (answer := history.final_answer(db, turn_id)):
            key = aliases.get(session, session)
            preview.accounts[key] = (who, answer)
        book = history.reply_evidence(db, turn_id)
        if not preview.overlap:
            preview.overlap = history.overlapping_turn(db, turn_id, pending=pending)
        if book is None:
            preview.missing_books += 1
            if (row["outcome"] == "interrupted" and row["exit_code"] is None
                    and not history.exit_recorded(db, turn_id)):
                preview.closed_entries.append(who)
            commands = chat_evidence.commands(db, turn_id, {})
            book = {"commands": commands}
        else:
            entry = entries.get(session)
            folder = Path(path_from_key(entry["workspace"])) if entry else None
            preview.books.append((folder, book))
        mark_earlier_checks(book["commands"], row, changes)
        outputs = reply_pack.failed_output(db, turn_id, book)
        for index, command in enumerate(book["commands"]):
            stamp = command.get("start")
            preview.commands.append((row["started"] if stamp is None else stamp, command, outputs.get(index, ())))

    if newest_ordinary is not None:
        preview.answer = history.final_answer(db, newest_ordinary)
    if whole:
        for row, who in reversed(unfinished_turns):
            preview.messages.extend(_messages(history.user_messages(db, row["id"]), who))
        preview.accounts = {sid: preview.accounts.get(sid, (latest[sid][1], {}))
                            for sid in dict.fromkeys([focus, *latest]) if sid in latest}
        preview.unfinished = [f"{who}'s last turn {status}." for _, who, status in latest.values()
                              if status != "finished"]
        for turn_id, result in preview.reviews.items():
            target = review_sources.get(turn_id)
            if (result["verdict"] == "needs revision" and target is not None
                    and latest[aliases.get(target, target)][0][0] <= result["time"]):
                preview.unfinished_reviews.append(review.line(result))
    return preview


def _messages(prompts, who, *, show_awareness=False):
    for stamp, asked in prompts:
        if asked.get("review_turn"):
            continue
        words = (asked.get("fresh_words", "") if asked.get("fresh_divider") else
                 sent_words(asked) if "catchup_turns" in asked else reply_pack.owner_words(asked))
        attachment = reply_pack.attachment_note(asked)
        row = asked.get("aware_row") if show_awareness else ""
        message = "\n".join(filter(None, (words if words.strip() else "", attachment, row)))
        if message:
            yield stamp, who, message


def _from_database(path, *args, build, **kwargs):
    """Read one snapshot with a connection owned by the preview thread."""
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        # A second entry can join while the first is handing a large paste to
        # its agent. Finish indexing that saved event before taking the snapshot.
        while chat_memory.pending(db, args[0]):
            db.rollback()
            chat_memory.drain_file(path, args[0])
            db.execute("BEGIN")
        preview = load(db, *args, **kwargs)
    return build(preview)


async def read(db, *args, build=None, **kwargs):
    build = build or _build
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if path:
        return await asyncio.to_thread(_from_database, path, *args, build=build, **kwargs)
    return await asyncio.to_thread(build, load(db, *args, **kwargs))


def _owner_messages(messages, on_cut):
    if not messages:
        return "No saved owner messages in these turns."
    entries = [(reply_pack.bounded(one_line(f"To {who}:"), TURNS_LIMIT, on_cut=on_cut), reply_pack.safe(words))
               for _, who, words in sorted(messages, key=lambda row: row[0])]
    blocks = [f"{label}\n{words}" for label, words in entries]
    full = "\n\n".join(blocks)
    if len(full) <= OWNER_LIMIT:
        return full
    on_cut()
    omitted = full.count("\n") + 1
    room = OWNER_LIMIT - len(f"cut here: {omitted} more lines") - 1
    kept = []
    for block in reversed(blocks):
        if len(block) > room:
            if not kept:
                label, words = entries[-1]
                earlier = omitted - (block.count("\n") + 1)
                cut = f"cut here: {earlier} more lines\n" if earlier else ""
                return cut + label + "\n" + reply_pack.bounded_owner(words, OWNER_LIMIT - len(cut + label) - 1)
            break
        omitted -= block.count("\n") + (2 if kept else 1)
        kept.append(block)
        room -= len(block) + 2
    return f"cut here: {omitted} more lines\n" + "\n\n".join(reversed(kept))


def _files(preview, on_cut, limit=None, *, whole=False):
    notes, coverage, scoped, union = [], [], [], {}
    if preview.overlap:
        notes.append(history.OVERLAP_NOTE)
    if count := preview.missing_books:
        verb = "has" if count == 1 else "have"
        notes.append(f"{count} of the {'saved' if whole else 'missed'} turns {verb} no record of changes.")
        notes.extend(f"xframe was closed during {who}'s turn: what it changed was not recorded."
                     for who in preview.closed_entries)
    for folder, book in preview.books:
        if note := reply_pack.look_only_note(book, review_request=book.get("reviewing")):
            notes.append(note)
        if book.get("method") == reply_places.METHOD and book.get("notes"):
            scoped.append(book)
        elif note := reply_pack.folder_note(book):
            coverage.append(note)
        for row in book["files"]:
            if whole and row["kind"] == "reported":
                continue
            key = folder, reply_pack.file_name(row)
            if row["kind"] != "reported" or key not in union or union[key][1]["kind"] == "reported":
                union[key] = (folder, row, book)
    if len(scoped) == 1:
        coverage.insert(0, reply_pack.folder_note(scoped[0]))
    elif scoped:
        projects = {p["path"]: p for book in scoped for p in book.get("projects", ())}
        coverage.insert(0, chat_evidence.scope_note(
            scoped[0].get("cutoff"), projects.values(),
            commands_only=not any(book["files"] for book in scoped) and any(book["commands"] for book in scoped)))
    summaries, changes = reply_pack.file_summaries(union.values(), on_cut=on_cut, current_fingerprint=True)
    before = list(dict.fromkeys(notes))
    if changes:
        before.extend((reply_pack.DIFF_NOTE, ""))
    before.extend(dict.fromkeys(coverage))
    lines = reply_pack.safe("\n".join(before)).split("\n") if before else []
    file_rows = []
    for summary in summaries:
        if summary[0].startswith("reported "):
            summary = ["Claim · " + summary[0].removeprefix("reported "), *summary[1:]]
        file_rows.append(len(lines))
        lines.extend(reply_pack.safe("\n".join(summary)).split("\n"))
    if not union and preview.books:
        missing = any(book.get("files_note") for _, book in preview.books)
        if missing:
            lines.append("No file list available.")
        elif not preview.missing_books:
            lines.append("No file changes observed.")
    if changes:
        lines.extend(("", *reply_pack.safe("\n".join(changes)).split("\n")))
    text, kept = reply_pack.bounded_prefix(lines, FILES_LIMIT if limit is None else limit)
    if text != "\n".join(lines):
        on_cut()
    return text, sum(index < kept for index in file_rows)


def _commands(preview, on_cut):
    if not preview.commands:
        return ("No commands observed." if preview.books else "No saved command evidence for these turns."), 0
    ordered = sorted(preview.commands, key=lambda row: row[0])
    newest = reversed(list(enumerate(ordered)))
    priority, regular = [], []
    remaining = 0
    for index, (_, command, output) in newest:
        text = reply_pack.safe(reply_pack.command_lines(index, command, *output, on_cut=on_cut))
        if not text:
            continue
        lines = text.count("\n") + 1
        remaining += lines
        group = priority if chat_evidence._failed(command) or command.get("check") else regular
        group.append((index, text, lines))

    # Use the full share if everything fits. Otherwise reserve room for the count of omitted commands.
    kept = {}
    room = COMMANDS_LIMIT
    for index, text, lines in priority + regular:
        if len(kept) == COMMAND_COUNT:
            break
        after = remaining - lines
        reserve = len(f"\ncut here: {after} more lines") if after else 0
        if len(text) + reserve <= room:
            kept[index] = text
            room -= len(text) + 1
            remaining = after
    lines = [kept[index] for index in sorted(kept)]
    if remaining:
        on_cut()
        lines.append(f"cut here: {remaining} more lines")
    return "\n".join(lines), len(kept)


def _answer(claim):
    if claim is None:
        return "No missed ordinary turn."
    return reply_pack.answer_text(claim)


def pack(preview):
    return _build(preview).preview


def _build(preview):
    notices = [f"{who} is still replying; that turn is not included." for who in preview.running]
    notices.extend(f"{who} has an unfinished turn; it is not included." for who in preview.unfinished)
    running = reply_pack.bounded("\n".join(notices), RUNNING_LIMIT)
    if not preview.turns:
        text = running or reply_pack.bounded(
            f"Nothing to catch up: xframe has sent {preview.focus} every finished turn of this chat.", TURNS_LIMIT)
        if preview.memory.text:
            context = "Open · " + running + "\n" if running else ""
            return Pack(context + preview.memory.text, preview.focus, memory=preview.memory)
        return Pack(text, preview.focus)

    cut = False

    def mark_cut():
        nonlocal cut
        cut = True

    introduction = "\n".join(filter(None, (INTRO, preview.memory.text)))
    if preview.left_out:
        introduction += f"\n{left_out_line(len(preview.left_out))}. A completed send closes those turns."
    parts = [introduction]
    if running:
        parts.append("Open · " + running)
    turns = sorted(preview.turns, key=lambda turn: turn[:2])
    turns_text = reply_pack.bounded("\n".join(line for _, _, line in turns), TURNS_LIMIT, on_cut=mark_cut)
    file_room = min(FILES_LIMIT, FILES_BUDGET - len(preview.memory.text))
    files_text, file_count = _files(preview, mark_cut, file_room)
    commands_text, command_count = _commands(preview, mark_cut)
    parts.extend((
        "Seen · Turns you missed\n" + turns_text,
        "Owner · The owner's messages\n" + _owner_messages(preview.messages, mark_cut),
        "Seen · Files xframe saw change\n" + files_text,
        "Seen · Commands xframe saw\n" + commands_text,
    ))
    if preview.reviews:
        verdicts = sorted(preview.reviews.values(), key=lambda result: result.get("time", 0))
        reviews = reply_pack.bounded("\n".join(map(review.line, verdicts)), REVIEWS_LIMIT, on_cut=mark_cut)
        parts.append("Interpretation · Reviews\n" + reviews)
    if preview.answer and preview.answer.get("truncated"):
        mark_cut()
    parts.append("Claim · The other agent's last answer (its account, not evidence)\n"
                 + reply_pack.bounded(_answer(preview.answer), ANSWER_LIMIT, tail=True, on_cut=mark_cut))
    return Pack("\n\n".join(parts), preview.focus, tuple(preview.included), tuple(preview.left_out),
                tuple(preview.running), (len(preview.included), file_count, command_count), cut, preview.memory)
