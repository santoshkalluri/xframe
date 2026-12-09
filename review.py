"""Build a manual review from the ordinary chat's saved observations."""

from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import islice
import json
from pathlib import Path
import re
import time
import uuid

import agents
import chat_memory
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
VERDICTS = ("accepted", "needs revision", "insufficient evidence", "incorrect conclusion",
            "blocked", "human judgment required")
# Reviewers often decorate the line: a list mark, a heading, bold on the label or on the value.
# Quoted and code text never reaches this pattern, and the value must still be an exact label.
_VERDICT_PREFIX = re.compile(r"^\s*(?:(?:#{1,6}|[-+*•]|\d+[.)])\s+)*[*_]*verdict[*_]*\s*:[*_]*", re.I)
_FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")
INSTRUCTIONS = (
    "Look only. Do not change any file of the project. You may read files and run commands; anything you need "
    "to write goes in a NEW folder that you make with `mktemp -d`; never use or remove a folder with a fixed "
    "name; keep it small (no copies of data, no run that writes without end: give every command you start a "
    "time limit); remove your folder when you finish.\n"
    "Your job is to find out whether the owner's problem is really gone. It is not to check that the writer's "
    "account is consistent.\n"
    "List each requirement from the owner's message. Try each yourself in the real program with its real keys "
    "and commands. Use stand-ins or generated input for external services. Try another starting state, key "
    "order or selected agent. The writer's tests alone cannot prove a fix. Compare each claim with the "
    "evidence and name any contradiction. Read the change for other faults. To compare the old code, use "
    "`git show` or a temporary `git worktree`. Never use `git stash` or `git checkout` in the project.\n"
    "The verdict is about the owner's points only:\n"
    "- accepted: you saw every point work, including the other ways you tried.\n"
    "- needs revision: a requested part is missing or still needs a change. Say which. If you would write a "
    "point under 'still open', this is the verdict.\n"
    "- insufficient evidence: the reply may be right but neither you nor xframe saw proof. Name the missing check.\n"
    "- incorrect conclusion: you saw the claim go wrong. Say where and what happened.\n"
    "- blocked: you could not check. Say what you could not reach.\n"
    "- human judgment required: only the owner can settle this question of taste or risk. Ask the question.\n"
    "Faults that are not one of the owner's points go under the heading `Other findings` and never change "
    "the verdict.\n"
    "After the verdict line give one line per owner's point: the point, what you tried, what you saw.\n"
    "The first line of your reply must be exactly one of these lines:\n"
    + "\n".join(f"verdict: {verdict}" for verdict in VERDICTS)
)

REVIEW_WORKING = "The reviewer is still working, so close the review when it finishes or stop it with Esc."
ROW_CHANGED = "The saved review changed. The review rows have been refreshed."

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
    command_output: dict
    attachment_note: str = ""
    attached: str = ""
    skipped: str = ""
    aware_row: str = ""          # the short row of what xframe added to the owner's message
    root: int = 0
    round: int = 1
    followup: str = ""


class Request(str):
    """The agent gets the pack. History and the owner see the short label."""
    def __new__(cls, pack, source, source_name, reviewer_name):
        request = super().__new__(cls, pack)
        request.source_id = source.id
        request.root = source.root or source.id
        request.round = source.round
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


def _with_steering(owner, messages):
    ordered = sorted(messages, key=lambda data: data.get("mid_order", 0))
    steered = [f"(sent during the reply)\n{words}" for data in ordered
               if (words := reply_pack.owner_words(data)).strip()]
    return "\n\n".join(filter(None, (owner, *steered)))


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
          AND NOT EXISTS (SELECT 1 FROM turn_events x WHERE x.turn_id=t.id AND x.kind='replaced')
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
                owner = _with_steering(owner, messages)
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
    root = asked.get("review_root", turn_id)
    followup = ""
    if root != turn_id:
        sent_back = reply_pack.owner_words(asked)
        followup = reply_pack.bounded_owner(sent_back, ATTACHED_LIMIT)
        later_owner_words = owner.removeprefix(sent_back).strip()
        original = [data for _, data in history.user_messages(db, root)]
        if original:
            first = original[0]
            assignment = _with_steering(reply_pack.owner_words(first), original[1:])
            owner = "\n\n".join(filter(None, (assignment, later_owner_words)))
            note = reply_pack.attachment_note(first)
            attached_id = first.get("relay_turn")
            attached = reply_pack.attached_text(first) if note and type(attached_id) is int and attached_id != root else ""
    return Source(turn_id, agent, Path(path_from_key(session["workspace"]) if session else folder),
                  owner, claim, book, reply_pack.command_output(db, turn_id, book, include_success=True), note, attached, skipped,
                  aware_row=asked.get("aware_row") or "", root=root, round=asked.get("review_round", 1),
                  followup=followup)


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
    lines = []
    success_room = 1200
    for index, cmd in enumerate(source.book["commands"]):
        output, cut = source.command_output.get(index, ("", False))
        if cmd.get("state") in ("running", "stopped"):
            line = reply_pack.command_lines(index, cmd, status="stopped")
        elif cmd.get("state") != "error" and (cmd.get("exit_code") == 0 or
                                              cmd.get("exit_code") is None and cmd.get("state") == "ok"):
            line = reply_pack.command_lines(index, cmd)
            if line and (output or cut):
                excerpt = reply_pack.success_tail(output, cut, min(300, success_room))
                if excerpt:
                    success_room -= len(excerpt)
                    line += "\nSaved output:\n" + excerpt
                elif excerpt is None:
                    line += "\ncut here: saved output omitted"
        else:
            line = reply_pack.command_lines(index, cmd, output, cut)
        if line:
            lines.append(line)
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
    if source.followup:
        parts.append("Previous review sent to the writer\n" + source.followup)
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
    labels = {}
    for raw, line, after_quote in verdict_prose(answer):
        if match := _VERDICT_PREFIX.match(line):
            words = raw[match.end():].strip().rstrip("#").strip().strip("*_").strip()      # "## Verdict: blocked ##"
            visible = line[match.end():].strip().rstrip("#").strip().strip("*_").strip()
            if visible and not visible.strip("\0 \t"):
                # The label is plain prose and only the value sits in a code span: still the reviewer's own verdict.
                words = words.strip("`").strip()
                if "`" in words:
                    continue
            normalized = words.casefold().removesuffix(".")
            label = normalized if normalized in VERDICTS else None
            if after_quote and label == "accepted":
                continue      # it may be the end of the quote: such a line can refuse, never accept
            labels.setdefault(label or words, words)
    if len(labels) > 1:
        labels.pop("accepted", None)
    if not labels:
        return "none given"
    if len(labels) == 1 and (label := next(iter(labels))) in VERDICTS:
        return label
    return "verdict not understood: " + one_line(reply_pack.safe(" / ".join(labels.values())))


def verdict_prose(answer):
    # Code spans can cross a newline within the same paragraph.
    paragraph, after_quote = [], []

    def prose():
        text = "\n".join(paragraph)
        if "`" in text:
            text = re.sub(r"(?<!`)(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)",
                          lambda span: "\n".join("\0" * len(line) for line in span[0].split("\n")), text)
        return zip(paragraph, text.split("\n"), after_quote)

    # HTML comments and code blocks are quoted material too.
    answer = re.sub(r"<!--[\s\S]*?(?:-->|\Z)|<(pre|code)\b[^>]*>[\s\S]*?(?:</\1>|\Z)",
                    lambda block: "\n" * block[0].count("\n"), answer, flags=re.I)
    fence = ""
    quoted = False      # Markdown lets a block quote run on over lines without ">", until a blank line
    for raw in answer.splitlines():
        line = raw.strip()
        if fence:
            if line.startswith(fence) and not line.strip(fence[0]):
                fence = ""
            continue
        marker = _FENCE.match(line)
        if marker and marker[1][0] == "`" and "`" in marker[2]:
            marker = None
        indented = raw.startswith(("    ", "\t")) and not paragraph      # an indented code block
        if line.startswith(">"):
            quoted = True
        elif not line or marker:
            quoted = False
        if marker or not line or line.startswith(">") or indented:
            yield from prose()
            paragraph.clear()
            after_quote.clear()
            if marker:
                fence = marker[1]
        else:
            paragraph.append(line)
            after_quote.append(quoted)
    yield from prose()


REVISE = {"needs revision", "incorrect conclusion", "insufficient evidence"}
LIMIT_REASON = "Two review rounds finished without acceptance. Your decision is needed."
CLOSED = "closed by the owner"


def last_result(db, source):
    row = db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='chat_review' "
                     "ORDER BY seq DESC LIMIT 1", (source,)).fetchone()
    return json.loads(row[0]) if row else None


def reviewer_source(db, native_id):
    """A follow-up typed on the reviewer's entry belongs to its most recent review."""
    row = db.execute("""SELECT id FROM turns WHERE native_id=? AND task_id IS NULL AND outcome='completed'
                        ORDER BY finished DESC,id DESC LIMIT 1""", (native_id,)).fetchone()
    if row:
        asked = next(history.user_messages(db, row[0]), (None, {}))[1]
        if source := asked.get("review_turn"):
            result = last_result(db, source)
            if result and result["reviewer_turn"] == row[0]:
                writer = db.execute("SELECT native_id FROM turns WHERE id=?", (source,)).fetchone()
                return source, writer[0], result


def stop_reason(db, conversation, root):
    row = chain_row(db, conversation, root)
    if row:
        result = json.loads(row[1])
        if result.get("limit") or result.get("closed"):
            return next_step(result)
        if result.get("round", 1) >= 2:
            return "This reply was accepted after two review rounds."
    return ""


def remaining(result):
    return result and not result.get("closed") and result["verdict"] != "accepted"


def next_step(result, *, plain=False):
    if result.get("closed"):
        return CLOSED
    if result.get("limit"):
        return LIMIT_REASON
    verdict = result["verdict"]
    key = "/review revise" if plain else "ctrl+r"
    if verdict in REVISE:
        return key + (" asks the writer to run the missing check and show its output"
                      if verdict == "insufficient evidence" else " sends the reviewer's points to the writer")
    if verdict == "blocked":
        return result.get("detail") or "The reviewer did not say what was missing."
    if verdict == "human judgment required":
        if not result.get("question"):
            return "The reviewer gave no question. /review done closes this review."
        return "Your decision · /review done closes this review."
    return ""


class Revision(str):
    def __new__(cls, source, result, points):
        words = ("Run the missing check and show its output. Keep the work as it is."
                 if result["verdict"] == "insufficient evidence" else
                 "Revise your reply to address the reviewer's points.")
        message = super().__new__(cls, words + "\n\n" + points)
        message.source_id = source.id
        message.root = source.root
        message.round = result.get("round", 1) + 1
        message.reviewer_turn = result["reviewer_turn"]
        return message


def revision(db, source):
    result = last_result(db, source.id)
    if not remaining(result) or result["verdict"] not in REVISE or result.get("limit"):
        return None
    points = "\n\n".join(reply_pack.answer_text(data)
                          for data in reversed(list(history.final_answers(db, result["reviewer_turn"]))))
    return Revision(source, result, points or result["verdict"])


def chain_row(db, conversation, root):
    return db.execute("""SELECT e.id,e.payload,e.turn_id FROM turns t JOIN turn_events e ON e.turn_id=t.id
        WHERE (t.conversation=? OR (t.conversation IS NULL AND t.native_id IN
            (SELECT native_id FROM agent_sessions WHERE conversation=?)))
          AND t.task_id IS NULL AND e.kind='chat_review'
          AND coalesce(json_extract(e.payload,'$.root'),e.turn_id)=?
        ORDER BY e.id DESC LIMIT 1""", (conversation, conversation, root)).fetchone()


@contextmanager
def cycle_lock(db, conversation, root):
    # Reviewers in different windows can have different native session locks.
    key = uuid.uuid5(uuid.NAMESPACE_URL, f"xframe/review/{conversation}/{root}")
    lock = sessions.SessionLock(db, key)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def close_target(argument):
    match = re.fullmatch(r"done +([1-9][0-9]{0,17})", argument, re.I)
    return int(match[1]) if match else None


def close(db, conversation, source_id):
    try:
        with cycle_lock(db, conversation, source_id), db:
            return _close(db, conversation, source_id)
    except sessions.ProtocolError as exc:
        if isinstance(exc.__cause__, BlockingIOError):
            return REVIEW_WORKING
        return str(exc)


def _close(db, conversation, source_id):
    db.execute("BEGIN IMMEDIATE")
    row = chain_row(db, conversation, source_id)
    if not row or not remaining(result := json.loads(row[1])):
        roots = [str(root) for _, root, _ in open_reviews(db, conversation)]
        if roots:
            return "Open review turns: " + ", ".join(roots) + ". Use /review done TURN."
        return "No open review on this reply."
    db.execute("UPDATE turn_events SET payload=json_set(payload,'$.closed',?) WHERE id=?", (CLOSED, row[0]))
    db.execute("DELETE FROM chat_questions WHERE chat=? AND turn=? AND speaker='reviewer'",
               (conversation, result["reviewer_turn"]))
    return CLOSED


def open_reviews(db, conversation=None):
    # One current decision per original reply, including decisions made on a revision.
    scope = "" if conversation is None else """
        AND (t.conversation=? OR (t.conversation IS NULL AND t.native_id IN
             (SELECT native_id FROM agent_sessions WHERE conversation=?)))"""
    args = () if conversation is None else (conversation, conversation)
    return db.execute(f"""WITH latest AS (
        SELECT coalesce(t.conversation,s.conversation,t.native_id) chat, e.payload,
            coalesce(json_extract(e.payload,'$.root'),e.turn_id) root,
            row_number() OVER (PARTITION BY coalesce(json_extract(e.payload,'$.root'),e.turn_id)
                               ORDER BY e.id DESC) pos
        FROM turns t JOIN turn_events e ON t.id=e.turn_id JOIN agent_sessions s ON s.native_id=t.native_id
        WHERE e.kind='chat_review' AND t.task_id IS NULL AND json_valid(e.payload) {scope})
        SELECT chat,root,json_extract(payload,'$.reviewer_turn') FROM latest WHERE pos=1
            AND json_extract(payload,'$.verdict')!='accepted' AND coalesce(json_extract(payload,'$.closed'),0)=0
        ORDER BY root""", args)


def pending_steps(db, conversation):
    latest = dict((root, reviewer) for _, root, reviewer in open_reviews(db, conversation))
    if latest:
        offers = db.execute("""SELECT json_extract(e.payload,'$.root'),t.id FROM turns t JOIN turn_events e
            ON t.id=e.turn_id WHERE t.conversation=? AND e.kind='chat_review_offer'
            AND json_extract(e.payload,'$.revision')""", (conversation,))
        for root, revised_turn in offers:
            if root in latest and revised_turn > latest[root]:
                del latest[root]
    return set(latest.values())


def open_counts(db, conversation=None):
    counts = {}
    for chat, _, _ in open_reviews(db, conversation):
        counts[chat] = counts.get(chat, 0) + 1
    return counts


def open_label(count):
    return f"{count} review{'' if count == 1 else 's'} open" if count else ""


def eligible(book):
    return bool(book and any(row.get("kind") in ("new", "changed", "removed", "renamed")
                             for row in book.get("files", ())))


@dataclass
class Offer:
    root: int
    revision: bool


def reviewer_for(writer, available):
    other = "claude" if writer == "codex" else "codex"
    if other in available:
        return other
    return next((agent for agent in available if agent != writer), writer)


def available(ws, agent):
    status = ws.status(agent)
    return status.installed and status.state not in ("not logged in", "cannot start", "native only")


def saved_offer(db, turn, logged=None):
    """Old chats can offer the same action from the evidence they already have."""
    if not turn:
        return None
    if logged is None:
        row = db.execute("SELECT payload FROM turn_events WHERE turn_id=? AND kind='chat_review_offer'",
                         (turn,)).fetchone()
        offer = json.loads(row[0]) if row else None
    else:
        offer = next((data for kind, data in logged if kind == "chat_review_offer"), None)
    if offer is not None:
        if offer.get("revision") and (last_result(db, offer["root"]) or {}).get("closed"):
            return None
        return offer
    if logged is None:
        asked = next(history.user_messages(db, turn), (None, {}))[1]
        book = history.reply_evidence(db, turn)
    else:
        asked = next((data for kind, data in logged if kind == "user"), {})
        book = next((data for kind, data in logged if kind == "chat_evidence"), {})
    if (asked.get("skill_ordinary") is False or "catchup_turns" in asked
            or any(asked.get(key) for key in ("automatic", "plan", "advice", "review_turn", "fresh_divider"))):
        return None
    if eligible(book):
        return {"revision": False}


class RowChanged(sessions.ProtocolError):
    pass


@dataclass
class KeyRow:
    turn: int
    result: dict | None = None
    offer: dict | None = None

    @property
    def version(self):
        if self.result:
            return (self.result["reviewer_turn"], self.result["verdict"], bool(self.result.get("limit")),
                    bool(self.result.get("closed")))
        return ()

    @property
    def action(self):
        if self.offer:
            return ""
        if remaining(self.result) and self.result["verdict"] in REVISE and not self.result.get("limit"):
            return "revise"


def key_row(db, conversation, native_id):
    followed = reviewer_source(db, native_id)
    turn = followed[0] if followed else latest_id(db, conversation, native_id)
    if turn:
        result = last_result(db, turn)
        offer = None if result else saved_offer(db, turn)
        if result or offer:
            return KeyRow(turn, result, offer)


def job_active(db, conversation):
    import catchup
    if catchup.team_active(db, conversation):
        return True
    if not conversation or not db.execute("SELECT 1 FROM sqlite_master WHERE name='job_events'").fetchone():
        return False
    # Old single-agent jobs have no chat id. Their saved /tasks turn names the approved plan.
    return db.execute("""SELECT 1 FROM jobs j JOIN job_events e ON e.job_id=j.id
        WHERE j.state='active' AND json_extract(e.payload,'$.team') IS NULL AND e.kind='job.created'
        AND coalesce(json_extract(e.payload,'$.conversation'), (
            SELECT min(coalesce(t.conversation,s.conversation,s.native_id))
            FROM turns t JOIN agent_sessions s ON t.native_id=s.native_id
                         JOIN turn_events u ON u.turn_id=t.id AND u.kind='user'
            WHERE s.workspace=j.workspace AND t.finished<=j.created
              AND json_extract(u.payload,'$.plan') AND json_extract(u.payload,'$.text')='/tasks ' || j.description
            HAVING count(DISTINCT coalesce(t.conversation,s.conversation,s.native_id))=1))=? LIMIT 1""", (conversation,)).fetchone() is not None


def offer_text(writer, agent, revised=False, *, plain=False):
    name = agents.name(agent)
    key = "/review" if plain else "ctrl+r"
    action = f"{key} asks {name}" + (" in a fresh session" if agent == writer else "")
    return ("revision ready" if revised else "not reviewed") + " · " + action


def record(log, request, agent, model, book, verdict, answer=""):
    root = getattr(request, "root", request.source_id)
    round_number = getattr(request, "round", 1)
    previous = last_result(log.db, request.source_id)
    if previous:
        round_number = max(round_number, previous.get("round", 1) + 1)
    limited = round_number >= 2 and verdict != "accepted"
    result = {
        "reviewer_turn": log.turn_id, "agent": agent,
        "name": request.reviewer_name, "model": model,
        "verdict": "human judgment required" if limited else verdict,
        "round": min(round_number, 2), "root": root,
        "time": time.time(), "no_command": book is not None and not book["commands"],
    }
    if limited:
        result.update(limit=True, reviewer_verdict=verdict)
    if verdict in ("blocked", "human judgment required"):
        saved = reversed(list(history.final_answers(log.db, log.turn_id)))
        rationale = "\n\n".join(reply_pack.answer_text(data) for data in saved) or reply_pack.safe(answer)
        lines = [line for line in rationale.splitlines() if not _VERDICT_PREFIX.match(line)]
        if verdict == "blocked":
            reasons = [line.strip() for line in lines if line.strip()]
            result["detail"] = next((line for line in reasons if re.search(
                r"\b(could not|couldn['’]t|cannot|can['’]t|missing|unavailable|no access)\b", line, re.I)),
                reasons[0] if reasons else "")
        else:
            if question := next(chat_memory.owner_questions("\n".join(lines)), ""):
                result["question"] = question
    if files := getattr(request, "reviewed_files", None):
        result["reviewed_files"] = files
    log.event("chat_review", for_turn=request.source_id, **result)
    return result


def line(result):
    verdict = reply_pack.safe(result.get("reviewer_verdict") or verdict_label(result))
    if result.get("limit") and verdict != "human judgment required":
        verdict += " · human judgment required"
    name = reply_pack.safe(result.get("name") or agents.name(result["agent"]))
    suffix = " · the reviewer ran no command" if result.get("no_command") else ""
    if result.get("show_file_change"):
        suffix += CHANGED
    return f"reviewed by {name}: {verdict}{suffix}" + (" · " + CLOSED if result.get("closed") else "")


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
