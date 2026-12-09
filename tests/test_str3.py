"""The built-in code map through generated folders, native stand-ins and terminal keys."""
import asyncio
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from threading import Event
import unittest
from unittest.mock import patch

from helpers import FAKES, Sandbox
import folder_snapshot
import history
import knowledge
import skills
from test_catchup import talk
from test_inject1 import TASK
from test_inject3 import finished
from test_know1 import literal_env
from test_p5_send import last_prompt
from test_p6_structure import fake_map, source_repo
from test_route1 import terminal
from workspace import Workspace


PREFIX = "engram --db .engram/engram.db "
QUESTIONS = (
    ("where is the retry logic", "query -- 'the retry logic'"),
    ("who calls save_turn", "explain -- save_turn"),
    ("what breaks if i change the parser", "impact --depth 3 -- FILE::SYMBOL"),
)


def private_program(box):
    found = subprocess.check_output(["/bin/sh", "-c", "command -v engram"], text=True).strip()
    print(found, flush=True)
    assert Path(found) == box.bin / "engram"
    assert Path(found).read_bytes() == (FAKES / "engram").read_bytes()


def install(box):
    source_repo(box.workspace)
    (box.workspace / "parser.py").write_text("def parse(s): return s.strip()\n")
    (box.workspace / "core.py").write_text("def save_turn(s): return s\n")
    (box.workspace / "caller.py").write_text("from parser import parse\nfrom core import save_turn\n"
                                             "def retry(s): return save_turn(parse(s))\n")
    subprocess.run(["git", "add", "core.py", "caller.py", "parser.py"], cwd=box.workspace, check=True)
    return fake_map(box)


class MapOffers(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(FAKE_LITERAL_REPLY="Checked caller.py and core.py."))
        private_program(self.box)
        self.folder = self.box.workspace
        self.db = self.box.db

    def open(self, agent="claude", folder=None):
        self.ws = Workspace(self.db, folder or self.folder)
        self.ws.set_agent(agent)

    def commands(self, arg=""):
        text, ok = knowledge.command(self.db, self.folder, arg)
        self.assertTrue(ok, text)
        return text

    def test_folder_or_git_top_only_and_both_dependencies(self):
        install(self.box)
        self.open()
        self.assertIn("found", self.commands())
        child = self.folder / "nested" / "chat"
        child.mkdir(parents=True)
        self.assertIn("code map", knowledge.command(self.db, child, "")[0])
        self.assertNotIn("code map", knowledge.command(self.db, child, "", lambda: [str(self.box.dir)])[0])
        standalone = self.box.dir / "other"
        standalone.mkdir()
        (standalone / ".engram").mkdir()
        self.assertNotIn("code map", knowledge.command(self.db, standalone, "")[0])
        talk(self.ws, TASK)
        self.assertIn(PREFIX + "query", last_prompt(self.box))
        self.assertFalse((self.box.dir / "map.log").exists())
        (self.folder / ".engram" / "engram.db").unlink()
        self.assertNotIn("code map", self.commands())
        talk(self.ws, "who calls retry")
        self.assertNotIn("Knowledge base", last_prompt(self.box))
        fake_map(self.box)
        self.assertIn("found", self.commands())
        with patch.object(self.ws.adapter, "process_path", return_value=[str(self.box.dir)]):
            talk(self.ws, "who calls retry")
            self.assertNotIn("Knowledge base", last_prompt(self.box))
        fake_map(self.box, folder=self.box.home)
        self.assertNotIn("code map", knowledge.command(self.db, self.box.home, "")[0])

    def test_three_short_questions_and_existing_source_stages(self):
        install(self.box)
        self.open()
        self.commands("add docs | cat QUERY | For context | source")
        for words, form in QUESTIONS:
            turn = talk(self.ws, words)
            prompt = last_prompt(self.box)
            self.assertIn(PREFIX + form, prompt)
            self.assertEqual(prompt.count('Knowledge base "code map"'), 1)
            user = next(d for k, d in history.turn_events(self.db, turn) if k == "user")
            self.assertEqual(user["knowledge_stage"], "structure")
            self.assertEqual(user["knowledge"]["offered"], ["code map"])
        items = knowledge.folder_entries(knowledge.entries(self.db), self.folder, os.get_exec_path)
        for handover, conflict, expected in ((True, False, ()), (False, True, ("code map", "docs"))):
            hint, _, _ = asyncio.run(skills.turn_guidance(
                self.db, str(self.folder), self.ws.session, "claude", TASK, None, items, os.get_exec_path,
                ordinary=False, handover=handover, conflict=conflict, native_command=False))
            self.assertEqual(hint.offered if hint else (), expected)
        talk(self.ws, "Thanks.")
        self.assertNotIn("Knowledge base", last_prompt(self.box))

    def test_tracked_times_refresh_after_edit_and_ignore_untracked_and_subdirectories(self):
        db_file = install(self.box)
        self.open()
        now = time.time_ns()
        def stamp(path, offset):
            os.utime(path, ns=(now + offset, now + offset))
        stamp(self.folder / "core.py", 10)
        stamp(db_file, 0)
        nested = db_file.parent / "cache"
        nested.mkdir()
        (nested / "new").touch()
        stamp(nested / "new", 90)
        stamp(nested, 90)
        talk(self.ws, "who calls adjust")
        prompt = last_prompt(self.box)
        self.assertIn("map may be behind", prompt)
        self.assertIn("engram build .", prompt)
        newest = db_file.parent / "stamp"
        newest.touch()
        stamp(newest, 20)
        stamp(self.folder / "decoy.py", 30)
        talk(self.ws, "who calls adjust")
        self.assertIn("explain -- adjust", last_prompt(self.box))
        self.assertNotIn("may be behind", last_prompt(self.box))
        self.assertFalse((self.box.dir / "map.log").exists())

    def test_same_map_once_and_counts_for_both_agents(self):
        install(self.box)
        self.open()
        self.commands("add local | engram query QUERY | Find code | source")
        self.commands("add again | " + PREFIX + "query -- QUERY | Find code | source")
        listing = self.commands()
        self.assertIn("found", listing)
        self.assertEqual(listing.count(" · offered 0"), 1)
        for agent in ("claude", "codex"):
            self.open(agent)
            with patch.dict(os.environ, FAKE_MODE="bookliteral"), literal_env(
                    self.box, PREFIX + "explain -- save_turn"):
                turn = talk(self.ws, "who calls save_turn")
                source, = history.reply_evidence(self.db, turn)["knowledge_sources"]
                self.assertEqual((source["name"], source["query"], source["used_after"]),
                                 ("code map", "save_turn", True))
                turn = talk(self.ws, "okay")
                source, = history.reply_evidence(self.db, turn)["knowledge_sources"]
                self.assertEqual(source["status"], "ok")
        entry, = json.loads(knowledge.listing(self.db, self.folder, os.get_exec_path, as_json=True))["entries"]
        self.assertEqual(entry["totals"], dict(offered=2, run=4, unoffered=2, used_after=4))
        self.assertIn("save_turn", self.commands("queries code map"))
        self.commands("off code map")
        talk(self.ws, "who calls save_turn")
        self.assertNotIn("Knowledge base", last_prompt(self.box, "codex"))
        self.commands("on local")
        talk(self.ws, "Who calls save_turn?")
        self.assertIn(PREFIX + "explain -- save_turn", last_prompt(self.box, "codex"))

    def test_existing_receipt_for_two_registrations_keeps_one_lookup(self):
        install(self.box)
        self.open()
        for name in ("local", "again"):
            self.commands(f"add {name} | engram query QUERY | Find code | source")
        with literal_env(self.box, "engram query retry"):
            turn = talk(self.ws, "okay [fake:bookliteral]")
        book = history.reply_evidence(self.db, turn)
        self.assertIn("knowledge_sources", book)
        self.assertEqual([s["name"] for s in book["knowledge_sources"]], ["code map"])
        source, = book["knowledge_sources"]
        # Recreate the earlier format. The same call was attributed to both registered names.
        book["knowledge_sources"] = [{**source, "name": n} for n in ("local", "again")]
        user = next(d for k, d in history.turn_events(self.db, turn) if k == "user")
        user["knowledge"] = {"offered": ["local"], "runs": {"local": 1, "again": 1}}
        with self.db:
            for kind, data in (("user", user), ("chat_evidence", book)):
                self.db.execute("UPDATE turn_events SET payload=? WHERE turn_id=? AND kind=?",
                                (json.dumps(data), turn, kind))
        entry, = json.loads(knowledge.listing(self.db, self.folder, os.get_exec_path, as_json=True))["entries"]
        self.assertEqual(entry["totals"], dict(offered=1, run=1, unoffered=0, used_after=1))
        self.assertEqual(len(entry["queries"]), 1)

    def test_unoffered_default_lookup_and_unrelated_commands(self):
        install(self.box)
        self.open("codex")
        with literal_env(self.box, "engram explain -- adjust"):
            turn = talk(self.ws, "okay [fake:bookliteral]")
        self.assertIn("knowledge_sources", history.reply_evidence(self.db, turn))
        src, = history.reply_evidence(self.db, turn)["knowledge_sources"]
        self.assertEqual((src["name"], src["query"], src["used_after"]), ("code map", "adjust", True))
        from agents.base import Tool
        items = knowledge.folder_entries((), self.folder, os.get_exec_path)
        runs = knowledge.Runs(items)
        for cmd in ("engram build .", "engram maps", "engram --db ../other/engram.db query foo"):
            runs.tool(Tool(cmd, command=cmd))
            runs.tool(Tool(cmd, state="ok", output="unrelated", output_seen=True))
            self.assertFalse(runs.matched(cmd))
        self.assertFalse(runs.counts)
        self.assertIn("run unoffered 1", self.commands())

    def test_nested_command_budget_cache_and_no_startup_process(self):
        install(self.box)
        child = self.folder / "nested"
        child.mkdir()
        reading, release = Event(), Event()
        read_git = folder_snapshot.git_result

        def slow_git(*args, **kwargs):
            reading.set()
            if not release.wait(5):
                raise AssertionError("opening the chat waited for Git")
            return read_git(*args, **kwargs)

        project = None
        with patch.object(folder_snapshot, "git_result", side_effect=slow_git):
            try:
                self.open(folder=child)
                self.assertIn("code map", knowledge.command(self.db, child, "")[0])
                import structure_map
                project = structure_map.discover(str(child), tuple(os.get_exec_path()))
                self.assertTrue(reading.wait(3))
                with patch.object(structure_map, "map_file", side_effect=AssertionError("rechecked")), \
                     patch.object(structure_map, "executable", side_effect=AssertionError("rechecked")), \
                     patch("subprocess.Popen", side_effect=AssertionError("started a process")):
                    items = knowledge.folder_entries((), str(child), os.get_exec_path)
                    extras = [knowledge.Entry("docs" + str(i), "cat QUERY", "z" * 160) for i in range(4)]
                    cue = skills.cue("claude", (), [*items, *extras])
                    self.assertIn("Map age not checked.", cue.block)
                    self.assertNotIn("may be behind", cue.block)     # no claim and no push to rebuild
            finally:
                release.set()
                if project:
                    project.listing[1].result(timeout=3)
        self.assertIn("engram --db ../.engram/engram.db query", cue.block)
        self.assertLessEqual(len(cue.block), 900)
        self.assertEqual(cue.block.count(skills.CUE_HEADER), 1)
        self.assertFalse((self.box.dir / "map.log").exists())


class MapTerminal(unittest.TestCase):
    def test_real_keys_and_received_commands(self):
        def save(name, screen):
            if directory := os.getenv("STR3_CAPTURES"):
                Path(directory, name + ".txt").write_text(screen)

        with Sandbox(FAKE_MODE="bookliteral", FAKE_LITERAL_REPLY="Checked caller.py and core.py.") as box:
            private_program(box)
            # Pin this pane to a scratch bin, including the small set of ordinary utilities it needs.
            for name in ("env", "sh", "bash", "git", "dirname", "readlink"):
                (box.bin / name).symlink_to(shutil.which(name))
            (box.bin / "python3").symlink_to(sys.executable)
            os.environ["PATH"] = str(box.bin)
            private_program(box)
            with terminal(box) as app:
                app.send("/knowledge")
                save("absent", app.wait_screen("No knowledge commands registered."))
            db_file = install(box)
            for i, (words, form) in enumerate(QUESTIONS):
                agent = "codex" if i == 1 else "claude"
                if i == 2:
                    stamp = db_file.stat().st_mtime_ns + 10_000_000
                    os.utime(box.workspace / "core.py", ns=(stamp, stamp))
                private_program(box)
                run = form.replace("FILE::SYMBOL", "parser.py::parse")
                with literal_env(box, PREFIX + run), terminal(box) as app:
                    app.send("/" + agent)
                    app.send("/knowledge")
                    listing = app.wait_screen(" · found")
                    if i == 0:
                        save("found", listing)
                    if i == 0:
                        for name in ("local", "again"):
                            app.send(f"/knowledge add {name} | engram query QUERY | Find code | source")
                            app.wait_screen("Added " + name + ".")
                        app.send("/knowledge")
                        save("registered", app.wait_screen("registered as local, again"))
                    finished(app, words)
                    label = ("where", "callers", "impact")[i]
                    save(label, app.wait_screen("ran code map"))
                    prompt = last_prompt(box, agent)
                    self.assertIn(PREFIX + form, prompt)
                    if i == 2:
                        self.assertIn("map may be behind", prompt)
                    # Show the actual command received by the fake, in a second private tmux window.
                    reader = box.bin / "received"
                    reader.write_text(f"""#!{sys.executable}
import json
with open({str(box.log)!r}) as log:
    rows = [json.loads(line) for line in log]
print(next(line for row in reversed(rows) for arg in reversed(row["argv"])
           for line in arg.splitlines() if line.startswith('Knowledge base "code map"')))
""")
                    reader.chmod(0o700)
                    app.tmux("new-window", "-d", "-t", "chat", "-n", "received", "-c", str(box.workspace),
                             "/bin/bash --noprofile --norc")
                    shell = shlex.quote(str(reader))
                    app.tmux("send-keys", "-t", "chat:received", "-l", "--", shell)
                    app.tmux("send-keys", "-t", "chat:received", "Enter")
                    def received():
                        pane = app.tmux("capture-pane", "-p", "-t", "chat:received").stdout
                        return pane if PREFIX + form in pane else ""
                    save(label + "-received", app.wait(received, "received map command"))
                    if i == 1:
                        finished(app, "okay")
                    app.send("/evidence")
                    evidence = app.wait_screen(" · run unoffered · used after" if i == 1 else " · offered · used after")
                    save(label + "-evidence", evidence)
                    app.send("/knowledge")
                    screen = app.wait_screen(f"code map · offered {i + 1} · run {1 if i == 0 else i + 2}")
                    save(label + "-counts", screen)


class LargeAndChangingFolders(unittest.TestCase):
    """What a cold tester found: a false "behind" warning in a large folder, and an offer for a removed map."""

    def setUp(self):
        import tempfile
        self.scratch = tempfile.TemporaryDirectory(prefix="xframe-map-")
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name) / "repo"
        (self.root / ".engram").mkdir(parents=True)
        (self.root / ".engram/engram.db").write_bytes(b"map")
        self.files = []
        for number in range(40):
            path = self.root / f"module{number}.py"
            path.write_text("x = 1\n")
            self.files.append(str(path))
        self.index = self.root / "index"
        self.index.write_bytes(b"index")

    def project(self):
        import structure_map
        from concurrent.futures import Future
        import folder_snapshot
        listed = Future()
        listed.set_result(tuple(self.files))
        made = structure_map.ProjectMap(self.root, self.index)
        made.listing = folder_snapshot._stat(self.index, strict=True), listed
        made.scan = structure_map._git_reader.submit(structure_map._newest_change, listed)
        made.scan.result(timeout=3)
        return made

    def note_when_the_send_budget_is_spent(self, project):
        import structure_map
        clock = iter(range(0, 10_000, 1))            # every look at the clock is a second later
        with patch.object(structure_map.time, "monotonic", side_effect=lambda: next(clock)):
            return project.age_note("engram build .")

    def test_large_folder_is_dated_from_the_background_scan(self):
        old = 1_700_000_000
        for path in self.files:
            os.utime(path, (old, old))
        os.utime(self.root / ".engram/engram.db", (old + 50, old + 50))
        self.assertEqual(self.note_when_the_send_budget_is_spent(self.project()), "")
        os.utime(self.files[-1], (old + 90, old + 90))      # the last tracked file changes after the map
        self.assertIn("The map may be behind.", self.note_when_the_send_budget_is_spent(self.project()))
        unscanned = self.project()
        unscanned.scan = None
        self.assertEqual(self.note_when_the_send_budget_is_spent(unscanned), " Map age not checked.")

    def test_a_map_built_while_open_is_found_without_a_restart(self):
        import structure_map
        engram = self.root / "bin/engram"
        engram.parent.mkdir()
        engram.write_text("#!/bin/sh\n")
        engram.chmod(0o755)
        key = str(self.root), (str(engram.parent),)
        structure_map._folders.pop(key, None)
        getattr(structure_map, "_missing", {}).pop(key, None)
        built = self.root / ".engram/engram.db"
        built.unlink()
        with patch.object(structure_map.trust, "git_root", return_value=None):
            self.assertIsNone(structure_map.discover(*key))
            built.write_bytes(b"map")
            self.assertIsNone(structure_map.discover(*key))       # the same instant: no second look yet
            with patch.object(structure_map, "RECHECK", 0, create=True):
                self.assertIsNotNone(structure_map.discover(*key))
            self.assertIsNotNone(structure_map.discover(*key))

    def test_a_folder_named_like_the_map_is_not_a_map(self):
        import structure_map
        engram = self.root / "bin/engram"
        engram.parent.mkdir()
        engram.write_text("#!/bin/sh\n")
        engram.chmod(0o755)
        key = str(self.root), (str(engram.parent),)
        structure_map._folders.pop(key, None)
        getattr(structure_map, "_missing", {}).pop(key, None)
        with patch.object(structure_map.trust, "git_root", return_value=None):
            known = structure_map.discover(*key)
            self.assertIsNotNone(known)
            (self.root / ".engram/engram.db").unlink()
            (self.root / ".engram/engram.db").mkdir()
            self.assertFalse(known.present())
            self.assertIsNone(structure_map.discover(*key, refresh=True))

    def test_a_listing_that_timed_out_is_asked_for_again(self):
        import structure_map
        from concurrent.futures import Future
        index = self.root / "index"
        index.write_bytes(b"i")
        stamp = structure_map.folder_snapshot._stat(index, strict=True)
        empty = Future()
        empty.set_result(None)
        known = structure_map.ProjectMap(self.root, index, listing=(stamp, empty))
        asked = []

        class Reader:
            def submit(self, work, *args):
                asked.append(work)
                done = Future()
                done.set_result(("tracked.py",) if work is structure_map._tracked_paths else 0)
                return done

        with patch.object(structure_map, "_git_reader", Reader()):
            known.prepare()
        self.assertIn(structure_map._tracked_paths, asked)
        self.assertEqual(known.listing[1].result(), ("tracked.py",))

    def test_removed_or_unreadable_map_is_not_offered_again(self):
        import structure_map
        engram = self.root / "bin/engram"
        engram.parent.mkdir()
        engram.write_text("#!/bin/sh\n")
        engram.chmod(0o755)
        key = str(self.root), (str(engram.parent),)
        structure_map._folders.pop(key, None)
        with patch.object(structure_map.trust, "git_root", return_value=None):
            self.assertIsNotNone(structure_map.discover(*key))
            self.assertIsNotNone(structure_map.discover(*key))
            (self.root / ".engram/engram.db").chmod(0)
            if os.geteuid():
                self.assertIsNone(structure_map.discover(*key))
            (self.root / ".engram/engram.db").chmod(0o644)
            self.assertIsNotNone(structure_map.discover(*key, refresh=True))
            engram.unlink()
            self.assertIsNone(structure_map.discover(*key))
            engram.write_text("#!/bin/sh\n")
            engram.chmod(0o755)
            self.assertIsNotNone(structure_map.discover(*key, refresh=True))
            (self.root / ".engram/engram.db").unlink()
            self.assertIsNone(structure_map.discover(*key))
