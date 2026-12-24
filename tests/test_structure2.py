"""Structure views through stand-in agent streams and a private map."""
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest

from helpers import alive, ROOT, Sandbox
from test_app import plain_screen, until
from test_chat_evidence import book, plain
from test_p6_structure import fake_map, fixture_head, line_view, source_repo
from test_step16 import run, send, settle, to

import linemode
from ui.app import COMMANDS

AFTER = "After the file's last change"
BEFORE = "Before the file's last change"
STEPS = "(by the order of the agent's steps)"
REPORTED = "(by times reported by the agent)"
CLOCK = "(by xframe's clock)"
WARNINGS = ("Leads from the code map may be incomplete or out of date.",
            "They give no proof that tests passed.")
STOPPED = "The newest turn was stopped; this is the reply before it."


def literal(commands):
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([[command, None] for command in commands])


def edit(number):
    return f"sed -i -E 's/return value [+] [0-9]+/return value + {number}/' core.py"


def wait_for(predicate, seconds=7):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(.02)
    raise AssertionError("the stand-in did not reach the expected step")


class Structure2(unittest.TestCase):
    def test_no_times_separate_edit_and_check_passing_and_failing(self):
        with Sandbox(FAKE_DELAY=".025") as box:
            source_repo(box.workspace)
            ws = None
            for number, fails in ((2, False), (3, True)):
                with self.subTest(fails=fails):
                    if fails:
                        (box.workspace / "test_sample.py").write_text(
                            "import unittest\nclass Test(unittest.TestCase):\n"
                            "    def test_fails(self): self.fail('generated failure')\n")
                    literal([edit(number), "sleep 1.2", f"{shlex.quote(sys.executable)} -B -m unittest test_sample"])
                    ws, _ = plain(box, "bookliteral", ws=ws)
                    command = book(box)["commands"][-1]
                    self.assertFalse(command.get("started_reported"))
                    self.assertEqual(command["exit_code"], int(fails))
                    self.assertIn(f"{AFTER} {STEPS}", line_view(ws, "/evidence structure"))

    def test_reported_times_and_xframes_clock(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureafter")
            self.assertTrue(book(box)["commands"][-1]["started_reported"])
            self.assertIn(f"{AFTER} {REPORTED}", line_view(ws, "/evidence structure"))
            ws, _ = plain(box, "structureclock", ws=ws)
            self.assertFalse(book(box)["commands"][-1].get("started_reported"))
            self.assertIn(f"{AFTER} {CLOCK}", line_view(ws, "/evidence structure"))

    def test_claude_bash_steps_have_order_without_reported_times(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            literal([edit(2), f"{shlex.quote(sys.executable)} -B -m unittest test_sample"])
            ws, _ = plain(box, "bookliteral", agent="claude")
            command = book(box)["commands"][-1]
            self.assertFalse(command.get("started_reported"))
            self.assertFalse(command.get("ended_reported"))
            self.assertIn(f"{AFTER} {STEPS}", line_view(ws, "/evidence structure"))

    def test_parallel_steps_have_no_step_order(self):
        with Sandbox(FAKE_DELAY=".025") as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureparallel")
            output = line_view(ws, "/evidence structure")
            self.assertIn("Timing could not be placed (steps overlapped)", output)
            self.assertNotIn(STEPS, output)

    def test_later_edit_wins_over_after_and_before_has_a_grade(self):
        with Sandbox(FAKE_DELAY=".05") as box:
            source_repo(box.workspace)
            check = f"{shlex.quote(sys.executable)} -m unittest test_sample"
            literal([check, edit(2)])
            ws, _ = plain(box, "bookliteral")
            self.assertIn(f"{BEFORE} {STEPS}", line_view(ws, "/evidence structure"))
            ws, _ = plain(box, "structureclock", ws=ws)
            (box.workspace / "core.py").write_text("def replacement():\n    pass\n")
            output = line_view(ws, "/evidence structure")
            self.assertIn(f"{BEFORE} {CLOCK}", output)
            self.assertNotIn(AFTER, output)

    def test_check_commands_and_print_only_commands(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            checks = ("git diff --check", "git diff --cached --check", "ruff check", "ruff format --check",
                      "flake8", "mypy", "pyright", "tsc --noEmit", "eslint .",
                      "cargo check", "cargo clippy", "cargo test", "go vet", "go test",
                      "npm test", "make test", "make check")
            prints = ("git diff", "echo git diff --check", "ruff --version", "ruff format",
                      "flake8 --help", "mypy -h", "eslint --print-config sample.js", "make -n test",
                      "go test -list .", "pytest --version")
            literal([edit(2), *checks, *prints])
            ws, _ = plain(box, "bookliteral")
            output = line_view(ws, "/evidence structure")
            timing = " ".join(line for line in output.splitlines() if " #" in line)
            for number, command in enumerate(checks, 2):
                with self.subTest(command=command):
                    self.assertIn(f"#{number} {command}", timing)
            for number, command in enumerate(prints, len(checks) + 2):
                with self.subTest(command=command):
                    self.assertNotIn(f"#{number} {command}", timing)

    def test_structure_numbering_skips_failed_and_stopped_replies(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            gate = box.dir / "gate"
            os.environ["FAKE_BOOK_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "First finished [fake:structurebefore]")
                await settle(pilot, app, 1)
                await send(pilot, app, "Last finished [fake:structureafter]")
                await settle(pilot, app, 2)
                await send(pilot, app, "Stopped [fake:bookexternal]")
                await until(pilot, lambda: gate.with_suffix(".ready").exists())
                await pilot.press("escape")
                await settle(pilot, app, 3)
                await send(pilot, app, "/evidence structure")
                await until(pilot, lambda: "Reply structure" in plain_screen(app))
                self.assertIn(STOPPED, plain_screen(app))
                self.assertIn(AFTER, plain_screen(app))
                await send(pilot, app, "Failed [fake:bookfail]")
                await settle(pilot, app, 4)
                selected = app.ws
                structure = line_view(selected, "/evidence structure earlier")
                self.assertIn("1  Last finished", structure)
                self.assertIn("2  First finished", structure)
                self.assertNotIn("[fake:bookfail]", structure)
                self.assertNotIn("[fake:bookexternal]", structure)
                evidence = line_view(selected, "/evidence earlier")
                self.assertIn("1  Failed [fake:bookfail] · failed", evidence)
                self.assertIn("2  Stopped [fake:bookexternal] · stopped", evidence)
                self.assertIn("3  Last finished", evidence)
                self.assertIn("4  First finished", evidence)
                self.assertIn(AFTER, line_view(selected, "/evidence structure"))
                self.assertIn(BEFORE, line_view(selected, "/evidence structure 2"))

            run(box, scenario)

    def test_small_files_show_new_changed_again_and_out_of_git(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            fixture_head(box.workspace)
            literal([edit(2), "printf 'def appeared():\\n    return 1\\n' > new_module.py"])
            ws, _ = plain(box, "bookliteral")
            first = line_view(ws, "/evidence structure")
            self.assertIn("The file was new in this reply.", first)
            self.assertIn("Function  appeared", first)
            (box.workspace / "core.py").write_text("def replacement():\n    pass\n")
            self.assertIn("The file changed again after this reply.", line_view(ws, "/evidence structure"))
            shutil.rmtree(box.workspace / ".git")
            self.assertIn("The file is not in a Git repository.", line_view(ws, "/evidence structure"))

    def test_map_errors_and_empty_results_are_distinct(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureafter")
            for mode in ("failure", "garbage"):
                with self.subTest(mode=mode):
                    fake_map(box, mode)
                    output = line_view(ws, "/evidence structure")
                    self.assertIn("the map lookup failed", output)
                    self.assertNotIn("the map gave no leads", output)
            engram = box.bin / "engram"
            engram.write_text(f"#!{sys.executable}\nprint('no symbol is named exactly')\n")
            self.assertIn("the map gave no leads", line_view(ws, "/evidence structure"))

    def test_view_ends_with_same_two_warnings_as_help(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureafter")
            output = line_view(ws, "/evidence structure")
            self.assertEqual(output.rstrip().splitlines()[-2:], ["  " + warning for warning in WARNINGS])
        for help_text in (linemode.HELP, next(row[1] for row in COMMANDS if row[0] == "/evidence structure"),
                          (ROOT / "docs/GUIDE.md").read_text()):
            for warning in WARNINGS:
                self.assertIn(warning, help_text)

    @unittest.skipUnless(sys.platform == "linux", "Linux parent-death signal")
    def test_killing_xframe_kills_map_and_next_view_only_removes_orphan(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            fake_map(box)
            plain(box, "structureafter")
            tmp = box.dir / "scratch"
            tmp.mkdir()
            os.environ["TMPDIR"] = str(tmp)
            log = box.dir / "map-pids"
            engram = box.bin / "engram"
            engram.write_text(f"#!{sys.executable}\nimport os, sys, time\n"
                              f"with open({str(log)!r}, 'a') as log:\n"
                              "    print(os.getpid(), sys.argv[2], file=log)\n"
                              "time.sleep(10)\n")
            script = ("import sqlite3,sys,reply_structure; db=sqlite3.connect(sys.argv[1]); db.row_factory=sqlite3.Row; "
                      "reply_structure.for_reply(db, 1, sys.argv[2])")
            command = [sys.executable, "-c", script, str(box.db_path), str(box.workspace)]
            children, maps = [], []
            unrelated = tmp / "xframe-structure-keep"
            unrelated.mkdir()

            def start_lookup():
                children.append(subprocess.Popen(command, cwd=ROOT))
                rows = wait_for(lambda: (lines if len(lines := log.read_text().splitlines()) >= len(children)
                                         else None) if log.exists() else None)
                pid, copy = rows[-1].split()
                maps.append(int(pid))
                return children[-1], Path(copy).parent

            try:
                owner, orphan = start_lookup()
                owner.kill()
                owner.wait()
                self.assertEqual(owner.returncode, -signal.SIGKILL)
                map_pid = maps[0]
                deadline = time.monotonic() + .5
                while alive(map_pid) and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertFalse(alive(map_pid))
                self.assertTrue(orphan.is_dir())
                _, live = start_lookup()
                self.assertFalse(orphan.exists())
                _, newer = start_lookup()
                self.assertTrue(live.is_dir())
                self.assertTrue(newer.is_dir())
                self.assertTrue(unrelated.is_dir())
            finally:
                for child in children:
                    if child.poll() is None:
                        child.terminate()
                    child.wait()
                for pid in maps:
                    if alive(pid):
                        os.kill(pid, signal.SIGKILL)

    def test_unchanged_rename_is_one_row(self):
        rename = 'from pathlib import Path; Path("core.py").rename("moved.py")'
        for command in ("mv core.py moved.py", f"{shlex.quote(sys.executable)} -c {shlex.quote(rename)}"):
            with self.subTest(command=command), Sandbox(FAKE_DELAY=".025") as box:
                source_repo(box.workspace)
                fixture_head(box.workspace)
                literal([command])
                ws, _ = plain(box, "bookliteral")
                output = line_view(ws, "/evidence structure")
                self.assertIn("core.py -> moved.py", output)
                self.assertEqual(output.count("core.py"), 1)
                self.assertNotIn("Function  adjust", output)

    def test_agent_file_move_is_one_row_without_git(self):
        with Sandbox(FAKE_DELAY=".025") as box:
            source_repo(box.workspace)
            shutil.rmtree(box.workspace / ".git")
            ws, _ = plain(box, "structurerename")
            output = line_view(ws, "/evidence structure")
            self.assertIn("core.py -> moved.py", output)
            self.assertEqual(output.count("core.py"), 1)

    def test_leads_after_eof_are_dropped_and_counted(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureafter")
            fake_map(box)
            engram = box.bin / "engram"
            engram.write_text(engram.read_text().replace("range(9)", "range(2)"))
            output = line_view(ws, "/evidence structure")
            self.assertIn("Caller  caller.py:3", output)
            self.assertNotIn("caller.py:20", output)
            self.assertNotIn("caller.py:21", output)
            self.assertIn("2 leads pointed past the end of the file: the map is out of date", output)


if __name__ == "__main__":
    unittest.main()
