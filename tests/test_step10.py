"""Step 10: usage you can read at a glance (named bars for both agents at the bottom), and one
command per agent instead of /agents."""

import asyncio
import contextlib
import os
import re
import time
import unittest

from helpers import Sandbox

import agents  # noqa: E402
import usage  # noqa: E402
from test_app import plain_screen, ready, send, until  # noqa: E402
from ui.app import XframeApp  # noqa: E402
from ui.items import Line, bar_cells  # noqa: E402


def notes(app):
    return " ".join(str(line.text) for line in app.query(Line))


def run_app(box, scenario, size=(140, 40)):
    async def main():
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]), timeout=60)
            await pilot.pause(1.2)               # the start-up usage read (fake Codex app server)
            return await scenario(pilot, app)
    return asyncio.run(main())


def store(box, agent, *rows, age=0):
    usage.initialize(box.db)
    usage.store(box.db, agent, [{"window": w, "percent": p, "resets_at": r, "status": s, "plan": "max"}
                                for w, p, r, s in rows], "stream")
    if age:
        box.db.execute("UPDATE usage SET observed=? WHERE agent=?", (time.time() - age, agent))
        box.db.commit()


class OtherWindows(unittest.TestCase):
    """The owner's real Claude also reports "seven_day_overage_included" (the fake replays it):
    the footer keeps to week and 5 hours unless another window is at its limit; /usage lists
    every window with a plain label in one wide column."""

    def run_turn(self, **env):
        with Sandbox(FAKE_CLAUDE_UTIL="0.12", **env) as box:
            async def scenario(pilot, app):
                await send(pilot, app, "hi")
                bottom = footer(plain_screen(app))
                app.composer.set_value("/usage")
                await pilot.press("enter")
                await pilot.pause(0.4)
                return bottom, plain_screen(app)
            return run_app(box, scenario, size=(200, 40))

    def test_footer_and_usage(self):
        bottom, report = self.run_turn()
        self.assertRegex(bottom, r"Claude Code  week ▰▱{9} 12% used · resets")
        self.assertRegex(report, r"Claude Code\s+week\s+▰{2}▱{18}\s+12% used · resets")
        self.assertNotIn("overage", bottom)
        self.assertNotIn("seven day", report)                     # never the raw key turned into words
        self.assertNotIn("other limit", report)                   # under 80%: not listed at all

    def test_a_limit_is_never_left_out(self):
        bottom, report = self.run_turn(FAKE_CLAUDE_OVERAGE_UTIL="0.97")
        self.assertRegex(bottom, r"other limit \(seven_day_overage_included\) ▰{9}▱ 97% used")
        week = next(l for l in report.splitlines() if "12% used" in l)
        other = next(l for l in report.splitlines() if "other limit (seven_day_overage_included)" in l)
        self.assertEqual(week.index("▰"), other.index("▰"))       # one column, wide enough
        self.assertIn("97% used", other)


class Bars(unittest.TestCase):
    """A7: honest at the edges."""

    def test_edges(self):
        self.assertEqual(bar_cells(0, 20), 0)                 # 0%: no filled cell
        for percent in (0.5, 1, 2, 4):
            self.assertGreaterEqual(bar_cells(percent, 20), 1)    # 1-4%: visibly more than nothing
        self.assertEqual(bar_cells(50, 20), 10)
        for percent in (95, 99, 99.9):
            self.assertEqual(bar_cells(percent, 20), 19)      # almost full is not full
        self.assertEqual(bar_cells(100, 20), 20)
        self.assertEqual(bar_cells(60, 20, limited=True), 20)  # the agent says the limit is reached
        for percent in (0.4, 1, 3):
            self.assertGreaterEqual(bar_cells(percent, 8), 1)
            self.assertLess(bar_cells(percent, 8), 8)


def footer(screen):
    return screen.splitlines()[-1]


class FooterUsage(unittest.TestCase):
    """Usage of BOTH agents on the second footer line, each with its name, words not codes."""

    def test_rows(self):
        now = time.time()
        with Sandbox(FAKE_CODEX_RATE="fivehour") as box:
            store(box, "claude", ("7d", 34, now + 3 * 86400, "allowed"), ("5h", 3, now + 3600, "allowed"),
                  age=3 * 3600)

            async def scenario(pilot, app):
                welcome = plain_screen(app)
                app.composer.set_value("/usage")
                await pilot.press("enter")
                await pilot.pause(0.3)
                return welcome, plain_screen(app)
            welcome, report = run_app(box, scenario, size=(220, 40))
            line = footer(welcome)
            self.assertRegex(line, r"Claude Code  week ▰{3}▱{7} 34% used · resets \w{3} \d\d:\d\d  "
                                   r"5 hours ▰▱{9} 3% used")
            self.assertRegex(line, r"Codex  week ▰{8}▱{2} 82% left")
            agents_line = next(l for l in welcome.splitlines() if "Codex 0.167.0" in l)
            self.assertNotIn("%", agents_line)                           # numbers left the agents lines
            self.assertNotRegex(welcome, r"\b7d\b")       # (a temp folder name may hold "7d")
            self.assertRegex(report, r"week\s+▰{7}▱{13}\s+34% used .*plan max\s+from its replies")

    def test_no_reading_reset_and_limit(self):
        now = time.time()
        with Sandbox(FAKE_CODEX_RATE="error") as box:
            store(box, "codex", ("7d", 97, now - 3600, "allowed"), ("5h", 100, now + 1800, "rejected"))

            async def scenario(pilot, app):
                return footer(plain_screen(app))
            line = run_app(box, scenario, size=(220, 40))
            self.assertIn("Claude Code  ▱▱▱▱▱▱▱▱▱▱ no reading yet", line)
            self.assertIn("week ▱▱▱▱▱▱▱▱▱▱ reset, no reading since", line)
            self.assertRegex(line, r"5 hours ▱{10} limit reached · resets \w{3} \d\d:\d\d")
            self.assertNotIn("97", line)                                 # never the old number

    def test_shrinks_in_order(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                seen = {}
                for width in range(160, 39, -3):
                    await pilot.resize_terminal(width, 30)
                    await pilot.pause(0.05)
                    seen[width] = footer(plain_screen(app))
                return seen
            seen = run_app(box, scenario, size=(160, 30))
            full = [w for w, l in seen.items() if "▰" in l and "resets" in l]
            bars = [w for w, l in seen.items() if "▰" in l and "resets" not in l]
            words = [w for w, l in seen.items() if "▰" not in l and "82% left" in l and " · Codex" not in l]
            short = [w for w, l in seen.items() if "82% left" in l and " · Codex" in l]
            self.assertTrue(full and bars and words and short, seen)
            self.assertGreater(min(full), max(bars))          # the reset times go first
            self.assertGreater(min(bars), max(words))         # then the bars
            self.assertGreater(min(words), max(short))
            for line in seen.values():
                self.assertIn("Claude Code", line)            # always both names
                if "82%" in line:
                    self.assertIn("Codex", line)

    def test_ascii_and_no_colour(self):
        for env in ({"XFRAME_ASCII": "1"}, {"NO_COLOR": "1"}):
            with self.subTest(env=env), Sandbox(**env) as box:
                async def scenario(pilot, app):
                    app.composer.set_value("/usage")
                    await pilot.press("enter")
                    await pilot.pause(0.3)
                    return plain_screen(app)
                screen = run_app(box, scenario, size=(220, 40))
                self.assertIn("Codex  week [########--] 82% left", footer(screen))
                self.assertIn("Claude Code  [----------] no reading yet", footer(screen))
                self.assertRegex(screen, r"week\s+\[#{16}-{4}\]\s+82% left")


class SlashAlwaysWorks(unittest.TestCase):
    """Item 1: with any list open, "/" on an empty filter closes it and opens the commands.
    Every command of the palette, one after another, no Esc in between."""

    def walk(self, box, with_tasks):
        import tasks
        if with_tasks:
            tasks.initialize(box.db)
            tasks.create(box.db, "write the README", str(box.workspace), "claude")

        async def scenario(pilot, app):
            ran, palette_seen = [], []
            real = app.command

            async def logged(name, argument):
                ran.append(name)
                return await real(name, argument)
            app.command = logged
            names = [c.value for c in app.palette().choices if c.value not in ("/exit", "/native")]
            for name in [*names, "/tasks", "/sessions", "/model", "/tasks"]:
                await pilot.press("/")
                await pilot.pause(0.1)
                palette_seen.append(app.chooser.is_open and app.chooser.picker.kind == "palette")
                await pilot.press(*name[1:], "enter")
                await pilot.pause(0.4)
            return names, ran, palette_seen
        return run_app(box, scenario)

    def test_every_command_in_a_row(self):
        for with_tasks in (False, True):
            with self.subTest(with_tasks=with_tasks), Sandbox() as box:
                names, ran, seen = self.walk(box, with_tasks)
                self.assertTrue(all(seen), list(zip([*names, "/tasks", "/sessions", "/model", "/tasks"], seen)))
                # A row such as "/evidence structure" runs its command with the rest as the argument.
                self.assertEqual(ran, [name.split()[0] for name in [*names, "/tasks", "/sessions", "/model", "/tasks"]])

    def test_a_list_with_nothing_to_pick_does_not_open(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press(*"/sessions", "enter")
                await pilot.pause(0.3)
                return app.chooser.is_open, notes(app)
            is_open, said = run_app(box, scenario)
            self.assertFalse(is_open)
            self.assertIn("No saved chats yet. Send a message to start one.", said)


import test_tmux  # noqa: E402


class FastCommandsWithAListOpen(unittest.TestCase):
    """A whole command arriving in one write ("/help" Enter in one send, as over SSH) while any
    list is open runs that command, never a row of the old list. In the two one-line prompts
    ("+ new job", the review line) a leading "/" is plain text, and their hint says so."""
    R = test_tmux.RealTerminalTest
    setUp, tmux, screen, wait_for, keys, started = R.setUp, R.tmux, R.screen, R.wait_for, R.keys, R.started
    HELP_ROW = re.compile(r"ctrl\+t\s+open the chosen agent in its own window")

    def fast(self, *keys):
        self.keys(*keys)                 # one tmux call: the keys reach XFRAME together

    def ran_help(self):
        screen = self.wait_for(self.HELP_ROW, 10)
        self.assertRegex(screen, r"/tasks\s+the jobs, and the card that waits for you")
        self.assertNotIn("no match for", screen)
        return screen

    def test_every_kind_of_list(self):
        import json as _json
        with Sandbox() as box, self.started(box, size=(130, 45)):
            self.wait_for(re.compile(r"new chat .*ready"))
            self.fast("hello", "Enter")                               # a saved chat for /sessions
            self.wait_for(re.compile(r"[●*]  (Claude Code|Codex)  [^\n]*  \d[\d.ms]*s(  | *[│|]? *$)", re.M))     # the reply's last line: it is over
            for opener, marker in (("/sessions", "saved chats"), ("/model", "Default"), ("/effort", "Default"),
                                   ("/tasks", "+ new job")):
                self.fast(opener, "Enter")
                self.assertNotRegex(self.wait_for(marker), self.HELP_ROW)
                self.fast("/help", "Enter")
                self.ran_help()
                self.fast("/new", "Enter")
                deadline = time.monotonic() + 15      # a clean window: the overview, no /help left
                while time.monotonic() < deadline and not (
                        "Claude Code and Codex. One window. One chat." in self.screen() and not self.HELP_ROW.search(self.screen())):
                    time.sleep(0.15)
                self.assertIn("Claude Code and Codex. One window. One chat.", self.screen())
                self.assertNotRegex(self.screen(), self.HELP_ROW)
            # a task card, then "/tasks" fast: the task list, not "no match"
            self.fast("/task write the README", "Enter")
            self.wait_for("open in Claude Code")
            self.fast("/tasks", "Enter")
            screen = self.wait_for("+ new job")
            self.assertNotIn("no match for", screen)
            self.fast("Escape")
            self.wait_for("Message Claude Code")  # the terminal has finished reading Esc before the next slash
            # /trust asks nothing (step 27): "/help" fast right after it runs /help
            (box.workspace / ".claude").mkdir()
            (box.workspace / ".claude" / "settings.json").write_text(_json.dumps({"model": "x"}))
            self.fast("/trust", "Enter")
            self.wait_for("nothing was changed")
            self.fast("/help", "Enter")
            self.ran_help()
            # the two one-line prompts: a leading "/" is the text itself
            self.fast("/tasks", "Enter")
            self.wait_for("+ new job")
            self.fast("Enter")                                        # "+ new job" (step: Phase 2)
            self.wait_for("a leading / is plain text here")
            self.fast("/help", "Enter")
            self.wait_for('plan for "/help"')                         # the text itself went to the agent
            self.fast("d")                                            # drop (Esc only closes its menu)
            self.wait_for("List dropped")
            self.fast("/tasks", "Enter")
            self.wait_for("write the README")
            self.fast("Down", "Enter")                                # the old card, under its heading
            self.wait_for(re.compile(r"task #1\s+open"))
            screen = self.wait_for("finish")
            self.fast("Down", "Down", "Enter")                        # finish: the review-line prompt
            self.wait_for("a leading / is plain text here")
            self.fast("/done", "Enter")
            self.wait_for("Review: /done")


class TabSwitchesAgent(unittest.TestCase):
    """A tapped Tab (no list open) selects the other agent for the next message. The window's
    one chat, its draft and the sessions stay as they are; nothing is replayed or re-headed.
    Allowed while a reply runs."""

    def test_flip_and_back_keeps_the_chat_and_the_draft(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "hello from claude")
                first = app.ws.session
                app.composer.set_value("my draft")
                await pilot.press("tab")
                await until(pilot, lambda: app.current == "codex", timeout=10)
                await pilot.press("escape")
                await pilot.pause(0.2)
                on_codex = (plain_screen(app), app.composer.text)
                app.composer.set_value("hello from codex")
                await pilot.press("enter")
                await until(pilot, lambda: app.turns_finished >= 2 and not app.running, timeout=15)
                await pilot.pause(0.2)
                codex_chat = app.ws.session
                app.composer.set_value("second draft")
                await pilot.press("tab")
                await until(pilot, lambda: app.current == "claude", timeout=10)
                await pilot.press("escape")
                await pilot.pause(0.3)
                back = (app.ws.session, plain_screen(app), app.composer.text)
                return first, on_codex, back, codex_chat, app.panes["codex"].ws.session
            first, on_codex, back, codex_chat, codex_after = run_app(box, scenario)
            self.assertNotIn("New chat with", on_codex[0])                # no header on a switch
            self.assertIn("hello from claude", on_codex[0])               # the one chat stays
            self.assertEqual(on_codex[1], "my draft")                     # one input: the draft stays
            self.assertEqual(back[0], first)                              # the same Claude session
            self.assertRegex(back[1], r"❯ hello from claude +→ Claude Code")
            self.assertRegex(back[1], r"❯ hello from codex +→ Codex")
            self.assertNotIn("Chat:", back[1])                            # not replayed
            self.assertEqual(back[2], "second draft")
            self.assertNotEqual(codex_chat, first)
            self.assertEqual(codex_after, codex_chat)                     # Codex keeps its session
            self.assertIn("tab agent", "".join(on_codex[0].splitlines()[-2:]))

    def test_allowed_while_a_reply_runs(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.composer.set_value("wait [fake:hang]")
                await pilot.press("enter")
                await until(pilot, lambda: app.ws.turn is not None, timeout=10)
                await pilot.press("tab")
                await until(pilot, lambda: app.current == "codex", timeout=10)    # the tap settles by itself
                await pilot.pause(0.3)
                running = app.panes["claude"].ws.busy
                footer = plain_screen(app).splitlines()[-2]
                await pilot.press("escape")                    # nothing waits: interrupts the reply
                await until(pilot, lambda: not app.panes["claude"].ws.busy, timeout=10)
                return running, app.current, footer
            running, current, footer = run_app(box, scenario)
            self.assertTrue(running)                                      # the reply ran on
            self.assertEqual(current, "codex")
            self.assertIn("Claude Code", footer)                          # the replying agent named


class AgentCommands(unittest.TestCase):
    """B: one command per registered agent, its state in the palette; /agents is gone."""

    def test_switch_refuse_and_hint(self):
        with Sandbox(agents=("claude", "codex"), FAKE_CODEX_LOGIN="out") as box:
            async def scenario(pilot, app):
                rows = {c.value: str(c.cells[1][0]) for c in app.palette().choices}
                for command in ("/codex", "/claude", "/agents", "/agent codex"):
                    app.composer.set_value(command)
                    await pilot.press("enter")
                    await pilot.pause(0.2)
                help_text = app.help_text()[0]
                return rows, notes(app), app.ws.agent, help_text
            rows, said, agent, help_text = run_app(box, scenario)
            self.assertEqual(rows["/claude"], "switch to Claude Code · ready (current)")
            self.assertEqual(rows["/codex"], "switch to Codex · not logged in")
            self.assertNotIn("/agents", rows)
            self.assertIn("Not switched: Codex is not logged in", said)
            self.assertIn("Claude Code is already selected.", said)
            self.assertIn("/agents is gone: switch agents with /claude or /codex", said)
            self.assertIn("/agent is gone: switch agents with /claude or /codex", said)
            self.assertEqual(agent, "claude")
            self.assertNotIn("/agents", help_text)
            self.assertIn("/codex", help_text)

    def test_not_installed_and_switching(self):
        with Sandbox(agents=("claude",)) as box:
            async def scenario(pilot, app):
                row = next(str(c.cells[1][0]) for c in app.palette().choices if c.value == "/codex")
                app.composer.set_value("/codex")
                await pilot.press("enter")
                await pilot.pause(0.2)
                return row, notes(app), app.ws.agent
            row, said, agent = run_app(box, scenario)
            self.assertEqual(row, "switch to Codex · not installed")
            self.assertIn("Not switched: Codex is not installed (not found in PATH or the usual install folders).", said)
            self.assertEqual(agent, "claude")
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press(*"/codex", "enter")
                await pilot.pause(0.3)
                return app.ws.agent, plain_screen(app)
            agent, screen = run_app(box, scenario)
            self.assertEqual(agent, "codex")
            self.assertIn("Message Codex", screen)

    def test_a_clashing_adapter_name_gets_a_suffix(self):
        """An adapter registered as "help" or "new" never takes over /help or /new: its command
        gets "-agent" added."""
        from echo_adapter import Echo
        for name in ("help", "new"):
            adapter = type("Clash", (Echo,), {"id": name, "name": f"Agent {name}"})()
            agents.register(adapter)
            try:
                from ui.app import agent_commands
                commands = agent_commands()
                self.assertEqual(commands.get(f"/{name}-agent"), name)
                self.assertNotIn(f"/{name}", commands)
                with Sandbox() as box:
                    async def scenario(pilot, app):
                        app.composer.set_value(f"/{name}")
                        await pilot.press("enter")
                        await pilot.pause(0.2)
                        return notes(app), app.ws.agent
                    said, agent = run_app(box, scenario)
                    self.assertEqual(agent, "claude")              # /help and /new kept their meaning
                    if name == "help":
                        self.assertIn("Keys and commands", said)
            finally:
                agents.unregister(name)

    def test_line_mode(self):
        import io
        import linemode
        from unittest import mock
        from workspace import Workspace
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            printed = io.StringIO()
            answers = iter(["/codex", "/agents", "/exit"])
            with mock.patch("builtins.input", lambda prompt="": next(answers)), \
                    contextlib.redirect_stdout(printed), mock.patch.object(linemode, "Workspace", lambda db: ws):
                linemode.run(box.db)
            text = printed.getvalue()
            self.assertIn("agent: Codex", text)
            self.assertIn("/agents is gone: switch agents with /claude or /codex", text)


if __name__ == "__main__":
    unittest.main()
