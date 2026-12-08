"""Retrieval at the point of work, observed through private agents and saved replies."""
import json
import os
import shlex
import sys
from pathlib import Path
import unittest

from helpers import FAKES, ROOT, Sandbox
import fresh
import history
import knowledge
from test_catchup import add_entry, talk
from test_inject1 import TASK
from test_inject3 import finished
from test_know1 import literal_env
from test_know2 import cli
from test_p5_send import last_prompt
from test_route1 import terminal, turns
from test_team import PLAN, team_box
from workspace import Workspace


def install(box):
    (box.bin / "fixture-lookup").symlink_to(FAKES / "fixture-lookup")


def capture(name, screen):
    if directory := os.getenv("RAG2_CAPTURES"):
        Path(directory, name + ".txt").write_text(screen)


class Retrieval(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(FAKE_LITERAL_REPLY="I checked src/palette.py."))
        install(self.box)
        self.ws = Workspace(self.box.db, self.box.workspace)
        self.ws.set_agent("claude")

    def add(self, name, category):
        text, ok = knowledge.command(self.box.db, self.box.workspace,
                                     f"add {name} | fixture-lookup QUERY | When checking records | {category}")
        self.assertTrue(ok, text)

    def test_categories_and_fresh_delivery(self):
        for legacy in ("fixture-lookup QUERY | head -2", "fixture-lookup QUERY 'left | right'"):
            msg, ok = knowledge.command(self.box.db, self.box.workspace, f"add old | {legacy} | debugging")
            self.assertTrue(ok, msg)
            self.assertIn(knowledge.Entry("old", legacy, "debugging"), knowledge.entries(self.box.db))
            knowledge.command(self.box.db, self.box.workspace, "remove old")
        self.add("notes", "session")
        self.add("manual", "technical")
        self.add("archive", "historical")
        msg, ok = knowledge.command(self.box.db, self.box.workspace,
                                    "add typo | fixture-lookup QUERY | For checks | unknown")
        self.assertFalse(ok)
        self.assertIn("category", msg)
        talk(self.ws, TASK)
        self.assertNotIn('Knowledge base "notes"', last_prompt(self.box))
        self.assertIn('Knowledge base "archive"', last_prompt(self.box))
        self.assertIn('Knowledge base "manual"', last_prompt(self.box))
        turn = talk(self.ws, fresh.Send("", self.ws.name))
        self.assertIn('Knowledge base "notes"', last_prompt(self.box))
        self.assertNotIn('Knowledge base "manual"', last_prompt(self.box))
        user = next(d for k, d in history.turn_events(self.box.db, turn) if k == "user")
        self.assertEqual(user["fresh_prompt"], last_prompt(self.box))
        self.assertTrue(user["pack_delivered"])
        self.assertEqual(user["knowledge"]["offered"], ["notes", "archive"])
        talk(self.ws, fresh.Send("", self.ws.name))
        self.assertNotIn('Knowledge base "notes": run', last_prompt(self.box).split(fresh.ENDING)[-1])

    def test_repeated_failures_stay_local_and_do_not_repeat(self):
        self.add("manual", "technical")
        with literal_env(self.box, "make check", "true", "make check"):
            talk(self.ws, TASK + " [fake:bookliteral]")
            other = add_entry(self.box, self.ws, "codex")
            turn = talk(other, TASK)
            user = next(d for k, d in history.turn_events(self.box.db, turn) if k == "user")
            self.assertEqual(user["skill_hint"]["knowledge_reason"], "task start")
            talk(self.ws, TASK + " [fake:bookliteral]")
            self.assertIn('Knowledge base "manual"', last_prompt(self.box))
            talk(self.ws, TASK + " [fake:bookliteral]")
            self.assertNotIn('Knowledge base "manual"', last_prompt(self.box))
            talk(self.ws, "Okay.")
            self.assertNotIn("Knowledge base", last_prompt(self.box))

    def test_sources_queries_privacy_and_saved_quality(self):
        self.add("manual", "technical")
        for agent in ("claude", "codex"):
            ws = Workspace(self.box.db, self.box.workspace)
            ws.set_agent(agent)
            with literal_env(self.box, 'fixture-lookup "query number one"', 'fixture-lookup broken'):
                turn = talk(ws, TASK + " [fake:bookliteral]")
            book = history.reply_evidence(self.box.db, turn)
            sources = book["knowledge_sources"]
            self.assertEqual([row["query"] for row in sources], ["query number one", "broken"])
            self.assertEqual([row["status"] for row in sources], ["ok", "failed"])
            self.assertTrue(all(row["lines"] == 2 and row["used_after"] for row in sources))
            events = history.turn_events(self.box.db, turn)
            self.assertNotIn("private fixture excerpt", json.dumps(events))
            with literal_env(self.box, 'fixture-lookup --api-key generated-needle'):
                turn = talk(ws, "Okay. [fake:bookliteral]")
            self.assertNotIn("generated-needle", json.dumps(history.turn_events(self.box.db, turn)))
        result = cli(self.box, "knowledge", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        entry, = json.loads(result.stdout)["entries"]
        self.assertEqual(entry["stages"]["task"], dict(offered=2, run=4, unoffered=0, used_after=4))
        self.assertEqual(entry["stages"]["other"]["unoffered"], 2)
        self.assertEqual(len(entry["queries"]), 5)
        self.assertEqual([row["query"] for row in entry["queries"][1:3]], ["broken", "query number one"])
        self.assertNotIn("generated-needle", result.stdout)
        self.assertNotIn("private fixture excerpt", result.stdout)

    def test_failed_reply_and_short_answer(self):
        self.add("manual", "methodology")
        talk(self.ws, "Try this [fake:crash]")
        turn = talk(self.ws, TASK)
        user = next(d for k, d in history.turn_events(self.box.db, turn) if k == "user")
        self.assertEqual(user["skill_hint"]["knowledge_reason"], "last reply failed")
        talk(self.ws, "Try again [fake:crash]")
        talk(self.ws, "Okay.")
        self.assertNotIn("Knowledge base", last_prompt(self.box))

    def test_one_executable_two_collections_and_no_false_use(self):
        for name in ("notes", "manual"):
            text, ok = knowledge.command(self.box.db, self.box.workspace,
                                        f"add {name} | fixture-lookup {name} QUERY | For checks | source")
            self.assertTrue(ok, text)
        os.environ["FAKE_LITERAL_REPLY"] = "I checked src/palette.py.bak and NewPaletteReader."
        with literal_env(self.box, 'timeout 5 fixture-lookup manual "first; second"'):
            turn = talk(self.ws, TASK + " [fake:bookliteral]")
        source, = history.reply_evidence(self.box.db, turn)["knowledge_sources"]
        self.assertEqual((source["name"], source["query"]), ("manual", "first; second"))
        self.assertEqual((source["status"], source["lines"], source["used_after"]), ("ok", 2, False))

    def test_same_failed_command_across_restart(self):
        self.add("manual", "technical")
        with literal_env(self.box, "false"):
            talk(self.ws, TASK + " [fake:bookliteral]")
            reopened = Workspace(self.box.db, self.box.workspace)
            reopened.resume(self.ws.session)
            talk(reopened, TASK + " [fake:bookliteral]")
            user = next(d for k, d in history.turn_events(self.box.db, reopened.turn_id) if k == "user")
            self.assertEqual(user["knowledge"]["offered"], [])
            # Leave the command books in the exact shape available before stage receipts existed.
            with self.box.db:
                self.box.db.execute("DELETE FROM turn_events WHERE kind='knowledge_state'")
            turn = talk(reopened, TASK)
            user = next(d for k, d in history.turn_events(self.box.db, turn) if k == "user")
            self.assertEqual(user["knowledge"]["offered"], ["manual"])
            self.assertEqual(user["skill_hint"]["knowledge_reason"], "command failed twice")

    def test_empty_missing_and_denied_results_stay_distinct(self):
        from agents.base import Tool
        item = knowledge.Entry("manual", "fixture-lookup QUERY", "For checks")
        runs = knowledge.Runs([item])
        for key in ("empty", "invisible", "denied", "unfinished"):
            runs.tool(Tool(key, command="fixture-lookup " + key))
        runs.tool(Tool("empty", state="ok", output_seen=True))
        runs.tool(Tool("invisible", state="error"))
        runs.tool(Tool("denied", state="error", output="not run"))
        runs.tool(Tool("denied", state="denied"))
        runs.settle()
        rows = {row["query"]: row for row in runs.sources()}
        self.assertEqual(set(rows), {"empty", "invisible", "unfinished"})
        self.assertEqual(rows["empty"]["lines"], 0)
        self.assertIsNone(rows["invisible"]["lines"])
        self.assertIsNone(rows["unfinished"]["used_after"])
        self.assertEqual(rows["unfinished"]["status"], "end unknown")

    def test_live_terminal(self):
        commands = ("fixture-lookup palette", "fixture-lookup broken", "fixture-lookup --api-key fixture-secret",
                    "make check", "true", "make check")
        with literal_env(self.box, *commands), terminal(self.box) as app:
            app.send("/claude")
            app.send("/knowledge add manual | fixture-lookup QUERY | For generated references | technical")
            capture("add", app.wait_screen("Added manual."))
            finished(app, TASK + " [fake:bookliteral]")
            capture("task", app.wait_screen("task start"))
            finished(app, TASK + " [fake:bookliteral]")
            capture("stalled", app.wait_screen("last check failed twice"))
            app.send("/evidence")
            evidence = app.wait_screen("broken · failed · 2 lines")
            self.assertIn("[redacted: secret]", evidence)
            self.assertNotIn("fixture-secret", evidence)
            capture("sources", evidence)
            app.send("/knowledge")
            capture("quality", app.wait_screen("used after"))
            app.send("/knowledge queries manual")
            recent = app.wait_screen("Recent queries")
            capture("queries", recent)
            self.assertNotIn("fixture-secret", recent)
            app.send("/knowledge add notes | fixture-lookup notes QUERY | Earlier decisions | session")
            app.wait_screen("Added notes.")
            finished(app, "/fresh")
            capture("fresh", app.wait_screen("fresh hand-over"))

            app.tmux("new-window", "-d", "-t", "chat", "-n", "shell", "-c", str(self.box.workspace),
                     "exec /bin/bash --noprofile --norc")
            command = shlex.join([sys.executable, str(ROOT / "cli.py"), "--db", str(self.box.db_path),
                                  "knowledge", "--json"])
            app.tmux("send-keys", "-t", "chat:shell", "-l", "--", command)
            app.tmux("send-keys", "-t", "chat:shell", "Enter")
            def json_screen():
                screen = app.tmux("capture-pane", "-p", "-t", "chat:shell").stdout
                return screen if '"used_after"' in screen else ""
            capture("shell-json", app.wait(json_screen, "shell quality"))
            app.send("Fail the generated reply [fake:crash]")
            app.wait(lambda: turns(self.box)[-1]["outcome"] in ("crashed", "failed"), "failed reply")
            finished(app, TASK)
            capture("failed", app.wait_screen("last reply failed"))


class Conflict(unittest.TestCase):
    def test_team_mismatch_reaches_the_supervisor(self):
        script = {"build the login form": {"report": "yes,yes,yes"}}
        with team_box(script, [PLAN[0]], FAKE_ADVICE="reject|The form is missing. The recorded check failed.|Add the form.") as box:
            install(box)
            with terminal(box) as app:
                app.send("/knowledge add manual | fixture-lookup QUERY | For checks | source")
                app.wait_screen("Added manual.")
                app.send("/codex")
                app.send("/team build the login form")
                app.wait_screen("who is the supervisor")
                app.keys("Enter")
                app.wait_screen("who may work")
                app.keys("Enter")
                def plan_ready():
                    screen = app.screen()
                    return screen if "the supervisor made this list" in screen or "Alt+T: see the plan" in screen else ""
                if "the supervisor made this list" not in app.wait(plan_ready, "completed plan"):
                    app.keys("M-t")
                    app.wait_screen("the supervisor made this list")
                app.keys("Enter")
                capture("conflict", app.wait_screen("evidence conflicts"))
                user = box.db.execute("""SELECT payload FROM turn_events WHERE kind='user'
                    AND json_extract(payload,'$.knowledge_stage')='conflict'""").fetchone()
                self.assertEqual(json.loads(user[0])["knowledge"]["offered"], ["manual"])
                calls = [arg for call in box.turn_calls() for arg in call["argv"]
                         if 'does not match:' in arg and 'Knowledge base "manual"' in arg]
                self.assertTrue(calls)
