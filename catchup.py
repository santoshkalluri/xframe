"""Build a local preview of the chat a particular entry has missed."""

from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import agents
import chat_evidence
import history
import reply_pack
import review
from textsafe import one_line, path_from_key

INTRO = ("xframe catch-up: what happened in this chat since you last replied. Built by xframe from its own "
         "records; the other agent's own words are marked as its account.")
USAGE = "Use /catchup show."
CHAT_ONLY = "/catchup is for chat replies."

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
    turns: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    books: list = field(default_factory=list)
    commands: list = field(default_factory=list)
    reviews: dict = field(default_factory=dict)
    missing_books: int = 0
    overlap: bool = False
    answer: dict | None = None


def load(db, conversation, native_id, name, *, names=None, pending=()):
    """Read the saved records on the caller's SQLite thread. The file look happens in pack()."""
    preview = Preview(name)
    if not conversation:
        return preview
    entries = {row["native_id"]: row for row in db.execute(
        "SELECT native_id, agent, model, workspace FROM agent_sessions WHERE conversation=?", (conversation,))}
    counts = Counter(row["agent"] for row in entries.values())
    names = names or {}

    def entry_name(session, agent):
        if session in names:
            return names[session]
        label = agents.name(agent)
        if counts[agent] > 1:
            entry = entries.get(session)
            model = entry["model"] if entry else None
            if model and agents.known(agent):
                model = agents.get(agent).model_label(model)
            label += f" {model or 'default'}"
        return label

    if native_id in entries:
        preview.focus = entry_name(native_id, entries[native_id]["agent"])

    # The transcript is ordered by finish time. Running turns can have started before the cutoff.
    missed, running = [], {}
    cutoff = False
    for row in reversed(history.conversation_turns(db, conversation)):
        session = row["native_id"]
        outcome = "running" if row["id"] in pending else row["outcome"]
        if row["task_id"] is not None or (outcome not in OUTCOMES and outcome != "running"):
            continue
        if (cutoff and outcome != "running") or (session == native_id and outcome != "completed"):
            continue
        prompts = list(history.user_messages(db, row["id"]))
        first = prompts[0][1] if prompts else {}
        if first.get("plan") or first.get("advice"):
            continue
        if session == native_id:
            cutoff = True
        elif outcome == "running":
            running[session] = entry_name(session, row["agent"])
        else:
            missed.append((row, prompts))
    preview.running = list(reversed(running.values()))

    newest_ordinary = None
    for row, prompts in reversed(missed):
        turn_id, session = row["id"], row["native_id"]
        who = entry_name(session, row["agent"])
        ended = OUTCOMES[row["outcome"]]
        finished = row["finished"] or row["started"]
        request = prompts[0][1].get("review_turn") if prompts else None
        for result in history.chat_reviews(db, turn_id):
            preview.reviews[result["reviewer_turn"]] = result
        if request:
            results = list(review.results_for(db, request, turn_id))
            result = results[-1] if results else None
            if result:
                preview.reviews[turn_id] = result
            preview.turns.append((row["started"], turn_id, f"review request to {who}: {ended}"))
            if result or history.final_answer(db, turn_id):
                preview.turns.append((finished, turn_id, f"{who}'s review: {review.verdict_label(result)} · {ended}"))
        else:
            preview.turns.append((finished, turn_id, f"{who}: {ended}"))
            newest_ordinary = turn_id
        for stamp, asked in prompts:
            if asked.get("review_turn"):
                continue
            words = reply_pack.owner_words(asked)
            if words.strip():
                preview.messages.append((stamp, who, words))

        book = history.reply_evidence(db, turn_id)
        if not preview.overlap:
            preview.overlap = (history.OVERLAP_NOTE in (book or {}).get("notes", ())
                               or history.overlapping_turn(db, turn_id))
        if book is None:
            preview.missing_books += 1
            continue
        entry = entries.get(session)
        folder = Path(path_from_key(entry["workspace"])) if entry else None
        preview.books.append((folder, book))
        outputs = reply_pack.failed_output(db, turn_id, book)
        for index, command in enumerate(book["commands"]):
            stamp = command.get("start")
            preview.commands.append((row["started"] if stamp is None else stamp, command, outputs.get(index, "")))

    if newest_ordinary is not None:
        preview.answer = history.final_answer(db, newest_ordinary)
    return preview


def _owner_messages(messages):
    if not messages:
        return "No saved owner messages in these turns."
    entries = [(reply_pack.bounded(one_line(f"To {who}:"), TURNS_LIMIT), reply_pack.safe(words))
               for _, who, words in sorted(messages, key=lambda row: row[0])]
    blocks = [f"{label}\n{words}" for label, words in entries]
    full = "\n\n".join(blocks)
    if len(full) <= OWNER_LIMIT:
        return full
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


def _files(preview):
    notes, coverage, union = [], [], {}
    if preview.overlap:
        notes.append(history.OVERLAP_NOTE)
    if count := preview.missing_books:
        notes.append(f"{count} of the missed turns were made before xframe kept records of changes.")
    for folder, book in preview.books:
        if note := reply_pack.look_only_note(book, review_request=book.get("reviewing")):
            notes.append(note)
        if note := reply_pack.folder_note(book):
            coverage.append(note)
        for row in book["files"]:
            key = folder, reply_pack.file_name(row)
            if row["kind"] != "reported" or key not in union or union[key][1]["kind"] == "reported":
                union[key] = (folder, row, book.get("exact_paths"))
    listed, changes = reply_pack.file_lines(union.values())
    listed = [*dict.fromkeys(coverage), *listed]
    if not union and preview.books:
        missing = any(book.get("files_note") for _, book in preview.books)
        listed.append("No file list available." if missing else "No file changes observed.")
    if changes:
        listed = [reply_pack.DIFF_NOTE, "", *listed, "", *changes]
    return "\n".join([*dict.fromkeys(notes), *listed])


def _commands(preview):
    if not preview.commands:
        return "No commands observed." if preview.books else "No saved command evidence for these turns."
    ordered = sorted(preview.commands, key=lambda row: row[0])
    total = len(ordered)
    newest = reversed(list(enumerate(ordered)))
    priority, regular = [], []
    for index, (_, command, output) in newest:
        group = priority if chat_evidence._failed(command) or command.get("check") else regular
        group.append((index, command, output))

    # Use the full share if everything fits. Otherwise reserve room for the count of omitted commands.
    kept = {}
    room = COMMANDS_LIMIT
    for index, command, output in priority + regular:
        if len(kept) == COMMAND_COUNT:
            break
        text = reply_pack.safe(reply_pack.command_lines(index, command, output))
        reserve = len(f"cut here: {total - len(kept) - 1} more lines") + 1 if len(kept) + 1 < total else 0
        if len(text) + reserve <= room:
            kept[index] = text
            room -= len(text) + 1
    lines = [kept[index] for index in sorted(kept)]
    if omitted := total - len(kept):
        lines.append(f"cut here: {omitted} more lines")
    return "\n".join(lines)


def _answer(claim):
    if claim is None:
        return "No missed ordinary turn."
    if not claim:
        return "No saved final answer for the newest missed ordinary turn."
    text = claim["text"]
    if claim.get("truncated"):
        text += "\nThe saved answer ended at xframe's history limit."
    return text


def pack(preview):
    running = reply_pack.bounded("\n".join(
        f"{who} is still replying; that turn is not included." for who in preview.running), RUNNING_LIMIT)
    if not preview.turns:
        nothing = reply_pack.bounded(f"Nothing to catch up: {preview.focus} has seen every turn of this chat.",
                                    TURNS_LIMIT)
        return "\n".join(filter(None, (nothing, running)))

    parts = [INTRO]
    if running:
        parts.append(running)
    turns = sorted(preview.turns, key=lambda turn: turn[:2])
    parts.extend((
        "Turns you missed\n" + reply_pack.bounded("\n".join(line for _, _, line in turns), TURNS_LIMIT),
        "The owner's messages\n" + _owner_messages(preview.messages),
        "Files xframe saw change\n" + reply_pack.bounded(_files(preview), FILES_LIMIT),
        "Commands xframe saw\n" + _commands(preview),
    ))
    if preview.reviews:
        verdicts = sorted(preview.reviews.values(), key=lambda result: result.get("time", 0))
        parts.append("Reviews\n" + reply_pack.bounded("\n".join(map(review.line, verdicts)), REVIEWS_LIMIT))
    parts.append("The other agent's last answer (its account, not evidence)\n"
                 + reply_pack.bounded(_answer(preview.answer), ANSWER_LIMIT, tail=True))
    return "\n\n".join(parts)
