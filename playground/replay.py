"""Offline replay gate. Each probe imports the product inside its own disposable home."""
from contextlib import chdir, redirect_stdout
import difflib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "playground" / "cases"


def case_names():
    names = []
    for path in CASES.iterdir():
        if path.name.startswith((".", "__")):
            continue
        if path.is_symlink():
            raise ValueError(f"replay case cannot be a symlink: {path.name}")
        if path.is_dir():
            names.append(path.name)
    return sorted(names)


def lines(box, *commands, before_command=None):
    """Type scripted input through plain xframe and collect the text it displayed."""
    import linemode
    output = io.StringIO()
    inputs = iter((*commands, "/exit"))

    def read(prompt):
        command = next(inputs)
        if before_command:
            before_command(command, output.tell())
        return command

    with chdir(box.workspace), patch("builtins.input", side_effect=read), redirect_stdout(output):
        linemode.run(box.db)
    return output.getvalue()


def evidence(box, case):
    import history
    offsets = {}
    output = lines(box, "/codex", case["owner"], "/evidence", before_command=offsets.__setitem__)
    book = history.reply_evidence(box.db, 1)
    # Keep every displayed evidence row. Only the fingerprint of the disposable
    # folder varies, since it incorporates its absolute path and metadata.
    _, start, _ = output[:offsets["/evidence"]].partition("  " + book["text"] + "\n")
    tail = output[offsets["/evidence"]:offsets["/exit"]]
    evidence_lines = [re.sub(r"(folder snapshot )[0-9a-f]{64}$", r"\1$SNAPSHOT", s.strip())
                      for s in (start + tail).splitlines() if s.strip()]
    return {"visible": evidence_lines, "saved_line": book["text"],
            "files": [[f["path"], f["kind"]] for f in book["files"]],
            "checks": [[c["exit_code"], c["ended_before_change"]] for c in book["commands"]],
            "final_file": (box.workspace / "note.txt").read_text()}


def review_revision(box, case):
    import history
    import sessions
    lines(box, "/codex", case["owner"])
    writer = box.db.execute("SELECT * FROM turns WHERE id=1").fetchone()
    # As in a two-entry chat, the reviewer already has a seat but no turns.
    sessions.create_session(box.db, "claude", box.workspace, "Reviewer", conversation=writer["conversation"])
    output = lines(box, "/resume " + writer["native_id"], "/review show", "/review claude")
    source, = history.chat_reviews(box.db, writer["id"])
    reply = next(data["text"] for kind, data in history.turn_events(box.db, source["reviewer_turn"]) if kind == "text")
    revision = lines(box, "/resume " + writer["native_id"], case["revision"] + "\n" + reply)
    calls = box.turn_calls()
    turns = box.db.execute("SELECT * FROM turns ORDER BY id").fetchall()
    return {"review_prompt": calls[1]["argv"][-1], "preview_matches_delivery": calls[1]["argv"][-1] in output,
            "verdict": source["verdict"], "reviewer_turn": source["reviewer_turn"],
            "visible_verdict": [s.strip() for s in output.splitlines() if "reviewed by " in s],
            "revision_prompt": calls[2]["argv"][-1],
            "revision_reply": [d["text"] for k, d in history.turn_events(box.db, turns[2]["id"]) if k == "text"],
            "revision_displayed": any(d.get("text") in revision for k, d in history.turn_events(box.db, turns[2]["id"])
                                      if k == "text"),
            "same_writer_session": turns[0]["native_id"] == turns[2]["native_id"],
            "one_chat": len({t["conversation"] for t in turns}) == 1,
            "agents": [t["agent"] for t in turns], "file_after_revision": (box.workspace / "note.txt").read_text()}


def reopened(box, case):
    import scrollback
    first, second, continuation = case["requests"]
    lines(box, "/codex", first, second)
    session = box.db.execute("SELECT native_id FROM turns ORDER BY id").fetchone()[0]
    box.db.close()
    box.db = sqlite3.connect(box.db_path)
    box.db.row_factory = sqlite3.Row
    opened = lines(box, "/resume " + session, "/evidence earlier", continuation)
    archive = scrollback.render(box.db, [session], 0, False)
    return {"outcomes": [row[0] for row in box.db.execute("SELECT outcome FROM turns ORDER BY id")],
            "archive": [s.strip() for s in archive.splitlines() if s.strip() and not s.startswith(
                ("── ", "Back to these chats:"))],
            "reopened": [s.strip() for s in opened.splitlines() if "saved turns." in s],
            "one_session": box.db.execute("SELECT count(DISTINCT native_id) FROM turns").fetchone()[0] == 1}


def run_probe(name, case):
    """Runs only in the environment constructed by observe()."""
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / "tests"))
    from playground.offline import restrict_sockets
    restrict_sockets()
    from helpers import Sandbox
    with Sandbox(FAKE_DELAY="0") as box:
        stand_in = ROOT / "tests/fakes/replay-agent"
        if not stand_in.is_file() or not os.access(stand_in, os.X_OK):
            raise ValueError("missing executable replay stand-in")
        for agent in ("claude", "codex"):
            entry = box.bin / agent
            entry.unlink()
            entry.symlink_to(stand_in)
        (box.bin / "python3").symlink_to(sys.executable)
        if git := shutil.which("git", path=os.defpath):
            (box.bin / "git").symlink_to(git)
        os.environ["PATH"] = str(box.bin)
        stream_file = box.dir / "streams.json"
        stream_file.write_text(json.dumps(case["turns"]))
        cursor = box.dir / "position"
        cursor.write_text("0")
        os.environ.update(XFRAME_REPLAY_INPUT=str(stream_file), XFRAME_REPLAY_WORK=str(box.workspace))
        drivers = {"evidence": evidence, "review": review_revision, "reopen": reopened}
        driver = case.get("driver", name)
        if driver not in drivers:
            from playground.replay_features import CASES as features
            drivers.update(features)
        result = drivers[driver](box, case)
        if (box.dir / "stream-error").exists():
            raise RuntimeError((box.dir / "stream-error").read_text())
        if int(cursor.read_text()) != len(case["turns"]) or len(box.turn_calls()) != len(case["turns"]):
            raise ValueError("Replay did not deliver exactly the saved turns")
        return result


def observe(name, case):
    with tempfile.TemporaryDirectory(prefix="xframe-replay-") as temp:
        env = {"HOME": temp, "TMPDIR": temp, "PATH": "/usr/bin:/bin", "TERM": "xterm-256color",
               "PYTHONPATH": str(ROOT / "tests/isolated"), "PYTHONNOUSERSITE": "1", "LC_ALL": "C.UTF-8",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        proc = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--probe", name],
                              cwd=temp, env=env, input=json.dumps(case), capture_output=True,
                              text=True)
        if proc.returncode:
            raise RuntimeError(proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "probe failed")
        return json.loads(proc.stdout)


def formatted(value):
    return json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def difference(expected, actual):
    return list(difflib.unified_diff(expected, formatted(actual).splitlines(),
                                     fromfile="expected", tofile="replay", lineterm=""))


def mismatch(expected, actual, path="$"):
    """Keep the first differing value readable even for multiline prompts."""
    if type(actual) is type(expected):
        if isinstance(expected, dict):
            for key in sorted(expected.keys() | actual.keys()):
                at = f"{path}.{key}"
                if key not in actual:
                    return f"{at} is missing"
                if key not in expected:
                    return f"{at} is new"
                if actual[key] != expected[key]:
                    return mismatch(expected[key], actual[key], at)
        elif isinstance(expected, list):
            for i, (left, right) in enumerate(zip(expected, actual)):
                if left != right:
                    return mismatch(left, right, f"{path}[{i}]")
            return f"{path} has {len(actual)} rows, expected {len(expected)}"
    # For long prompt changes show the first differing words, even when the
    # common instruction prefix runs to hundreds of characters.
    left, right = expected, actual
    if isinstance(left, str) and isinstance(right, str):
        offset = max(0, len(os.path.commonprefix((left, right))) - 16)
        left, right = left[offset:offset + 64], right[offset:offset + 64]
    return f"{path} expected {json.dumps(left, ensure_ascii=False)[:88]}, got {json.dumps(right, ensure_ascii=False)[:88]}"


def status(label, message):
    from textsafe import clean
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM", "dumb") != "dumb":
        colour = {"pass": 32, "updated": 33, "fail": 31, "error": 31}[label]
        label = f"\x1b[{colour}m{label}\x1b[0m"
    print(label, clean(message))


def regress(update=None):
    try:
        names = case_names()
    except (OSError, ValueError) as exc:
        status("error", f"reading cases  {exc}")
        return 1
    if not names:
        status("error", "no replay cases found")
        return 1
    if update is not None and update not in names:
        print(f"Unknown replay case {update!r}. Choose from {', '.join(names)}.")
        return 1
    failed = False
    for name in ([update] if update else names):
        try:
            directory = CASES / name
            manifest = directory / "case.json"
            path = directory / "expected.json"
            if manifest.is_symlink() or path.is_symlink():
                raise ValueError("replay files must belong to the case")
            case = json.loads(manifest.read_text())
            expected = None if update and not path.exists() else json.loads(path.read_text())
            actual = observe(name, case)
            diff = difference(formatted(expected).splitlines() if expected is not None else [], actual)
            if diff and update:
                # Write by replacement so another gate never reads half an expectation.
                with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as handle:
                    handle.write(formatted(actual))
                    temporary = Path(handle.name)
                temporary.replace(path)
                status("updated", name + "\n" + "\n".join(diff))
            elif diff:
                failed = True
                status("fail", f"{name}  {mismatch(expected, actual)}")
            else:
                status("pass", name)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            failed = True
            status("error", f"{name}  {exc}")
    return int(failed)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--probe":
    print(json.dumps(run_probe(sys.argv[2], json.load(sys.stdin))))
