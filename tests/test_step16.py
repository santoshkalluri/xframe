"""Step 16 part 1: one window. One transcript in time order for both agents, Tab selects who
gets the next message, one queue for the window (one reply at a time), Tab+Left/Right open
Codex / Claude Code on their own session of this conversation, and the welcome is gone with the
first message. Fakes only."""
import asyncio
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, ready, screen_text, until  # noqa: E402

SIZE = (146, 32)          # the owner's real window
QUADRANTS = set("▘▝▀▖▌▞▛▗▚▐▜▄▙▟█")      # every cell of the logo is one of these (ui/opening.py)


def run(box, scenario, size=SIZE):
    from ui.app import XframeApp

    async def main():
        os.environ["XFRAME_NO_ANIMATION"] = "1"
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            await until(pilot, lambda: all(s.state != "checking" for s in app.welcome.facts["agents"]),
                        timeout=30)
            return await scenario(pilot, app)
    return asyncio.run(main())


async def to(pilot, app, key):
    """Tapped Tabs until that agent is selected (a tap acts a quarter second later); Esc ends
    the mode."""
    while app.current != key:
        before = app.current
        await pilot.press("tab")
        await until(pilot, lambda: app.current != before, timeout=3)
        await pilot.press("escape")
        await pilot.pause(0.05)


async def send(pilot, app, text):
    app.composer.set_value(text)
    await pilot.press("enter")
    await pilot.pause(0.05)


async def settle(pilot, app, count):
    await until(pilot, lambda: app.turns_finished >= count and not app.running and not app.queue, timeout=60)
    await pilot.pause(0.4)


def rows(app):
    return screen_text(app).splitlines()


def chat_rows(app):
    """The transcript region exactly as drawn (colours included): under the selector bar,
    above the input (rule, input, rule and the two footer lines are the last five rows)."""
    return rows(app)[2:-5]


def plain(text):
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).replace(" ", " ")


def sgr(key):
    """The escape sequence that starts text in that agent's colour, as screen_text writes it."""
    import io
    from rich.console import Console
    from rich.text import Text
    from ui.theme import agent_style
    console = Console(width=20, file=io.StringIO(), record=True, force_terminal=True, color_system="truecolor")
    console.print(Text("x", style=agent_style(key)))
    codes = console.export_text(styles=True).split("x")[0].removeprefix("\x1b[").removesuffix("m")
    return f"\x1b[{codes};49m"          # the screen also sets the default background


def key_name(key):
    import agents
    return agents.name(key)


def turns(box):
    """(agent, session id, prompt) of every interactive turn the fakes saw, in order."""
    out = []
    for call in box.turn_calls():
        argv = call["argv"]
        if call["agent"] == "codex":
            out.append(("codex", argv[1], argv[-1]))
        else:
            flag = next(i for i, a in enumerate(argv) if a in ("--session-id", "--resume"))
            out.append(("claude", argv[flag + 1], argv[-1]))
    return out


def recorded_native(app, started):
    """Native handoff without a real terminal: who was opened, on which session, is recorded;
    the program 'exits' 0."""
    import contextlib
    import sessions
    app.suspend = lambda: contextlib.nullcontext()
    original = sessions.run_native

    def fake_run(argv, cwd, fds):
        started.append((list(argv), {k: p.ws.session for k, p in app.panes.items()}))
        return 0, ""
    sessions.run_native = fake_run
    return lambda: setattr(sessions, "run_native", original)


class OneWindow(unittest.TestCase):
    def test_a_tapped_tab_changes_only_the_selector_the_marker_and_the_placeholder(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                before = rows(app)
                await pilot.press("tab")
                await until(pilot, lambda: app.current == "claude", timeout=3)
                await until(pilot, lambda: not app.switch_mode, timeout=3)     # the mode ends by itself
                await pilot.pause(0.3)
                return before, rows(app)
            before, after = run(box, scenario)
            self.assertEqual(before[2:-5], after[2:-5])          # the transcript: the very same cells
            self.assertNotEqual(before[0], after[0])             # the selector bar
            self.assertIn("▸ ● Codex", plain(before[0]))
            self.assertIn("▸ ● Claude Code", plain(after[0]))
            self.assertIn("Message Codex", plain(before[-4]))
            self.assertIn("Message Claude Code", plain(after[-4]))
            self.assertNotEqual(before[-4].split("Message")[0], after[-4].split("Message")[0])   # marker colour
            self.assertEqual(before[-5:-4] + before[-3:], after[-5:-4] + after[-3:])    # rules and footer

    def test_codex_then_claude_in_one_stream_each_on_its_own_session(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import ReplyBlock, UserMessage
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await settle(pilot, app, 2)
                blocks = [b.agent for b in app.query(ReplyBlock)]
                said = [(m.text, m.agent) for m in app.query(UserMessage)]
                app.transcript.scroll_home(animate=False)         # the window is short: see the top too
                await pilot.pause(0.3)
                top = screen_text(app)
                return (plain(top), blocks, said, {k: p.ws.session for k, p in app.panes.items()},
                        top + screen_text(app))
            screen, blocks, said, sessions_now, coloured = run(box, scenario)
            self.assertEqual(said, [("hi", "codex"), ("hello", "claude")])
            self.assertEqual(blocks, ["codex", "claude"])               # one stream, in time order
            self.assertLess(screen.index("hi  → Codex"), screen.index("hello  → Claude Code"))
            self.assertLess(screen.index("hi  → Codex"), screen.index("Codex · "))      # its reply footer
            self.assertLess(screen.index("Codex · "), screen.index("hello  → Claude Code"))
            for key, tag in (("codex", "→ Codex"), ("claude", "→ Claude Code")):
                self.assertIn(sgr(key) + "  " + tag, coloured)          # the tag in its agent's colour
                self.assertIn(sgr(key) + key_name(key), coloured)          # and its name in the reply footer
            seen = turns(box)
            self.assertEqual([(a, p) for a, _, p in seen], [("codex", "hi"), ("claude", "hello")])
            self.assertEqual(seen[0][1], sessions_now["codex"])
            self.assertEqual(seen[1][1], sessions_now["claude"])
            self.assertNotEqual(sessions_now["codex"], sessions_now["claude"])
            stored = {r["native_id"]: r["agent"] for r in box.db.execute("SELECT native_id, agent FROM agent_sessions")}
            self.assertEqual(stored, {sessions_now["codex"]: "codex", sessions_now["claude"]: "claude"})

    def test_waiting_messages_for_both_agents_go_one_at_a_time_in_order(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "one [fake:slow]")
                await until(pilot, lambda: app.running)
                await to(pilot, app, "claude")
                await send(pilot, app, "two")
                await to(pilot, app, "codex")
                await send(pilot, app, "three")
                await to(pilot, app, "claude")
                await send(pilot, app, "four")
                waiting = list(app.queue)
                shown = plain_screen(app)
                busy_calls = len(box.turn_calls())
                await settle(pilot, app, 4)
                return waiting, shown, busy_calls
            waiting, shown, busy_calls = run(box, scenario)
            self.assertEqual(waiting, [("claude", "two"), ("codex", "three"), ("claude", "four")])
            self.assertEqual(busy_calls, 1)                             # only the running one went out
            self.assertRegex(shown, r"1 waiting  two +→ Claude Code")
            self.assertRegex(shown, r"2 waiting  three +→ Codex")
            self.assertRegex(shown, r"3 waiting  four +→ Claude Code")
            self.assertEqual([(a, p) for a, _, p in turns(box)],
                             [("codex", "one [fake:slow]"), ("claude", "two"), ("codex", "three"), ("claude", "four")])
            logged = box.db.execute("SELECT t.started, t.finished, s.agent FROM turns t "
                                    "JOIN agent_sessions s ON s.native_id = t.native_id ORDER BY t.id").fetchall()
            self.assertEqual([r["agent"] for r in logged], ["codex", "claude", "codex", "claude"])
            for previous, following in zip(logged, logged[1:]):
                self.assertGreaterEqual(following["started"], previous["finished"])   # one after another

    def test_tab_left_and_right_open_each_program_on_its_own_session_and_come_back(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await settle(pilot, app, 2)
                ids = {k: p.ws.session for k, p in app.panes.items()}
                before = chat_rows(app)
                started = []
                restore = recorded_native(app, started)
                try:
                    await pilot.press("tab", "left")                # Claude Code is selected
                    await until(pilot, lambda: len(started) == 1, timeout=10)
                    await pilot.pause(0.5)
                    after_left = (app.current, chat_rows(app))
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: len(started) == 2, timeout=10)
                    await pilot.pause(0.5)
                finally:
                    restore()
                return ids, before, started, after_left, app.current, plain_screen(app), app.switch_tapped
            ids, before, started, (current_left, rows_left), current, screen, tapped = run(box, scenario)
            self.assertFalse(tapped)                                   # no selection change happened
            (left_argv, _), (right_argv, _) = started
            self.assertEqual(Path(left_argv[0]).name, "codex")
            self.assertIn(ids["codex"], left_argv)
            self.assertEqual(Path(right_argv[0]).name, "claude")
            self.assertIn(ids["claude"], right_argv)
            self.assertEqual((current_left, current), ("claude", "claude"))      # selection unchanged
            # The same chat, moved up only by the one quiet line the handoff adds at the end.
            strip = [plain(r)[:-2] for r in before]                    # without the scrollbar column
            after = [plain(r)[:-2] for r in rows_left]
            self.assertTrue(any(strip[shift:len(strip) - 3] == after[:len(after) - 3 - shift] for shift in range(4)))
            self.assertIn("opened Codex's terminal", screen)
            self.assertIn("opened Claude Code's terminal", screen)
            self.assertIn("hello  → Claude Code", screen)              # the same chat (the top scrolled up)

    def test_tab_left_with_no_codex_session_starts_one_for_this_conversation(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await settle(pilot, app, 1)
                started = []
                restore = recorded_native(app, started)
                try:
                    await pilot.press("tab", "left")
                    await until(pilot, lambda: started, timeout=10)
                    await pilot.pause(0.5)
                finally:
                    restore()
                return started, app.panes["claude"].ws.session
            started, claude = run(box, scenario)
            argv, during = started[0]
            self.assertEqual(Path(argv[0]).name, "codex")
            self.assertTrue(during["codex"])                           # a new one, reserved for the visit
            self.assertNotEqual(during["codex"], claude)
            self.assertIn(during["codex"], " ".join(argv))
            self.assertEqual(during["claude"], claude)                 # Claude Code's session untouched


class Welcome(unittest.TestCase):
    def test_the_welcome_is_gone_with_the_first_message(self):
        with Sandbox(COLORTERM="truecolor") as box:
            async def scenario(pilot, app):
                await pilot.pause(0.3)
                empty = plain_screen(app)
                welcome = [line.strip() for line in app.welcome.full().plain.splitlines() if len(line.strip()) > 3]
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                from ui.items import Welcome as Banner
                return empty, welcome, [plain(r) for r in chat_rows(app)], len(app.query(Banner))
            empty, welcome, chat, banners = run(box, scenario)
            self.assertTrue(QUADRANTS & set(empty))                    # the logo was drawn before
            self.assertIn("AGENT ORCHESTRATION FRAMEWORK", empty)
            self.assertTrue(welcome)
            region = "\n".join(chat)
            self.assertFalse(QUADRANTS & set(region), "a cell of the logo is still in the transcript")
            for line in welcome:
                self.assertNotIn(line, region)
            self.assertEqual(banners, 0)
            self.assertIn("hi  → ", region)

    def test_new_brings_the_welcome_back_and_fresh_sessions(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                first = app.ws.session
                await send(pilot, app, "/new")
                await pilot.pause(0.5)
                cleared = (plain_screen(app), {k: p.ws.session for k, p in app.panes.items()})
                await send(pilot, app, "again")
                await settle(pilot, app, 2)
                return first, cleared, app.ws.session
            first, (screen, ids), second = run(box, scenario)
            self.assertNotIn("hi  → ", screen)
            self.assertIn("AGENT ORCHESTRATION FRAMEWORK", screen)
            self.assertEqual(set(ids.values()), {None})
            self.assertTrue(second and second != first)


if __name__ == "__main__":
    unittest.main()
