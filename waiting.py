"""Entered chat messages, held until a receipt or an explicit return to a draft."""
import hashlib
import json
import time
import uuid

import catchup
import private_files
import redact
import saved_find
import sessions
import textsafe


class Outgoing(str):
    def __new__(cls, prompt, shown, relay=None, item=None):
        made = super().__new__(cls, prompt)
        made.shown, made.relay, made.item = shown, relay, item
        return made


def relay_prompt(text, item):
    """The user's words, then the attached reply, framed in plain words."""
    import agents
    who = agents.name(item["agent"]) + (f" ({item['model']})" if item.get("model") else "")
    framed = f"[Reply from {who}:]\n{item['text']}"
    return f"{text}\n\n{framed}" if text.strip() else framed


def restore(data, context=None):
    if data.get("catchup"):
        return catchup.Send(data["words"], data["name"], context, typed=data["text"])
    if (data["item"] or {}).get("quote"):
        return saved_find.Quote(data["text"], data["shown"], data["item"])
    return Outgoing(data["text"], data["shown"], data["relay"], data["item"])


def banner(n):
    noun = "message was" if n == 1 else "messages were"
    return f"{n} {noun} waiting when xframe closed · enter sends the first · esc turns them into a draft"


def chat_marker_prefix(conversation):
    return "wake-" + hashlib.sha256(conversation.encode()).hexdigest() + "-"


def oldest_chat_view(db, conversation, opened):
    """Transient presence lives with window locks, outside the saved chat."""
    prefix = chat_marker_prefix(conversation)
    for marker in sessions.database_lock_dir(db).glob(prefix + "*"):
        try:
            if sessions.database_lock_held(db, marker.name.removeprefix(prefix)):
                opened = min(opened, float(marker.read_text()))
            else:
                marker.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    return opened


class Window:
    def __init__(self, db):
        self.db = db
        self._new_owner()

    def leave(self):
        """Let another window claim this chat, even if we later hold a different chat."""
        self.close()
        self._new_owner()

    def _new_owner(self):
        self.id = str(uuid.uuid4())
        self.lock = sessions.SessionLock(self.db, self.id)
        self.chat_marker = None

    def show_chat(self, conversation, opened):
        if not conversation or not self.db.execute("PRAGMA database_list").fetchone()[2]:
            return
        marker = sessions.database_lock_dir(self.db) / (chat_marker_prefix(conversation) + self.id)
        if self.chat_marker == marker:
            return
        if self.chat_marker is not None:
            self.close()
        try:
            self.hold()
            private_files.write_text(marker, str(opened))
        except (OSError, sessions.ProtocolError):
            return
        self.chat_marker = marker

    def close(self):
        try:
            if self.chat_marker is not None:
                self.chat_marker.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            self.chat_marker = None
            self.lock.release()

    def hold(self):
        if not self.lock.handles:
            self.lock.acquire()

    def put(self, ws, target, prompt, *, now=False, first=False, clear_draft=None, remember=None):
        if ws.task is not None or (ws.thread.id or "").startswith(sessions.JOB_THREAD) or (
                getattr(prompt, "plan", None) is not None or getattr(prompt, "automatic", False)):
            return prompt
        if getattr(prompt, "waiting_id", None) and not now:
            return prompt
        if ws.thread.id is None:
            ws.thread.id = str(uuid.uuid4())
        self.hold()
        if type(prompt) is str:
            prompt = Outgoing(prompt, prompt)
        data = dict(text=str(prompt), shown=getattr(prompt, "shown", str(prompt)),
                    item=getattr(prompt, "item", None), relay=getattr(prompt, "relay", None))
        if isinstance(prompt, catchup.Send):
            data.update(catchup=True, words=prompt.words, name=prompt.name)
        deleted_draft = False
        with self.db:
            if getattr(prompt, "waiting_id", None):
                if now:
                    self.db.execute("UPDATE waiting_messages SET send_now=1 WHERE id=? AND owner=?",
                                    (prompt.waiting_id, self.id))
            else:
                new_id = str(uuid.uuid4())
                order = "COALESCE(MIN(position),0)-1" if first else "COALESCE(MAX(position),0)+1"
                self.db.execute(f"""INSERT INTO waiting_messages
                    (id,conversation,folder,owner,target,message,created,position,send_now)
                    SELECT ?,?,?,?,?,?,?,{order},? FROM waiting_messages WHERE conversation=?""",
                    (new_id, ws.thread.id, textsafe.path_key(ws.run_folder()), self.id, json.dumps(target),
                     json.dumps(data), time.time(), now, ws.thread.id))
            if remember is not None:
                sessions.append_input(self.db, ws.path, remember)
            if clear_draft:
                slot, value = clear_draft
                if value and sessions.setting(self.db, slot) == value:
                    draft = json.loads(sessions.draft_original(self.db, slot, value))
                    draft.update(text="", attachment=None)
                    keep = bool(draft.get("parked"))
                    deleted_draft = not keep
                    sessions.put_draft(self.db, slot, json.dumps(textsafe.stored(redact.deep(draft))) if keep else None,
                                       json.dumps(draft) if keep else None)
        if deleted_draft:
            sessions.checkpoint_after_delete(self.db)
        if not getattr(prompt, "waiting_id", None):
            prompt.waiting_id = new_id
            prompt.waiting_owner = self.id
        return prompt

    def open(self, conversation, context=None):
        if not conversation:
            return []
        db = self.db
        with db:
            # Competing openers can only claim rows that still belong to the old owner.
            owners = db.execute("SELECT DISTINCT owner FROM waiting_messages WHERE conversation=?",
                                (conversation,)).fetchall()
            for (owner,) in owners:
                if owner == self.id:
                    continue
                held = sessions.database_lock_held(db, owner)
                if held is None:
                    # A reboot may clear the lock directory. Use the same lock to distinguish
                    # a missing file from an unknown or inaccessible owner.
                    old = sessions.SessionLock(db, owner)
                    try:
                        old.acquire()
                    except sessions.ProtocolError:
                        continue
                    old.release()
                    held = False
                if not held:
                    self.hold()
                    db.execute("UPDATE waiting_messages SET owner=? WHERE conversation=? AND owner=?",
                               (self.id, conversation, owner))
            rows = db.execute("SELECT * FROM waiting_messages WHERE conversation=? AND owner=? ORDER BY position,id",
                              (conversation, self.id)).fetchall()
        result = []
        for row in rows:
            if row["receipt"] and reconcile(db, row):
                continue
            prompt = restore(json.loads(row["message"]), context)
            prompt.waiting_id = row["id"]
            prompt.waiting_owner = self.id
            prompt.uncertain = bool(row["receipt"])
            result.append((json.loads(row["target"]), prompt))
        return result

    def reorder(self, conversation, messages, *, unread=()):
        """Reuse the displayed rows' positions. In-flight and other windows' rows keep theirs."""
        ids = [msg.waiting_id for _, msg in messages if getattr(msg, "waiting_id", None)]
        with self.db:
            self.db.executemany("UPDATE waiting_messages SET receipt=NULL, send_now=0 WHERE id=? AND owner=?",
                                ((msg.waiting_id, self.id) for msg in unread if getattr(msg, "waiting_id", None)))
            if len(ids) < 2:
                return
            rows = self.db.execute("SELECT id,position FROM waiting_messages WHERE conversation=? AND owner=? "
                                   "ORDER BY position", (conversation, self.id))
            original = [(key, pos) for key, pos in rows if key in ids]
            self.db.executemany("UPDATE waiting_messages SET position=? WHERE id=? AND owner=?",
                                ((pos, ident, self.id) for ident, (key, pos) in zip(ids, original) if ident != key))

    def to_draft(self, slot, previous, rows):
        """Move the full group in one commit. Separate attachments retain their own recipients."""
        draft = dict(previous)
        parked = list(draft.get("parked", []))
        targets = list(draft.get("parked_targets", [None] * len(parked)))
        parts = [(getattr(msg, "typed", msg.shown), getattr(msg, "item", None), dest) for dest, msg in rows]
        dest = rows[0][0]
        occupied = bool(draft.get("text") or draft.get("attachment"))
        if (not draft.get("attachment") and all(not item and target == dest for _, item, target in parts)
                and (not occupied or draft.get("recipient") == dest)):
            words = [words for words, _, _ in parts]
            if draft.get("text"):
                words.append(draft["text"])
            draft.update(text="\n\n".join(words), attachment=None, recipient=dest)
        else:
            if not occupied:
                words, item, target = parts.pop(0)
                draft.update(text=words, attachment=item, recipient=target)
            for words, item, target in parts:
                parked.append([words, item])
                targets.append(target)
        draft["parked"] = parked
        if any(targets):
            draft["parked_targets"] = targets
        display = json.dumps(textsafe.stored(redact.deep(draft)))
        if sessions.write_draft(self.db, slot, display, original=json.dumps(draft),
                                returned=[msg.waiting_id for _, msg in rows]):
            return draft
        return None

    def elsewhere(self, conversation):
        return self.db.execute("SELECT count(*) FROM waiting_messages WHERE conversation=? AND owner<>?",
                               (conversation, self.id)).fetchone()[0]

    def latest(self, folder):
        row = self.db.execute("SELECT conversation FROM waiting_messages WHERE folder=? ORDER BY rowid DESC LIMIT 1",
                              (textsafe.path_key(folder),)).fetchone()
        return row[0] if row else None


def handing_over(db, prompt, session, offset, wire, turn, seq, fields):
    receipt = dict(session=session, offset=offset, digest=digest(wire), turn=turn, seq=seq, stamp=time.time(),
                   user=textsafe.stored(redact.deep(fields)))
    with db:
        updated = db.execute("UPDATE waiting_messages SET receipt=? WHERE id=? AND owner=?",
                             (json.dumps(receipt), prompt.waiting_id, prompt.waiting_owner))
        if not updated.rowcount:
            raise sessions.ProtocolError("This waiting message has moved to another window.")


def digest(words):
    return hashlib.sha256(words.encode("utf-8", "surrogatepass")).hexdigest()


def reconcile(db, row):
    """Only a complete matching user record past the send's offset counts as a receipt."""
    import agents
    import chat_memory
    attempt = json.loads(row["receipt"])
    agent = json.loads(row["target"])[2]
    if attempt["turn"] is None or attempt["offset"] is None or sessions.database_lock_held(db, attempt["session"]):
        return False
    if db.execute("SELECT 1 FROM turns WHERE native_id=? AND id>? LIMIT 1",
                  (attempt["session"], attempt["turn"])).fetchone():
        return False
    if attempt["user"].get("mid") and db.execute(
            "SELECT 1 FROM waiting_messages WHERE conversation=? AND id<>? AND json_extract(receipt,'$.digest')=?",
            (row["conversation"], row["id"], attempt["digest"])).fetchone():
        return False
    if attempt["user"].get("mid") and db.execute(
            "SELECT 1 FROM turn_events WHERE turn_id=? AND kind='user' AND json_extract(payload,'$.text')=? LIMIT 1",
            (attempt["turn"], attempt["user"]["text"])).fetchone():
        # A matching native line could be the earlier copy's receipt.
        return False
    adapter = agents.get(agent)
    if not recorded(adapter, attempt["session"], attempt["offset"], attempt["digest"]):
        return False
    fields = attempt["user"]
    with db:
        if db.execute("DELETE FROM waiting_messages WHERE id=? AND owner=?", (row["id"], row["owner"])).rowcount:
            event = db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) VALUES (?,?,?,'user',?)",
                               (attempt["turn"], attempt["seq"], attempt.get("stamp", row["created"]), json.dumps(fields)))
            chat_memory.user_event(db, attempt["turn"], fields, event.lastrowid)
    sessions.checkpoint_after_delete(db)
    return True

def recorded(adapter, session, offset, expected):
    """Check only user text added after the hand-off started, with the complete wire text."""
    if not adapter or not adapter.session_record_supported or offset is None:
        return False
    path = adapter.session_record(session)
    if path is None:
        return False
    try:
        with open(path, "rb") as stream:
            stream.seek(offset)
            for line in stream:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                message = event.get("message") if event.get("type") == "user" else event.get("payload")
                if not isinstance(message, dict) or not (
                        event.get("type") == "user" or
                        event.get("type") == "response_item" and message.get("role") == "user"):
                    continue
                content = message.get("content")
                if isinstance(content, list):
                    content = "".join(p["text"] for p in content
                                      if isinstance(p, dict) and isinstance(p.get("text"), str))
                if isinstance(content, str) and digest(content) == expected:
                    return True
    except OSError:
        pass
    return False
