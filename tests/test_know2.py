"""Knowledge and skill totals through private databases and the stand-in agents."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import shlex
import subprocess
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
import history
import knowledge
import sessions
import skills
from test_catchup import talk
from test_inject1 import TASK
from test_inject3 import deliveries, finished
from test_know1 import literal_env
from test_p5_send import last_prompt
from test_review import line_mode
from test_route1 import TMUX, terminal, turns
from workspace import Workspace


PROGRAM = "cedar-find"
ADD = f"/knowledge add cedar | {PROGRAM} QUERY | When looking up generated notes"
WARNING = "The saved knowledge list could not be read. Add the entries again."
TOO_LONG = "Command is too long (200 characters at most)."
AGENTS = ("claude", "codex")
SKILL = "linked-draw"
LINKED_TASK = "Please use the linked-draw skill to draw the generated router diagram."


def capture(name, text):
    if folder := os.getenv("KNOW2_CAPTURES"):
        Path(folder, name + ".txt").write_text(text)


def install(box, name=PROGRAM, script="exit 0"):
    path = box.bin / name
    path.write_text(f"#!/bin/sh\n{script}\n")
    path.chmod(0o700)
    return path


def receipt(box, turn_id):
    return next(data["knowledge"] for kind, data in history.turn_events(box.db, turn_id) if kind == "user")


def cli(box, *args, inputs=None):
    return subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), *args],
                          cwd=box.workspace, input=inputs, env={**os.environ, "XFRAME_PLAIN": "1"},
                          capture_output=True, text=True, timeout=20, check=False)


def write_row(box, key, value):
    sessions.initialize(box.db)
    sql = "INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)"
    if sqlite := os.getenv("KNOW2_SQLITE"):
        args = ", ".join("'" + part.replace("'", "''") + "'" for part in (key, value))
        subprocess.run([sqlite, str(box.db_path)], input=sql.replace("?,?", args) + ";\n",
                       check=True, text=True, timeout=10)
    else:
        with box.db:
            box.db.execute(sql, (key, value))


def rows(*names):
    return [(name, f"{PROGRAM} QUERY", "When looking up generated notes") for name in names]


class RunsFromShell(unittest.TestCase):
    def test_command_shapes_on_both_tool_streams(self):
        with Sandbox() as box:
            path = install(box)
            (box.workspace / "bin").symlink_to(box.bin, target_is_directory=True)
            (box.workspace / "f").write_text("generated\n")
            install(box, "ragtime")
            install(box, PROGRAM + "-tool")
            install(box, "sudo", 'shift\nexec "$@"')
            install(box, "env", f'shift\nexec /usr/bin/env -i PATH={shlex.quote(str(box.bin))} "$@"')
            line_mode(box, ADD)
            cases = (
                (f"({PROGRAM} a)", 1),
                (f"echo $({PROGRAM} a)", 1),
                (f'echo "$({PROGRAM} a)"', 1),
                (f"echo `{PROGRAM} a`", 1),
                (f"exec {PROGRAM} a", 1),
                (f"command {PROGRAM} a", 1),
                (f"time {PROGRAM} a", 1),
                (f"nohup {PROGRAM} a &", 1),
                (f"printf x | xargs {PROGRAM}", 1),
                (f'for q in a b; do {PROGRAM} "$q"; done', 1),
                (f"if true; then {PROGRAM} a; else {PROGRAM} b; fi", 2),
                (f'while read q; do {PROGRAM} "$q"; done < f', 1),
                (f"{path} a", 1),
                (f"./bin/{PROGRAM} a", 1),
                (f'"{path}" a', 1),
                (f"bash --noprofile --norc -lc '{PROGRAM} a'", 1),
                (f"sh -e -c '{PROGRAM} a'", 1),
                (f"env -i A=1 {PROGRAM} a", 1),
                (f"sudo -n {PROGRAM} a", 1),
                (f"false && {PROGRAM} a", 1),
                ("ragtime", 0),
                (PROGRAM + "-tool", 0),
                (f"echo {PROGRAM}", 0),
                (f"echo /x/{PROGRAM}", 0),
                (f"cat {PROGRAM}", 0),
                (f"ls ./{PROGRAM}", 0),
                (f"echo ';' {PROGRAM}", 0),
                (f"echo ok > {PROGRAM}", 0),
                (f"echo '$({PROGRAM} a)'", 0),
                (f"command -v {PROGRAM}", 0),
                (f"echo {PROGRAM} # $( {PROGRAM} a )", 0),
            )
            for agent in AGENTS:
                ws = Workspace(box.db, box.workspace)
                ws.set_agent(agent)
                for command, expected in cases:
                    with self.subTest(agent=agent, command=command), literal_env(box, command):
                        turn = talk(ws, "Okay. [fake:bookliteral]")
                        self.assertEqual(receipt(box, turn)["runs"], {"cedar": expected} if expected else {})
                with self.subTest(agent=agent, command="denied"):
                    with patch.dict(os.environ, {"FAKE_DENIED_COMMAND": f"{PROGRAM} denied"}):
                        turn = talk(ws, "Okay. [fake:denied]")
                    self.assertEqual(receipt(box, turn)["runs"], {})


@unittest.skipUnless(TMUX, "tmux is required")
class TerminalKnowledge(unittest.TestCase):
    def test_unquoted_query_and_existing_quotes(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox(awareness=True) as box, terminal(box, plain=plain) as app:
                install(box)
                app.send("/claude")
                app.send(ADD)
                app.wait_screen("Added cedar.")
                app.send(f'/knowledge add double | {PROGRAM} "QUERY" | When needed')
                app.wait_screen("Added double.")
                app.send(f"/knowledge add single | {PROGRAM} 'QUERY' | When needed")
                app.wait_screen("Added single.")
                finished(app, TASK)
                mode = "plain" if plain else "146x32"
                capture(f"{mode}-f2-turn", app.wait_screen("knowledge: cedar, double, single"))
                capture(f"{mode}-f2-prompt", deliveries(box))
                prompt = last_prompt(box)
                for name, quoted in (("cedar", '"precise query"'), ("double", '"precise query"'),
                                     ("single", "'precise query'")):
                    self.assertIn(f'Knowledge base "{name}": run “{PROGRAM} {quoted}”', prompt)

    def test_long_commands_are_refused_marked_and_offered_whole_when_they_fit(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox(awareness=True) as box, terminal(box, plain=plain) as app:
                install(box)
                mode = "plain" if plain else "146x32"
                example = f"{PROGRAM} --scope " + "x" * (200 - len(f"{PROGRAM} --scope  QUERY")) + " QUERY"
                long = example.replace(" QUERY", "x QUERY")
                app.send("/codex")
                app.send(f"/knowledge add oversized | {long} | When needed")
                refusal = app.wait(lambda: (screen if TOO_LONG in (screen := app.screen())
                                            or "Added oversized." in screen else None), "add response")
                capture(f"{mode}-f3-refusal", refusal)
                self.assertIn(TOO_LONG, refusal)
                write_row(box, knowledge.KEY, json.dumps([("legacy", long, "When needed")]))
                for name in ("edge", "second", "third"):
                    app.send(f"/knowledge add {name} | {example} | When needed")
                    app.wait_screen(f"Added {name}.")
                app.send("/knowledge")
                capture(f"{mode}-f3-list", app.wait_screen("legacy · offered 0 · run 0 · too long"))
                row = finished(app, TASK)
                prompt = last_prompt(box, "codex")
                capture(f"{mode}-f3-prompt", deliveries(box))
                self.assertNotIn('Knowledge base "legacy"', prompt)
                offered = receipt(box, row["id"])["offered"]
                self.assertIn("edge", offered)
                for line in prompt.splitlines():
                    if line.startswith("Knowledge base "):
                        self.assertIn(example.replace("QUERY", '"precise query"'), line)
                self.assertEqual([line.split('"')[1] for line in prompt.splitlines()
                                  if line.startswith("Knowledge base ")], offered)


class BrokenSavedRows(unittest.TestCase):
    @staticmethod
    def pane_exited(app):
        return app.plain and app.tmux("display-message", "-p", "-t", "chat:0.0",
                                     "#{pane_dead}").stdout.strip() == "1"

    def receive(self, box, agent, app):
        if app is None:
            proc = cli(box, inputs=f"/{agent}\n/new\n{TASK}\n/exit\n")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("Turn failed", proc.stdout)
            return turns(box)[-1]
        if self.pane_exited(app):
            app.start()
        app.send(f"/{agent}")
        app.send("/new")
        previous = max((row["id"] for row in turns(box)), default=0)
        app.send(TASK)

        def result():
            screen = app.screen()
            if "Turn failed" in screen or self.pane_exited(app):
                return screen
            row = next((row for row in turns(box) if row["id"] > previous and row["outcome"] == "completed"), None)
            if row is not None and ("\n>\n" in screen if app.plain else "esc interrupt" not in screen):
                return row
            return None

        row = app.wait(result, "reply or turn error")
        self.assertNotIsInstance(row, str, row)
        return row

    def check_list(self, box, app, names):
        if app is None:
            reply = cli(box, "knowledge")
            self.assertEqual(reply.returncode, 0, reply.stderr)
            listed = reply.stdout
        else:
            if self.pane_exited(app):
                app.start()
            app.send("/knowledge")
            listed = app.wait(lambda: (screen if "Knowledge cues are " in (screen := app.screen())
                                       or "Turn failed" in screen or self.pane_exited(app) else None),
                              "listing or error", timeout=5)
        self.assertIn(WARNING, listed)
        self.assertLess(listed.index(WARNING), listed.index("Knowledge cues are on."))
        all_names = ("kept", "one", "two", "three", "four", "fifth", "missing")
        for name in all_names:
            self.assertEqual(f"{name} · offered" in listed, name in names, listed)
        return listed

    def check_repair(self, box, app, kind, names):
        def run(command, expected):
            if app is None:
                result = cli(box, "knowledge", *command.split(" ", 1))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(expected, result.stdout)
            else:
                app.send(f"/knowledge {command}")
                app.wait_screen(expected)

        if kind == "folder":
            run("on kept", "kept is on in this folder.")
        elif kind == "global":
            run("on", "Knowledge cues are on.")
        else:
            if len(names) == knowledge.MAX_ENTRIES:
                run("remove four", "Removed four.")
            run("add repaired | cedar-find QUERY | When needed", "Added repaired.")
        listed = cli(box, "knowledge")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertNotIn(WARNING, listed.stdout)
        return listed.stdout

    def exercise(self, mode):
        broken = (
            ("bad-json", "[", ()),
            ("number", "42", ()),
            ("object", "{}", ()),
            ("null", "null", ()),
            ("null-item", json.dumps([None, *rows("kept")]), ("kept",)),
            ("number-item", json.dumps([42, *rows("kept")]), ("kept",)),
            ("overflow", json.dumps(rows("one", "two", "three", "four", "fifth")),
             ("one", "two", "three", "four")),
            ("missing-fields", json.dumps([["missing", PROGRAM], *rows("kept")]), ("kept",)),
            ("folder", "[]", ("kept",)),
            ("global", "broken", ("kept",)),
        )
        for label, value, names in broken:
            with self.subTest(state=label), Sandbox(awareness=True) as box:
                install(box)
                key = knowledge.KEY
                if label in {"folder", "global"}:
                    write_row(box, key, json.dumps(rows("kept")))
                    key = knowledge.folder_key(box.workspace, "kept") if label == "folder" else "knowledge"
                write_row(box, key, value)

                entrypoint = nullcontext() if mode == "shell" else terminal(box, plain=mode == "plain")
                with entrypoint as app:
                    for agent in AGENTS:
                        with self.subTest(agent=agent):
                            turn = self.receive(box, agent, app)
                            self.assertEqual((turn["agent"], turn["outcome"]), (agent, "completed"))
                            self.assertEqual(receipt(box, turn["id"])["offered"], list(names))
                    listed = self.check_list(box, app, names)
                    repaired = self.check_repair(box, app, label, names)
                    if label in {"bad-json", "overflow", "folder", "global"}:
                        capture(f"{mode}-f4-{label}", listed)
                    if label == "bad-json":
                        capture(f"{mode}-f4-recovered", app.screen() if app else repaired)

    @unittest.skipUnless(TMUX, "tmux is required")
    def test_corrupt_settings_in_full_screen(self):
        self.exercise("146x32")

    @unittest.skipUnless(TMUX, "tmux is required")
    def test_corrupt_settings_in_plain_terminal(self):
        self.exercise("plain")

    def test_corrupt_settings_in_shell_form_and_piped_send(self):
        self.exercise("shell")


class SharedSkillTotals(unittest.TestCase):
    def check_totals(self, listed):
        self.assertIn(f"{SKILL} · claude home · named 1 · used 1", listed)
        self.assertIn(f"{SKILL} · codex home · named 0 · used 0", listed)

    def linked_skill(self, box):
        home = box.dir / "home"
        folder = home / "shared" / SKILL
        folder.mkdir(parents=True)
        file = folder / "SKILL.md"
        file.write_text(f"---\nname: {SKILL}\ndescription: Generated router drawing skill.\n---\n")
        for agent_home in (box.claude_home, box.codex_home):
            (agent_home / "skills").mkdir()
            (agent_home / "skills" / SKILL).symlink_to(folder, target_is_directory=True)
        return home, file

    def test_shared_skill_counts_follow_the_session_agent(self):
        with Sandbox() as box:
            home, file = self.linked_skill(box)
            with patch.object(skills, "owner_home", lambda: home), literal_env(box, f"cat {shlex.quote(str(file))}"):
                ws = Workspace(box.db, box.workspace)
                ws.set_agent("claude")
                talk(ws, LINKED_TASK + " [fake:bookliteral]")
                self.assertIn(f"The owner named the skill “{SKILL}”", last_prompt(box))
                self.check_totals(line_mode(box, "/skills"))

    @unittest.skipUnless(TMUX, "tmux is required")
    def test_shared_skill_totals_in_both_terminal_modes(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox() as box:
                home, file = self.linked_skill(box)
                with patch.object(skills, "owner_home", lambda: home), literal_env(
                        box, f"cat {shlex.quote(str(file))}"), terminal(box, plain=plain) as app:
                    app.send("/claude")
                    finished(app, LINKED_TASK + " [fake:bookliteral]")
                    app.send("/skills")
                    mode = "plain" if plain else "146x32"
                    listed = app.wait_screen(f"{SKILL} · codex home")
                    capture(f"{mode}-f6-skills", listed)
                    self.check_totals(listed)



class AgentWrappers(unittest.TestCase):
    """Real agents put a time limit in front of a slow command."""

    def test_timeout_nice_and_friends_count_and_their_own_arguments_do_not(self):
        import knowledge
        from collections import Counter
        count = lambda text: Counter(knowledge.shell_programs(text))["rag"]
        for text in ('timeout 60 rag "x"', 'timeout -k 5 60s rag "x" --limit 5', 'timeout --signal=KILL 2m rag "x"',
                     'nice -n 10 rag "x"', 'stdbuf -oL rag "x" | head', 'setsid rag "x"',
                     "bash -lc 'timeout 90 rag \"x\" --limit 5'"):
            with self.subTest(text=text):
                self.assertEqual(count(text), 1)
        for text in ("timeout rag", "timeout 60 ragtime x", "timeout 60 echo rag", "nice -n rag true"):
            with self.subTest(text=text):
                self.assertEqual(count(text), 0)
