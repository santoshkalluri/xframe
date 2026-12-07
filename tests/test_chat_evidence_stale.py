"""Phase 3 timing, owner wording and scoped places, using generated evidence."""
import asyncio
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import chat_evidence
import history
import linemode
import redact
import reply_places
import scrollback
from agents.base import Tool
from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_chat_evidence import REPLY, book, large_folder, plain
from test_step16 import run, send
from ui.app import Outgoing
from workspace import Workspace

WRAPPED = "cd ~/proj/sub; CARGO_TARGET_DIR=../target timeout 1500 cargo test -j6 -p some-crate --test name"

WRAPPED_RUNS = (
    'cd ~/proj/sub; L=../logs/x_$(date -u +%H%M%S).log; time '
    '(FRAMES=direct CARGO_TARGET_DIR=../target timeout 1500 cargo test -j6 -p some-crate '
    '--test name 2>&1 | tee "$L")',
    'export CARGO_TARGET_DIR=/abs/target && nohup cargo test -p some-crate --test name > log 2>&1 &',
    WRAPPED,
    "frostkeep run -- bash -lc 'CARGO_TARGET_DIR=/abs/target cargo test -j6 -p some-crate'",
    'cd /abs/proj && TERM=xterm-256color /abs/.venv/bin/python -m unittest test_x',
    'cd /abs/proj/tests && PYTHONPATH=.. timeout 900 /abs/.venv/bin/python -m pytest -q test_x.py 2>&1 | tail -5',
    'for cfg in "a 1" "b 2"; do set -- $cfg; timeout 900 cargo test ... ; done',
    'pwd\n{ nice -n 5 env time nohup uv run poetry run ./node_modules/.bin/jest; }',
    '(pwd)\npytest -q',
    'cd a; pytest',
    'echo do && pytest',
)

UNCERTAIN_RUNS = (
    "ps -eo pid,etimes,cmd | rg 'cargo test -j6 -p some-crate|rustc --crate-name x'",
    'grep -rn "pytest" docs/ ; echo "run cargo test later"',
    'python3 tests/run_all.py', './run_tests.sh', 'make verify', 'make unit-spec',
    'echo text | pytest -q', 'echo text | (echo input; pytest -q)',
    'echo text |\n./run_tests.sh', '[[ "$kind" = quick || pytest = "$kind" ]]',
    '(( ready || pytest ))',
    "echo 'ready; pytest'", 'echo ready \\; pytest', 'echo ready # pytest',
    'echo "$(cargo test)"', 'echo $(echo x; pytest)',
    'cat <<EOF\npytest\nEOF', 'npm run test',
    'cd /abs/proj || sh -c \'python3.12 -m unittest\'',
    'if ready; then bash -lc "pytest -q" | tail -5; fi',
)

WORK_ORDERS = (
    'yeah do it and you know supervise it chek its end results properly and tell it the rules',
    'chek the pane and doit pls', 'go ahead and chek when its up',
    'proceeed with it and reveiw it after', 'just chek first and contiune with it',
    'check whats there then start it', 'finish it and chek the end result',
    'check that first then run it', 'test it and chek the output', 'check it and try again pls',
    'review the notes and work on it', 'chek the result and supervize it',
    'check it looks right and send it', 'check the branch then push it pls',
    'reveiw it and merge it if ok', 'chek the settings and set up the second one',
    'check what it needs and setup the rest', 'check that and configure it pls',
    'check the dir and clean it up', 'check where it goes and move it',
    'look at this and reanme it', 'chek the old one and replace it',
    'check that diff then apply it', 'review this and improve it plz',
    'check whats slow and speed up the whole thing', 'check the shed and hunt for more',
    'chek that list and get the logs', 'check then deploy it', 'chek the args and launch it',
    'check why it stopped and restart it', 'check the toggles and enable it',
    'check whats using it and disable it', 'review it and save pls',
    'check that and record the result', 'check and report to the other one',
    'look at it and tell it the rules', 'check its answer and ask it again',
)

PLAIN_QUESTIONS = (
    'what do you think of this? No edits.', 'check why it is not opening', 'can you chek why it went blank?',
    'could you reveiw the current diff?', 'can you look at the reply picker?',
    'is it oky to use this here? Read only.', 'can you inspect the warning?', 'could you verify that it ended?',
    'what do you think of the spacing? Do not change it.', 'would you look at why Esc does nothing? No changes.',
)

OWNER_MESSAGES = [
    ("Chek why the panel flashes on Esc pls", True),
    ("Reveiw the diff when you get a sec", True),
    ("Can you lok at the reply picker?", True),
    ("Aduit the adapter for me", True),
    ("Inspcet the tool rows for me", True),
    ("Verfy that both hooks are called", True),
    ("What do you thnik of this?", False),
    ("Is it oky to use the plain mode here?", False),
    ("Dont chnage anything here", True),
    ("Do nto chage any of the files", True),
    ("Don't touhc the config pls", True),
    ("Jsut look at why the tool exits", True),
    ("Read olny please", True),
    ("Tell me why it stops without chnaging files", True),
    ("No chnages please", True),
    ("Chek the current changes and dont fx them or add a patch", True),
    ("Chek the config then fiz the bad path", False),
    ("Reveiw this and chnage the wrong line", False),
    ("Lok at the picker and updat its hint", False),
    ("Audit the handler then implemnt the guard", False),
    ("Inspcet the menu and afd the row", False),
    ("Verfy the output and wirte the report", False),
    ("What do you thnik? Remvoe that line.", False),
    ("Is it oky? Delte the dead code if so", False),
    ("Just lok, then refacor the helper", False),
    ("Read olny for now but mkae it quiet", False),
    ("Without changing the help text, bulid the new screen", False),
    ("Dont chnage the menu, craete the new action", False),
    ("No changes to the script, just isntall it", False),
    ("Chek the diff and comimt it please", False),
    ("Dont fix that path, updat the docs", False),
    ("Whta happened in the last reply?", False),
]


def owner_reply(box, prompt, mode, *, attached=None):
    ws = Workspace(box.db, box.workspace)
    ws.set_agent("codex")
    message = f"{prompt} [fake:{mode}]"
    if attached:
        message = Outgoing(f"{message}\n\n{attached}", message, "Claude", {})
    output = io.StringIO()
    with redirect_stdout(output):
        asyncio.run(linemode.turn(ws, message))
    return ws, output.getvalue()


def observed_command(folder, command, code, *, start=20, end=22, edit=19, mtime=None, state="ok", removed=False):
    files = [{"path": "sample.py", "kind": "changed", "mtime_ns": (edit if mtime is None else mtime) * 10**9,
              "ctime_ns": edit * 10**9}]
    if removed:
        files.append({"path": "gone.py", "kind": "removed"})
    saved = {"method": "exact", "files": files, "source": {}, "notes": []}
    events = [
        ("tool_start", start, {"id": "shell", "summary": command}),
        ("tool_end", end, {"id": "shell", "exit_code": code, "state": state}),
    ]

    async def observe():
        observation = chat_evidence.FolderObservation(folder, ())
        observation.saw_tool(Tool("shell", command=command))
        await observation.save(Mock())

    with patch.object(chat_evidence, "_finish_safely", return_value=saved), \
            patch.object(history, "command_events", return_value=events):
        asyncio.run(observe())
    return saved


class StaleEvidence(unittest.TestCase):
    def test_line_reports_command_failure_without_claiming_test_failure_or_timing(self):
        with Sandbox() as box:
            saved = observed_command(box.workspace, "pytest > missing/output", 1, state="error")
        self.assertEqual(saved["text"], "xframe saw: 1 file changed · 1 command, 1 failed")

    def test_timing_mark_requires_a_foreground_runner_and_ctime(self):
        with Sandbox() as box:
            for command, expected in (
                ("pwd", (False, False)),
                ("pytest &", (True, False)),
                ("bash -c 'pytest &'", (True, False)),
                ("pytest 2>&1", (True, True)),
            ):
                with self.subTest(command=command):
                    saved = observed_command(box.workspace, command, 0, edit=23)
                    marks = dict(chat_evidence.details(saved))["Commands in this reply"][0][1]
                    self.assertEqual((" · names a test runner" in marks,
                                      " · ended before the last change xframe saw" in marks), expected)
            future_mtime = observed_command(box.workspace, "pytest", 0, edit=19, mtime=50)
            marks = dict(chat_evidence.details(future_mtime))["Commands in this reply"][0][1]
            self.assertIn(" · names a test runner", marks)
            self.assertNotIn(" · ended before the last change xframe saw", marks)

    def test_key_like_argument_values_are_masked_before_display_shortens(self):
        cli = ("cli --api-key mango --refreshTOKEN='r two' --db-secret '-x' --password 5 "
               "--passwd=a --auth-header \"Bearer short\" --keyboard us --author Alice "
               "--tokenizer-path model.json")
        command = "APP_KEY=x PRIVATE_TOKEN='two words' DB_PASSWORD=z " + cli
        masked = redact.command(command)
        for name, value in (("APP_KEY=", "x"), ("PRIVATE_TOKEN=", "'two words'"), ("DB_PASSWORD=", "z"),
                            ("--api-key ", "mango"), ("--refreshTOKEN=", "'r two'"), ("--db-secret ", "'-x'"),
                            ("--password ", "5"), ("--passwd=", "a"), ("--auth-header ", '"Bearer short"')):
            with self.subTest(name=name):
                self.assertNotIn(name + value, masked)
                # A quoted value after `name=` keeps its quotes around the mark (the quoted-assignment rule).
                mark = "'[redacted: secret]'" if name.endswith("=") and value.startswith("'") else "[redacted: secret]"
                self.assertIn(name + mark, masked)
        self.assertIn("--keyboard us --author Alice --tokenizer-path model.json", masked)
        self.assertEqual(redact.command(masked), masked)
        self.assertEqual(
            redact.command("""cli "--api-key=my fake key" '--secret' 'a b' --auth=$(echo "$(echo seed)")"""),
            """cli "--api-key=[redacted: secret]" '--secret' [redacted: secret] --auth=[redacted: secret]""")
        long = "echo " + "a" * 4050 + "; cli --api-key " + "b" * 300
        label = chat_evidence.command_label({"shell": long})
        self.assertIn("--api-key [redacted: secret]", label)

    def test_only_runner_command_ended_before_change_is_marked(self):
        with Sandbox() as box:
            _, output = plain(box, "bookstale")
            self.assertIn("xframe saw: 1 file changed · 2 commands\n", output)
            saved = book(box)
            self.assertEqual([(c["check"], c["ended_before_change"]) for c in saved["commands"]],
                             [(False, False), (True, True)])
            info = (box.workspace / "sample.py").stat()
            self.assertEqual((saved["files"][0]["mtime_ns"], saved["files"][0]["ctime_ns"]),
                             (info.st_mtime_ns, info.st_ctime_ns))

    def test_file_then_runner_has_no_order_mark(self):
        with Sandbox() as box:
            _, output = plain(box, "bookfresh")
            self.assertIn("xframe saw: 1 file changed · 1 command\n", output)
            self.assertFalse(book(box)["commands"][0]["ended_before_change"])

    def test_failed_last_runner_command_only_counts_as_a_failed_command(self):
        with Sandbox() as box:
            _, output = plain(box, "bookcheckfail")
            self.assertIn("xframe saw: 1 file changed · 2 commands, 1 failed\n", output)
            self.assertEqual([c["exit_code"] for c in book(box)["commands"]], [0, 7])

    def test_changed_files_without_check(self):
        with Sandbox() as box:
            _, output = plain(box, "booknocheck")
            self.assertIn("xframe saw: 1 file changed\n", output)

    def test_a_script_with_an_ordinary_name_gets_no_test_claim(self):
        with Sandbox() as box:
            saved = observed_command(box.workspace, "./verify", 0)
        self.assertEqual(saved["text"], "xframe saw: 1 file changed · 1 command")
        self.assertFalse(saved["commands"][0]["check"])

    def test_edit_during_test_command_has_no_timing_claim(self):
        with Sandbox() as box:
            saved = observed_command(box.workspace, "pytest; printf work > sample.py", 0, edit=21)
            same_second_start = observed_command(box.workspace, "pytest", 0, edit=20)
        for item in (saved, same_second_start):
            self.assertEqual(item["text"], "xframe saw: 1 file changed · 1 command")
            self.assertEqual((item["commands"][0]["check"], item["commands"][0]["ended_before_change"]),
                             (True, False))

    def test_shell_runner_recognition_is_unchanged(self):
        cases = (
            ("true || pytest", 0, False),
            ("false && pytest", 1, False),
            ("false &&\npytest", None, False),
            ("if false; then pytest; fi", 0, False),
            ("if true; then :; else pytest; fi", 0, False),
            ("if true; then :; elif pytest; then :; fi", 0, False),
            ("case x in y) pytest;; esac", 0, False),
            ("case x in y) echo no; pytest;; esac", 0, False),
            ("case x in (esac) echo no; pytest;; esac", 0, False),
            ("case x in c) :;; case) :;; esac; pytest", 0, True),
            ("if false; then echo no; pytest; fi", 0, False),
            ("if false; then pytest; fi; pytest", 0, True),
            ("cd work && pytest", 0, True),
            ("cd work; pytest", None, True),
            ("cd work\npytest", None, True),
            ("for name in one; do pytest; done", None, True),
        )
        with Sandbox() as box:
            for command, code, recognized in cases:
                with self.subTest(command=command):
                    saved = observed_command(box.workspace, command, code)
                    self.assertIs(saved["commands"][0]["check"], recognized)
                    expected = ", 1 failed" if code not in (0, None) else ""
                    self.assertEqual(saved["text"], "xframe saw: 1 file changed · 1 command" + expected)

    def test_shell_status_never_establishes_a_test_result(self):
        cases = (
            ("pytest; false", 1, "error", True),
            ("pytest | false", 1, "error", True),
            ("pytest & false", 1, "error", True),
            ("bash -c 'pytest; false'", 1, "error", True),
            ("pytest", None, "error", True),
            ("pytest", 0, "ok", False),
            ("pwd; pytest > log 2>&1", 1, "error", True),
            ("bash -c 'pwd; pytest' > log", 1, "error", True),
        )
        with Sandbox() as box:
            for command, code, state, failed in cases:
                with self.subTest(command=command, code=code):
                    saved = observed_command(box.workspace, command, code, state=state)
                    self.assertTrue(saved["commands"][0]["check"])
                    expected = ", 1 failed" if failed else ""
                    self.assertEqual(saved["text"], "xframe saw: 1 file changed · 1 command" + expected)

    def test_check_without_file_changes_has_no_test_words_on_line(self):
        with Sandbox() as box:
            _, output = plain(box, "bookcheckonly")
            self.assertIn("xframe saw: 1 command\n", output)
            saved = book(box)
            self.assertEqual(saved["files"], [])
            self.assertTrue(saved["commands"][0].get("check"))
            self.assertFalse(saved["commands"][0]["ended_before_change"])

    def test_same_second_has_no_timing_claim(self):
        with Sandbox() as box:
            _, output = plain(box, "booksame")
            self.assertIn("xframe saw: 1 file changed · 1 command\n", output)
            saved = book(box)
            row, = saved["files"]
            self.assertIn("mtime_ns", row)
            cmd, = saved["commands"]
            self.assertEqual(max(row["mtime_ns"], row["ctime_ns"]) // 10**9, int(cmd["end"]))
            self.assertTrue(cmd["check"])
            self.assertFalse(cmd["ended_before_change"])

    def test_removed_file_has_no_times_or_stale_mark(self):
        with Sandbox() as box:
            (box.workspace / "sample.py").touch()
            _, output = plain(box, "bookremoved")
            self.assertIn("xframe saw: 1 file changed · 2 commands\n", output)
            saved = book(box)
            row, = saved["files"]
            self.assertEqual(row["kind"], "removed")
            self.assertNotIn("mtime_ns", row)
            self.assertNotIn("ctime_ns", row)
            self.assertFalse(any(command["ended_before_change"] for command in saved["commands"]))

    def test_removed_file_keeps_timing_only_for_a_newer_existing_file(self):
        with Sandbox() as box:
            older = observed_command(box.workspace, "pytest", 0, removed=True)
            stale = observed_command(box.workspace, "pytest", 0, edit=23, removed=True)
        self.assertEqual(older["text"], "xframe saw: 2 files changed · 1 command")
        self.assertFalse(older["commands"][0]["ended_before_change"])
        self.assertEqual(stale["text"], older["text"])
        self.assertTrue(stale["commands"][0]["ended_before_change"])

    def test_scoped_wording_says_what_xframe_saw(self):
        with Sandbox() as box:
            large_folder(box.workspace)
            _, output = plain(box, "bookstale")
            self.assertEqual(book(box)["method"], reply_places.METHOD)
            self.assertIn("xframe saw: 1 file changed in here · 2 commands\n", output)
            self.assertTrue(book(box)["commands"][-1]["ended_before_change"])

    def test_evidence_marks_and_reopen(self):
        with Sandbox() as box:
            _, output = owner_reply(box, "Chek the folder, dont chnage it", "bookstale")
            line = "you asked for a check · 1 file changed · 2 commands"
            self.assertIn(line, output)
            turn = box.db.execute("SELECT id, native_id, conversation FROM turns").fetchone()
            with closing(sqlite3.connect(box.db_path)) as reopened:
                self.assertEqual(history.reply_evidence(reopened, turn["id"])["text"], line)
            self.assertIn(line, scrollback.render(box.db, [turn["native_id"]], 0, False))

            async def scenario(pilot, app):
                await app.resume_conversation(turn["conversation"])
                await until(pilot, lambda: line in plain_screen(app))
                await send(pilot, app, "/evidence")
                screen = plain_screen(app)
                self.assertIn("names a test runner · ended before the last change xframe saw", screen)
                self.assertRegex(screen, r"\d+\.\d{3} s · pwd")
                self.assertNotIn("Stale means", screen)

            run(box, scenario, size=(146, 36))

    def test_old_reader_opens_chat_with_stale_book(self):
        with Sandbox() as box:
            ws, _ = plain(box, "bookstale")
            old = box.dir / "old"
            old.mkdir()
            archive = subprocess.check_output(["git", "archive", "3f63a00"], cwd=ROOT)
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
items = render_turn(Glyphs(True), turn, logged)
assert any(kind == "chat_evidence" for kind, _ in logged)
assert all("xframe saw:" not in getattr(getattr(item, "text", None), "plain", "") for item in items)
print(render(db, [sys.argv[2]], 0, False))
db.close()
""", str(box.db_path), ws.session], cwd=old, capture_output=True, text=True)
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertIn(REPLY, child.stdout)
            self.assertNotIn("xframe saw:", child.stdout)
            self.assertTrue(book(box)["commands"][-1].get("ended_before_change"))

    def test_check_command_first_words_and_wrappers(self):
        runners = ("pytest", "python -m pytest", "python -m unittest", "unittest", "npm test",
                   "yarn test", "pnpm test", "cargo test", "go test", "make test", "make check",
                   "tox", "nox", "ctest", "mvn test", "gradle test", "jest", "vitest", "phpunit", "rspec")
        recognize = getattr(chat_evidence, "is_check", lambda _: None)
        for runner in runners:
            with self.subTest(runner=runner):
                self.assertIs(recognize(f"cd 'a project'; MODE='unit test' uv run poetry run timeout 2s {runner}"), True)
        self.assertIs(recognize("cd ~/; env CI=1 timeout .5s pytest"), True)
        self.assertIs(recognize('cd "$PROJECT"; pytest'), True)
        for command in ("echo pytest", "npm run test", "pytest-extra", "make checkstyle",
                        "timeout maybe pytest", "python -m pytest_like", "npm; test",
                        "timeout -k 1 pytest", "echo 'go test'"):
            with self.subTest(command=command):
                self.assertIs(recognize(command), False)

    def test_round_two_command_readings(self):
        read = getattr(chat_evidence, "_check_reading", chat_evidence.is_check)
        with Sandbox() as box:
            for command in WRAPPED_RUNS:
                with self.subTest(command=command):
                    saved = observed_command(box.workspace, command, 0)
                    self.assertTrue(saved["commands"][0]["check"])
        for command in UNCERTAIN_RUNS:
            with self.subTest(command=command):
                self.assertIsNone(read(command))
        self.assertIs(read("git status"), False)

    def test_round_two_wrapped_test_after_code_change(self):
        with Sandbox() as box:
            _, output = plain(box, "bookwrapped")
            self.assertIn("xframe saw: 1 file changed · 1 command\n", output)
            saved = book(box)
            self.assertEqual(saved["files"][0]["path"], "sample.py")
            cmd, = saved["commands"]
            self.assertEqual((cmd["command"], cmd["check"], cmd["ended_before_change"]), (WRAPPED, True, False))
            rows = dict(chat_evidence.details(saved))["Commands in this reply"]
            self.assertIn(" · names a test runner · ", rows[0][1])

    def test_round_two_reads_past_display_summary(self):
        with Sandbox() as box:
            _, output = plain(box, "bookmultiline")
            self.assertIn("xframe saw: 1 file changed · 1 command\n", output)
            cmd, = book(box)["commands"]
            self.assertTrue(cmd["check"])
            self.assertTrue(cmd["command"].endswith("…"))
            self.assertNotIn("\n", cmd["command"])

    def test_round_two_uncertain_command_has_no_test_words(self):
        with Sandbox() as box:
            _, output = plain(box, "bookuncertain")
            saved = book(box)
            cmd, = saved["commands"]
            self.assertEqual((cmd["check"], cmd["ended_before_change"]), (False, False))
            details = dict(chat_evidence.details(saved))
            self.assertNotIn(" · names a test runner · ", details["Commands in this reply"][0][1])
            self.assertNotIn(" · ended before the last change xframe saw · ", details["Commands in this reply"][0][1])
            self.assertIn("xframe saw: 1 file changed · 1 command\n", output)

    def test_round_two_notes_only_has_no_test_words(self):
        for mode, commands in (("booknotes", ""), ("booknotestest", " · 1 command")):
            with self.subTest(mode=mode), Sandbox() as box:
                _, output = plain(box, mode)
                saved = book(box)
                self.assertEqual(saved["files"][0]["path"], "note.txt")
                self.assertEqual([cmd["check"] for cmd in saved["commands"]], [True] if commands else [])
                self.assertIn(f"xframe saw: 1 file changed{commands}\n", output)


class OwnerCheck(unittest.TestCase):
    def test_every_clause_must_be_a_look_tell_or_explicit_no_change_request(self):
        for message in (
            "Please review the draft and polish the wording",
            "Look at the headings and correct any typos",
            "Check the fixture then patch the problem",
            "Review and amend the draft",
            "Please lock the branch",
            "Chuck the old config",
            "Check both checkboxes",
            "Read only; tidy the heading",
            "Check the file.\nSquash the commits",
            "Please verify the file, also prettify the table",
        ):
            with self.subTest(message=message):
                self.assertFalse(chat_evidence.look_only(message))
        for message in (
            "Please inspect the file, then tell me what changed",
            "Kindly read the report and summarize it",
            "No edits. Could you compare the files and let me know what differs?",
            "Check my patch, please",
        ):
            with self.subTest(message=message):
                self.assertTrue(chat_evidence.look_only(message))

    def test_owner_messages(self):
        classify = getattr(chat_evidence, "look_only", lambda _: None)
        for message, expected in OWNER_MESSAGES:
            with self.subTest(message=message):
                self.assertIs(classify(message), expected)

    def test_look_only_change_uses_owners_words_and_only_tells(self):
        with Sandbox() as box:
            prompt = "Chek what happened here"
            attached = "Implement a new handler."
            _, output = owner_reply(box, prompt, "booknocheck", attached=attached)
            self.assertIn("you asked for a check · 1 file changed\n", output)
            self.assertTrue(book(box)["look_only"])
            self.assertIn("changed for stale evidence", (box.workspace / "sample.py").read_text())
            self.assertNotIn("you asked for a check", str(box.turn_calls()))

    def test_look_only_without_changes_has_no_prefix(self):
        with Sandbox() as box:
            _, output = owner_reply(box, "Dont chnage anything, just look", "bookquiet")
            self.assertTrue(book(box).get("look_only"))
            self.assertNotIn("you asked for a check", output)

    def test_change_request_in_owners_words_has_no_prefix(self):
        with Sandbox() as box:
            _, output = owner_reply(box, "Chek and fx the path", "booknocheck", attached="Just look.")
            self.assertIn("xframe saw: 1 file changed\n", output)
            self.assertIs(book(box)["look_only"], False)

    def test_round_two_work_orders_and_plain_questions(self):
        for index, message in enumerate(WORK_ORDERS):
            question = PLAIN_QUESTIONS[index % len(PLAIN_QUESTIONS)]
            with self.subTest(message=message, question=question):
                self.assertEqual((chat_evidence.look_only(message), chat_evidence.look_only(question)),
                                 (False, True))

    def test_check_work_orders_and_nouns_have_no_prefix(self):
        orders = (
            "Check out branch blue", "Checkout branch blue and check the result",
            "Check off the box in the list", "Check in the pending patch",
            "Check the box next to the completed item", "Check all boxes",
            "Check the list and mark the item", "Check this and tick it",
            "Check the ticket and complete it", "Check it and set it as complete",
            "Check the release and sign off", "Check the request and approve it",
            "Check the issue and close the ticket", "Check what happened and open a ticket",
            "Check the result and file a report", "Check the form and submit it",
            "Mark the check as complete", "The check is failing", "This check is failing",
            "That check is failing", "Each check is failing", "A check is failing",
        )
        for message in orders:
            with self.subTest(message=message):
                self.assertFalse(chat_evidence.look_only(message))
        self.assertTrue(chat_evidence.look_only("Could you check if this looks right"))
        self.assertTrue(chat_evidence.look_only("Review the check in the script"))

    def test_only_explicit_no_change_clauses_allow_the_prefix(self):
        with Sandbox() as box:
            _, output = owner_reply(box, "Chek it but dont run or restart it", "booknocheck")
            self.assertFalse(book(box)["look_only"])
            self.assertNotIn("you asked for a check", output)
            (box.workspace / "sample.py").write_text("before the next reply")
            _, output = owner_reply(box, "Chek it but dont touch or modify it", "booknocheck")
            self.assertTrue(book(box)["look_only"])
            self.assertIn("you asked for a check", output)
            _, output = owner_reply(box, "Chek it but do not run it and restart the pane", "booknocheck")
            self.assertFalse(book(box)["look_only"])
            self.assertNotIn("you asked for a check", output)

    def test_round_two_embedded_reply_uses_only_owner_words(self):
        header = "[Reply from Other agent (generated-model):]"
        examples = (
            (f"Chek why the pane is blank\n\n{header}\nImplement the handler.", True),
            (f"{header}\nChek why it is blank.", False),
            (f"Here it is {header}\nChek why it is blank.", False),
        )
        for message, expected in examples:
            with self.subTest(message=message), Sandbox() as box:
                _, output = owner_reply(box, message, "booknocheck")
                self.assertEqual(book(box)["look_only"], expected)
                self.assertEqual("you asked for a check" in output, expected)


class LiteralPlaces(unittest.TestCase):
    def test_command_names_absolute_home_and_relative_files(self):
        with Sandbox() as box, patch.dict(os.environ, {"HOME": str(box.workspace)}):
            root = box.workspace
            large_folder(root)
            for name in ("absolute", "tilde", "relative", "start"):
                (root / name).mkdir()
            commands = [(f"printf work > {shlex.quote(str(root / 'absolute/a b.txt'))}", None),
                        ("printf work > ~/tilde/edit.txt", None),
                        ("printf work > ../relative/edit.txt", str(root / "start"))]
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps(commands)
            plain(box, "bookliteral")
            rows = {(row["project"], row["path"]) for row in book(box)["files"]}
            self.assertEqual(rows, {("absolute", "a b.txt"), ("tilde", "edit.txt"), ("relative", "edit.txt")})

    def test_nonexisting_expanded_and_outside_words_name_no_places(self):
        with Sandbox() as box:
            root = box.workspace
            (root / "known").mkdir()
            (root / "known" / "file.txt").touch()
            outside = box.dir / "outside"
            outside.mkdir()
            (outside / "file.txt").touch()
            (root / "escape").symlink_to(outside, target_is_directory=True)
            command = (f"printf '%s' missing/not-here.txt {outside / 'file.txt'} "
                       "../outside/file.txt escape/file.txt known/*.txt \"$DIR/file.txt\" known/file.txt")
            projects, paths = reply_places._tool_places(root, [((), None, command, "ok")],
                                                       time.monotonic() + 2, [])
            self.assertEqual(list(projects), [root / "known"])
            self.assertFalse(paths)
            excluded = command.rsplit(" ", 1)[0]
            projects, _ = reply_places._tool_places(root, [((), None, excluded, "ok")],
                                                   time.monotonic() + 2, [])
            self.assertFalse(projects)

    def test_project_limit_keeps_file_tools_first(self):
        with Sandbox() as box:
            root = box.workspace
            special = root / "file-tool"
            special.mkdir()
            file = special / "edit.txt"
            file.touch()
            tools = []
            for index in range(reply_places.PROJECT_LIMIT + 2):
                directory = root / f"command-{index}"
                directory.mkdir()
                tools.append(((), None, f"ls {directory.name}", "ok"))
            tools.append((((str(file), "changed"),), None, None, "ok"))
            saved = reply_places.look(root, set(), tools, 0, time.time_ns(), time.monotonic() + 2, "size")
            projects = [p["path"] for p in saved["projects"]]
            self.assertEqual(projects, ["file-tool", *(f"command-{n}" for n in
                                                     range(reply_places.PROJECT_LIMIT - 1)), "."])
            self.assertIn("project folder limit", " ".join(saved["notes"]))


if __name__ == "__main__":
    unittest.main()
