"""The structure view uses scratch source, fake agents and a fake engram."""
import io
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from unittest.mock import patch

from helpers import ROOT, Sandbox
from test_app import plain_screen, until
from test_chat_evidence import book, plain
from test_step16 import run, send, settle, to

import linemode
import folder_snapshot
import reply_places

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


def fake_map(box, mode="normal", *, built=None, folder=None):
    folder = folder or box.workspace
    path = folder / ".engram" / "engram.db"
    path.parent.mkdir(exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        db.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?)", [
            ("root", str(folder)), ("last_build", str(time.time() if built is None else built)),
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


GIT_LABEL = "changed since the last commit before this reply (can include earlier uncommitted changes)"
COPY_LIMIT = 64_000_000


def fixture_head(folder, *, date="@1000000000 +0000"):
    def git(*args, env=None):
        return subprocess.check_output(["git", *args], cwd=folder, env=env).strip()

    git("add", ".")
    tree = git("write-tree").decode()
    env = dict(os.environ, GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
               GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.test",
               GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    parent = [] if (folder / ".git/HEAD").read_text().startswith("ref:") else ["-p", "HEAD"]
    oid = git("commit-tree", tree, *parent, "-m", "Generated source", env=env)
    (folder / ".git/HEAD").write_bytes(oid + b"\n")


def owner_tree(box, *, projects=("projects/nested",), with_head=True, lines=6000):
    """Make the chat exceed the walk limit without making the Git project large."""
    filler = box.workspace / "filler"
    filler.mkdir()
    for n in range(folder_snapshot.FOLDER_FILES + 1):
        (filler / f"{n}.txt").touch()
    for name in projects:
        folder = box.workspace / name
        folder.mkdir(parents=True)
        source_repo(folder)
        (folder / ".gitignore").write_text(".engram/\n__pycache__/\n")
        (folder / "core.py").write_text(
            "# Generated filler\n" * (lines - 7) + "\n"
            "def adjust(value):\n" + "    result = value + 1\n" * 4 + "    return value + 1\n")
        if with_head:
            fixture_head(folder)
    large = box.workspace / ".engram" / "engram.db"
    large.parent.mkdir()
    large.touch()
    os.truncate(large, 3 << 30)
    scratch = box.dir / "structure-scratch"
    scratch.mkdir()
    os.environ.update(P6_PLACE_PROJECTS=os.pathsep.join(projects), TMPDIR=str(scratch))
    return box.workspace / projects[0], scratch


@contextmanager
def count_map_writes(scratch):
    """Measure successful writes and stop a broken view before it fills the disk."""
    sizes = []
    open_file = io.open

    @contextmanager
    def measure(file):
        class Writer:
            def write(self, data):
                if sum(sizes) + len(data) >= COPY_LIMIT:
                    raise AssertionError("the view tried to write 64 MB or more of map copies")
                written = file.write(data)
                sizes.append(written)
                return written
        with file:
            yield Writer()

    def opened(path, mode="r", *args, **kwargs):
        file = open_file(path, mode, *args, **kwargs)
        if mode == "wb" and isinstance(path, (str, Path)):
            path = Path(path)
            if path.is_relative_to(scratch) and path.name.startswith("engram.db"):
                return measure(file)
        return file

    with patch("io.open", side_effect=opened):
        yield sizes


class Structure(unittest.TestCase):
    def test_large_chat_uses_project_rows_and_keeps_each_check_time(self):
        with Sandbox() as box:
            project, _ = owner_tree(box)
            fake_map(box, folder=project)
            ws = None
            for order, timing in (("before", BEFORE), ("after", AFTER)):
                ws, _ = plain(box, "structureplaces" + order, ws=ws)
                saved = book(box)
                self.assertEqual(saved["method"], reply_places.METHOD)
                self.assertTrue(any(row["kind"] == "reported" and row["path"] == "decoy.py"
                                    for row in saved["files"]))
                output = line_view(ws, "/evidence structure")
                self.assertIn("projects/nested/", output)
                self.assertIn("\n  core.py\n", output)
                self.assertIn(timing + " (by times reported by the agent):", output.split("core.py", 1)[1])
                self.assertNotIn("decoy", output)

    def test_nested_map_copy_ignores_sparse_home_map_and_cleans_up(self):
        with Sandbox() as box:
            project, scratch = owner_tree(box)
            db = fake_map(box, folder=project)
            ws, _ = plain(box, "structureplacesbefore")
            with count_map_writes(scratch) as sizes:
                output = line_view(ws, "/evidence structure")
            self.assertLess(sum(sizes), COPY_LIMIT)
            self.assertEqual(sum(sizes), db.stat().st_size)
            self.assertFalse(list(scratch.iterdir()))
            self.assertIn("Map built", output)
            self.assertIn("test_sample.py:5", output)
            self.assertNotIn("too large", output)
            log = (box.dir / "map.log").read_text()
            self.assertIn(f"{project} --db ", log)
            self.assertIn(" impact --depth 3 -- core.py::adjust", log)

            db.write_bytes(b"invalid database")
            self.assertIn("The code map could not be read.", line_view(ws, "/evidence structure"))
            self.assertFalse(list(scratch.iterdir()))

    def test_git_names_for_6000_lines_and_explains_another_edit(self):
        with Sandbox() as box:
            project, _ = owner_tree(box)
            fake_map(box, folder=project)
            ws, _ = plain(box, "structureplacesbefore")
            # HEAD now contains the reply's edit. Its parent is still the right comparison.
            fixture_head(project, date=f"@{int(time.time()) + 120} +0000")
            started = time.monotonic()
            output = line_view(ws, "/evidence structure")
            self.assertLess(time.monotonic() - started, 2)
            self.assertIn(GIT_LABEL, output)
            self.assertIn("Function  adjust", output)
            self.assertIn("Caller  caller.py:3", output)
            self.assertNotIn("decoy", output)
            source = project / "core.py"
            source.write_text(source.read_text() + "\n# another edit\n")
            output = line_view(ws, "/evidence structure")
            self.assertIn("The file changed again after this reply.", output)
            self.assertNotIn("Function  adjust", output)

    def test_no_check_timing_still_shows_nested_map_leads(self):
        with Sandbox() as box:
            project, _ = owner_tree(box)
            fake_map(box, folder=project)
            ws, _ = plain(box, "structureplacesquiet")
            output = line_view(ws, "/evidence structure")
            self.assertIn("No command naming a test runner or check was recorded for this reply.", output)
            self.assertIn("Caller  caller.py:3", output)
            self.assertIn("Test  test_sample.py:5", output)

    def test_git_fallback_handles_20000_lines_and_explains_missing_baselines(self):
        with Sandbox() as box:
            project, scratch = owner_tree(box, projects=("projects/nested", "projects/new", "projects/plain"),
                                          with_head=False, lines=20_000)
            core = project / "core.py"
            core.write_text('class Settings:\n    fallback = "value + 1"\n'
                            + "".join(core.read_text().splitlines(keepends=True)[2:]))
            fixture_head(project)
            new_project = project.with_name("new")
            source = new_project / "core.py"
            initial = source.read_bytes()
            source.unlink()
            fixture_head(new_project)
            source.write_bytes(initial)
            shutil.rmtree(project.with_name("plain") / ".git")
            fake_map(box, folder=project)
            ws, _ = plain(box, "structureplacesquiet")
            started = time.monotonic()
            output = line_view(ws, "/evidence structure")
            self.assertLess(time.monotonic() - started, 2)
            self.assertIn("Function  adjust", output)
            self.assertIn("Class  Settings", output)
            self.assertIn("Caller  caller.py:3", output)
            self.assertIn("The file was new since the last commit before this reply.", output)
            self.assertIn("The file is not in a Git repository.", output)
            self.assertFalse(list(scratch.iterdir()))

    def test_two_nearest_maps_have_separate_groups_and_share_copy_limit(self):
        with Sandbox() as box:
            project, scratch = owner_tree(box, projects=("projects/nested", "projects/second"))
            second = project.with_name("second")
            first_db = fake_map(box, folder=project, built=1000000000)
            second_db = fake_map(box, folder=second, built=1100000000)
            ws, _ = plain(box, "structureplacesafter")
            output = line_view(ws, "/evidence structure")
            for relative in ("projects/nested/", "projects/second/"):
                self.assertEqual(output.count(relative), 1)
            first, last = output.split("projects/second/", 1)
            for group in (first, last):
                self.assertIn("Map built", group)
                self.assertIn("Caller  caller.py:3", group)
                self.assertIn(AFTER, group)
            self.assertNotEqual(first.split("Map built", 1)[1].splitlines()[0],
                                last.split("Map built", 1)[1].splitlines()[0])
            self.assertFalse(list(scratch.iterdir()))

            for db in (first_db, second_db):
                with sqlite3.connect(db) as connection:
                    connection.execute("CREATE TABLE padding (bytes BLOB)")
                    connection.execute("INSERT INTO padding VALUES (zeroblob(?))", (35 << 20,))
            with count_map_writes(scratch) as sizes:
                output = line_view(ws, "/evidence structure")
            self.assertLess(sum(sizes), COPY_LIMIT)
            self.assertEqual(sum(sizes), first_db.stat().st_size)
            self.assertIn("The code map in projects/second/ is too large", output)
            self.assertFalse(list(scratch.iterdir()))

    def test_too_large_nearest_map_includes_journal_and_has_no_fallback(self):
        with Sandbox() as box:
            project, scratch = owner_tree(box)
            (box.workspace / ".engram/engram.db").unlink()
            fake_map(box)
            db = fake_map(box, folder=project)
            journal = db.with_name("engram.db-wal")
            journal.touch()
            os.truncate(journal, COPY_LIMIT)
            ws, _ = plain(box, "structureplacesbefore")
            with count_map_writes(scratch) as sizes:
                output = line_view(ws, "/evidence structure")
            self.assertEqual(sizes, [])
            self.assertIn("The code map in projects/nested/ is too large for xframe to read (", output)
            self.assertIn(GIT_LABEL, output)
            self.assertNotIn("Caller", output)
            self.assertFalse((box.dir / "map.log").exists())
            self.assertFalse(list(scratch.iterdir()))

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
            scratch = box.dir / "structure-scratch"
            scratch.mkdir()
            os.environ["TMPDIR"] = str(scratch)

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
                self.assertFalse(list(scratch.iterdir()))

            run(box, scenario)

    def test_closing_structure_and_exiting_release_slow_map_scratch(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            fake_map(box, "slow")
            os.environ["P6_EXTRA_SYMBOL"] = "1"
            scratch = box.dir / "structure-scratch"
            scratch.mkdir()
            os.environ["TMPDIR"] = str(scratch)
            log = box.dir / "map.log"

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Generated reply [fake:structurebefore]")
                await settle(pilot, app, 1)
                for key in ("escape", "/exit"):
                    log.write_text("")
                    await send(pilot, app, "/evidence structure")
                    await until(pilot, lambda: "core.py::extra" in log.read_text())
                    self.assertTrue(list(scratch.iterdir()))
                    if key == "escape":
                        await pilot.press(key)
                        await until(pilot, lambda: not list(scratch.iterdir()), timeout=.8)
                        self.assertNotIn("Reply structure", plain_screen(app))
                    else:
                        app.composer.set_value(key)
                        await pilot.press("enter")

            run(box, scenario)
            self.assertFalse(list(scratch.iterdir()))

    def test_help_command_list_and_readme_describe_the_leads(self):
        from ui.app import COMMANDS
        self.assertIn("/evidence structure", linemode.HELP)
        self.assertIn("proof", linemode.HELP)
        self.assertTrue(any("/evidence structure" in " ".join(row) and "proof" in " ".join(row)
                            for row in COMMANDS))
        readme = (ROOT / "README.md").read_text()
        self.assertIn("/evidence structure", readme)
        self.assertIn("proof that tests passed", readme)

    def test_failed_and_garbage_map_output_are_reported(self):
        with Sandbox() as box:
            source_repo(box.workspace)
            ws, _ = plain(box, "structureafter")
            for mode in ("failure", "garbage"):
                with self.subTest(mode=mode):
                    fake_map(box, mode)
                    output = line_view(ws, "/evidence structure")
                    self.assertIn("the map lookup failed", output)
                    self.assertIn(AFTER, output)
                    self.assertNotIn("junk.py", output)
                    self.assertNotIn("should not leak", output)


if __name__ == "__main__":
    unittest.main()
