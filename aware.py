"""A short record of what happened since an entry last heard from this chat."""

from dataclasses import dataclass
import sqlite3

import agents
import catchup
import chat_evidence
import history
from quoted_text import quote
import reply_pack
import review
import sessions

LIMIT = 1200
CUE = ('xframe keeps a searchable record of earlier work in this folder by both agents: '
       'run xframe find "words" when earlier work matters.')
CUE_ROW = "lookup cue sent"


def enabled(db):
    return sessions.setting(db, "aware", "on") == "on"


def command(db, argument):
    option = argument.strip().lower()
    if option in ("on", "off"):
        sessions.set_setting(db, "aware", option)
    elif option:
        return "Use /aware, /aware on, or /aware off."
    return f"Awareness is {'on' if enabled(db) else 'off'}."


def session_needs_cue(db, native_id):
    return bool(sessions.setting(db, f"aware.session:{native_id}")) and not db.execute(
        """SELECT 1 FROM turns t JOIN turn_events e ON e.turn_id=t.id
           WHERE t.native_id=? AND e.kind='user' AND json_extract(e.payload, '$.aware_cue')
           LIMIT 1""", (native_id,)).fetchone()


@dataclass(frozen=True)
class Added:
    block: str
    ids: tuple
    row: str
    cue: bool

    def append(self, prompt):
        return "\n\n".join(part for part in (str(prompt), self.block, CUE if self.cue else "") if part)

    def saved(self):
        return {**({"aware_turns": self.ids, "aware_row": self.row} if self.ids else {}),
                **({"aware_cue": True} if self.cue else {})}

    @property
    def shown(self):
        return self.row or CUE_ROW


def saved_row(asked):
    return asked.get("aware_row") or (CUE_ROW if asked.get("aware_cue") else "")


class EchoFilter:
    """Keep an exact copy of attached context out of the agent's displayed reply."""

    def __init__(self):
        self.parts = []
        self.pending = ""

    def add(self, addition):
        for part in (addition.block, CUE if addition.cue else ""):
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
    if asked.get("fresh_divider"):
        return asked.get("fresh_words", "")
    if asked.get("catchup_turns"):
        return catchup.sent_words(asked)
    return reply_pack.owner_words(asked)


@dataclass
class Facts:
    owner: str
    answer: str
    files: list
    commands: list
    verdicts: list


def facts(db, turn_id, *, whole_reply=False):
    prompts = [asked for _, asked in history.user_messages(db, turn_id)]
    book = history.reply_evidence(db, turn_id) or {}
    verdicts = list(history.chat_reviews(db, turn_id))
    if prompts and (source := prompts[0].get("review_turn")):
        verdicts.extend(review.results_for(db, source, turn_id))
    commands = book.get("commands")
    if commands is None:
        commands = chat_evidence.commands(db, turn_id, {})
    if whole_reply:
        answer = "\n\n".join(reply_pack.answer_text(data) for kind, data in history.turn_events(db, turn_id)
                             if kind == "text" and data.get("text", "").strip())
    else:
        claim = history.final_answer(db, turn_id)
        answer = reply_pack.answer_text(claim) if claim else ""
    return Facts(
        "\n".join(filter(None, (owner_words(asked) for asked in prompts))),
        answer,
        list(dict.fromkeys(reply_pack.file_name(row) for row in book.get("files", ())
                           if row.get("path") and row.get("kind") not in ("reported", None))),
        commands, verdicts)


def count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


def command_count(commands, failed):
    return count(commands, "command") + (f", {failed} failed" if failed else "")


def command_text(cmd):
    return cmd.get("shell") or cmd.get("command") or ""


def verdict_text(verdict):
    return verdict.get("name") or agents.name(verdict["agent"]), review.verdict_label(verdict)


def item(turn_id, who, data):
    paths = []
    for index, path in enumerate(data.files):
        paths.append(quote(path, inline=True, filename=True))
        left = len(data.files) - index - 1
        if len(", ".join(paths)) + (len(f", +{left} more") if left else 0) > 105:
            paths[-1] = f"+{left + 1} more"
            break
    failed = sum(map(chat_evidence._failed, data.commands))
    parts = [f"turn {turn_id}", who, "owner asked " + quote(data.owner, inline=True, limit=84),
             "xframe saw " + count(len(data.files), "file")]
    if paths:
        parts[-1] += " (" + ", ".join(paths) + ")"
    parts.append(command_count(len(data.commands), failed))
    checks = [cmd for cmd in data.commands if cmd.get("check") and cmd.get("end") is not None]
    # Books saved by older builds can have a status without an end stamp.
    if not checks:
        checks = [cmd for cmd in data.commands if cmd.get("check")]
    if checks:
        check = max(checks, key=lambda cmd: cmd.get("end") or 0)
        text = quote(command_text(check), command=True, inline=True, limit=94)
        status = chat_evidence.command_status(check)
        stale = ", ended before the last change" if check.get("ended_before_change") else ""
        parts.append(f"last check {text} ({status}{stale})")
    if data.verdicts:
        reviewer, verdict = verdict_text(data.verdicts[-1])
        parts.append(f"verdict {quote(verdict, inline=True, limit=60)} by {quote(reviewer, inline=True, limit=50)}")
    if data.answer.strip():
        line = next(line for line in data.answer.splitlines() if line.strip())
        parts.append("own account, xframe did not check " + quote(line, inline=True, limit=104))
    return " · ".join(parts)


def prepare(db, conversation, native_id, name, *, cue=True, already=()):
    if not enabled(db):
        return None
    try:
        add_cue = cue and session_needs_cue(db, native_id)
        if not conversation:
            return Added("", (), "", True) if add_cue else None
        return _prepare(db, conversation, native_id, name, add_cue, already)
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
    length = len(header) + len(lookup) + 1
    older = ""
    for row in missed:
        turn_id = row["id"]
        label = entry_name(row["native_id"], row["agent"])
        data = facts(db, turn_id)
        line = item(turn_id, quote(label, inline=True, limit=60), data)
        left = len(missed) - len(items) - 1
        next_older = (f"{count(left, 'older turn')} left out. /catchup show lists them. "
                      'Search with xframe find "words".') if left else ""
        if length + len(line) + 1 + (len(next_older) + 1 if next_older else 0) > LIMIT:
            break
        length += len(line) + 1
        older = next_older
        items.append(line)
        ids.append(turn_id)
        authors.setdefault(label, None)
        files.update(data.files)
        commands += len(data.commands)
        failed += sum(map(chat_evidence._failed, data.commands))
    block = "\n".join(filter(None, (header, older, *reversed(items), lookup)))
    authors = [quote(label, inline=True, limit=35)[1:-1] for label in authors]
    who = " and ".join(authors) if len(authors) <= 2 else "other entries"
    row = (f"with what {who} did since: {count(len(ids), 'turn')} · {count(len(files), 'file')} · "
           f"{command_count(commands, failed)}")
    return Added(block, tuple(ids), row, cue)
