"""The structure view uses scratch source, fake agents and a fake engram."""
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_chat_evidence import plain
from test_step16 import run, send, settle, to

import linemode

BEFORE = "Before the file's last change"
AFTER = "After the file's last change"
LEADS = "Leads from the code map may be incomplete or out of date."
TIMEOUT = "the map did not answer in time"
CHECK = " -m unittest test_sample"
BUILD = "engram build ."
SOURCE = "def adjust(value):\n    return value + 1\n"


def source_repo(folder):
    os.environ["P6_PYTHON"] = sys.executable
    subprocess.run(["git", "init", "-q", "."], cwd=folder, check=True)
    (folder / "core.py").write_text(SOURCE)
    (folder / "caller.py").write_text("from core import adjust\n\ndef invoke(value):\n    return adjust(value)\n")
    (folder / "decoy.py").write_text(
        "def adjust(value):\n    return value * 10\n\ndef misleading():\n    return adjust(2)\n")
    (folder / "test_sample.py").write_text(
        "import unittest\nfrom caller import invoke\n\n"
        "class Check(unittest.TestCase):\n"
        "    def test_value(self):\n        self.assertGreater(invoke(3), 3)\n")


FAKE_ENGRAM = """import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
with open(os.environ["P6_MAP_LOG"], "a") as log:
    print(Path.cwd(), *args, file=log)
assert args[:1] == ["--db"] and args[2:3] == ["impact"]
assert args[3:6] == ["--depth", "3", "--"]
with open(args[1], "ab") as copy:
    copy.write(b"proof that engram was given a separate copy")
mode = os.environ.get("P6_MAP_MODE", "normal")
subject = args[6]
if mode == "slow" and subject != "core.py::adjust":
    time.sleep(8)
if mode == "failure":
    print("should not leak")
    sys.exit(2)
if mode == "garbage":
    print("garbage (junk.py:87)")
    sys.exit()
if subject not in ("core.py::adjust", "core.py::extra"):
    print("no symbol is named exactly")
    sys.exit()
print(f"IMPACT of {subject} (function, core.py:1)")
print("depth 1 — 1 dependent(s):")
print("  caller.py::invoke  --calls-->  (caller.py:3)")
print("depth 2 — 1 dependent(s):")
print("  test_sample.py::Check.test_value  --calls-->  (test_sample.py:5)")
print("  outside.py::unrelated  --calls-->  (/outside.py:8)")
if mode == "normal":
    print("depth 1 — 9 dependent(s):")
    for n in range(9):
        print(f"  caller.py::another  --calls-->  (caller.py:{20 + n})")
"""


def fake_map(box, mode="normal", *, built=None):
    path = box.workspace / ".engram" / "engram.db"
    path.parent.mkdir(exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [
            ("root", str(box.workspace)), ("last_build", str(time.time() if built is None else built)),
        ])
    engram = box.bin / "engram"
    engram.write_text(f"#!{sys.executable}\n" + FAKE_ENGRAM)
    engram.chmod(0o755)
    os.environ["P6_MAP_LOG"] = str(box.dir / "map.log")
    os.environ["P6_MAP_MODE"] = mode
    return path


def line_view(ws, *commands):
    output = io.StringIO()
    with patch.object(linemode, "Workspace", return_value=ws), patch.object(linemode, "check_agents"), \
            patch("builtins.input", side_effect=[*commands, "/exit"]), redirect_stdout(output):
        linemode.run(ws.db)
    return output.getvalue()


class Structure(unittest.TestCase):
    def test_latest_and_earlier_are_local_in_both_interfaces(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structurebefore")
            ws, _ = plain(box, "structureafter", ws=ws)
            expected_turns = box.db.total_changes
            expected_calls = box.turn_calls()
            output = line_view(ws, "/evidence structure", "/evidence structure earlier", "/evidence structure 2")
            self.assertIn("Generated reply [fake:structurebefore]", output)
            self.assertIn(AFTER, output)
            self.assertIn(BEFORE, output)
            self.assertLess(output.index(AFTER), output.index(BEFORE))
            self.assertEqual(box.db.total_changes, expected_turns)
            self.assertEqual(box.turn_calls(), expected_calls)

        with Sandbox() as box:
            source_repo(box.workspace)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "first [fake:structurebefore]")
                await settle(pilot, app, 1)
                await send(pilot, app, "second [fake:structureafter]")
                await settle(pilot, app, 2)
                await to(pilot, app, "claude")
                await send(pilot, app, "another entry [fake:bookquiet]")
                await settle(pilot, app, 3)
                await to(pilot, app, "codex")
                expected_turns = box.db.total_changes
                expected_calls = box.turn_calls()
                await send(pilot, app, "/evidence structure")
                await until(pilot, lambda: AFTER in plain_screen(app))
                await send(pilot, app, "/evidence structure earlier")
                await until(pilot, lambda: app.chooser.is_open)
                await pilot.press("enter")
                await until(pilot, lambda: BEFORE in plain_screen(app))
                self.assertEqual(box.db.total_changes, expected_turns)
                self.assertEqual(box.turn_calls(), expected_calls)

            run(box, scenario)

    def test_saved_symbols_and_per_file_timing_without_a_map(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            os.environ["P6_SECOND_FILE"] = "1"
            ws, normal = plain(box, "structurebefore")
            self.assertNotIn("Reply structure", normal)
            (box.workspace / "core.py").write_text("def newer():\n    pass\n")
            output = line_view(ws, "/evidence structure")
            self.assertIn("core.py", output)
            self.assertIn("adjust", output)
            self.assertNotIn("newer", output)
            self.assertIn("decoy.py", output)
            self.assertIn("which part changed is not known", output)
            self.assertIn(CHECK, output)
            self.assertIn(BEFORE, output.split("core.py", 1)[1].split("decoy.py", 1)[0])
            self.assertIn(AFTER, output.split("decoy.py", 1)[1])

    def test_map_uses_qualified_names_and_limits_located_leads(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            fake_map(box)
            ws, _ = plain(box, "structureafter")
            output = line_view(ws, "/evidence structure")
            self.assertIn(LEADS, output)
            self.assertIn("caller.py:3", output)
            self.assertIn("test_sample.py:5", output)
            self.assertIn("Test", output)
            self.assertNotIn("decoy", output)
            self.assertNotIn("/outside.py", output)
            self.assertNotIn("caller.py:23", output)
            log = (box.dir / "map.log").read_text()
            self.assertIn(f"{box.workspace} --db ", log)
            self.assertIn(" impact --depth 3 -- core.py::adjust", log)

    def test_build_stamp_and_age_use_each_file(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structurebefore")
            fake_map(box, built=time.time() - 60)
            output = line_view(ws, "/evidence structure")
            self.assertIn("Map built", output)
            self.assertIn("the map is older than this file", output)
            fake_map(box)
            self.assertNotIn("the map is older than this file", line_view(ws, "/evidence structure"))
            later = (box.workspace / "core.py").stat().st_mtime + 120
            os.utime(box.workspace / "core.py", (later, later))
            self.assertIn("the map is older than this file", line_view(ws, "/evidence structure"))

    def test_missing_map_or_executable_keeps_local_facts(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            fake_map(box).unlink()
            ws, _ = plain(box, "structurebefore")
            output = line_view(ws, "/evidence structure")
            self.assertIn("No code map", output)
            self.assertIn(BUILD, output)
            self.assertIn(BEFORE, output)
            fake_map(box)
            (box.bin / "engram").unlink()
            output = line_view(ws, "/evidence structure")
            self.assertIn("engram is not on PATH", output)
            self.assertIn(BUILD, output)
            self.assertIn(BEFORE, output)

    def test_lookup_does_not_run_checks_or_change_the_map(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            db = fake_map(box)
            ws, _ = plain(box, "structurebefore")
            runs = box.dir / "check-runs"
            self.assertIn("caller.py:3", line_view(ws, "/evidence structure"))
            before = (runs.read_bytes(), db.read_bytes(), db.stat().st_mtime_ns, sorted(db.parent.iterdir()))
            for _ in range(2):
                self.assertIn("caller.py:3", line_view(ws, "/evidence structure"))
            after = (runs.read_bytes(), db.read_bytes(), db.stat().st_mtime_ns, sorted(db.parent.iterdir()))
            self.assertEqual(before, after)
            log = (box.dir / "map.log").read_text().splitlines()
            self.assertTrue(all(" impact " in line for line in log))

    def test_slow_map_keeps_partial_answers_without_blocking_the_screen(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            fake_map(box, "slow")
            os.environ["P6_EXTRA_SYMBOL"] = "1"

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Generated reply [fake:structurebefore]")
                await settle(pilot, app, 1)
                app.composer.set_value("/evidence structure")
                start = time.monotonic()
                await pilot.press("enter")
                await until(pilot, lambda: app.evidence_building, timeout=1)
                await pilot.press("z")
                self.assertEqual(app.composer.text, "z")
                self.assertTrue(app.evidence_building)
                await until(pilot, lambda: TIMEOUT in plain_screen(app), timeout=2)
                self.assertLess(time.monotonic() - start, 2.0)
                screen = plain_screen(app)
                self.assertIn("caller.py:3", screen)
                self.assertIn(BEFORE, screen)
                self.assertIn("extra", screen)
                self.assertRegex(screen, r"Class\s+Settings")

            run(box, scenario)

    def test_help_command_list_and_readme_describe_the_leads(self):
        from ui.app import COMMANDS
        self.assertIn("/evidence structure", linemode.HELP)
        self.assertIn("proof", linemode.HELP)
        self.assertTrue(any("/evidence structure" in " ".join(row) and "proof" in " ".join(row)
                            for row in COMMANDS))
        readme = (ROOT / "README.md").read_text()
        self.assertIn("/evidence structure", readme)
        self.assertIn("proof that tests passed", readme)

    def test_failed_and_garbage_map_output_give_no_leads(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureafter")
            for mode in ("failure", "garbage"):
                with self.subTest(mode=mode):
                    fake_map(box, mode)
                    output = line_view(ws, "/evidence structure")
                    self.assertIn("the map gave no leads", output)
                    self.assertIn(AFTER, output)
                    self.assertNotIn("junk.py", output)
                    self.assertNotIn("should not leak", output)


if __name__ == "__main__":
    unittest.main()
