"""Build and send the same catch-up text for a chat entry."""

import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3

import agents
import chat_evidence
import history
import reply_pack
import reply_places
import review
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
FILES_LIMIT = PACK_LIMIT - (RUNNING_LIMIT + TURNS_LIMIT + OWNER_LIMIT + COMMANDS_LIMIT
                            + REVIEWS_LIMIT + ANSWER_LIMIT + 1_000)  # room for headings and the introduction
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


@dataclass(frozen=True)
class Pack:
    text: str
    focus: str
    included: tuple[int, ...] = ()
    left_out: tuple[int, ...] = ()
    running: tuple[str, ...] = ()
    counts: tuple[int, int, int] = (0, 0, 0)
    cut: bool = False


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
    def __new__(cls, words, name, context=None):
        request = super().__new__(cls, f"/catchup send {words}".rstrip())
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
        if not pack.included:
            return NothingToSend(pack.text)
        return Request(pack, self.words)


class Request(str):
    """The prepared prompt with the short line and the turn IDs it covers."""
    def __new__(cls, pack, words):
        ending = OWNER_ENDING + words if words else "\n\n" + ENDING
        request = super().__new__(cls, pack.text + ending)
        request.included, request.left_out, request.words = pack.included, pack.left_out, words
        counts = " · ".join(f"{count} {noun}{'' if count == 1 else 's'}"
                            for count, noun in zip(pack.counts, ("turn", "file", "command")))
        notices = [f"{who} is still replying, that turn is not included" for who in pack.running]
        if pack.left_out:
            notices.append(left_out_line(len(pack.left_out)))
        if pack.cut:
            notices.append("cut to fit")
        request.shown = _short(" · ".join([f"catch-up sent to {pack.focus}: {counts}", *notices]), words)
        return request


def _short(label, words):
    return one_line(reply_pack.safe(f"{label} · {words}" if words else label))


def left_out_line(count):
    return f"{count} older turn{'s' if count != 1 else ''} left out"


def _sent_words(asked):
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


def load(db, conversation, native_id, name, *, names=None, pending=()):
    """Read the saved records on the caller's SQLite thread. The file look happens in pack()."""
    preview = Preview(reply_pack.safe(name))
    if not conversation:
        return preview
    entries = {row["native_id"]: row for row in db.execute(
        "SELECT native_id, agent, model, workspace FROM agent_sessions WHERE conversation=? ORDER BY rowid",
        (conversation,))}
    turns = list(history.catchup_headers(db, conversation, native_id))
    counts = Counter(row["agent"] for row in entries.values())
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

    appeared = dict.fromkeys(row["native_id"] for row in sorted(turns, key=lambda row: (row["started"], row["id"])))
    labels = {sid: base_name(sid, entries[sid]["agent"]) for sid in dict.fromkeys([*appeared, *entries])
              if sid in entries}
    copies, numbered = Counter(labels.values()), Counter()
    for session, label in labels.items():
        if copies[label] > 1:
            numbered[label] += 1
            labels[session] = f"{label} ({numbered[label]})"

    def entry_name(session, agent):
        return labels[session] if session in labels else base_name(session, agent)

    if native_id in entries:
        preview.focus = entry_name(native_id, entries[native_id]["agent"])

    # Read only headers and coverage for the whole chat. Details are read for the newest turns that fit.
    missed, running, unfinished = [], {}, {}
    covered = set()
    for row in turns:
        session = row["native_id"]
        if row["job_prompt"] or row["outcome"] not in {*OUTCOMES, "running"}:
            continue
        active = row["id"] in pending
        incomplete = active or row["finished"] is None or row["outcome"] == "running"
        if session == native_id:
            if not incomplete and row["catchup_turns"]:
                covered.update(json.loads(row["catchup_turns"]))
                if row["catchup_left_out"]:
                    covered.update(json.loads(row["catchup_left_out"]))
        elif active:
            running.setdefault(session, entry_name(session, row["agent"]))
        elif incomplete:
            unfinished.setdefault(session, entry_name(session, row["agent"]))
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
            line = f"catch-up sent to {who}: {ended}" if first.get("catchup_turns") else f"{who}: {ended}"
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

    newest_ordinary = None
    for row, prompts, who, request, verdict, lines in reversed(kept):
        turn_id, session = row["id"], row["native_id"]
        preview.included.append(turn_id)
        preview.turns.extend(lines)
        for result in history.chat_reviews(db, turn_id):
            preview.reviews[result["reviewer_turn"]] = result
        if verdict:
            preview.reviews[turn_id] = verdict
        if not request:
            newest_ordinary = turn_id
        for stamp, asked in prompts:
            if asked.get("review_turn"):
                continue
            words = _sent_words(asked) if asked.get("catchup_turns") else reply_pack.owner_words(asked)
            attachment = reply_pack.attachment_note(asked)
            message = "\n".join(filter(None, (words if words.strip() else "", attachment)))
            if message:
                preview.messages.append((stamp, who, message))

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
        outputs = reply_pack.failed_output(db, turn_id, book)
        for index, command in enumerate(book["commands"]):
            stamp = command.get("start")
            preview.commands.append((row["started"] if stamp is None else stamp, command, outputs.get(index, ())))

    if newest_ordinary is not None:
        preview.answer = history.final_answer(db, newest_ordinary)
    return preview


def _from_database(path, *args, **kwargs):
    """Read one snapshot with a connection owned by the preview thread."""
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        preview = load(db, *args, **kwargs)
    return _build(preview)


async def read(db, *args, **kwargs):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if path:
        return await asyncio.to_thread(_from_database, path, *args, **kwargs)
    return await asyncio.to_thread(_build, load(db, *args, **kwargs))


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
                return label + "\n" + reply_pack.bounded(words, OWNER_LIMIT - len(label) - 1,
                                                          tail=True, omitted=earlier)
            break
        omitted -= block.count("\n") + (2 if kept else 1)
        kept.append(block)
        room -= len(block) + 2
    return f"cut here: {omitted} more lines\n" + "\n\n".join(reversed(kept))


def _files(preview, on_cut):
    notes, coverage, scoped, union = [], [], [], {}
    if preview.overlap:
        notes.append(history.OVERLAP_NOTE)
    if count := preview.missing_books:
        verb = "has" if count == 1 else "have"
        notes.append(f"{count} of the missed turns {verb} no record of changes.")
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
    summaries, changes = reply_pack.file_summaries(union.values(), on_cut=on_cut)
    before = list(dict.fromkeys(notes))
    if changes:
        before.extend((reply_pack.DIFF_NOTE, ""))
    before.extend(dict.fromkeys(coverage))
    lines = reply_pack.safe("\n".join(before)).split("\n") if before else []
    file_rows = []
    for summary in summaries:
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
    text, kept = reply_pack.bounded_prefix(lines, FILES_LIMIT)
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
    return _build(preview).text


def _build(preview):
    notices = [f"{who} is still replying; that turn is not included." for who in preview.running]
    notices.extend(f"{who} has an unfinished turn; it is not included." for who in preview.unfinished)
    running = reply_pack.bounded("\n".join(notices), RUNNING_LIMIT)
    if not preview.turns:
        text = running or reply_pack.bounded(
            f"Nothing to catch up: xframe has sent {preview.focus} every finished turn of this chat.", TURNS_LIMIT)
        return Pack(text, preview.focus)

    cut = False

    def mark_cut():
        nonlocal cut
        cut = True

    introduction = INTRO
    if preview.left_out:
        introduction += f"\n{left_out_line(len(preview.left_out))}. A completed send closes those turns."
    parts = [introduction]
    if running:
        parts.append(running)
    turns = sorted(preview.turns, key=lambda turn: turn[:2])
    turns_text = reply_pack.bounded("\n".join(line for _, _, line in turns), TURNS_LIMIT, on_cut=mark_cut)
    files_text, file_count = _files(preview, mark_cut)
    commands_text, command_count = _commands(preview, mark_cut)
    parts.extend((
        "Turns you missed\n" + turns_text,
        "The owner's messages\n" + _owner_messages(preview.messages, mark_cut),
        "Files xframe saw change\n" + files_text,
        "Commands xframe saw\n" + commands_text,
    ))
    if preview.reviews:
        verdicts = sorted(preview.reviews.values(), key=lambda result: result.get("time", 0))
        parts.append("Reviews\n" + reply_pack.bounded("\n".join(map(review.line, verdicts)), REVIEWS_LIMIT,
                                                      on_cut=mark_cut))
    if preview.answer and preview.answer.get("truncated"):
        mark_cut()
    parts.append("The other agent's last answer (its account, not evidence)\n"
                 + reply_pack.bounded(_answer(preview.answer), ANSWER_LIMIT, tail=True, on_cut=mark_cut))
    return Pack("\n\n".join(parts), preview.focus, tuple(preview.included), tuple(preview.left_out),
                tuple(preview.running), (len(preview.included), file_count, command_count), cut)
