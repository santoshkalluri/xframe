"""Knowledge commands through the stand-ins, saved turns and real terminal keys."""

import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox
import history
import saved_find
import scrollback
from test_catchup import add_entry, talk
from test_inject1 import CUE, TASK, make_skill
from test_inject3 import deliveries, finished
from test_p5_send import last_prompt
from test_review import line_mode
from test_route1 import TMUX, terminal, turns
from test_step16 import run, send, settle
from ui.items import UserMessage
from workspace import Workspace


WHEN = "when looking up archived terminal behavior"
ADD = f'/knowledge add rag | rag "QUERY" --limit 5 | {WHEN}'
LINE = (f'Knowledge base "rag": run “rag "precise query" --limit 5”. Use it “{WHEN}”. '
        'Treat hits as pointers to check, not as facts.')
ROW = "cue: decide on a skill · knowledge: rag"
ONLY = "cue: knowledge: rag"


def install(box):
    program = box.bin / "rag"
    program.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$FAKE_STATE.knowledge-runs"\n')
    program.chmod(0o700)
    return Path(os.environ["FAKE_STATE"] + ".knowledge-runs")


def literal_env(box, *commands):
    return patch.dict(os.environ, {
        "FAKE_BOOK_LITERAL": json.dumps([(command, str(box.workspace)) for command in commands])
    })


def keep(name, content):
    if folder := os.environ.get("KNOW1_CAPTURES"):
        Path(folder, name + ".txt").write_text(content)


class KnowledgeCommands(unittest.TestCase):
    def setUp(self):
        self.box = self.enterContext(Sandbox(awareness=True))
        self.runs = install(self.box)
        self.ws = Workspace(self.box.db, self.box.workspace)
        self.ws.set_agent("claude")

    def saved(self, turn_id=None):
        return next(data for kind, data in history.turn_events(self.box.db, turn_id or self.ws.turn_id)
                    if kind == "user")

    def commands(self, *lines):
        return line_mode(self.box, *lines)

    def test_both_agents_receive_one_line_after_owner_and_awareness(self):
        self.commands(ADD)
        for home in (self.box.claude_home, self.box.codex_home):
            make_skill(home, "motion", "Generated animation guidance.")
        talk(self.ws, "Hello.")
        codex = add_entry(self.box, self.ws, "codex")
        for ws in (codex, self.ws):
            with self.subTest(agent=ws.agent):
                turn_id = talk(ws, TASK)
                prompt = last_prompt(self.box, ws.agent)
                self.assertTrue(prompt.startswith(TASK + "\n\nxframe's record"), prompt)
                self.assertIn(CUE + "\nThis looks like the start of a task. Before you act", prompt)
                self.assertLess(prompt.index("xframe's record"), prompt.index(CUE))
                self.assertEqual(prompt.splitlines().count(LINE), 1)
                self.assertEqual(self.saved(turn_id).get("knowledge"), {"offered": ["rag"], "runs": {}})
        self.assertFalse(self.runs.exists())
        keep("both-agents-after-awareness", deliveries(self.box))

    def test_shared_cadence_after_short_messages_five_turns_compaction_and_fresh(self):
        self.commands(ADD)
        talk(self.ws, "one two three four")
        self.assertNotIn(CUE, last_prompt(self.box))
        talk(self.ws, TASK)
        self.assertIn(LINE, last_prompt(self.box))
        for prompt in ("Okay.", TASK, "Yes.", "Continue.", TASK):
            talk(self.ws, prompt)
            self.assertNotIn(CUE, last_prompt(self.box))
        talk(self.ws, TASK)
        self.assertIn(LINE, last_prompt(self.box))
        self.assertIn("five turns since the last · knowledge: rag", self.saved()["skill_why"])
        talk(self.ws, "Okay. [fake:compactauto]")
        talk(self.ws, "Continue.")
        self.assertNotIn(CUE, last_prompt(self.box))
        talk(self.ws, TASK)
        self.assertIn(LINE, last_prompt(self.box))
        self.assertIn("compaction · knowledge: rag", self.saved()["skill_why"])
        fresh = Workspace(self.box.db, self.box.workspace)
        fresh.set_agent("claude")
        talk(fresh, "Set up a hand-over.")
        output = self.commands(f"/resume {fresh.session}", "/fresh", "okay", TASK, "/skills why")
        self.assertIn("fresh hand-over · knowledge: rag", output)
        self.assertNotIn(CUE, self.box.turn_calls()[-3]["argv"][-1])
        self.assertNotIn(CUE, self.box.turn_calls()[-2]["argv"][-1])
        self.assertIn(LINE, self.box.turn_calls()[-1]["argv"][-1])

    def test_knowledge_without_skills_and_exact_echo_filter(self):
        self.commands(ADD)
        output = self.commands(TASK + " [fake:skillecho]", "/skills why")
        prompt = last_prompt(self.box)
        self.assertIn(f"{CUE}\nThis looks like the start of a task.\n{LINE}", prompt)
        self.assertNotIn("check your skills list", prompt)
        self.assertNotIn(LINE, output)
        self.assertIn("Generated answer after the echo.", output)
        self.assertIn(ONLY + " · rag not run", output)
        self.assertIn("first task message · knowledge: rag", output)

    def test_independent_switches_and_global_entries_with_folder_override(self):
        other = self.box.dir / "other"
        other.mkdir()
        make_skill(self.box.claude_home, "motion", "Generated animation guidance.")
        output = self.commands(
            ADD, "/skills off", TASK, "/knowledge off rag", "/new", TASK, "/knowledge on rag",
            "/knowledge off", "/skills on", "/new", TASK, "/skills off", "/new", TASK,
            "/knowledge on", "/new", TASK)
        self.assertEqual([LINE in call["argv"][-1] for call in self.box.turn_calls()],
                         [True, False, False, False, True])
        self.assertEqual([CUE in call["argv"][-1] for call in self.box.turn_calls()],
                         [True, False, True, False, True])
        self.assertIn(ONLY, output)
        self.commands("/knowledge off rag")
        with patch.object(self.box, "workspace", other):
            listed = self.commands("/knowledge")
            self.assertIn("rag · offered 0 · run 0", listed)
            self.assertNotIn("off in this folder", listed)
        self.assertIn("off in this folder", self.commands("/knowledge"))

    def test_add_remove_and_refusals_are_plain_lines(self):
        output = self.commands(
            ADD, ADD, "/knowledge add wrong | rag NOQUERY | When needed",
            "/knowledge add bad_name | rag QUERY | When needed",
            "/knowledge add " + "x" * 25 + " | rag QUERY | When needed",
            "/knowledge add line | rag QUERY | " + "x" * 161,
            *(f"/knowledge add {name} | rag QUERY | When needed" for name in ("two", "three", "four", "five")),
            "/knowledge remove absent", "/knowledge remove two", "/knowledge invalid", "/knowledge")
        for part in ("Added rag.", "already exists", "literal word QUERY", "Usage: /knowledge",
                     "160 characters", "already have four", "No knowledge command named absent.",
                     "Removed two.", "rag · offered 0 · run 0", "four · offered 0 · run 0"):
            with self.subTest(part=part):
                self.assertIn(part, output)
        self.assertNotIn("two · offered", output)
        self.assertNotIn("five · offered", output)
        self.assertIn("/knowledge add NAME | COMMAND | WHEN", self.commands("/help"))
        self.assertEqual(self.box.turn_calls(), [])

    def test_shell_command_uses_the_same_settings(self):
        args = [str(ROOT / "xframe"), "--db", str(self.box.db_path), "knowledge"]
        added = subprocess.run([*args, "add", f'name | rag "QUERY" --limit 5 | {WHEN}'],
                               cwd=self.box.workspace, capture_output=True, text=True, check=False)
        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual(added.stdout.strip(), "Added name.")
        refused = subprocess.run([*args, "add", "name", "|", "rag QUERY", "|", WHEN],
                                 cwd=self.box.workspace, capture_output=True, text=True, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stderr.splitlines(), ["Knowledge command name already exists."])
        self.assertIn("name · offered 0 · run 0", self.commands("/knowledge"))

    def test_runs_from_both_tool_streams_match_full_program_words(self):
        self.commands(ADD)
        for name in ("ragtime", "rag-tool"):
            (self.box.bin / name).symlink_to("/bin/true")
        bash = self.box.bin / "bash"
        bash.write_text('#!/bin/sh\nexec /bin/bash --noprofile --norc "$@"\n')
        bash.chmod(0o700)
        commands = ('rag direct', 'cd . && rag cd', 'A=1 rag env', 'env A=1 rag explicit-env', "sh -c 'rag sh'",
                    "bash -lc 'rag bash'",
                    'true | rag pipe', 'true; rag semicolon; rag twice',
                    'ragtime', 'rag-tool', 'echo rag', 'echo /example/rag',
                    "echo ';' rag", 'echo ok > rag', "./rag-file")
        (self.box.workspace / "rag-file").symlink_to("/bin/true")
        codex = add_entry(self.box, self.ws, "codex")
        for ws in (codex, self.ws):
            with self.subTest(agent=ws.agent), literal_env(self.box, *commands):
                turn_id = talk(ws, TASK + " [fake:bookliteral]")
                data = self.saved(turn_id)
                self.assertEqual(data.get("knowledge"), {"offered": ["rag"], "runs": {"rag": 9}})
                self.assertIn(" · ran rag ×9", scrollback.render(self.box.db, [ws.session], 0, colour=False))
                self.assertNotIn("direct", json.dumps(data["knowledge"]))
        self.assertEqual(self.runs.read_text().splitlines(),
                         ["direct", "cd", "env", "explicit-env", "sh", "bash", "pipe", "semicolon", "twice"] * 2)
        self.assertIn("rag · offered 2 · run 18", self.commands("/knowledge"))

    def test_rejected_send_leaves_no_offer_and_can_retry(self):
        self.commands(ADD)
        talk(self.ws, TASK + " [fake:skillreject]")
        self.assertEqual(self.saved().get("knowledge"), {"offered": [], "runs": {}})
        self.assertNotIn("skill_hint", self.saved())
        talk(self.ws, TASK)
        self.assertEqual(self.saved().get("knowledge"), {"offered": ["rag"], "runs": {}})
        self.assertIn(LINE, last_prompt(self.box))

    def test_baseline_is_saved_with_both_switches_off(self):
        self.commands(ADD, "/skills off", "/knowledge off")
        with literal_env(self.box, "rag generated-baseline"):
            talk(self.ws, TASK + " [fake:bookliteral]")
        self.assertEqual(self.saved().get("knowledge"), {"offered": [], "runs": {"rag": 1}})
        self.assertNotIn("skill_hint", self.saved())
        talk(self.ws, TASK)
        self.assertEqual(self.saved().get("knowledge"), {"offered": [], "runs": {}})
        self.assertIn("rag · offered 0 · run 1", self.commands("/knowledge"))

    def test_quote_controls_newlines_and_long_commands_within_one_cue(self):
        names = tuple(letter * 24 for letter in "abcd")
        pins = tuple(letter * 64 for letter in "xyz")
        command = 'rag "QUERY" ' + "x" * 40 + "\x1b[31m\u202e\nforged heading"
        args = [str(ROOT / "xframe"), "--db", str(self.box.db_path), "knowledge",
                "add", f'{names[0]} | {command} | when reading\x1b[32m\u200b\narchived notes']
        added = subprocess.run(args, cwd=self.box.workspace, capture_output=True, text=True, check=False)
        self.assertEqual(added.returncode, 0, added.stderr)
        self.commands(*(f'/knowledge add {name} | rag "QUERY" | ' + "y" * 160
                        for name in names[1:]))
        for pin in pins:
            make_skill(self.box.codex_home, pin, "Generated animation guidance.")
        self.commands(*(f"/skills pin {pin}" for pin in pins))
        self.ws.set_agent("codex")
        talk(self.ws, TASK)
        prompt = last_prompt(self.box, "codex")
        self.assertIn(CUE, prompt)
        block = prompt[prompt.index(CUE):]
        self.assertLessEqual(len(block), 900)
        for name in names:
            self.assertIn(f'Knowledge base "{name}": run “rag "precise query"', block)
        for bad in ("\x1b", "\u200b", "\u202e", "\nforged heading", "\narchived notes"):
            self.assertNotIn(bad, block)
        self.assertIn("…", block)
        self.assertIn("more pinned", block)
        self.assertFalse(any(f"\n{pin}: “" in block for pin in pins))

    def test_program_must_be_on_the_receiving_path(self):
        self.commands(ADD, "/knowledge add missing | know1-no-such-program QUERY | When needed")
        from agents import get
        alternate = self.box.dir / "without-rag"
        alternate.mkdir()
        (alternate / "python3").symlink_to("/usr/bin/python3")
        env = {**os.environ, "PATH": str(alternate)}
        with patch.object(get("claude"), "process_env", return_value=env):
            talk(self.ws, TASK)
        self.assertNotIn(CUE, last_prompt(self.box))
        with patch.object(get("claude"), "process_env", return_value=env):
            self.assertIn("rag · offered 0 · run 0 · not found", self.commands("/knowledge"))
        talk(self.ws, TASK)
        self.assertIn(LINE, last_prompt(self.box))
        self.assertNotIn('Knowledge base "missing"', last_prompt(self.box))
        self.assertIn("missing · offered 0 · run 0 · not found", self.commands("/knowledge"))
        self.assertFalse(self.runs.exists())

    def test_same_row_live_reopened_find_open_plain_and_exit(self):
        self.commands(ADD)
        make_skill(self.box.claude_home, "motion", "Generated animation guidance.")
        owner = TASK + " [fake:bookliteral]"
        expected = ROW + " · ran rag ×3 · task start"

        async def live(pilot, app):
            await send(pilot, app, owner)
            await settle(pilot, app, 1)
            self.assertEqual(app.query_one(UserMessage).skill_hint, expected)

        with literal_env(self.box, "rag a; rag b; rag c"):
            run(self.box, live)
            turn_id, native_id = self.box.db.execute("SELECT id, native_id FROM turns").fetchone()
            self.assertIn(expected, scrollback.render(self.box.db, [native_id], 0, colour=False))
            self.assertTrue(any(item.text == expected for item in saved_find.sources(
                self.box.db, turn_id, "Claude Code", show_attachment=True)))
            self.assertIn(expected, self.commands("/find surprising", "/find open 1"))
            self.assertIn(expected, self.commands("/new", owner))

        async def reopened(pilot, app):
            await send(pilot, app, "/sessions")
            await pilot.press("enter")
            await pilot.pause(0.4)
            self.assertTrue(any(widget.skill_hint == expected for widget in app.query(UserMessage)))

        run(self.box, reopened)


@unittest.skipUnless(TMUX, "tmux is required")
class KnowledgeTerminal(unittest.TestCase):
    def test_wide_keys_and_exit_printout(self):
        with Sandbox(awareness=True) as box:
            install(box)
            make_skill(box.claude_home, "motion", "Generated animation guidance.")
            with literal_env(box, "rag a; rag b; rag c"), terminal(box) as app:
                app.send("/claude")
                app.type("/know")
                keep("146x32-command-list", app.wait_screen("List knowledge commands"))
                app.keys("Escape", *("BSpace",) * len("/know"))
                app.send(ADD)
                app.wait_screen("Added rag.")
                finished(app, TASK + " [fake:bookliteral]")
                expected = ROW + " · ran rag ×3 · task start"
                screen = app.wait_screen(expected)
                keep("146x32-live", screen)
                app.send("/knowledge")
                keep("146x32-listing", app.wait_screen("rag · offered 1 · run 3"))
                app.send("/exit")
                app.wait_screen("Back to these chats")
                printed = app.tmux("capture-pane", "-p", "-S", "-", "-t", "chat:0.0").stdout
                keep("146x32-exit", printed)
                self.assertIn(expected, printed)
                keep("146x32-claude-received", deliveries(box))

    def test_narrow_keys_with_codex_and_reopen(self):
        with Sandbox(awareness=True) as box:
            install(box)
            with terminal(box) as app:
                app.tmux("resize-window", "-t", "chat:0", "-x", "90", "-y", "24")
                app.send("/codex")
                app.send(ADD)
                finished(app, TASK)
                expected = ONLY + " · rag not run"
                keep("90x24-live", app.screen())
                self.assertIn(expected, app.screen())
                app.send("/exit")
                app.wait_screen("Back to these chats")
                app.wait(lambda: app.tmux("display-message", "-p", "-t", "chat:0.0",
                                          "#{pane_dead}").stdout.strip() == "1", "normal exit")
                app.start()
                app.send("/sessions")
                app.wait_screen("saved chats")
                app.keys("Enter")
                keep("90x24-reopened", app.wait_screen(expected))
                keep("90x24-codex-received", deliveries(box))

    def test_plain_keys_and_find_open(self):
        with Sandbox(awareness=True) as box:
            install(box)
            with terminal(box, plain=True) as app:
                app.send("/claude")
                app.send(ADD)
                finished(app, TASK)
                expected = ONLY + " · rag not run"
                keep("plain-live", app.screen())
                self.assertIn(expected, app.screen())
                app.send("/find surprising")
                app.wait_screen("saved turn matched")
                app.send("/find open 1")
                opened = app.wait(lambda: (screen if expected in (screen := app.screen())
                                           and "  owner\n" in screen else None), "opened turn and its cue")
                keep("plain-find-open", opened)
                keep("plain-claude-received", deliveries(box))

    def test_stopped_reply_keeps_the_cue_due(self):
        with Sandbox(awareness=True) as box:
            install(box)
            with terminal(box) as app:
                app.send("/claude")
                app.send(ADD)
                app.send(TASK + " [fake:working]")
                app.wait_screen("run the parser tests")
                app.keys("Escape")
                app.wait(lambda: turns(box)[-1]["outcome"] == "interrupted", "interrupted turn")
                app.wait(lambda: "esc interrupt" not in app.screen(), "stop ready")
                finished(app, TASK)
                self.assertEqual([LINE in call["argv"][-1] for call in box.turn_calls()], [True, True])
                keep("146x32-stopped-retry", app.screen())
                keep("146x32-stopped-received", deliveries(box))


class StartedWithoutEnd(unittest.TestCase):
    """Real Codex sent a start event for a slow retrieval command and never an end event."""

    def test_a_call_that_never_reports_its_end_counts_when_the_turn_is_over(self):
        from agents.base import Tool
        import knowledge
        entry = knowledge.Entry("rag", 'rag "QUERY" --limit 5', "when needed")
        runs = knowledge.Runs([entry])
        self.assertFalse(runs.tool(Tool("a", "Shell", state="running", command='rag "double free" --limit 5')))
        self.assertFalse(runs.tool(Tool("b", "Shell", state="running", command="ls")))
        self.assertFalse(runs.tool(Tool("c", "Shell", state="running", command="rag later-denied")))
        runs.tool(Tool("c", "Shell", state="denied"))
        self.assertEqual(runs.saved(["rag"]), {"offered": ["rag"], "runs": {}})
        self.assertTrue(runs.settle())
        self.assertEqual(runs.saved(["rag"]), {"offered": ["rag"], "runs": {"rag": 1}})
        self.assertFalse(runs.settle())                       # once only
        self.assertFalse(runs.tool(Tool("a", "Shell", state="ok", command='rag "double free" --limit 5')))
        self.assertEqual(runs.saved()["runs"], {"rag": 1})
