"""Build a manual review from the ordinary chat's saved observations."""

from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import islice
import json
from pathlib import Path
import re
import time

import agents
import history
import folder_snapshot
import reply_pack
import sessions
from textsafe import one_line, path_key, path_from_key

PACK_LIMIT = 60_000
OWNER_LIMIT = 8_000
ATTACHED_LIMIT = 2_000
CLAIM_LIMIT = 10_000
COMMANDS_LIMIT = 12_000
FILES_LIMIT = PACK_LIMIT - OWNER_LIMIT - CLAIM_LIMIT - COMMANDS_LIMIT - 2_000

CHAT_ONLY = "/review is for chat replies."
VERDICTS = {
    "accepted": ("accepted", "accept", "approve", "approved", "lgtm", "looks good"),
    "needs revision": ("needs revision", "needs changes", "revise", "reject", "rejected", "changes requested"),
}
_VERDICT_PREFIX = re.compile(r"""^\s*(?:(?:[>*_+\-•"'“‘]|\d+[.)])\s*)*verdict[*_]*:""", re.I)
_VERDICT_EDGES = " \t*_\"'“”‘’"
INSTRUCTIONS = (
    "Look only. Do not change any file of the project. You may read files and run commands; anything you need "
    "to write goes in a NEW folder that you make with `mktemp -d`; never use or remove a folder with a fixed "
    "name; keep it small (no copies of data, no run that writes without end: give every command you start a "
    "time limit); remove your folder when you finish.\n"
    "Your job is to find out whether the owner's problem is really gone. It is not to check that the first "
    "agent's account is consistent.\n"
    "1. From the owner's message alone, list the owner's points: each thing the owner saw go wrong or asked "
    "for.\n"
    "2. Try each point yourself on the changed program, through the path the owner uses: the real program "
    "with its real keys and commands, with stand-in or generated input where a real service would be needed. "
    "Then try to make the same point go wrong again by other ordinary ways an owner would reach it (another "
    "starting state, another order of the same keys, the other agent selected). The first agent's own tests "
    "do not count as proof: the one who made the change wrote them. To compare with the code before the "
    "change use `git show` or a `git worktree` in a temporary folder; never `git stash` or `git checkout` "
    "in the project.\n"
    "3. Then read the change for other faults.\n"
    "The verdict is about the owner's points only:\n"
    "- `accepted`: you saw every one of the owner's points work yourself, and none of your other ways made "
    "one go wrong.\n"
    "- `needs revision`: at least one of the owner's points still goes wrong in some ordinary way, also when "
    "the change made it rarer and also when that way behaved the same before the change. If you would write "
    "a point under 'still open', this is the verdict.\n"
    "If you could not try one of the owner's points, say what evidence is missing in your explanation.\n"
    "Faults that are not one of the owner's points go under the heading `Other findings` and never change "
    "the verdict.\n"
    "After the verdict line give one line per owner's point: the point, what you tried, what you saw.\n"
    "The first line of your reply must be exactly one of these lines:\n"
    + "\n".join(f"verdict: {verdict}" for verdict in VERDICTS)
)

NO_REPLY = "No finished reply to review."
NO_AGENT = "No second agent is open for review."
SAME_SESSION = "Choose a different agent session to review this reply."


@dataclass
class Source:
    id: int
    agent: str
    folder: Path
    owner: str
    claim: dict
    book: dict
    failed_output: dict
    attachment_note: str = ""
    attached: str = ""
    skipped: str = ""
    aware_row: str = ""          # the short row of what xframe added to the owner's message


class Request(str):
    """The agent gets the pack. History and the owner see the short label."""
    def __new__(cls, pack, source, source_name, reviewer_name):
        request = super().__new__(cls, pack)
        request.source_id = source.id
        request.folder = source.folder
        request.reviewer_name = reply_pack.safe(reviewer_name)
        request.reviewed_files = [
            [path_key(source.folder / reply_pack.file_name(row)), row["hash"]]
            for row in source.book.get("files", ())
            if row["kind"] != "reported" and row.get("hash")
        ]
        files = sum(row["kind"] != "reported" for row in source.book.get("files", ()))
        commands = len(source.book.get("commands", ()))
        request.shown = (f"/review → {request.reviewer_name}: {reply_pack.safe(source_name)}'s reply · "
                         f"{files} file{'' if files == 1 else 's'} · {commands} command{'' if commands == 1 else 's'}")
        return request


@dataclass
class Recorded:
    source_id: int
    result: dict

    @property
    def text(self):
        return display_line(self.result)


def named(argument, agent, *labels):
    names = (agent, agents.name(agent), getattr(agents.get(agent), "command_name", agent), *labels)
    return argument.casefold().lstrip("/") in {label.casefold() for label in names}


def _select(db, conversation, native_id, *, include_unfinished=False):
    if not conversation or not native_id:
        return None
    entry = sessions.entry_sessions(db, conversation, native_id)
    rows = db.execute("""
        SELECT t.id, t.native_id, t.agent, t.outcome, u.payload
        FROM turns t JOIN turn_events u ON u.id=(
          SELECT id FROM turn_events WHERE turn_id=t.id AND kind='user' ORDER BY seq LIMIT 1)
        WHERE (t.conversation=? OR (t.conversation IS NULL AND t.native_id IN
               (SELECT native_id FROM agent_sessions WHERE conversation=?)))
          AND t.native_id IN (SELECT value FROM json_each(?)) AND t.task_id IS NULL AND t.finished IS NOT NULL
          AND t.outcome IN ('completed', 'interrupted', 'failed', 'crashed')
          AND json_extract(u.payload, '$.review_turn') IS NULL
          AND ((t.outcome <> 'completed' AND NOT ?) OR (
               json_extract(u.payload, '$.catchup_turns') IS NULL
               AND json_extract(u.payload, '$.fresh_divider') IS NULL
               AND json_extract(u.payload, '$.fresh_words') IS NULL))
          AND json_extract(u.payload, '$.plan') IS NOT TRUE
          AND json_extract(u.payload, '$.advice') IS NOT TRUE
        ORDER BY t.finished DESC, t.id DESC
        """, (conversation, conversation, json.dumps(entry), include_unfinished))
    skipped = ""
    for turn_id, native_id, agent, outcome, raw in rows:
        asked = json.loads(raw)
        owner = reply_pack.owner_words(asked)
        if asked.get("relay") and not owner and "\n\n(xframe auto:" in asked.get("text", ""):
            continue
        messages = [data for _, data in history.user_messages(db, turn_id) if data.get("mid")]
        if owner.strip() or messages or asked.get("relay") or asked.get("earlier_turn"):
            if outcome != "completed" and not include_unfinished:
                if not skipped:
                    skipped = ("The newest turn was stopped; this reviews the reply before it."
                               if outcome == "interrupted"
                               else "The newest turn failed; this reviews the reply before it.")
                continue
            if messages:
                messages.sort(key=lambda data: data.get("mid_order", 0))
                steered = [f"(sent during the reply)\n{words}" for data in messages
                           if (words := reply_pack.owner_words(data)).strip()]
                owner = "\n\n".join(filter(None, (owner, *steered)))
            return turn_id, native_id, agent, asked, owner, bool(messages), skipped
    return None


def latest_id(db, conversation, native_id, *, include_unfinished=False):
    selected = _select(db, conversation, native_id, include_unfinished=include_unfinished)
    return selected[0] if selected else None


def latest(db, conversation, folder, native_id):
    selected = _select(db, conversation, native_id)
    if selected is None:
        return None
    turn_id, native_id, agent, asked, owner, steered, skipped = selected
    if steered:
        # An acknowledgement can be saved as a separate completed message after the answer.
        answers = [reply_pack.answer_text(answer) for answer in history.final_answers(db, turn_id)][::-1]
        combined = "\n\n".join(answers)
        if len(combined) > CLAIM_LIMIT and len(answers) > 1:
            # Leave room for each segment even if one of them repeats a long owner message.
            room = (CLAIM_LIMIT - 2 * (len(answers) - 1)) // len(answers)
            combined = "\n\n".join(reply_pack.bounded(answer, room, tail=True) for answer in answers)
        claim = {"text": combined} if combined else {}
    else:
        claim = history.final_answer(db, turn_id)
    session = sessions.get_session(db, native_id)
    book = history.reply_evidence(db, turn_id) or {}
    note = reply_pack.attachment_note(asked)
    attached_id = asked.get("relay_turn")
    attached = (reply_pack.attached_text(asked) if note and type(attached_id) is int
                and attached_id != turn_id else "")
    return Source(turn_id, agent, Path(path_from_key(session["workspace"]) if session else folder),
                  owner, claim, book, reply_pack.failed_output(db, turn_id, book), note, attached, skipped,
                  asked.get("aware_row") or "")


def _files(source, room):
    book = source.book
    if not book:
        return "No saved file evidence for this reply."
    rows = sorted(book["files"], key=lambda row: row.get("ctime_ns", row.get("mtime_ns", 0)), reverse=True)
    notes = [note for note in (reply_pack.look_only_note(book, quiet=True),
                               history.OVERLAP_NOTE if history.OVERLAP_NOTE in book["notes"] else "",
                               reply_pack.DIFF_NOTE + "\n" if any(row["kind"] != "reported" for row in rows) else "",
                               reply_pack.folder_note(book)) if note]
    preface = reply_pack.bounded("\n".join(notes), room // 4)
    if not rows:
        status = "No file changes observed." if not book.get("files_note") else "No file list available."
        return "\n".join(filter(None, (preface, status)))

    list_room = room // 3
    entries = [(source.folder, row, book) for row in rows]
    summaries, changes = reply_pack.file_summaries(entries, change_limit=room - len(preface) - list_room - 3)
    listed = []
    for index, summary in enumerate(summaries):
        text = reply_pack.safe("\n".join(summary))
        left = len(summaries) - index - 1
        reserve = len(f"\ncut here: {left} more file names") if left else 0
        if len(text) + reserve > list_room:
            listed.append(f"cut here: {left + 1} more file names")
            break
        listed.append(text)
        list_room -= len(text) + 1
    files = "\n".join(filter(None, (preface, *listed)))
    return files + ("\n\n" + "\n".join(changes) if changes else "")


def _commands(source):
    if not source.book:
        return "No saved command evidence for this reply."
    if not source.book["commands"]:
        return "No commands observed."
    lines = [reply_pack.command_lines(index, cmd, *source.failed_output.get(index, ()))
             for index, cmd in enumerate(source.book["commands"])]
    lines = [line for line in lines if line]
    shown = []
    room = COMMANDS_LIMIT
    total_lines = sum(line.count("\n") + 1 for line in lines)
    for line in lines:
        remaining = total_lines - line.count("\n") - 1
        reserve = len(f"\ncut here: {remaining} more lines") if remaining else 0
        if len(line) + reserve > room:
            break
        shown.append(line)
        room -= len(line) + 1
        total_lines = remaining
    if total_lines:
        shown.append(f"cut here: {total_lines} more lines")
    return "\n".join(shown)


def pack(source):
    claim = reply_pack.answer_text(source.claim)
    note = reply_pack.bounded(source.attachment_note, 400)
    owner = reply_pack.bounded_owner(source.owner, OWNER_LIMIT - (len(note) + 1 if note else 0))
    parts = ["Owner's message\n" + "\n".join(filter(None, (owner, note)))]
    if source.skipped or source.aware_row:
        parts.append("xframe's message\n" + "\n".join(filter(None, (
            source.skipped, reply_pack.bounded(source.aware_row, 400)))))
    if source.attached:
        parts.append("Attached to the owner's message (an agent's account, not evidence)\n"
                     + reply_pack.bounded(source.attached, ATTACHED_LIMIT, tail=True))
    parts.extend((
        "Review instructions\n" + INSTRUCTIONS,
        "Commands xframe saw (run by the first agent)\n" + _commands(source),
        "The first agent's account (not evidence)\n" + reply_pack.bounded(claim, CLAIM_LIMIT, tail=True),
    ))
    heading = "Files xframe saw\n"
    room = PACK_LIMIT - sum(map(len, parts)) - 2 * len(parts) - len(heading)
    parts.insert(-2, heading + _files(source, min(FILES_LIMIT, room)))
    return "\n\n".join(parts)


def verdict_for(answer):
    for line in answer.splitlines():
        if match := _VERDICT_PREFIX.match(line):
            words = line[match.end():].strip(_VERDICT_EDGES)
            normalized = " ".join(words.casefold().split())
            return next((verdict for verdict, aliases in VERDICTS.items() if normalized in aliases),
                        f"verdict not understood: {one_line(reply_pack.safe(words))}")
    return "none given"


def record(log, request, agent, model, book, verdict):
    result = {
        "reviewer_turn": log.turn_id, "agent": agent,
        "name": request.reviewer_name, "model": model,
        "verdict": verdict,
        "time": time.time(), "no_command": book is not None and not book["commands"],
    }
    if files := getattr(request, "reviewed_files", None):
        result["reviewed_files"] = files
    log.event("chat_review", for_turn=request.source_id, **result)
    return result


def line(result):
    verdict = reply_pack.safe(verdict_label(result))
    name = reply_pack.safe(result.get("name") or agents.name(result["agent"]))
    suffix = " · the reviewer ran no command" if result.get("no_command") else ""
    if result.get("show_file_change"):
        suffix += CHANGED
    return f"reviewed by {name}: {verdict}{suffix}"


CHANGED = " · files changed since this review"


@lru_cache(maxsize=4096)
def _digest(path, info):
    return folder_snapshot.describe(path, expected=info)[1]


def files_changed(result):
    for encoded, saved in result.get("reviewed_files", ()):
        path = path_from_key(encoded)
        info = folder_snapshot._stat(path, strict=True)
        if info is None or _digest(path, info) != saved:
            return True
    return False


def display_line(result):
    return line(result) + (CHANGED if files_changed(result) else "")


def catchup_display(preview):
    """The owner's preview of a catch-up, including the current state of its verdicts."""
    import catchup
    stale = {key for key, result in preview.reviews.items() if files_changed(result)}
    if not stale:
        return catchup.pack(preview)
    shown = [(stamp, key, text + CHANGED if key in stale and "'s review: " in text else text)
             for stamp, key, text in preview.turns]
    reviews = {key: dict(result, show_file_change=True) if key in stale else result
               for key, result in preview.reviews.items()}
    return catchup.pack(replace(preview, turns=shown, reviews=reviews))


def verdict_label(result):
    verdict = result["verdict"] if result else "none given"
    return "no verdict given" if verdict == "none given" else verdict


def results_for(db, source_id, reviewer_id):
    return (result for result in history.chat_reviews(db, source_id) if result["reviewer_turn"] == reviewer_id)


def results(db, turn_id, logged):
    for kind, data in logged:
        if kind == "chat_review":
            yield data
        elif kind == "user" and data.get("review_turn"):
            yield from results_for(db, data["review_turn"], turn_id)


def lines(db, turn_id, logged):
    for result in results(db, turn_id, logged):
        yield display_line(result)
