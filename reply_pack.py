"""Saved reply facts formatted for review and catch-up packs."""

from hashlib import sha256
import private_files
import os
from pathlib import Path
import re
import stat
import time

import chat_evidence
import folder_snapshot
import history
import redact
import reply_places
from textsafe import one_line

CHANGE_LIMIT = 8_000
OUTPUT_LIMIT = 1_200
OUTPUT_LINES = 12
OUTPUT_CUT = "cut here: the rest was not saved"
FILE_READ_LIMIT = 1 << 20
GIT_SECONDS = 2
NO_EARLIER_COPY = "no earlier copy to compare with"
PRIVATE_KEY = "content not shown: the file holds a private key"
NO_DIFF = "no uncommitted difference now; the change was committed or undone"
COMMITTED_DIFF = ("This file was committed during or after the reply; the diff is between the commit at "
                  "the start of the reply and the present commit.")
_KEY_HEADER = re.compile(rb"^(?:\xef\xbb\xbf)?[ \t]*-----BEGIN [A-Z0-9 -]*PRIVATE KEY-----[ \t]*\r?$",
                         re.MULTILINE)
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

DIFF_NOTE = ("A diff against the last commit can include earlier uncommitted changes. "
             "Diffs compare raw file content. Diffs and untracked content are read from the folder "
             "when this pack is built.")


def owner_words(asked):
    if asked.get("wake"):
        return ""
    owner = asked.get("text", "")
    if asked.get("relay"):
        # Older attachments may only have the assembled prompt in history.
        shown = asked.get("shown")
        if shown is None:
            prefix, marker, _ = safe(owner).partition("\n\n[Reply from ")
            shown = prefix if marker else ""
        owner = shown
    return owner


def attachment_note(asked):
    if earlier := asked.get("earlier_turn"):
        return one_line(safe(earlier))
    if not owner_words(asked).strip() and "\n\n(xframe auto:" in asked.get("text", ""):
        return ""
    if who := one_line(safe(asked.get("relay") or "")):
        return f"(sent with the reply of {who} attached)"
    return ""


def attached_text(asked):
    """Read the text that was sent, even if the original turn has since changed."""
    owner = owner_words(asked)
    prompt = asked.get("text", "")
    if owner.strip():
        # An escaped slash is visible in the composer's words and removed before sending.
        sent = owner.lstrip()[1:] if owner.lstrip().startswith("//") else owner
        for words in (owner, sent):
            if prompt.startswith(words + "\n\n[Reply from "):
                prompt = prompt[len(words) + 2:]
                break
        else:
            return ""
    if header := re.match(r"\[Reply from [^\n]+:\]\n", prompt):
        return prompt[header.end():]
    return ""


def failed_output(db, turn_id, book):
    return command_output(db, turn_id, book, include_success=False)


def command_output(db, turn_id, book, *, include_success):
    commands = book.get("commands", ())
    if not commands or not include_success and not any(chat_evidence._failed(row) for row in commands):
        return {}
    old_rows = None
    if any("id" not in row for row in commands):
        old_rows = chat_evidence.commands(db, turn_id, {})
    wanted = {row.get("id") if old_rows is None else old_rows[index]["id"]: index
              for index, row in enumerate(commands)
              if (include_success or chat_evidence._failed(row)) and (old_rows is None or index < len(old_rows))}
    rows = db.execute("""SELECT json_extract(payload,'$.id'),json_extract(payload,'$.output'),
                                json_extract(payload,'$.output_cut')
                         FROM turn_events WHERE turn_id=? AND kind='tool_end' ORDER BY seq""", (turn_id,))
    return {wanted[key]: (output or "", bool(cut)) for key, output, cut in rows if key in wanted}


def safe(text):
    return redact.terminal(text)


def answer_text(claim):
    if not claim:
        return "The agent gave no final answer."
    text = safe(claim["text"])
    if not claim.get("truncated"):
        return text
    # A saved answer from an older build can end in the middle of a credential.
    return "\n".join(filter(None, (text.rpartition("\n")[0], "The saved answer ended at xframe's history limit.")))


def bounded(text, limit, *, tail=False, max_lines=None, omitted=0, on_cut=None):
    return _bounded(safe(text), limit, tail=tail, max_lines=max_lines, omitted=omitted, on_cut=on_cut)


def bounded_owner(text, limit, *, on_cut=None):
    """Keep the start and end of an owner's message, including a single long line."""
    text = safe(text)
    if len(text) <= limit:
        return text
    if on_cut:
        on_cut()
    if "\n" not in text:
        return _cut_line(text, limit, middle=True)
    total = text.count("\n") + 1
    marker = f"cut here: {total} more lines"
    room = limit - len(marker) - 2
    if room < 2:
        return marker[:max(0, limit)]
    head_room = room // 2
    head, tail = text[:head_room], text[-(room - head_room):]
    above = head.rpartition("\n")[0]
    below = tail.partition("\n")[2]
    if above:
        head = above
        total -= head.count("\n") + 1
    if below:
        tail = below
        total -= tail.count("\n") + 1
    return f"{head}\ncut here: {total} more lines\n{tail}"


def _cut_line(line, limit, *, middle=False, tail=False):
    kept = limit
    while True:
        marker = f"cut here: {len(line) - kept} more characters"
        room = limit - len(marker) - (2 if middle else 1)
        if room <= int(middle):
            return f"cut here: {len(line)} more characters"[:max(0, limit)]
        if room == kept:
            break
        kept = room
    if middle:
        head = kept // 2
        return f"{line[:head]}\n{marker}\n{line[-(kept - head):]}"
    return f"{marker}\n{line[-kept:]}" if tail else f"{line[:kept]}\n{marker}"


def _bounded(text, limit, *, tail=False, max_lines=None, omitted=0, on_cut=None):
    excerpt, kept = _bound_text(text, limit, tail=tail, max_lines=max_lines, omitted=omitted)
    if on_cut and (omitted or kept < (text.count("\n") + 1 if text else 0)):
        on_cut()
    return excerpt


def bounded_prefix(lines, limit):
    """Bound clean lines and return the number of complete lines retained."""
    return _bound_text("\n".join(lines), limit)


def _bound_text(text, limit, *, tail=False, max_lines=None, omitted=0):
    lines = text.split("\n") if text else []
    if not omitted and len(text) <= limit and (max_lines is None or len(lines) <= max_lines):
        return text, len(lines)
    if not omitted and len(lines) == 1 and len(text) > limit and max_lines != 0:
        return _cut_line(text, limit, tail=tail), 0
    kept = []
    size = 0
    ordered = reversed(lines) if tail else iter(lines)
    for line in ordered:
        mark = f"cut here: {omitted + len(lines) - len(kept)} more lines"
        if (size + len(line) + 1 + len(mark) > limit
                or max_lines is not None and len(kept) >= max_lines):
            if not kept and (room := limit - len(mark) - 1) > 0:
                fragment = line[-room:] if tail else line[:room]
                return (f"{mark}\n{fragment}" if tail else f"{fragment}\n{mark}"), 0
            break
        kept.append(line)
        size += len(line) + 1
    mark = f"cut here: {omitted + len(lines) - len(kept)} more lines"
    if tail:
        return "\n".join([mark, *reversed(kept)]), len(kept)
    return "\n".join([*kept, mark]), len(kept)


def _git(folder, deadline, *args):
    return folder_snapshot.git_result(folder, *args,
                                      deadline=deadline, snapshot_seconds=GIT_SECONDS)


def _diff_excerpt(data, on_cut):
    if len(data) > FILE_READ_LIMIT and b"\n" not in data[:FILE_READ_LIMIT]:
        if on_cut:
            on_cut()
        return f"diff too large to include ({len(data)} bytes)"
    return _bounded(safe(data.decode("utf-8", "replace")).rstrip("\n"), CHANGE_LIMIT, on_cut=on_cut)


def _source_modes(diff, old, current):
    """Restore Git's file modes after comparing private, non-executable scratch copies."""
    if old == current == "100755":
        return re.sub(rb"(?m)^(index [0-9a-f]+\.\.[0-9a-f]+) 100644$", rb"\1 100755", diff)
    if {old, current} == {"100644", "100755"}:
        modes = f"old mode {old}\nnew mode {current}\n".encode()
        if not diff:
            return modes
        heading, _, rest = diff.partition(b"\n")
        rest = re.sub(rb"(?m)^(index [0-9a-f]+\.\.[0-9a-f]+) 100644$", rb"\1", rest, count=1)
        return heading + b"\n" + modes + rest
    if old == "100755":
        diff = diff.replace(b"\ndeleted file mode 100644\n", b"\ndeleted file mode 100755\n", 1)
    if current == "100755":
        diff = diff.replace(b"\nnew file mode 100644\n", b"\nnew file mode 100755\n", 1)
    return diff


def _raw_diff(repo, name, info, data, deadline, on_cut):
    missing = "Diff against the last commit unavailable."
    entry = _git(repo, deadline, "ls-tree", "-z", "-l", "HEAD", "--", f":(literal){name}")
    if entry.returncode:
        return missing
    mode, old = "", None
    for row in entry.stdout.split(b"\0"):
        fields, _, path = row.partition(b"\t")
        if path != os.fsencode(name):
            continue
        mode, kind, oid, size = fields.decode("ascii").split()
        if kind != "blob" or not size.isdigit() or int(size) > folder_snapshot.HASH_BYTES:
            return missing
        blob = _git(repo, deadline, "cat-file", "blob", oid)
        if blob.returncode:
            return missing
        old = blob.stdout
        break
    if old is None and info is None:
        return ""
    paired = old is not None and info is not None
    prefixes = ("--no-prefix",) if paired else ("--src-prefix=a/", "--dst-prefix=b/")
    with private_files.temporary_directory(prefix="xframe-diff-", dir=folder_snapshot.scratch_parent(repo)) as tmp:
        folder = Path(tmp)
        previous, current = os.devnull, os.devnull
        if old is not None:
            previous = "a/" + name if paired else name
            copy = folder / previous
            private_files.directory(copy.parent)
            if mode == "120000":
                copy.symlink_to(os.fsdecode(old))
            else:
                private_files.write_bytes(copy, old)
        if info is not None:
            current = "b/" + name if paired else name
            copy = folder / current
            private_files.directory(copy.parent)
            if stat.S_ISLNK(info.st_mode):
                copy.symlink_to(os.fsdecode(data))
            elif stat.S_ISREG(info.st_mode):
                private_files.write_bytes(copy, data)
            else:
                return missing
        diff = folder_snapshot.git_result(
            folder, "diff", "--no-index", *prefixes, "--no-ext-diff", "--no-textconv",
            "--no-renames", "--no-color", "--", previous, current,
            deadline=deadline, isolated=True, snapshot_seconds=GIT_SECONDS)
    if diff.returncode not in (0, 1):
        return missing
    current_mode = ""
    if info is not None:
        current_mode = ("120000" if stat.S_ISLNK(info.st_mode) else
                        "100755" if info.st_mode & stat.S_IXUSR else "100644")
    return _diff_excerpt(_source_modes(diff.stdout, mode, current_mode), on_cut)


def _holds_private_key(data):
    if _KEY_HEADER.search(data):
        return True
    if b"\0" in data:
        for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            if "-----BEGIN ".encode(encoding) in data:
                if _KEY_HEADER.search(data.decode(encoding, "replace").encode("utf-8")):
                    return True
    return False


def _file_data(path, deadline, info):
    if stat.S_ISLNK(info.st_mode):
        return os.fsencode(os.readlink(path)), "unavailable for this file type."
    if not stat.S_ISREG(info.st_mode):
        return b"", "unavailable for this file type."

    def open_file(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    with open(path, "rb", opener=open_file) as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            return b"", "unavailable for this file type."
        if info.st_size > folder_snapshot.HASH_BYTES:
            return b"", "unavailable above 50 MiB."
        data = bytearray()
        while chunk := handle.read(FILE_READ_LIMIT):
            if time.monotonic() >= deadline:
                return b"", "could not be read in time."
            data.extend(chunk)
            if len(data) > folder_snapshot.HASH_BYTES:
                return b"", "unavailable above 50 MiB."
    return data, ""


def _untracked(data, issue, deadline, on_cut):
    if issue:
        return "Untracked file content " + issue
    if b"\0" in data:
        return "Untracked file content is binary."
    heading = "Untracked content:\n"
    text = safe(data.decode("utf-8", "replace")).removesuffix("\n")
    if time.monotonic() >= deadline:
        return "Untracked file content could not be read in time."
    return heading + _bounded(text, CHANGE_LIMIT - len(heading), on_cut=on_cut)


def _committed_key(repo, commit, name, deadline):
    entry = _git(repo, deadline, "--literal-pathspecs", "ls-tree", "-lz", commit, "--", name)
    if entry.returncode:
        raise folder_snapshot.FolderLook("committed file lookup failed")
    metadata, _, label = entry.stdout.partition(b"\t")
    if label != os.fsencode(name) + b"\0":
        return False
    _, kind, oid, size = metadata.split()
    if kind != b"blob":
        return False
    if int(size) > folder_snapshot.HASH_BYTES:
        raise folder_snapshot.FolderLook("committed file is too large to read")
    blob = _git(repo, deadline, "cat-file", "blob", oid.decode("ascii"))
    if blob.returncode:
        raise folder_snapshot.FolderLook("committed file read failed")
    return _holds_private_key(blob.stdout)


def _diff(repo, deadline, *args):
    return _git(repo, deadline, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                "--ignore-submodules=all", *args)


def file_name(row):
    project = row.get("project")
    return f"{project}/{row['path']}" if project and project != "." else row["path"]


def _file_stat(path):
    info = folder_snapshot._stat(path, strict=True)
    return info if info is not None and not stat.S_ISDIR(info[4]) else None


def _change(root, name, row, book, repos, deadline, on_cut, current_fingerprint):
    if (any(part in ("", ".", "..") for part in name.split("/")) or "[redacted:" in name
            or redact.path(name) != name):
        return "File details unavailable.", False, None
    path = root / name
    lines = []
    try:
        parent = path.parent
        if parent.resolve() != parent:
            return "File details unavailable.", False, None
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                info = None
        except (FileNotFoundError, NotADirectoryError):
            info = None
        expected = _file_stat(path) if info is not None else None
        if info is not None and expected is None:
            return "File details unavailable.", False, None
        data, issue = _file_data(path, deadline, info) if info is not None else (b"", "")
        if _holds_private_key(data):
            return PRIVATE_KEY, False, None
        digest = sha256(data).hexdigest() if info is not None and (not issue or stat.S_ISLNK(info.st_mode)) else None
        update = digest if current_fingerprint and row.get("hash") and digest != row["hash"] else None
        if info is None and row["kind"] != "removed":
            lines.append("no longer there")
        elif info is not None and row["kind"] == "removed":
            lines.append("there again now")
        elif info is not None and row.get("mode", info.st_mode) != info.st_mode:
            lines.append("changed again since the reply")
        elif info is not None and row.get("hash"):
            if digest is None:
                lines.append("File details unavailable.")
            elif digest != row["hash"] and not update:
                lines.append("changed again since the reply")
        folder = next((p for p in (parent, *parent.parents) if p.is_dir()), root)
        if folder not in repos:
            probe = _git(folder, deadline, "rev-parse", "--show-toplevel")
            if probe.returncode == 0:
                repos[folder] = Path(os.fsdecode(probe.stdout.removesuffix(b"\n")))
            elif b"not a git repository" in probe.stderr:
                repos[folder] = None
            else:
                raise folder_snapshot.FolderLook("repository lookup failed")
        repo = repos[folder]
        if repo is None:
            if _file_stat(path) != expected or parent.resolve() != parent:
                return "File details unavailable.", False, None
            if info is not None:
                lines.append(_untracked(data, issue, deadline, on_cut))
            return "\n".join(lines), row["kind"] in ("changed", "written"), update
        git_name = path.relative_to(repo).as_posix()
        paths = ("--", f":(literal){git_name}", f":(exclude,literal){git_name}/")
        head = _git(repo, deadline, "rev-parse", "--verify", "-q", "HEAD")
        present = head.stdout.decode("ascii").strip() if head.returncode == 0 else None
        if present and _committed_key(repo, present, git_name, deadline):
            return PRIVATE_KEY, False, None
        if issue and not stat.S_ISLNK(info.st_mode):
            if row["kind"] == "new":
                lines.append(_untracked(data, issue, deadline, on_cut))
            else:
                lines.append("File details unavailable.")
            return "\n".join(lines), False, None

        tracked_entry = False
        can_read_untracked = False
        untracked = None
        if info is not None:
            tracked = _git(repo, deadline, "ls-files", "-z", "--cached", *paths)
            if tracked.returncode != 0:
                lines.append("File details unavailable.")
            else:
                tracked_entry = os.fsencode(git_name) in tracked.stdout.split(b"\0")
                can_read_untracked = not tracked_entry
        # Raw bytes against the committed blob: no filter, external diff or text converter is ever run.
        diff = _raw_diff(repo, git_name, info if tracked_entry else None, data, deadline, on_cut)
        if can_read_untracked:
            project = row.get("project")
            if (row["kind"] in ("changed", "written") and project is not None and not diff
                    and not reply_places._git_marker(root / project)):
                return "\n".join(filter(None, lines)), True, None
            untracked = _untracked(data, issue, deadline, on_cut)
        if _file_stat(path) != expected or parent.resolve() != parent:
            return "File details unavailable.", False, None
        if diff:
            lines.append(diff)
        elif untracked is None:
            if root.is_relative_to(repo):
                start_commit = book.get("start_commit") or ""
            else:
                project = repo.relative_to(root).as_posix()
                start_commit = next((row["commit"] for row in book.get("start_commits", ())
                                     if row["path"] == project), "")
            if present and start_commit != present and _COMMIT.fullmatch(start_commit):
                committed = _diff(repo, deadline, start_commit, present, *paths)
                if committed.returncode == 0 and committed.stdout:
                    if _committed_key(repo, start_commit, git_name, deadline):
                        return PRIVATE_KEY, False, None
                    lines.extend((COMMITTED_DIFF, _diff_excerpt(committed.stdout, on_cut)))
                    return "\n".join(filter(None, dict.fromkeys(lines))), False, update
            lines.append(NO_DIFF)
        if untracked is not None:
            lines.append(untracked)
    except (OSError, ValueError, RuntimeError, folder_snapshot.FolderLook):
        lines.append("File details unavailable.")
        update = None
    return "\n".join(filter(None, dict.fromkeys(lines))), False, update


def look_only_note(book, *, review_request=False, quiet=False):
    if not book.get("look_only"):
        return ""
    changed = sum(row["kind"] != "reported" for row in book["files"])
    if not changed:
        return "xframe read the owner's message as a request to look only." if quiet else ""
    if review_request:
        return history.review_change_line(changed)
    count = chat_evidence._count(changed, "file")
    return f"xframe read the owner's message as a request to look only. {count} changed during the reply."


def folder_note(book):
    if book.get("method") == reply_places.METHOD and book["notes"]:
        return book["notes"][0]
    if book.get("files_note"):
        return f"xframe {book['files_note']}."
    return ""


def file_lines(entries):
    """Summary lines and current details for each (folder, row, book)."""
    summaries, changes = file_summaries(entries)
    return [line for summary in summaries for line in summary], changes


def file_summaries(entries, *, on_cut=None, change_limit=None, current_fingerprint=False):
    """Keep each file's heading and its optional note together."""
    listed, changes, repos = [], [], {}
    deadline = time.monotonic() + GIT_SECONDS
    unread = 0
    first_diff_room = 0
    if change_limit is not None:
        # Reserve space to count file details beyond the excerpt.
        change_limit -= len(f"\ncut here: {len(entries)} more file details")
        first_diff_room = max(0, min(CHANGE_LIMIT, change_limit // 2))
    for root, row, book in entries:
        name = file_name(row)
        label = chat_evidence.file_label(row, name)
        digest = f" · SHA-256 {row['hash']}" if row.get("hash") else ""
        note = f" · {row['note']}" if row.get("note") else ""
        summary = [f"{row['kind']} {label}{digest}{note}"]
        listed.append(summary)
        if row["kind"] != "reported":
            if change_limit is not None:
                if not first_diff_room and change_limit < len(label) + 32:
                    unread += 1
                    continue
                # One slow file must not change the excerpt for later files.
                deadline = time.monotonic() + GIT_SECONDS
            # Older books may have had control characters stripped from these labels.
            change, no_earlier_copy, updated = (
                _change(root, name, row, book, repos, deadline, on_cut, current_fingerprint)
                if root is not None and book.get("exact_paths") else ("File details unavailable.", False, None))
            if updated:
                summary[0] = (f"{row['kind']} {label} · SHA-256 {updated}"
                              " · changed again since this reply; shown as it is now" + note)
            if no_earlier_copy:
                summary.append(NO_EARLIER_COPY)
            if change:
                detail = f"{label}\n{change}"
                if change_limit is not None:
                    if "\ndiff --git " in detail or "\nUntracked content:\n" in detail:
                        first_diff_room = 0
                    room = change_limit - first_diff_room
                    if room < len(label) + 32:
                        unread += 1
                        continue
                    detail = _bounded(detail, room)
                    change_limit -= len(detail) + 1
                changes.append(detail)
    if unread:
        changes.append(f"cut here: {unread} more file details")
    return listed, changes


def success_tail(output, cut, limit):
    """Keep the last saved characters, even when the last complete line is short."""
    output = redact.saved_output(output).rstrip("\n")
    if not output and not cut:
        return ""
    suffix = "\n" + OUTPUT_CUT if cut else ""
    room = limit - len(suffix)
    if len(output) > room:
        if room <= len(f"cut here: {len(output)} more characters\n"):
            return None
        output = _cut_line(output, room, tail=True)
    return output + suffix


def command_lines(index, cmd, output="", output_cut=False, *, on_cut=None, status=None):
    label = chat_evidence.command_label(cmd, on_cut=on_cut)
    if not label:
        return ""
    line = " · ".join([f"{index + 1}. {label}", status or chat_evidence.command_status(cmd),
                       *chat_evidence.command_marks(cmd)])
    output = safe(output).rstrip("\n")
    if output or output_cut:
        limit = OUTPUT_LIMIT - (len(OUTPUT_CUT) + 1 if output_cut else 0)
        excerpt = _bounded(output, limit, tail=True, max_lines=OUTPUT_LINES, on_cut=on_cut)
        if output_cut and on_cut:
            on_cut()
        parts = [line, "Saved failure output:", excerpt, OUTPUT_CUT if output_cut else ""]
        line = "\n".join(filter(None, parts))
    return line
