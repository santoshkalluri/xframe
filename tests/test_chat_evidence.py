"""The ordinary chat's own observations, with generated folders and stand-ins."""
import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_evidence
import folder_snapshot
import history
import linemode
import scrollback
import reply_places
import reply_pack
from agents import base as events
from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_phase2 import one_task, run_try
from test_step16 import run, send, settle, to
from workspace import Workspace

LINE = "xframe saw: 3 files changed · 2 commands, 1 failed"
REPLY = "Finished the generated reply."


def fixture(box):
    (box.workspace / "removed.txt").write_text("remove me")


def plain(box, mode="book", agent="codex", ws=None):
    if ws is None:
        ws = Workspace(box.db, box.workspace)
        ws.set_agent(agent)
    output = io.StringIO()
    with redirect_stdout(output):
        asyncio.run(linemode.turn(ws, f"Generated reply [fake:{mode}]"))
    return ws, output.getvalue()


def book(box, turn=None):
    if turn is None:
        turn = box.db.execute("SELECT max(id) FROM turns").fetchone()[0]
    return next((data for kind, data in history.turn_events(box.db, turn)
                 if kind == "chat_evidence"), {})


def git(box, *args):
    return subprocess.check_output(["git", *args], cwd=box.workspace, text=True).strip()


class ChatEvidence(unittest.TestCase):
    def test_file_kinds_hashes_and_git_version(self):
        with Sandbox() as box:
            fixture(box)
            git(box, "init", "-q")
            git(box, "add", ".")
            git(box, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                "commit", "-qm", "Start")
            _, output = plain(box)
            self.assertIn(LINE, output)
            saved = book(box)
            self.assertEqual([(f["path"], f["kind"], f["hash"]) for f in saved["files"]], [
                ("added.txt", "new", hashlib.sha256(b"new").hexdigest()),
                ("note.txt", "changed", hashlib.sha256(b"changed").hexdigest()),
                ("removed.txt", "removed", None),
            ])
            self.assertEqual(saved["source"], {"commit": git(box, "rev-parse", "HEAD"), "dirty": True})

    def test_commands_codes_times_order_and_redaction(self):
        for agent, appserver, codes in (("codex", "on", [0, 7]), ("codex", "off", [0, 7]),
                                         ("claude", "on", [None, None])):
            with self.subTest(agent=agent, appserver=appserver), Sandbox(FAKE_CODEX_APPSERVER=appserver) as box:
                fixture(box)
                _, output = plain(box, agent=agent)
                self.assertIn(LINE, output)
                commands = book(box)["commands"]
                self.assertEqual([c["exit_code"] for c in commands], codes)
                self.assertIn("printf new", commands[0]["command"])
                self.assertIn("[redacted:", commands[1]["command"])
                self.assertNotIn("generated_book_secret", str(commands))
                self.assertLessEqual(commands[0]["start"], commands[0]["end"])
                self.assertLessEqual(commands[0]["end"], commands[1]["start"])
                self.assertLessEqual(commands[1]["start"], commands[1]["end"])

        with Sandbox() as box:
            _, output = plain(box, "normal")
            self.assertIn("xframe saw: 2 commands, 1 failed", output)
            self.assertEqual(book(box)["files"], [])

    def test_nothing_touched_has_a_book_and_no_line(self):
        with Sandbox() as box:
            _, output = plain(box, "bookquiet")
            self.assertTrue(book(box), "even a quiet reply records a source version")
            self.assertEqual(book(box)["files"], [])
            self.assertEqual(book(box)["commands"], [])
            self.assertNotIn("xframe saw:", output)

    def test_command_durations_require_a_measurement(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookquiet")
            log = history.TurnLog(box.db, ws.session, "codex")
            command = "ls -la .engram; git diff --check; python3 -m exprlang examples/demo.expr"
            log.event("tool_end", id="zero", name="Shell", shell=command,
                      exit_code=0, state="ok", duration=0)
            log.event("tool_end", id="positive", name="Shell", shell="generated reported duration",
                      exit_code=0, state="ok", duration=0.25)
            log.event("tool_start", id="measured", name="Bash", shell="generated measured duration")
            log.event("tool_end", id="measured", name="Bash", exit_code=0, state="ok")
            with box.db:
                box.db.execute("UPDATE turn_events SET stamp=20+seq/2.0 WHERE turn_id=?", (log.turn_id,))
            saved = dict(book(box, ws.turn_id), commands=chat_evidence.commands(box.db, log.turn_id, {}))
            rows = dict(chat_evidence.details(saved))["Commands in this reply"]
            self.assertEqual(rows, [("exit 0", command), ("exit 0", "0.250 s · generated reported duration"),
                                    ("exit 0", "0.500 s · generated measured duration")])

    def test_command_result_without_an_exit_code(self):
        with Sandbox() as box:
            ws, _ = plain(box, agent="claude", mode="bookquiet")
            log = history.TurnLog(box.db, ws.session, "claude")
            command = "ls -la && cat README.md && python3 --version"
            log.event("tool_end", id="ok", name="Bash", shell=command, state="ok", duration=0.686)
            log.event("tool_end", id="failed", name="Bash", shell="generated failed command", state="error")
            log.event("tool_start", id="unknown", name="Bash", shell="generated command without a result")
            saved = dict(book(box, ws.turn_id), commands=chat_evidence.commands(box.db, log.turn_id, {}))
            rows = dict(chat_evidence.details(saved))["Commands in this reply"]
            self.assertEqual([status for status, _ in rows], ["ok (no exit code reported)",
                                                              "failed (no exit code reported)",
                                                              "no exit code reported"])
            self.assertEqual(rows[0][1], "0.686 s · " + command)
            self.assertEqual(chat_evidence.summary(saved, []), "xframe saw: 3 commands, 1 failed")

    def test_quiet_reply_with_unreadable_folder_keeps_reason_in_evidence(self):
        with Sandbox() as box, patch.object(
                chat_evidence, "_look", return_value={"error": "xframe could not look at the folder"}):
            _, output = plain(box, "bookquiet")
            saved = book(box)
        self.assertNotIn("xframe saw:", output)
        self.assertEqual(saved["text"], "")
        self.assertIn("xframe could not look at the folder. Changed files were not compared.",
                      dict(chat_evidence.details(saved)))

    def test_saved_reply_drops_the_retired_no_test_suffix(self):
        with Sandbox() as box:
            ws, _ = plain(box, "booknocheck")
            turn = box.db.execute("SELECT id FROM turns").fetchone()[0]
            old_line = "xframe saw: 1 file changed · no test run seen"
            box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.text', ?) "
                           "WHERE turn_id=? AND kind='chat_evidence'", (old_line, turn))
            line = "xframe saw: 1 file changed"
            self.assertEqual(history.reply_evidence(box.db, turn)["text"], line)
            self.assertEqual(book(box)["text"], line)
            self.assertIn(line + "\n", scrollback.render(box.db, [ws.session], 0, False))

    def test_saved_reply_drops_all_retired_test_parts(self):
        with Sandbox() as box:
            ws, _ = plain(box, "booknocheck")
            turn = box.db.execute("SELECT id FROM turns").fetchone()[0]
            line = "you asked for a check · 1 file changed in sub/ · 1 command, 1 failed"
            for suffix in ("", " xframe saw"):
                for timing in ("tests last ran before the last change", "tests ran after the last change"):
                    old = line + " · last test run failed · " + timing + suffix
                    box.db.execute("UPDATE turn_events SET payload=json_set(payload, '$.text', ?) "
                                   "WHERE turn_id=? AND kind='chat_evidence'", (old, turn))
                    self.assertEqual(history.reply_evidence(box.db, turn)["text"], line)
                    self.assertIn(line + "\n", scrollback.render(box.db, [ws.session], 0, False))

    def test_plain_evidence_earlier_lists_the_latest_five_numbered_replies(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            output = io.StringIO()
            with redirect_stdout(output):
                for number in range(1, 7):
                    asyncio.run(linemode.turn(ws, f"Generated reply {number} [fake:bookquiet]"))
            output = io.StringIO()
            with patch.object(linemode, "Workspace", return_value=ws), \
                    patch.object(linemode, "check_agents"), redirect_stdout(output), \
                    patch("builtins.input", side_effect=["/evidence earlier", "/evidence 2", "/exit"]):
                linemode.run(box.db)
        lines = output.getvalue().splitlines()
        usage = lines.index("  Use /evidence or /evidence N (1 = last reply).")
        self.assertEqual(lines[usage + 1:usage + 6], [
            f"  {number}  Generated reply {7 - number} [fake:bookquiet]" for number in range(1, 6)
        ])
        self.assertEqual(lines[usage + 6], "  No file changes or commands observed.")

    def test_interrupted_reply_keeps_observations(self):
        with Sandbox() as box:
            fixture(box)
            gate = box.dir / "gate"
            os.environ["FAKE_BOOK_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Run generated commands [fake:bookwait]")
                await until(pilot, lambda: gate.with_suffix(".ready").exists())
                await pilot.press("escape")
                await settle(pilot, app, 1)
                self.assertIn("xframe saw: 3 files changed · 3 commands, 1 failed", plain_screen(app))

            run(box, scenario)
            self.assertEqual(box.db.execute("SELECT outcome FROM turns").fetchone()[0], "interrupted")
            commands = book(box)["commands"]
            self.assertEqual([c["exit_code"] for c in commands], [0, 7, None])
            self.assertIsNone(commands[-1]["end"])
            self.assertIsNotNone(commands[-1]["start"])

    def test_failed_reply_keeps_observations(self):
        with Sandbox() as box:
            fixture(box)
            _, output = plain(box, "bookfail")
            self.assertIn(LINE, output)
            self.assertEqual(box.db.execute("SELECT outcome FROM turns").fetchone()[0], "failed")

    def test_another_process_changes_the_folder_during_the_reply(self):
        with Sandbox() as box:
            gate = box.dir / "gate"
            os.environ["FAKE_BOOK_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Wait here [fake:bookexternal]")
                await until(pilot, lambda: gate.with_suffix(".ready").exists())
                subprocess.run([sys.executable, "-c", "from pathlib import Path; Path('outside.txt').touch()"],
                               cwd=box.workspace, check=True)
                gate.touch()
                await settle(pilot, app, 1)
                self.assertIn("xframe saw: 1 file changed", plain_screen(app))
                await send(pilot, app, "/evidence")
                await until(pilot, lambda: "Files changed during this reply" in plain_screen(app), timeout=3)

            run(box, scenario)
            self.assertEqual([f["path"] for f in book(box)["files"]], ["outside.txt"])

    def test_large_folder_says_it_could_not_compare(self):
        with Sandbox() as box:
            for i in range(5000):
                (box.workspace / str(i)).touch()
            _, output = plain(box, "bookquiet")
            self.assertNotIn("xframe saw:", output)
            self.assertEqual(book(box)["method"], "where-the-reply-worked")
            self.assertIn("too large", " ".join(book(box)["notes"]))
            self.assertEqual(book(box)["files"], [])

    def test_plain_folder_records_snapshot_hash_and_reply_identity(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookquiet")
            self.assertRegex(book(box).get("source", {}).get("snapshot", ""), r"^[a-f0-9]{64}$")
            turn = box.db.execute("SELECT * FROM turns").fetchone()
            self.assertEqual(turn["native_id"], ws.session)
            self.assertEqual(turn["agent"], "codex")
            self.assertTrue(turn["conversation"] and turn["model"])
            stamp, = box.db.execute("SELECT stamp FROM turn_events WHERE kind='chat_evidence'").fetchone()
            self.assertGreaterEqual(stamp, turn["started"])

    def test_reopened_chat_line_copy_and_plain_view(self):
        with Sandbox() as box:
            fixture(box)
            ws, _ = plain(box)
            turn = box.db.execute("SELECT conversation FROM turns").fetchone()
            self.assertIn(LINE, scrollback.render(box.db, [ws.session], 0, False))

            async def scenario(pilot, app):
                from textual.selection import Selection
                from textual.widgets import Static
                from ui.items import Line

                await app.resume_conversation(turn["conversation"])
                await until(pilot, lambda: LINE in plain_screen(app))
                self.assertLess(plain_screen(app).index(REPLY), plain_screen(app).index(LINE))
                saved_line = LINE
                widget = next(line for line in app.query(Line) if line.text.plain == saved_line)
                app.screen.selections = {widget.query_one(".main", Static): Selection(None, None)}
                self.assertEqual(app.selected_text().strip(), saved_line)

            run(box, scenario)

    def test_old_reader_opens_the_chat_and_skips_the_book(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            ws, _ = plain(box, "bookplaces")
            self.assertEqual(book(box).get("method"), "where-the-reply-worked")
            old = box.dir / "old"
            old.mkdir()
            archive = subprocess.check_output(["git", "archive", "8f3e32e"], cwd=ROOT)
            subprocess.run(["tar", "-xf", "-"], input=archive, cwd=old, check=True)
            child = subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from cli import open_workspace_db
from history import load
from scrollback import render
from ui.app import render_turn
from ui.theme import Glyphs

db, error = open_workspace_db(Path(sys.argv[1]))
assert db is not None, error
(turn, logged), = load(db, sys.argv[2])[0]
assert any(kind == "chat_evidence" for kind, data in logged)
items = render_turn(Glyphs(True), turn, logged)
assert all("xframe saw:" not in getattr(getattr(item, "text", None), "plain", "") for item in items)
print(render(db, [sys.argv[2]], 0, False))
db.close()
""", str(box.db_path), ws.session], cwd=old, capture_output=True, text=True)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertIn(REPLY, child.stdout)
            self.assertNotIn("xframe saw:", child.stdout)

    def test_evidence_contents_order_and_earlier_reply_picker(self):
        with Sandbox() as box:
            fixture(box)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "First generated turn [fake:book]")
                await settle(pilot, app, 1)
                await send(pilot, app, "Second generated turn [fake:bookquiet]")
                await settle(pilot, app, 2)
                await send(pilot, app, "/evidence")
                self.assertIn("Source version", plain_screen(app))
                self.assertIn("No file changes or commands observed.", plain_screen(app))
                await send(pilot, app, "/evidence earlier")
                self.assertIn("First generated turn", plain_screen(app))
                await pilot.press("enter")
                await until(pilot, lambda: "Files changed during this reply" in plain_screen(app))
                screen = plain_screen(app)
                entries = ("added.txt", "note.txt", "removed.txt", "exit 0", "exit 7", "Source version")
                self.assertEqual([screen.index(item) for item in entries],
                                 sorted(screen.index(item) for item in entries))

            run(box, scenario, size=(146, 40))

    def test_team_try_keeps_its_own_evidence_only(self):
        with Sandbox(FAKE_JOB_SCRIPT=json.dumps({"write a summary": {"mode": "book"}})) as box:
            fixture(box)
            store, _, task = one_task(box, agent="codex")
            tried, _ = run_try(store, task)
            rows = store.evidence(tried.attempt_id)
            self.assertEqual([r["location"] for r in rows if r["kind"] == "file"],
                             ["added.txt", "note.txt", "removed.txt"])
            self.assertEqual([r["source"] for r in rows if r["kind"] == "file"], ["xframe_saw"] * 3)
            self.assertFalse(book(box))
            plain(box, "bookquiet")
            self.assertTrue(book(box), "ordinary chats still record their own evidence")


def repo(path, *tracked):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "add", "--", *tracked], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-qm", "Start"], cwd=path, check=True)


def large_folder(root, count=5010):
    (root / "top.txt").write_text("top before")
    repo(root, "top.txt")
    ballast = root / "ballast"
    for index in range(count):
        if index % 1000 == 0:
            batch = ballast / str(index // 1000)
            batch.mkdir(parents=True)
        (batch / str(index)).touch()


def places(root):
    for name, names in (("xframe", ("edit.txt", "remove.txt", "old.txt", ".gitignore", "old folder/gone.txt")),
                        ("council", ("shell.txt",)), ("untouched", ("other.txt",))):
        project = root / name
        project.mkdir()
        for file in names:
            (project / file).parent.mkdir(exist_ok=True)
            (project / file).write_text(".venv/\n" if file == ".gitignore" else "before")
        repo(project, *names)
    (root / "xframe" / ".venv").mkdir()
    (root / "xframe" / "old.txt").write_text("changed before sending")
    (root / "xframe" / "old folder" / "gone.txt").unlink()
    (root / "plain project").mkdir()


class WhereTheReplyWorked(unittest.TestCase):
    def test_git_look_leaves_the_shared_split_index_timestamp_alone(self):
        with Sandbox() as box:
            root = box.workspace
            repo(root, "note.txt")
            git(box, "update-index", "--split-index")
            shared, = (root / ".git").glob("sharedindex.*")
            os.utime(shared, ns=(10**9, 10**9))
            _, output = plain(box, "bookquiet")
            self.assertNotIn("xframe saw:", output)
            self.assertEqual(shared.stat().st_mtime_ns, 10**9)
            self.assertIn("xframe did not read a possible split Git index.", book(box)["notes"])

    def test_git_looks_never_run_configured_programs_or_refresh_index(self):
        with Sandbox() as box:
            root = box.workspace
            (root / ".gitattributes").write_text("note.txt filter=fixture diff=fixture\n")
            repo(root, "note.txt", ".gitattributes")
            (root / ".git/info/exclude").write_text("ignored/\n")
            (root / "ignored").mkdir()
            (root / "ignored/file").touch()
            marker = box.dir / "programs-ran"
            helper = box.dir / "helper"
            helper.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$1\" >> '{marker}'\ncat\n")
            helper.chmod(0o755)
            for option, command in (
                ("filter.fixture.clean", f"{helper} clean"),
                ("filter.fixture.smudge", f"{helper} smudge"),
                ("diff.external", f"{helper} external"),
                ("diff.fixture.command", f"{helper} driver"),
                ("diff.fixture.textconv", f"{helper} textconv"),
                ("core.fsmonitor", str(helper)),
            ):
                git(box, "config", option, command)
            index = root / ".git/index"
            saved_index = (index.read_bytes(), index.stat().st_mtime_ns)
            started = time.time_ns()
            (root / "note.txt").write_text("changed bytes\n")
            _, output = plain(box, "bookquiet")
            self.assertNotIn("xframe saw:", output)
            scoped = reply_places.look(root, set(), (), started, time.time_ns(),
                                       time.monotonic() + 2, "size")
            self.assertEqual([row["path"] for row in scoped["files"]], ["note.txt"])
            coarse = folder_snapshot.snapshot(root, file_limit=2)
            self.assertEqual(coarse["kind"], "git")
            self.assertIn("note.txt", coarse["files"])
            row, = scoped["files"]
            _, changes = reply_pack.file_lines([(root, row, {"exact_paths": True})])
            self.assertIn("+changed bytes", changes[0])
            with self.subTest("Git started a configured program"):
                self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")
            with self.subTest("Git wrote the index"):
                self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), saved_index)

    def test_scoped_deletions_require_a_file_tool_report(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            project = box.workspace / "xframe"
            old = project / "already-gone.py"
            old.touch()
            repo(project, old.name)
            old.unlink()
            _, output = plain(box, "bookplaces")
            saved = book(box)
        self.assertIn("6 files changed in", output)
        removed, = [row for row in saved["files"] if row["kind"] == "removed"]
        self.assertEqual(removed["path"], "remove.txt")
        self.assertNotIn("ctime_ns", removed)
        self.assertNotIn("mtime_ns", removed)
        self.assertIn("when a file tool names them or when xframe checks a folder without using Git's ignore rules.",
                      saved["notes"][0])

    def test_stream_paths_projects_hashes_and_reopen(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            gate = box.dir / "gate"
            os.environ["FAKE_BOOK_GATE"] = str(gate)
            line = ("xframe saw: 6 files changed in xframe/, council/, plain project/, here"
                    " · 3 commands")

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Work in generated projects [fake:bookplaces]")
                await until(pilot, lambda: gate.with_suffix(".ready").exists())
                (box.workspace / "untouched" / "other.txt").write_text("external change during reply")
                gate.touch()
                await settle(pilot, app, 1)
                self.assertIn(line, plain_screen(app))
                await send(pilot, app, "/evidence")
                screen = plain_screen(app)
                for text in ("xframe/", "council/", "plain project/", "top level",
                             "only where this reply", "A change elsewhere"):
                    self.assertIn(text, screen)
                self.assertNotIn("other.txt", screen)
                self.assertNotIn("old.txt", screen)

            run(box, scenario, size=(146, 44))
            saved = book(box)
            turn = box.db.execute("SELECT * FROM turns").fetchone()
            self.assertEqual(saved["method"], "where-the-reply-worked")
            self.assertEqual({(f["project"], f["path"], f["kind"]): f["hash"] for f in saved["files"]}, {
                ("xframe", "edit.txt", "written"): hashlib.sha256(b"file tool").hexdigest(),
                ("xframe", ".venv/keep.txt", "written"): hashlib.sha256(b"ignored file").hexdigest(),
                ("xframe", "remove.txt", "removed"): None,
                ("council", "shell.txt", "written"): hashlib.sha256(b"shell").hexdigest(),
                ("plain project", "literal.txt", "written"): hashlib.sha256(b"cd").hexdigest(),
                (".", "top.txt", "written"): hashlib.sha256(b"top").hexdigest(),
            })
            self.assertIsNone(saved["projects"][0]["source"]["dirty"])
            self.assertTrue(saved["projects"][0]["source"]["commit"])
            self.assertEqual(saved["commands"][0]["cwd"], str(box.workspace / "council"))
            self.assertIn(line, scrollback.render(box.db, [turn["native_id"]], 0, False))

            async def reopen(pilot, app):
                await app.resume_conversation(turn["conversation"])
                await until(pilot, lambda: line in plain_screen(app))

            run(box, reopen)

    def test_claude_and_codex_exec_keep_complete_tool_paths(self):
        for agent, appserver in (("claude", "on"), ("codex", "off")):
            with self.subTest(agent=agent), Sandbox(FAKE_CODEX_APPSERVER=appserver) as box:
                large_folder(box.workspace)
                places(box.workspace)
                _, output = plain(box, "bookplaces", agent=agent)
                files = 5 if agent == "claude" else 6
                self.assertIn(f"{files} files changed in", output)
                turn = box.db.execute("SELECT max(id) FROM turns").fetchone()[0]
                tool = next(data for kind, data in history.turn_events(box.db, turn)
                            if kind == "tool_start" and data["name"] == "Edit" and data["summary"])
                self.assertEqual(tool.get("paths"), [{"path": str(box.workspace / "xframe" / "edit.txt"),
                                                      "kind": "changed"}])

    def test_claude_keeps_and_redacts_full_paths_for_all_file_tools(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            plain(box, "booktoolpaths", agent="claude")
            turn = box.db.execute("SELECT max(id) FROM turns").fetchone()[0]
            tools = {data["name"]: data.get("paths", []) for kind, data in history.turn_events(box.db, turn)
                     if kind == "tool_start" and data["summary"]}
            directory = box.workspace / "xframe" / ("a" * 200) / ("b" * 200)
            for name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                self.assertEqual(tools[name], [{"path": str(directory / (name + "-API_KEY=[redacted: secret]")),
                                                "kind": "written" if name == "Write" else "changed"}])
            self.assertNotIn("generated_book_path_secret", str(book(box)))

    def test_commands_only_when_no_working_place_is_reported(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            _, output = plain(box, "bookcommand")
            self.assertIn("xframe saw: 1 command, 1 failed", output)
            self.assertNotIn("too large", output)
            saved = book(box)
            self.assertEqual(saved["files"], [])
            self.assertIn("too large to see what the commands changed", " ".join(saved["notes"]))

    def test_project_and_file_bounds(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            for n in range(8):
                project = box.workspace / f"project-{n}"
                project.mkdir()
            for n in range(5001):
                (box.workspace / "project-0" / str(n)).touch()
            plain(box, "bookbounds")
            saved = book(box)
            notes = " ".join(saved["notes"])
            self.assertIn("project folder limit", notes)
            self.assertIn("5,000-entry limit", notes)
            self.assertLess(len(saved["projects"]), 8)

    def test_walk_timeout_uses_smaller_look_with_end_deadline(self):
        with Sandbox() as box:
            def slow_walk(*args, **kwargs):
                return {"error": "xframe could not look at the folder in time"}

            git_result = folder_snapshot.git_result

            def slow_git(*args, **kwargs):
                if "--others" in args:
                    raise folder_snapshot.FolderLook("generated timeout")
                return git_result(*args, **kwargs)

            large_folder(box.workspace)
            places(box.workspace)
            with patch.object(folder_snapshot, "snapshot", side_effect=slow_walk), \
                    patch.object(folder_snapshot, "git_result", side_effect=slow_git):
                _, output = plain(box, "bookplaces")
            self.assertIn("xframe saw:", output)
            saved = book(box)
            self.assertIn("whole-folder look ran out of time", " ".join(saved["notes"]))
            self.assertIn("ran out of time", " ".join(saved["notes"]))
            self.assertIn(".venv/keep.txt", [f["path"] for f in saved["files"]])

    def test_lookup_that_outlasts_reply_end_keeps_commands(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            ws.observe_replies = True

            def stalled(*args):
                time.sleep(.5)
                return {}

            async def measure():
                async for event in ws.send("Generated command [fake:bookcommand]"):
                    if isinstance(event, events.Exit):
                        ended = time.monotonic()
                return ended

            with patch.object(chat_evidence, "_finish_safely", side_effect=stalled):
                ended = asyncio.run(measure())
                self.assertLess(time.monotonic() - ended, .35)
            saved = book(box)
            self.assertEqual(saved["text"], "xframe saw: 1 command, 1 failed · files not checked")
            self.assertIn("ran out of time", " ".join(saved["notes"]))

    def test_commit_during_reply_in_project_source(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            places(box.workspace)
            plain(box, "bookcommit")
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=box.workspace / "council",
                                           text=True).strip()
            saved = book(box)
            council = next((p["source"] for p in saved.get("projects", []) if p["path"] == "council"), {})
            self.assertEqual(council, {"commit": head, "dirty": None, "commits": [head]})
            self.assertIn("xframe did not check unstaged tracked content for Git dirtiness in council/.",
                          saved["notes"])

    def test_home_skip_is_only_in_evidence(self):
        with Sandbox() as box, patch.dict(os.environ, {"HOME": str(box.workspace)}):
            fixture(box)
            _, output = plain(box)
            self.assertIn(LINE, output)
            self.assertNotIn("hidden home entries skipped", output)
            self.assertIn(chat_evidence.HOME_NOTE, book(box)["notes"])

    def test_ignored_heavy_directory_stays_exact(self):
        with Sandbox() as box:
            root = box.workspace
            fixture(box)
            (root / ".gitignore").write_text(".venv/\n")
            repo(root, "note.txt", "removed.txt", ".gitignore")
            (root / ".venv").mkdir()
            for n in range(5100):
                (root / ".venv" / str(n)).touch()
            _, output = plain(box)
            self.assertIn(LINE, output)
            self.assertEqual(book(box)["method"], "exact")
            self.assertIn(".venv/", " ".join(book(box)["notes"]))
