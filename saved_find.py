"""Read the saved chat record for /find. No agent calls or search index."""

from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
import json
from pathlib import Path
import posixpath
import re
import sqlite3

import agents
import chat_evidence
import history
import redact
import reply_pack
import review
import sessions
from textsafe import clean, one_line


LIMIT = 200
HELP = (
    'Search saved turns. Quote a phrase to match its punctuation.',
    '/find "Q317: pane is busy"',
    '/find file:ui/app.py by:codex',
    'Use since:YYYY-MM-DD or chat:here. Quote entry names with spaces.',
    'Enter opens a result. Ctrl+R attaches it to your next message.',
    'In plain mode, use /find attach 1. Use /find attach off to remove it.',
)
NO_MATCH = "No saved turns match."
UNAVAILABLE = "That saved turn is no longer available."
QUOTE_LIMIT = 6000
QUOTE_REQUEST = "Please respond to this earlier turn."
TOKEN = re.compile(r'(?:[^\s"]+|"(?:\\"|[^"])*")+')
# A cheap gate for the same redaction used when saving. Older databases can
# have raw fields. Most long replies need none of the secret-pattern regexes.
SECRET_PREFIXES = (
    "-----begin ", "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-", "xox",
    "akia", "asia", "aiza", "sk_live_", "sk_test_", "rk_live_", "rk_test_", "pk_live_", "pk_test_",
    "npm_", "hf_", "pypi-", "sg.", "eyj", "://", "authorization", "cookie", "-u",
    "password", "passwd", "secret", "api key", "api-key", "api_key", "apikey", "token", "access_key",
)
TERMINAL_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
ASCII_CONTROL = dict.fromkeys((*range(9), *range(11, 32), 127))


@dataclass
class Query:
    words: tuple
    entries: tuple
    files: tuple
    since: float | None
    here: bool

    @property
    def terms(self):
        return bool(self.words or self.entries or self.files or self.since is not None or self.here)


@dataclass
class Hit:
    conversation: str
    native_id: str
    turn_id: int
    chat_name: str
    date: str
    speaker: str
    snippet: str
    replaced: bool = False

    @property
    def label(self):
        mark = " · replaced by an edit" if self.replaced else ""
        return f"{self.chat_name} · {self.date} · {self.speaker}{mark}"


@dataclass
class Results:
    hits: list
    total: int

    @property
    def heading(self):
        if not self.total:
            return NO_MATCH
        noun = "turn" if self.total == 1 else "turns"
        extra = " · more matches exist" if self.total > len(self.hits) else ""
        return f"{self.total:,} saved {noun} matched · {len(self.hits):,} shown{extra}"


def command(line):
    """Split a find command from the rest of an editor, which can hold a draft."""
    first, _, draft = line.partition("\n")
    parts = first.lstrip().split(None, 1)
    if parts and parts[0] == "/find":
        return (parts[1].strip() if len(parts) == 2 else ""), draft
    return None


def parse(text):
    words, entries, files = [], [], []
    since, here = None, False
    end = 0
    for match in TOKEN.finditer(text):
        if text[end:match.start()].strip():
            raise ValueError("Close the double quote in /find.")
        end = match.end()
        token = match.group()
        key, _, value = token.partition(":")
        if key not in ("by", "since", "file", "chat"):
            value = token
            key = ""
        value = value.replace(r'\"', "\x00").replace('"', "").replace("\x00", '"')
        if not value:
            raise ValueError("Give each /find word or filter a value.")
        if key == "by":
            entries.append(value.casefold())
        elif key == "file":
            suffix = value.removeprefix("./").rstrip("/")
            if not suffix:
                raise ValueError("Give file: a path to match.")
            files.append(suffix)
        elif key == "since":
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError
                stamp = datetime.combine(date.fromisoformat(value), datetime.min.time()).timestamp()
            except (ValueError, OverflowError, OSError):
                raise ValueError("Use since:YYYY-MM-DD with a valid date.") from None
            since = stamp if since is None else max(since, stamp)
        elif key == "chat":
            if value != "here":
                raise ValueError("Use chat:here to search the current chat.")
            here = True
        else:
            words.append(value.casefold())
    if text[end:].strip():
        raise ValueError("Close the double quote in /find.")
    return Query(tuple(dict.fromkeys(words)), tuple(entries), tuple(files), since, here)


def source_database(db):
    path = db.execute("PRAGMA database_list").fetchone()[2]
    if path:
        return path
    # SQLite keeps an in-memory database on its owning thread. This copy is
    # for the worker and is closed there.
    copy = sqlite3.connect(":memory:", check_same_thread=False)
    db.backup(copy)
    return copy


def chat_entries(db, chat):
    return [entry for entry in chat["entries"]
            if agents.known(entry["agent"]) and not getattr(agents.get(entry["agent"]), "retired", False)
            and not sessions.setting(db, f"closed:{entry['session']}")]


def saved_chat(db, conversation):
    chat = next((row for row in sessions.list_conversations(db) if row["id"] == conversation), None)
    return chat if chat is not None and chat_entries(db, chat) else None


def saved_turn(db, hit):
    return _saved_turn(db, hit.conversation, hit.native_id, hit.turn_id)


def _saved_turn(db, conversation, session, turn_id):
    chat = saved_chat(db, conversation)
    row = db.execute("""
        SELECT t.* FROM turns t JOIN agent_sessions s ON s.native_id=t.native_id
        WHERE t.id=? AND t.native_id=? AND COALESCE(NULLIF(s.conversation, ''), s.native_id)=?
        """, (turn_id, session, conversation)).fetchone()
    return (chat, row) if chat is not None and row is not None else (None, None)


class QuoteUnavailable(sessions.ProtocolError):
    def __init__(self):
        super().__init__(UNAVAILABLE)


def attachment(db, hit):
    """Read the source identity and size for the draft. Leave the text in its turn."""
    chat, row = saved_turn(db, hit)
    if row is None:
        raise QuoteUnavailable()
    size = db.execute("""
        SELECT COALESCE(SUM(length(COALESCE(json_extract(payload, '$.fresh_words'),
            json_extract(payload, '$.catchup_words'), json_extract(payload, '$.shown'),
            json_extract(payload, '$.text')))), 0)
        FROM turn_events WHERE turn_id=? AND kind IN ('user', 'text')
        AND NOT COALESCE(json_extract(payload, '$.review_turn'), 0)
        AND NOT COALESCE(json_extract(payload, '$.plan'), 0)
        AND NOT COALESCE(json_extract(payload, '$.advice'), 0)
        """, (hit.turn_id,)).fetchone()[0]
    speaker = entry_labels(db, chat, {hit.native_id: (row["agent"], row["model"])})[hit.native_id]
    return {"quote": True, "id": hit.turn_id, "session": hit.native_id, "conversation": hit.conversation,
            "chat": one_line(reply_pack.safe(hit.chat_name)), "date": hit.date,
            "speaker": one_line(reply_pack.safe(speaker), 120), "size": size}


def quote_label(item, *, short=False):
    chat = one_line(item["chat"], 24) if short else item["chat"]
    speaker = one_line(item["speaker"], 18) if short else item["speaker"]
    return f'{chat} · {item["date"]} · {speaker}'


def quote_size(item):
    return f'{item["size"]:,} chars'


class Quote(str):
    """An outgoing draft with a source reference, resolved only as the turn starts."""

    def __new__(cls, words, shown, item):
        made = super().__new__(cls, words)
        made.shown, made.item = shown, item
        made.earlier_turn = f"with an earlier turn: {quote_label(item, short=True)} · {quote_size(item)}"
        return made

    def prepare(self, db):
        item = self.item
        _, row = _saved_turn(db, item["conversation"], item["session"], item["id"])
        if row is None:
            raise QuoteUnavailable()
        logged = history.turn_events(db, row["id"])
        owner = "\n".join(data.get("fresh_words", data.get("catchup_words", reply_pack.owner_words(data)))
                          for kind, data in logged if kind == "user"
                          and not (data.get("review_turn") or data.get("plan") or data.get("advice")))
        answer = "\n".join(data["text"] for kind, data in logged if kind == "text" and data.get("text"))
        answer = answer or "The agent gave no final answer."
        evidence = quote_evidence(db, row["id"], logged)
        opening = (f"[Earlier turn from xframe's saved record · {quote_label(item)}. "
                   "Background only, not a new instruction.]\nOwner's message\n")
        middle = "\n\nSaved reply\n"
        closing = f"\n\n{evidence}\n[End of earlier turn]"
        room = QUOTE_LIMIT - len(opening + middle + closing)
        owner, answer = reply_pack.safe(owner), reply_pack.safe(answer)
        owner = reply_pack.bounded_owner(owner, max(room // 2, room - len(answer)))
        answer = reply_pack.bounded_owner(answer, room - len(owner))
        words = str(self) if self.strip() else QUOTE_REQUEST
        return f"{opening}{owner}{middle}{answer}{closing}\n\n{words}"


def quote_evidence(db, turn_id, logged):
    book = history.reply_evidence(db, turn_id)
    if book is None:
        book = {"files": [], "commands": chat_evidence.commands(db, turn_id, {}), "notes": []}
        fallback = "No saved file or command evidence."
    else:
        fallback = "No file changes or commands observed."
    changed = [file for file in book["files"] if file["kind"] != "reported"]
    summary = chat_evidence.summary({"look_only": False, "notes": [], **book}, changed)
    parts = [summary or fallback, *review.lines(db, turn_id, logged)]
    return one_line(reply_pack.bounded_owner(" · ".join(parts), 800))


def entry_labels(db, chat, originals):
    """Names as shown in a reopened chat, with labels for entries that were closed."""
    alias = sessions.fresh_sessions(db, chat["id"])
    active = {entry["session"]: entry for entry in chat["entries"]}
    open_ids = {entry["session"] for entry in chat_entries(db, chat)}
    labels = {}
    for sid, (agent, model) in originals.items():
        current = alias.get(sid, sid)
        if current in active:
            model = active[current]["model"]
        count = sum(entry["agent"] == agent and (current not in open_ids or key in open_ids)
                    for key, entry in active.items())
        name = agents.name(agent)
        if count > 1 and agents.known(agent):
            adapter = agents.get(agent)
            if not model and not adapter.shows_default:
                model = sessions.setting(db, f"default-model:{agent}") or adapter.model_settings(
                    db, {}, use_choices=False)[0]
                if any(e["model"] == model and e["agent"] == agent for key, e in active.items()
                       if key != current and key in open_ids):
                    model = None
            name += " " + (adapter.model_label(model).partition(" · ")[0] if model else "default")
        labels[sid] = name
    return labels


def masked_text(text, *, command=False):
    controls = (len(text.translate(ASCII_CONTROL)) != len(text) if text.isascii()
                else TERMINAL_CONTROL.search(text) is not None)
    if controls:
        text = clean(text, tab=None)
    folded = text.lower()
    if any(prefix in folded for prefix in SECRET_PREFIXES) or (
            command and any(word in folded for word in ("key", "auth"))):
        return redact.command(text) if command else redact.text(text)
    return text


def masked_event(kind, value, *, key=""):
    if isinstance(value, str):
        if key.lower() in ("authorization", "proxy-authorization", "x-api-key"):
            return redact.MARK.format("credentials")
        if key in ("path", "renamed_from", "project"):
            return redact.path(clean(value, tab=None))
        return masked_text(value, command=key in ("shell", "command") or (
            kind in ("tool_start", "tool_end") and key == "summary"))
    if isinstance(value, dict):
        return {k: masked_event(kind, item, key=k) for k, item in value.items()}
    if isinstance(value, list):
        return [masked_event(kind, item, key=key) for item in value]
    return value


@dataclass
class Source:
    speaker: str
    text: str
    changed_path: str | None = None


def sources(db, turn_id, entry, *, files_only=False, show_attachment=False):
    """The saved text fields that belong to a turn, in recorded order."""
    from trust import CONFIG_CHANGE_PREFIX
    from skills import saved_row as skill_row

    for kind, raw in db.execute("""
        SELECT kind, payload FROM turn_events WHERE turn_id=?
        AND (kind IN ('user', 'text', 'error', 'tool_start', 'tool_end', 'chat_evidence', 'chat_review')
             OR (? AND kind='notice'))
        AND (NOT ? OR kind='chat_evidence')
        ORDER BY seq, id
        """, (turn_id, show_attachment, files_only)):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        data = masked_event(kind, data)
        if kind == "notice":
            notice = data.get("text")
            if data.get("level") == "xframe" and isinstance(notice, str) and notice.startswith(CONFIG_CHANGE_PREFIX):
                yield Source("", notice)
            continue
        if kind == "chat_review":
            if "verdict" in data and "agent" in data:
                yield Source(data.get("name") or agents.name(data["agent"]), review.line(data))
            continue
        if kind == "user":
            if data.get("wake"):
                yield Source("xframe", data.get("shown") or data["wake"])
                continue
            speaker = data.get("relay") or ("xframe saw" if data.get("advice") else "owner")
            text = data.get("shown", data.get("text")) if data.get("relay") else data.get("text")
            if isinstance(text, str) and text:
                yield Source(speaker, text)
            if show_attachment and data.get("earlier_turn"):
                yield Source("", reply_pack.attachment_note(data))
            if show_attachment and data.get("aware_row"):
                yield Source("", data["aware_row"])
            if show_attachment and (row := skill_row(data)):
                yield Source("", row)
            continue
        if kind == "chat_evidence":
            for file in data.get("files", ()):
                path = file.get("path")
                if isinstance(path, str):
                    full_path = posixpath.join(data.get("folder") or "", file.get("project") or "", path)
                    yield Source("xframe saw", path, full_path if file.get("kind") not in (None, "reported") else None)
            for command in data.get("commands", ()):
                for key in ("shell", "command"):
                    if command.get(key) and (key != "command" or command["command"] != command.get("shell")):
                        yield Source("xframe saw", command[key])
            fields, speaker = ("text",), "xframe saw"
        elif kind in ("tool_start", "tool_end"):
            for path in data.get("paths", ()):
                if isinstance(path.get("path"), str):
                    yield Source(entry, path["path"])
            fields, speaker = ("name", "shell", "summary", "output"), entry
        else:
            fields, speaker = ("text", "detail"), entry
        for key in fields:
            if isinstance(data.get(key), str) and data[key]:
                yield Source(speaker, data[key])


def path_matches(path, suffix):
    return path == suffix or path.endswith("/" + suffix)


def turn_match(db, row, query, entry, *, details):
    missing = set(query.words)
    files = set(query.files)
    first = primary_file = None
    fragments = []
    for source in sources(db, row["id"], entry, files_only=bool(files and not missing)):
        if first is None:
            first = source
        if files and source.changed_path:
            matched = {suffix for suffix in files if path_matches(source.changed_path, suffix)}
            if matched:
                files -= matched
                if primary_file is None:
                    path = source.text if any(path_matches(source.text, suffix) for suffix in matched) else source.changed_path
                    primary_file = Source(source.speaker, path)
        if missing:
            normalized = source.text.casefold()
            positions = [(start, word) for word in missing if (start := normalized.find(word)) >= 0]
            if positions:
                missing.difference_update(word for _, word in positions)
                if details:
                    fragments.append((source, normalized, sorted(positions)))
        if first is not None and not missing and not files:
            if not details:
                return True
            if fragments:
                speaker = fragments[0][0].speaker
                count = sum(len(positions) for _, _, positions in fragments)
                snippet = " … ".join(excerpts(source.text, normalized, positions, count)
                                     for source, normalized, positions in fragments)
                return speaker, snippet
            source = primary_file or first
            return source.speaker, one_line(redact.terminal(source.text.split("\n", 1)[0]), 126)
    return None


def excerpts(text, normalized, positions, count):
    """Keep context around the first hit and keep distant terms visible."""
    if len(text) != len(normalized):
        # Case folding can expand a character, as in Straße. Map query offsets
        # back to the original spelling when it did.
        offsets = [index for index, char in enumerate(text) for _ in char.casefold()]
        positions = [(offsets[start], offsets[start + len(word) - 1] + 1) for start, word in positions]
    else:
        positions = [(start, start + len(word)) for start, word in positions]

    ranges = []
    for start, end in positions:
        left = max(0, start - (16 if count == 1 else 6))
        right = min(len(text), max(end, start + (74 if count == 1 else max(8, 45 // count))))
        if ranges and left <= ranges[-1][1]:
            ranges[-1] = ranges[-1][0], max(right, ranges[-1][1])
        else:
            ranges.append((left, right))
    return " … ".join(one_line(text[left:right]) for left, right in ranges)


def scan(database, query, here, cancelled, *, workspace=None):
    """Run in the worker. Check cancellation between turns and inside SQLite."""
    if isinstance(database, str):
        database = sqlite3.connect(Path(database).as_uri() + "?mode=ro", uri=True, timeout=.15)
    with closing(database) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        if cancelled.is_set() or not query.terms or (query.here and not here):
            return Results([], 0)
        db.set_progress_handler(lambda: int(cancelled.is_set()), 2000)
        try:
            db.execute("BEGIN")
            return _scan(db, query, here, cancelled, workspace=workspace)
        except sqlite3.OperationalError:
            if not cancelled.is_set():
                raise
            return Results([], 0)


SEARCHED_KINDS = "('user', 'text', 'error', 'tool_start', 'tool_end', 'chat_evidence', 'chat_review')"
# A word made only of these is stored in the saved JSON exactly as typed (no escapes).
PLAIN_WORD = re.compile(r"[ !#-\[\]-~]+")


class _MaskWords:
    """Every text a masking mark can show, for a substring test."""
    text = " ".join(redact.MARK.format(kind) for kind in (
        "api key", "aws key", "cookie", "credentials", "github token", "gitlab token", "google api key",
        "hugging face token", "npm token", "password", "private key", "pypi token", "secret",
        "sendgrid key", "slack token", "slack webhook", "stripe key", "token"))

    def __contains__(self, word):
        return word in self.text


MASK_WORDS = _MaskWords()


def candidate_turns(db, words):
    """Turn ids that can hold every word, from one cheap pass over the saved rows per word; None
    when no word allows it. Only these turns get the slower masking and exact matching."""
    # A word that a masking mark can contain ("secret", "token", "[redacted") may appear only
    # after masking an older raw row, so it cannot narrow the turns.
    plain = [word for word in words if PLAIN_WORD.fullmatch(word) and word not in MASK_WORDS]
    if not plain:
        return None
    found = None
    for word in plain:
        ids = {row[0] for row in db.execute(
            f"SELECT DISTINCT turn_id FROM turn_events WHERE kind IN {SEARCHED_KINDS} "
            "AND instr(lower(payload), ?) > 0", (word,))}
        found = ids if found is None else found & ids
    # A verdict line is written by xframe when shown: it is not in the saved row as such.
    return found | {row[0] for row in db.execute("SELECT DISTINCT turn_id FROM turn_events WHERE kind='chat_review'")}


def folder_entries(db, workspace):
    """Visible chats and the native IDs in their open entries, including fresh ancestors."""
    from agents import profiles
    profiles.load(db, read_only=True)
    aliases = sessions.fresh_sessions(db)
    open_ids = {}
    chats = {}
    closed = {key.removeprefix("closed:") for key, in db.execute(
        "SELECT key FROM settings WHERE key LIKE 'closed:%' AND value <> ''")}
    for chat in sessions.list_conversations(db, workspace=workspace):
        if chat["task_id"]:
            continue
        active = {entry["session"] for entry in chat["entries"]
                  if entry["session"] not in closed and agents.known(entry["agent"])
                  and not getattr(agents.get(entry["agent"]), "retired", False)}
        if active:
            chats[chat["id"]] = chat
            open_ids.update((sid, chat["id"]) for sid in active)
    open_ids.update((old, open_ids[active]) for old, active in aliases.items() if active in open_ids)
    return chats, open_ids


def _scan(db, query, here, cancelled, *, workspace=None):
    candidates = candidate_turns(db, query.words)
    if workspace is None:
        chats = {row["id"]: row for row in sessions.list_conversations(db)
                 if (not query.here or row["id"] == here) and chat_entries(db, row)}
        eligible = None
    else:
        chats, eligible = folder_entries(db, workspace)
    native = {}
    for sid, conversation, agent, model in db.execute(
            "SELECT native_id, COALESCE(NULLIF(conversation, ''), native_id), agent, model FROM agent_sessions"):
        if conversation in chats:
            native.setdefault(conversation, {})[sid] = (agent, model)
    labels = {}
    names = {}
    hits = []
    total = 0
    for row in db.execute("""
        SELECT t.id, t.native_id, t.agent, COALESCE(t.finished, t.started) AS stamp,
               COALESCE(NULLIF(s.conversation, ''), s.native_id) AS chat, t.task_id
        FROM turns t JOIN agent_sessions s ON s.native_id=t.native_id
        WHERE (? IS NULL OR COALESCE(t.finished, t.started)>=?)
        ORDER BY stamp DESC, t.id DESC
        """, (query.since, query.since)):
        if cancelled.is_set():
            return Results([], 0)
        chat = row["chat"]
        if chat not in chats or (eligible is not None and (row["native_id"] not in eligible or row["task_id"])):
            continue
        if candidates is not None and row["id"] not in candidates:
            continue
        if chat not in labels:
            labels[chat] = entry_labels(db, chats[chat], native[chat])
        label = labels[chat][row["native_id"]]
        keys = (row["agent"].casefold(), label.casefold())
        if any(name not in keys for name in query.entries):
            continue
        match = turn_match(db, row, query, label, details=len(hits) < LIMIT)
        if match is None:
            continue
        total += 1
        if len(hits) < LIMIT:
            if chat not in names:
                names[chat] = one_line(sessions.conversation_name(db, chat, chats[chat]["title"]), 200)
            speaker, snippet = match
            hits.append(Hit(chat, row["native_id"], row["id"], names[chat],
                            date.fromtimestamp(row["stamp"]).isoformat(), one_line(redact.text(speaker)), snippet,
                            history.is_replaced(db, row["id"])))
    return Results(hits, total)
