"""The owner's exact rules and pending questions in one chat's saved record."""
from contextlib import closing, nullcontext
from dataclasses import dataclass
import json
import re
import sqlite3
from pathlib import Path

import agents
import redact
import sessions
import textsafe

# Quotes share a small envelope with stable references to anything that does not fit.
LIMIT = 768
MAX_ROWS = 6
USAGE = "/constraints · /constraints add WORDS · /constraints drop ID · /constraints answered TURN"
RULE = re.compile(
    r"^(?:(?:for (?:this|the) [^,:\n]{1,64})[,:]\s+)?(?:please\s+)?"
    r"(?:never(?!\s+mind\b)|always(?!\s+an?\b)|do not|don['’]t|must|"
    r"(?:you|we|I) (?:must|shall|will always|will never)|from now on|going forward|"
    r"(?:I|we)(?: have|['’]ve)? (?:decided|agreed to)|my decision is|under no circumstances|"
    r"(?:the |this )[\w -]{1,45} must|use\s+.+?\s+(?:not|instead of|rather than))\b", re.I | re.S)
FORGET = re.compile(r"forget (?:that|the (?:last|previous) rule)[.!]?", re.I)
PERMISSION = re.compile(r"(.+?) (?:is|are) (?:now allowed|allowed now|no longer forbidden)[.!]?", re.I | re.S)
# Skip punctuation inside a literal or common abbreviation without altering the quote.
BOUNDARIES = re.compile(
    r'`[^`\n]*`|"[^"\n]*"|“[^”\n]*”|'
    r'(?P<break>(?<=[.!?])(?<!\b\w\.\w\.)(?<!\bvs\.)(?<!\bDr\.)(?<!\bMr\.)\s+'
    r'|\n[ \t]*\n|\n(?=[ \t]*[-*•] ))', re.I)
PREFIX = re.compile(r"^(?:please\s+)?(?:(?:you|we|I)\s+)?(?:must not|must never|must always|must|"
                    r"do not|don['’]t|never|always)\s+", re.I)
CHOICE = re.compile(r"use (.+?)(?:,?\s+)(?:not|instead of|rather than)\s+(.+)", re.I | re.S)


# An instruction typed in a hurry: no capitals, no full stops, the rule in the middle of a line
# ("ok cool but dont touch the old folder its legacy"). A word that only describes ("i dont know",
# "it never adds") or asks ("dont you think") is left out.
_NOT_AN_ORDER = (r"(?:you\b|know|underst\w*|undrest\w*|think|thik|remember|see|get|have|worry|mind|care|want|need|"
                 r"like|feel|bother|saw|thought|knew|heard|had|was|were|did|got|went|said|been|\w+ed\b|"
                 r"\w+[^s\W]s\b|on\b|an?\b|the\b)")
_A_GUESS = r"(?:broken|wrong|missing|somewhere|around|here|there|why|an?\b|the\b|some\b|joking|kidding)"
SPOKEN = re.compile(
    r"(?<![\w'’])(?:(?P<order>do\s?n['’]?t|do not|never|always)(?!\s+" + _NOT_AN_ORDER + r")"
    r"|make sure|from now on|from here on|going forward|for all future|every time|under no circumstances"
    r"|must(?!\s+(?:have|be\s+" + _A_GUESS + r")\b)"
    r"|(?:has|have) to\s?be(?!\s+" + _A_GUESS + r")|not allowed|off limits|is legacy|out of (?:plan|scope)"
    r"|no more|only use|stick with|remember to|i want every|(?:pls|please) no\b|no \w+ing\b(?=.*\bwithout\b)"
    r"|(?:i|we)(?: have|['’]ve)? (?:decided|agreed)|my decision is)(?![\w'’])", re.I)
_DESCRIBES = re.compile(r"(?:i|we|it|its|it's|that|this|they|he|she|you|u|who|which|what|why|how|if|when|is|are|was|be|"
                        r"still|just|really|can|could|would|will|did|does|do|to|not)", re.I)
_TELLS_A_STORY = re.compile(r"(?:never|always)\s+(?:saw|thought|knew|heard|had|was|were|did|got|went|said|been|"
                            r"wondered|wanted|liked|loved|hated)\b", re.I)
_GUESSES = re.compile(r"\bmust be\s+" + _A_GUESS, re.I)
_ASKS = re.compile(r"(?:why|how|what|where|who|when|which)\b", re.I)
# A pasted log is not the owner speaking: a line that opens with a date or clock time, or carries a log level.
_LOG_LINE = re.compile(r"^\s*\[?(?:\d{4}-\d\d-\d\d|\d\d:\d\d(?::\d\d)?|[A-Z][a-z]{2} +\d{1,2} \d\d:\d\d)"
                       r"|\b(?:INFO|WARN|WARNING|ERROR|DEBUG|TRACE|FATAL)\b")


_QUOTED = re.compile(r'`[^`\n]*`|"[^"\n]*"|“[^”\n]*”')
_ONLY_IF = {"if", "whether", "wonder", "unless"}


def _spoken_rule(words):
    bare = _QUOTED.sub(" ", words)
    if _ASKS.match(bare) or _LOG_LINE.search(bare):
        return False
    question = bare.rstrip().endswith("?")
    for cue in SPOKEN.finditer(bare):
        order = cue.group("order")
        if question and (not order or cue.start() > 12):
            continue
        before = [word.strip(",.").lower() for word in bare[:cue.start()].split()]
        if order and before and _DESCRIBES.fullmatch(before[-1]):
            continue
        if not order and _ONLY_IF.intersection(before[-2:]):
            continue
        return True
    return False


def _prose(message):
    lines = []
    fence = None
    for line in message.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(('```', '~~~')):
            marker = stripped[:3]
            fence = None if marker == fence else fence or marker
        elif not fence and not stripped.startswith(">") and not line.startswith(("    ", "\t")):
            lines.append(line)
            continue
        if lines:
            yield "".join(lines)
            lines.clear()
    if lines:
        yield "".join(lines)


def _sentences(text):
    start = 0
    for boundary in BOUNDARIES.finditer(text):
        if boundary.lastgroup:
            yield text[start:boundary.start()]
            start = boundary.end()
    yield text[start:]


def sentences(message):
    if sum(1 for line in message.splitlines() if _LOG_LINE.match(line)) >= 2:
        return                                   # a pasted log: nothing in it is a rule
    for paragraph in _prose(message):
        for raw in _sentences(paragraph):
            words = re.sub(r"^[-*•]\s+", "", raw.strip())
            if not words:
                continue
            if _spoken_rule(words) or not words.endswith("?") and (
                    RULE.match(words) and not _TELLS_A_STORY.match(words) and not _GUESSES.search(words)
                    or FORGET.fullmatch(words) or PERMISSION.fullmatch(words)):
                yield words


def _subject(words):
    plain = " ".join(words.rstrip(".!").split())
    allowed = PERMISSION.fullmatch(plain)
    plain = allowed[1] if allowed else plain
    plain = re.sub(r"^(?:from now on[, ]+|going forward[, ]+|(?:i|we) (?:have )?decided to )", "", plain,
                   flags=re.I)
    plain = PREFIX.sub("", plain)
    choice = CHOICE.fullmatch(plain)
    if choice:
        return "choice " + " / ".join(sorted(choice.groups()))
    decision = re.fullmatch(r"(?:I|we) (?:have )?decided (?:that )?(.+?) (?:is|will be|should be) (.+)", plain, re.I)
    if decision:
        return "decision " + decision[1]
    # Fold the initial verb, but keep identifiers such as README and ReadMe distinct.
    first, space, rest = plain.partition(" ")
    verbs = {"using": "use", "publishing": "publish", "sending": "send", "editing": "edit",
             "running": "run", "writing": "write", "committing": "commit", "deploying": "deploy"}
    if allowed or space:
        first = verbs.get(first.lower(), first.lower() if first.istitle() else first)
    plain = first + space + rest
    if allowed:
        plain = plain.removeprefix("to ")
    return plain


def _record(db, chat, turn, words, manual=False):
    forget = FORGET.fullmatch(words)
    subject = _subject(words)
    choice = CHOICE.fullmatch(words.rstrip(".!"))
    preferred, excluded = choice.groups() if choice else (None, None)
    allowed = PERMISSION.fullmatch(words)
    permission = bool(allowed)
    if allowed and (name := allowed[1]) != subject and " " not in name:
        # Sentence-initial "Ink" can mean ordinary ink, or an identifier literally named Ink.
        # Prefer the exact active operand when both spellings occur.
        exact = db.execute("SELECT 1 FROM chat_rules WHERE chat=? AND active=1 AND replaced IS NULL "
                           "AND subject IN (?,?) LIMIT 1", (chat, name, "use " + name)).fetchone()
        if exact or len(name) == 1:
            subject = name
    # Keep both sources. The older row will point at this new decision.
    number = db.execute("INSERT INTO chat_rules(chat,turn,words,subject,preferred,excluded,permission,active,manual) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (chat, turn, words, subject, preferred, excluded, permission, not forget, manual)).lastrowid
    previous = "SELECT id FROM chat_rules WHERE chat=? AND replaced IS NULL AND active=1 AND id<?"
    args = (chat, number)
    if forget:
        previous += " ORDER BY id DESC LIMIT 1"
    elif choice:
        previous += " AND (subject IN (?,?,?) OR preferred=? OR excluded=?)"
        args += (subject, "use " + preferred, "use " + excluded, excluded, preferred)
    elif subject.startswith("use ") and PREFIX.match(words):
        forbidden = re.match(r"^(?:please )?(?:(?:you|we|I) )?(?:never|do not|don['’]t|must not|must never) ", words, re.I)
        alternative = "preferred" if forbidden else "excluded"
        previous += f" AND (subject=? OR {alternative}=? OR (permission=1 AND subject=?))"
        args += (subject, subject[4:], subject[4:])
    elif permission:
        previous += " AND subject IN (?,?)"
        args += (subject, "use " + subject)
    else:
        previous += " AND subject=?"
        args += (subject,)
    db.execute(f"UPDATE chat_rules SET replaced=? WHERE id IN ({previous})", (number, *args))
    return number


def question(text):
    if not isinstance(text, str):
        return ""
    text = text.strip()
    if not text.rstrip("*_ \t").endswith("?"):
        return ""
    paragraph = re.split(r"\n[ \t]*\n", text)[-1].strip()
    if paragraph.startswith((">", "```", "~~~")):
        return ""
    # Agents often put the closing question in bold or italics.
    paragraph = re.sub(r"\*\*|__", "", paragraph).strip("*_ \t")
    # Keep the original spacing between consecutive closing questions.
    start = 0
    for boundary in BOUNDARIES.finditer(paragraph):
        if boundary.lastgroup and paragraph[boundary.start() - 1] != "?":
            start = boundary.end()
    return paragraph[start:].strip("*_ \t\n")


def final_question(data):
    if data.get("partial"):
        return ""
    return question(data.get("final_question") if data.get("truncated") else data.get("text"))


def owner_questions(text):
    if "?" not in text:
        return
    for paragraph in _prose(text):
        for sentence in _sentences(paragraph):
            if sentence.rstrip().endswith("?"):
                yield sentence.strip()


def _owner(data):
    if any(data.get(k) for k in ("plan", "advice", "review_turn", "revision_of", "automatic")):
        return ""
    if "memory_owner_words" in data:
        return data["memory_owner_words"]
    if data.get("fresh_divider"):
        return data.get("fresh_words", "")
    if "catchup_words" in data:
        return data["catchup_words"]
    if "catchup_turns" in data:
        from catchup import sent_words
        return sent_words(data)
    if data.get("relay"):
        return data.get("shown", "")
    return data.get("text", "")


def user_event(db, turn, data, event_id=None, *, include_rules=True, committed_edit=False):
    if isinstance(data, dict) and data.get("edit_original") is not None and not committed_edit:
        return False
    words = _owner(data) if isinstance(data, dict) else ""
    if not isinstance(words, str) or not words or words.startswith("/"):
        return False
    place = _place(db, turn)
    if not place:
        return False
    chat, sid = place
    # A big paste (or a list of many short instructions) is already safely in
    # history. Save its address now and parse it once the agent has the prompt.
    if event_id is not None and (len(words) > 2048 or sum(words.count(c) for c in ".!?\n") > 12
                                 or _pending_paste(db, chat)):
        db.execute("INSERT INTO memory_pending(event,chat) VALUES(?,?)", (event_id, chat))
        return True
    if words.strip() and not words.lstrip().startswith("/"):
        _apply_words(db, turn, chat, sid, sentences(words) if include_rules else (), owner_questions(words))
    return False


def _apply_words(db, turn, chat, sid, rules, questions):
    for sentence in rules:
        _record(db, chat, turn, sentence)
    if db.execute("SELECT 1 FROM chat_questions WHERE chat=? AND speaker IN ('agent','reviewer') LIMIT 1",
                  (chat,)).fetchone():
        for entry in _related(db, chat, sid):
            db.execute("""DELETE FROM chat_questions WHERE chat=? AND
                (session=? AND speaker IN ('agent','reviewer') OR
                 speaker='reviewer' AND EXISTS (SELECT 1 FROM turns WHERE id=chat_questions.turn AND native_id=?))""", (chat, entry, entry))
    for asked in questions:
        _save_question(db, chat, sid, turn, "owner", asked)


def _pending_paste(db, chat):
    return db.execute("SELECT 1 FROM memory_pending WHERE chat=? LIMIT 1", (chat,)).fetchone() is not None


def _drain_pastes(db, chat):
    # Two windows may reach the same event. Parse outside the writer lock,
    # then claim its address and apply the derived rows in one transaction.
    while row := db.execute("""
        SELECT p.event,e.turn_id,t.native_id,CAST(e.payload AS BLOB) FROM memory_pending p
        JOIN turn_events e ON e.id=p.event JOIN turns t ON t.id=e.turn_id
        WHERE p.chat=? ORDER BY p.event LIMIT 1""", (chat,)).fetchone():
        event, turn, sid, raw = row
        words = _owner(_fields(raw))
        eligible = isinstance(words, str) and words.strip() and not words.lstrip().startswith("/")
        rules = list(sentences(words)) if eligible else []
        questions = list(owner_questions(words)) if eligible else []
        with (nullcontext() if db.in_transaction else db):
            if db.execute("DELETE FROM memory_pending WHERE event=?", (event,)).rowcount and eligible:
                _apply_words(db, turn, chat, sid, rules, questions)


def drain_file(path, chat):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=rw", uri=True)) as db:
        drain(db, chat)


def _place(db, turn):
    return db.execute("SELECT coalesce(nullif(conversation,''),(SELECT conversation FROM agent_sessions "
                      "WHERE native_id=t.native_id),native_id),native_id FROM turns t "
                      "WHERE id=? AND task_id IS NULL AND coalesce(conversation,'') NOT LIKE 'job:%'", (turn,)).fetchone()


def _related(db, chat, sid):
    aliases = sessions.fresh_sessions(db, chat)
    focus = aliases.get(sid, sid)
    return {sid, focus, *(session for session, current in aliases.items() if current == focus)}


def _save_question(db, chat, sid, turn, speaker, words):
    db.execute("INSERT OR REPLACE INTO chat_questions(chat,session,turn,speaker,words) VALUES(?,?,?,?,?)",
               (chat, sid, turn, speaker, words))


def review_question(db, source, result):
    place = _place(db, source)
    if not place:
        return
    chat, sid = place
    db.execute("""DELETE FROM chat_questions WHERE chat=? AND speaker='reviewer' AND turn IN (
        SELECT json_extract(payload,'$.reviewer_turn') FROM turn_events WHERE turn_id=? AND kind='chat_review')""",
               (chat, source))
    if words := result.get("question"):
        _save_question(db, chat, sid, result["reviewer_turn"], "reviewer", words)


def _fields(raw):
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def finished(db, turn, outcome, *, committed_edit=False):
    if outcome not in ("completed", "failed", "interrupted", "crashed") or not (place := _place(db, turn)):
        return
    chat, sid = place
    _drain_pastes(db, chat)
    prompt = db.execute("SELECT CAST(payload AS BLOB) FROM turn_events WHERE turn_id=? AND kind='user' AND json_valid(payload) "
                        "ORDER BY seq LIMIT 1", (turn,)).fetchone()
    if not prompt:
        return
    data = _fields(prompt[0])
    if not data or any(data.get(k) for k in ("plan", "advice", "review_turn", "automatic")):
        return
    if data.get("edit_original") is not None and not committed_edit:
        return
    answer = db.execute("""
        SELECT CAST(payload AS BLOB) FROM turn_events WHERE turn_id=? AND kind='text' AND json_valid(payload)
        AND NOT coalesce(json_extract(payload,'$.partial'),0) AND trim(json_extract(payload,'$.text'))!=''
        ORDER BY seq DESC LIMIT 1""", (turn,)).fetchone()
    if not answer:
        return
    final = _fields(answer[0])
    if not final:
        return
    pending = db.execute("SELECT turn FROM chat_questions WHERE chat=? AND speaker='owner'", (chat,))
    if outcome == "completed" and any(_owner(data) or row[0] == turn for row in pending):
        # The same agent has now answered the owner in the same session, with the earlier question in
        # front of it: older unanswered questions to it stop being shown. Nothing for the owner to tidy.
        # `/constraints answered TURN` clears one by hand before that.
        for entry in _related(db, chat, sid):
            db.execute("DELETE FROM chat_questions WHERE chat=? AND session=? AND speaker='owner' AND turn<=?",
                       (chat, entry, turn))
    if asked := final_question(final):
        asked = redact.terminal(asked)
        for entry in _related(db, chat, sid):
            db.execute("DELETE FROM chat_questions WHERE chat=? AND session=? AND speaker='agent' AND words=?",
                       (chat, entry, asked))
        _save_question(db, chat, sid, turn, "agent", asked)


def commit_edit(db, turn):
    """Add a replacement to present-state memory only after its fork committed."""
    row = db.execute("SELECT outcome FROM turns WHERE id=?", (turn,)).fetchone()
    prompt = db.execute("SELECT CAST(payload AS BLOB) FROM turn_events WHERE turn_id=? AND kind='user' "
                        "ORDER BY seq LIMIT 1", (turn,)).fetchone()
    if not row or row[0] != "completed" or not prompt:
        return
    data = _fields(prompt[0])
    if data.get("edit_original") is None:
        return
    user_event(db, turn, data, committed_edit=True)
    finished(db, turn, row[0], committed_edit=True)


def _install_index(db):
    # Both builds write these source tables. Record completion separately because
    # a running turn can finish after another entry has sent a newer message.
    db.execute("CREATE TABLE memory_cursor(chat TEXT PRIMARY KEY, sequence INTEGER NOT NULL)")
    db.execute("""CREATE TABLE memory_changes(sequence INTEGER PRIMARY KEY AUTOINCREMENT,
               chat TEXT, turn INTEGER, event INTEGER, outcome TEXT)""")
    db.execute("CREATE INDEX changes_chat ON memory_changes(chat,sequence)")
    chat = """coalesce(nullif(t.conversation,''),(SELECT conversation FROM agent_sessions
              WHERE native_id=t.native_id),t.native_id)"""
    eligible = "t.task_id IS NULL AND coalesce(t.conversation,'') NOT LIKE 'job:%'"
    db.execute(f"""CREATE TRIGGER memory_after_turn_events AFTER INSERT ON turn_events
               WHEN NEW.kind IN ('user','text')
               BEGIN INSERT INTO memory_changes(chat,turn,event,outcome)
               SELECT {chat},t.id,NEW.id,CASE WHEN NEW.kind='text' THEN t.outcome END
               FROM turns t WHERE t.id=NEW.turn_id AND {eligible}
               AND (NEW.kind='user' OR t.finished IS NOT NULL); END""")
    db.execute(f"""CREATE TRIGGER memory_after_turns AFTER UPDATE OF finished ON turns
               WHEN NEW.finished IS NOT NULL AND OLD.finished IS NULL
               BEGIN INSERT INTO memory_changes(chat,turn,outcome)
               SELECT {chat},t.id,t.outcome FROM turns t WHERE t.id=NEW.id AND {eligible}; END""")


def _changes(db, chat):
    return db.execute("SELECT 1 FROM memory_changes WHERE chat=? LIMIT 1", (chat,)).fetchone() is not None


def pending(db, chat):
    return _changes(db, chat) or _pending_paste(db, chat)


def _sync(db, chat, event=None, data=None):
    deferred = False
    if not _changes(db, chat):
        return deferred
    with (nullcontext() if db.in_transaction else db):
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT sequence,turn,event,outcome FROM memory_changes WHERE chat=?
                          AND sequence>coalesce((SELECT sequence FROM memory_cursor WHERE chat=?),0)
                          ORDER BY sequence""", (chat, chat)).fetchall()
        for sequence, turn, source, outcome in rows:
            if outcome is not None:
                finished(db, turn, outcome)
            else:
                fields = data
                if source != event:
                    raw = db.execute("SELECT CAST(payload AS BLOB) FROM turn_events WHERE id=?", (source,)).fetchone()
                    if not raw:
                        continue
                    fields = textsafe.stored(redact.deep(_fields(raw[0])))
                if user_event(db, turn, fields, source):
                    deferred = True
        if rows:
            last = rows[-1][0]
            db.execute("INSERT OR REPLACE INTO memory_cursor VALUES(?,?)", (chat, last))
            db.execute("DELETE FROM memory_changes WHERE chat=? AND sequence<=?", (chat, last))
    return deferred


def sync_turn(db, turn, event=None, data=None):
    place = _place(db, turn)
    return bool(place and _sync(db, place[0], event, data))


def drain(db, chat):
    # Every reader calls this. Another window may hold the write lock at that moment: what is not
    # indexed now stays in memory_changes for the next look. A reader never fails because of it.
    try:
        _sync(db, chat)
        _drain_pastes(db, chat)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc) and "busy" not in str(exc):
            raise


def _replay(db, indexed):
    # A steer on an older running turn may arrive after another entry's newer turn.
    # Replay the two timelines in observed order, reading only the payload being indexed.
    timeline = db.execute("""
        SELECT e.stamp,e.id,e.turn_id,NULL FROM turn_events e JOIN turns t ON t.id=e.turn_id
        WHERE e.kind='user' AND t.task_id IS NULL
        UNION ALL
        SELECT finished,9223372036854775807,id,outcome FROM turns
        WHERE finished IS NOT NULL AND task_id IS NULL ORDER BY 1,2,3""")
    for _, event_id, turn, outcome in timeline:
        if outcome:
            finished(db, turn, outcome)
            continue
        raw = db.execute("SELECT CAST(payload AS BLOB) FROM turn_events WHERE id=?", (event_id,)).fetchone()[0]
        prior = _place(db, turn) if indexed else None
        user_event(db, turn, textsafe.stored(redact.deep(_fields(raw))),
                   include_rules=not prior or event_id > indexed.get(prior[0], 0))


def initialize(db):
    def exists(table):
        return db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
    if exists("memory_cursor") and exists("chat_rules"):
        return
    db.execute("BEGIN IMMEDIATE")
    with db:
        if not exists("memory_cursor"):
            _install_index(db)
            if exists("chat_rules"):
                # The preceding build kept source turns but had no cursor. Preserve
                # its rule IDs and manual changes, and recover any later old-writer tail.
                for chat, in db.execute("SELECT DISTINCT chat FROM memory_pending").fetchall():
                    _drain_pastes(db, chat)
                indexed = dict(db.execute("""SELECT r.chat,max(e.id) FROM chat_rules r
                                          JOIN turn_events e ON e.turn_id=r.turn AND e.kind='user'
                                          GROUP BY r.chat"""))
                _replay(db, indexed)
        if exists("chat_rules"):
            return
        db.execute("""CREATE TABLE chat_rules(id INTEGER PRIMARY KEY, chat TEXT NOT NULL, turn INTEGER,
                   words TEXT NOT NULL, subject TEXT NOT NULL, preferred TEXT, excluded TEXT, permission INTEGER NOT NULL,
                   active INTEGER NOT NULL,
                   manual INTEGER NOT NULL,
                   replaced INTEGER, dropped INTEGER DEFAULT 0)""")
        db.execute("CREATE INDEX rules_chat ON chat_rules(chat,id)")
        db.execute("CREATE INDEX rules_active ON chat_rules(chat,id) WHERE active=1 AND replaced IS NULL")
        db.execute("CREATE INDEX rules_subject ON chat_rules(chat,subject,id) WHERE active=1 AND replaced IS NULL")
        for alternative in ("preferred", "excluded"):
            db.execute(f"CREATE INDEX rules_{alternative} ON chat_rules(chat,{alternative}) "
                       f"WHERE {alternative} IS NOT NULL AND active=1 AND replaced IS NULL")
        db.execute("""CREATE TABLE chat_questions(chat TEXT,session TEXT,turn INTEGER,speaker TEXT,words TEXT,
                   UNIQUE(chat,session,turn,speaker,words))""")
        db.execute("CREATE INDEX questions_turn ON chat_questions(chat,turn DESC)")
        db.execute("CREATE TABLE memory_pending(event INTEGER PRIMARY KEY, chat TEXT NOT NULL)")
        db.execute("CREATE INDEX pending_chat ON memory_pending(chat,event)")
        db.execute("CREATE TABLE memory_boundary(session TEXT PRIMARY KEY, event INTEGER NOT NULL)")
        db.execute("""INSERT INTO memory_boundary SELECT t.native_id,max(e.id) FROM turns t JOIN turn_events e
                   ON e.turn_id=t.id WHERE e.kind='notice' AND json_valid(e.payload) AND
                   json_extract(e.payload,'$.compaction.boundary_id') IS NOT NULL GROUP BY t.native_id""")
        _replay(db, {})


def command(db, chat, argument):
    verb, _, rest = argument.strip().partition(" ")
    if not chat:
        return "Open a chat to keep its rules."
    if not verb:
        drain(db, chat)
        lines = []
        for number, turn, words, manual, replaced, dropped, active in db.execute(
                "SELECT id,turn,words,manual,replaced,dropped,active FROM chat_rules WHERE chat=? ORDER BY id",
                (chat,)):
            origin = (f"manual after turn {turn}" if turn else "manual") if manual else f"turn {turn}"
            status = f" · replaced by #{replaced}" if replaced else " · dropped" if dropped else (
                "" if active else " · retraction")
            lines.append(f"#{number} · {origin}{status} · {words}")
        return "\n".join([*lines, USAGE]) if lines else "No rules kept yet.\n" + USAGE
    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        drain(db, chat)
        if verb == "answered" and re.fullmatch(r"[0-9]{1,18}", rest.strip()):
            turn = int(rest)
            removed = db.execute("""DELETE FROM chat_questions WHERE chat=? AND turn=? AND
                                 (speaker='agent' OR turn IN (SELECT id FROM turns WHERE id=?
                                  AND outcome IN ('failed','crashed','interrupted')))""", (chat, turn, turn)).rowcount
            return f"Marked turn {turn} answered." if removed else "No open question at that turn."
        if verb == "add" and rest.strip():
            turn = db.execute("SELECT max(id) FROM turns WHERE conversation=?", (chat,)).fetchone()[0]
            number = _record(db, chat, turn, redact.terminal(rest.strip()), manual=True)
            return f"Rule #{number} added."
        if verb == "drop" and re.fullmatch(r"#?[0-9]{1,18}", rest.strip()):
            number = int(rest.strip().lstrip("#"))
            changed = db.execute("UPDATE chat_rules SET active=0,dropped=1 WHERE chat=? AND id=? AND active=1 "
                                 "AND replaced IS NULL", (chat, number)).rowcount
            return f"Rule #{number} dropped." if changed else "No active rule with that ID in this chat."
    return USAGE


def _questions(db, chat, names=None, limit=LIMIT, *, reviewer=False):
    # Only the newest three bodies are used. Older questions need just a turn address.
    # A reviewer's question is for the owner's screen; a hand-over to an agent leaves it out.
    speakers = "('agent','reviewer')" if reviewer else "('agent')"
    from history import present_turn_sql
    rows = db.execute(f"""
        SELECT q.turn,q.speaker,CASE WHEN row_number() OVER (ORDER BY q.turn DESC,q.rowid DESC)<=3
                    THEN substr(q.words,1,?) END,t.agent,q.session
        FROM chat_questions q JOIN turns t ON t.id=q.turn WHERE q.chat=? AND
             (q.speaker IN {speakers} OR q.speaker='owner' AND t.outcome IN ('failed','crashed','interrupted'))
             AND {present_turn_sql('t.id')}
        ORDER BY q.turn DESC,q.rowid DESC""", (limit + 1, chat))
    newest, older = [], []
    for turn, speaker, words, agent, sid in rows:
        if words is None:
            older.append(turn)
            continue
        name = (None if speaker == "reviewer" else (names or {}).get(sid)) or agents.name(agent)
        origin = name if speaker != "owner" else f"owner to {name}"
        newest.append((turn, origin, redact.terminal(words)))
    return newest, older


def _question_summary(older, room):
    if not older:
        return ""
    turns = sorted(set(older))
    spans = []
    start = end = turns[0]
    for turn in turns[1:]:
        if turn == end + 1:
            end = turn
        else:
            spans.append(str(start) if start == end else f"{start}–{end}")
            start = end = turn
    spans.append(str(start) if start == end else f"{start}–{end}")
    prefix = f"{len(older)} more open questions: xframe find --turn N"
    summary = prefix + " · " + ", ".join(spans)
    if len(summary) > room:
        # A turn lookup also lists every open question number in its chat.
        return f"{len(older)} more open questions: xframe find --turn {turns[0]} lists their turns"
    return summary


def question_lines(db, chat, names=None, *, width=None, actions=False):
    import shutil
    import textwrap

    drain(db, chat)
    width = max(1, width or shutil.get_terminal_size().columns)
    limit = max(LIMIT, 2 * width)
    newest, older = _questions(db, chat, names, limit, reviewer=True)
    if not newest:
        return []
    try:
        from rich.console import Console
        from rich.text import Text
    except ImportError:  # Plain mode also runs without Textual or Rich.
        console = None
    else:
        console = Console(width=width)
    lines = []
    for turn, origin, words in newest:
        prefix = f"open question from {origin}: "
        action = f" · /constraints answered {turn}" if actions and origin.startswith("owner to ") else ""
        line = prefix + " ".join(words.splitlines()) + action
        wrapped = ([part.plain.rstrip() for part in Text(line).wrap(console, width)]
                   if console else textwrap.wrap(line, width))
        if len(words) > limit or len(wrapped) > 2:
            excerpt = wrapped[0]
            if console:
                first_line = Text(excerpt)
                first_line.truncate(width - 1)
                excerpt = first_line.plain
            else:
                excerpt = excerpt[:width - 1]
            address = f"xframe find --turn {turn}"
            if action and len(action + address) <= width:
                address = f"/constraints answered {turn} · {address}"
            lines.append(f"{excerpt}…\n{address}")
        else:
            lines.append("\n".join(wrapped))
    if older:
        lines.append(_question_summary(older, width))
    return lines


@dataclass(frozen=True)
class Block:
    text: str = ""
    kept: int | None = None
    questions_only: bool = False


def block(db, chat, names=None):
    drain(db, chat)
    from history import present_turn_sql
    active = ("FROM chat_rules WHERE chat=:chat AND active=1 AND replaced IS NULL AND "
              f"(manual=1 OR ({present_turn_sql('chat_rules.turn')}))")
    rules = db.execute(f"""SELECT id,turn,substr(words,1,:chars),manual,
                        (SELECT min(id) {active}), (SELECT count(*) {active})
                        {active} ORDER BY id DESC LIMIT :rows""",
                       dict(chat=chat, chars=LIMIT + 1, rows=MAX_ROWS + 1)).fetchall()
    newest, older = _questions(db, chat, names)
    questions = [f"Open · question from {origin} · xframe find --turn {turn}" for turn, origin, _ in newest]
    # A user-defined entry label must not crowd out a turn address.
    questions = [line if len(line) <= 96 else f"Open · xframe find --turn {turn}"
                 for line, (turn, _, _) in zip(questions, newest)]
    if older:
        questions.append(_question_summary(older, 160))
    header = []
    if rules:
        header.append("Active owner rules, newest first. On conflict, use the newest owner instruction.")
        first, total = rules[0][4:]
    elif db.execute("SELECT 1 FROM chat_rules WHERE chat=? LIMIT 1", (chat,)).fetchone():
        header.append("No earlier owner rules are active.")
    quotes = []

    def render():
        rows = [*questions, *header, *quotes]
        if len(quotes) < len(rules):
            last = rules[len(quotes)][0]
            if last - first + 1 == total - len(quotes):
                rows.append(f"rules {first} to {last} are kept too: xframe find rule:N reads one")
            else:
                rows.append(f"other active rule IDs are in {first} to {last}: xframe find rule:N reads one")
        return "\n".join(rows)

    def fits():
        text = render()
        return len(text) <= LIMIT and len(text.splitlines()) <= MAX_ROWS + (len(quotes) < len(rules))

    def quote_rule(row):
        number, turn, words, manual = row[:4]
        origin = f"manual #{number}" if manual else f"turn {turn}"
        return f"{origin} · {words}"

    # Reserve the newest full rule first, while every question still has an address.
    if rules:
        quotes.append(quote_rule(rules[0]))
        if not fits():
            quotes.clear()
    for index, (turn, origin, words) in enumerate(newest):
        address = questions[index]
        questions[index] = f"Open · turn {turn} · open question from {origin}: {words}"
        if not fits():
            questions[index] = address
    if quotes:
        for rule in rules[1:MAX_ROWS - 1]:
            quotes.append(quote_rule(rule))
            if not fits():
                quotes.pop()
                break
    return Block(render(), len(quotes) if rules else None, bool(newest and not rules))
