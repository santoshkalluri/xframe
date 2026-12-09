"""Edit the newest owner message in one chat entry."""
from dataclasses import dataclass
import json

import agents
import chat_evidence
import chat_memory
import history
import reply_pack
import sessions
from sessions import ProtocolError
from textsafe import one_line


class CannotGoBack(ProtocolError):
    pass


@dataclass(frozen=True)
class Finished:
    active: bool
    row: str = ""
    reason: str = ""
    ordinary: bool = False
    fold: str = ""


@dataclass(frozen=True)
class Target:
    turn_id: int
    native_id: str
    agent: str
    words: str
    checkpoint: str | None
    replaced_turns: tuple
    files: tuple = ()
    commands: bool = False


class Send(str):
    """The replacement words. Added background is kept separate from the owner's text."""
    def __new__(cls, words, target):
        made = super().__new__(cls, words)
        made.words = words
        made.target = target
        made.shown = words
        made.background = changes_background(target)
        return made

    @property
    def wire(self):
        return "\n\n".join(filter(None, (str(self), self.background)))


def _ordinary(payload):
    return not any(payload.get(key) for key in
                   ("automatic", "plan", "advice", "review_turn", "revision_of"))


def latest(db, conversation, native_id):
    """The newest editable owner turn in this entry, with the point before it."""
    if not conversation or not native_id:
        raise CannotGoBack("There is no sent message to edit in this entry.")
    entry = sessions.entry_sessions(db, conversation, native_id)
    placeholders = ",".join("?" for _ in entry)
    rows = db.execute(f"""
        SELECT t.*,u.payload FROM turns t JOIN turn_events u ON u.turn_id=t.id AND u.kind='user'
        WHERE t.native_id IN ({placeholders}) AND t.task_id IS NULL
          AND NOT EXISTS (SELECT 1 FROM turn_events r WHERE r.turn_id=t.id AND r.kind='replaced')
        ORDER BY t.started DESC,t.id DESC,u.seq DESC,u.id DESC
        """, entry).fetchall()
    chosen = None
    for row in rows:
        try:
            data = json.loads(row["payload"])
        except (ValueError, TypeError):
            continue
        words = reply_pack.owner_words(data)
        if _ordinary(data) and isinstance(words, str) and words.strip():
            if data.get("mid"):
                name = agents.name(row["agent"])
                raise CannotGoBack(f"Your newest message to {name} went into a running reply (alt+s). "
                                   "It cannot be edited on its own.")
            chosen = row, words
            break
    if chosen is None:
        raise CannotGoBack("There is no sent message to edit in this entry.")
    row, words = chosen
    prior = db.execute("""
        SELECT json_extract(e.payload,'$.id') FROM turns t JOIN turn_events e ON e.turn_id=t.id
        WHERE t.native_id=? AND t.started<? AND e.kind='native_checkpoint' AND t.outcome='completed'
        ORDER BY t.started DESC,t.id DESC,e.seq DESC LIMIT 1
        """, (row["native_id"], row["started"])).fetchone()
    first = db.execute("SELECT 1 FROM turns WHERE native_id=? AND started<? LIMIT 1",
                       (row["native_id"], row["started"])).fetchone() is None
    checkpoint = prior[0] if prior else None
    if not first and not checkpoint:
        raise CannotGoBack("This chat was recorded before edits were possible.")
    later = db.execute(f"""
        SELECT id FROM turns WHERE native_id IN ({placeholders}) AND started>=? ORDER BY started,id
        """, (*entry, row["started"])).fetchall()
    files, commands = _book_changes(db, row["id"])
    return Target(row["id"], row["native_id"], row["agent"], words, checkpoint,
                  tuple(item[0] for item in later), tuple(files), bool(commands))


def changes(target):
    # Filled by latest callers that have a database; kept as a helper for Send construction.
    return getattr(target, "_changes", ())


def _book_changes(db, turn_id):
    book = history.reply_evidence(db, turn_id) or {}
    files = list(dict.fromkeys(reply_pack.file_name(row) for row in book.get("files", ())
                              if row.get("path") and row.get("kind") not in (None, "reported")))
    commands = list(book.get("commands") or chat_evidence.commands(db, turn_id, {}))
    return files, commands


def changes_row(db, turn_id):
    files, commands = _book_changes(db, turn_id)
    if files:
        return f"its changes stay on disk: {len(files)} file{'s' if len(files) != 1 else ''}"
    if commands:
        return "its commands already ran"
    return ""


def target_changes_row(target):
    if target.files:
        return f"its changes stay on disk: {len(target.files)} file{'s' if len(target.files) != 1 else ''}"
    if target.commands:
        return "its commands already ran"
    return ""


def replaced_changes_row(logged):
    return next((data.get("changes", "") for kind, data in logged if kind == "replaced"), "")


def changes_background(target):
    files = getattr(target, "files", ())
    commands = getattr(target, "commands", False)
    if files:
        names = ", ".join(files[:5]) + (f", +{len(files) - 5} more" if len(files) > 5 else "")
        return ("Background: an earlier answer to a replaced message already changed these files and they "
                f"were not undone: {names}.")
    if commands:
        return "Background: an earlier answer to a replaced message already ran commands; they were not undone."
    return ""


def with_changes(db, target):
    if target.files or target.commands:
        return target
    files, commands = _book_changes(db, target.turn_id)
    return Target(target.turn_id, target.native_id, target.agent, target.words, target.checkpoint,
                  target.replaced_turns, tuple(files), bool(commands))


def mark_replaced(db, conversation, turn_ids, replacement):
    """Keep old events, adding one durable replacement marker to each old turn."""
    inserted = False
    with db:
        for turn_id in turn_ids:
            if db.execute("SELECT 1 FROM turn_events WHERE turn_id=? AND kind='replaced'", (turn_id,)).fetchone():
                continue
            payload = {"by": replacement}
            if row := changes_row(db, turn_id):
                payload["changes"] = row
            db.execute("""INSERT INTO turn_events(turn_id,seq,stamp,kind,payload)
                        SELECT ?,coalesce(max(seq),0)+1,strftime('%s','now'),'replaced',?
                        FROM turn_events WHERE turn_id=?""",
                       (turn_id, json.dumps(payload), turn_id))
            inserted = True
        # Derived memory readers filter source turns. Remove already-derived rows from old turns.
        marks = ",".join("?" for _ in turn_ids) or "NULL"
        db.execute(f"DELETE FROM chat_questions WHERE chat=? AND turn IN ({marks})", (conversation, *turn_ids))
        if inserted:
            chat_memory.commit_edit(db, replacement)


def fold_text(logged):
    lines = 0
    for kind, data in logged:
        if kind in ("user", "text"):
            text = data.get("shown", data.get("text", ""))
            if isinstance(text, str) and text:
                lines += text.count("\n") + 1
    lines = max(1, lines)
    return f"replaced by your edit · {lines} line{'' if lines == 1 else 's'}"


async def send(ws, target, words):
    """Core path shared by the full window and plain mode."""
    target = with_changes(ws.db, target)
    request = Send(words, target)
    async for _ in ws.send(request):
        pass
    if not history.is_replaced(ws.db, target.turn_id):
        raise CannotGoBack(f"{ws.name} cannot go back. Your new text was not sent.")

