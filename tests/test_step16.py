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
    """The transcript region exactly as drawn (colours included): from the top of the screen
    to above the input (rule, input, rule and the two footer lines are the last five rows)."""
    return rows(app)[:-5]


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
    def test_a_tapped_tab_changes_only_the_footer_agent_the_marker_and_the_placeholder(self):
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
            self.assertEqual(before[:-5], after[:-5])            # the transcript: the very same cells
            self.assertTrue(plain(before[-2]).startswith("  Codex gpt-6.2-astra · high effort · hi · ready"))
            self.assertTrue(plain(after[-2]).startswith("  Claude Code · hi · ready"))
            self.assertIn(sgr("codex") + "Codex", before[-2])                  # the name in its colour
            self.assertIn(sgr("claude") + "Claude Code", after[-2])
            self.assertIn("Message Codex", plain(before[-4]))
            self.assertIn("Message Claude Code", plain(after[-4]))
            self.assertNotEqual(before[-4].split("Message")[0], after[-4].split("Message")[0])   # marker colour
            self.assertEqual(before[-5:-4] + before[-3:-2] + before[-1:],
                             after[-5:-4] + after[-3:-2] + after[-1:])         # rules and usage line
            self.assertIn("hi  → Codex", plain(before[0] + before[1]))         # the chat starts at the top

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

    # Tab+Left / Tab+Right open the agent's own window: tests/test_step17.py.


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
            self.assertIn("· 1 chat", screen)                          # the welcome's facts are of now
            self.assertEqual(set(ids.values()), {None})
            self.assertTrue(second and second != first)


# -- part 2: conversations, plain refusals, a repeated notice once ---------------------------
FABLE_RAW = ("API Error: Fable 5.2's safeguards flagged this message (https://www.anthropic.com/legal/aup). "
             "Our intentionally broad safeguards allow us to deliver more capabilities faster, but can "
             "sometimes flag legitimate coding and cybersecurity tasks. Claude Code can't respond to this "
             "message with Fable 5.2. Try rephrasing the request in a new session or change your model. "
             "Learn more: https://support.claude.com/en/articles/15363606 Details: `[cyber]` Request ID: "
             "req_000000000000000000000071 Message ID: msg_000000000000000000000072")


def stream(app):
    """What the transcript holds, in order: ("user", text, agent) and ("reply", agent)."""
    from ui.items import ReplyBlock, UserMessage
    out = []
    for widget in app.transcript.children:
        if isinstance(widget, UserMessage):
            out.append(("user", widget.text, widget.agent))
        elif isinstance(widget, ReplyBlock):
            out.append(("reply", widget.agent))
    return out


class Conversations(unittest.TestCase):
    def test_an_old_two_agent_conversation_comes_back_whole_and_each_agent_continues_its_session(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await settle(pilot, app, 2)
                before = stream(app)
                ids = {k: p.ws.session for k, p in app.panes.items()}
                await to(pilot, app, "codex")
                await send(pilot, app, "/new")
                await pilot.pause(0.4)
                await send(pilot, app, "/sessions")
                await pilot.pause(0.4)
                listed = plain_screen(app)
                await pilot.press("enter")                      # the newest: the two-agent one
                await until(pilot, lambda: len(stream(app)) == 4, timeout=10)
                await pilot.pause(0.4)
                opened = (stream(app), app.current, plain_screen(app),
                          {k: p.ws.session for k, p in app.panes.items()})
                await send(pilot, app, "more")                  # Claude Code spoke last: selected
                await settle(pilot, app, 3)
                await to(pilot, app, "codex")
                await send(pilot, app, "again")
                await settle(pilot, app, 4)
                return before, ids, listed, opened
            before, ids, listed, (after, selected, screen, reconnected) = run(box, scenario)
            self.assertEqual(after, before)                             # the same stream, in time order
            self.assertEqual(selected, "claude")
            self.assertEqual(reconnected, ids)
            self.assertNotIn("Chat:", screen)
            self.assertNotIn("earlier messages follow", screen)
            self.assertRegex(listed, r"❯ ●●  hi  just now")               # both dots packed, the first message, age
            for session in ids.values():
                self.assertNotIn(session[:8], listed)                  # no ids on screen
            self.assertEqual([(a, s, p) for a, s, p in turns(box)][2:],
                             [("claude", ids["claude"], "more"), ("codex", ids["codex"], "again")])
            conversations = {r[0] for r in box.db.execute("SELECT conversation FROM agent_sessions")}
            self.assertEqual(len(conversations), 1)
            self.assertEqual({r[0] for r in box.db.execute("SELECT conversation FROM turns")}, conversations)

    def test_the_fable_refusal_is_three_plain_lines_and_the_raw_text_is_kept(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import Line
                await to(pilot, app, "claude")
                await send(pilot, app, "scan this [fake:fable]")
                await settle(pilot, app, 1)
                lines = [w for w in app.query(Line) if "refused" in w.text.plain]
                return [w.text.plain for w in lines], plain_screen(app), screen_text(app)
            texts, screen, coloured = run(box, scenario)
            # Only the first line is red (no colours are reported in tests: quiet is plain here).
            red = {row.split("refused")[0].count("31;") > 0 for row in coloured.splitlines() if "refused" in row}
            self.assertEqual(red, {True})
            for marker in ("Hold Tab", "request id"):
                row = next(r for r in coloured.splitlines() if marker in r)
                self.assertNotIn("31;", row.split("▎")[-1].split(marker)[0][-30:] + row.split(marker)[1][:5], row)
            self.assertEqual(texts, ["Claude's fable model refused this message (its safety filter, not a fault in "
                                     "XFRAME).\nHold Tab and press ↓ to pick another model, then send again.\n"
                                     "request id req_000000000000000000000071"])
            self.assertNotIn("safeguards", screen)
            self.assertNotIn("anthropic.com", screen)
            stored = [r[0] for r in box.db.execute("SELECT payload FROM turn_events WHERE kind='error'")]
            self.assertTrue(any("msg_000000000000000000000072" in p and "safeguards flagged" in p for p in stored))

    def test_any_other_long_agent_error_is_one_sentence_and_at_most_two_quiet_lines(self):
        from ui.items import agent_error
        from ui.theme import Glyphs
        long = "The upstream service failed. " + "It said many things about why, at length. " * 20
        line = agent_error(Glyphs(True), long)
        self.assertLessEqual(line.text.plain.count("\n"), 2)
        self.assertTrue(line.text.plain.startswith("The upstream service failed.\n"))
        self.assertEqual(agent_error(Glyphs(True), FABLE_RAW).text.plain.count("\n"), 2)

    def test_a_repeated_agent_notice_is_shown_once_per_conversation_and_quiet(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import Line
                await to(pilot, app, "codex")
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await send(pilot, app, "two")
                await settle(pilot, app, 2)
                live = [w for w in app.query(Line) if "loading hooks from both" in w.text.plain]
                styles = [(str(w.text.style), str(w.glyph.style)) for w in live]
                await send(pilot, app, "/sessions")
                await pilot.pause(0.4)
                await pilot.press("enter")
                await until(pilot, lambda: len(stream(app)) == 4, timeout=10)
                replayed = [w for w in app.query(Line) if "loading hooks from both" in w.text.plain]
                await send(pilot, app, "three")
                await settle(pilot, app, 3)
                after = [w for w in app.query(Line) if "loading hooks from both" in w.text.plain]
                await send(pilot, app, "/new")
                await pilot.pause(0.3)
                await send(pilot, app, "four")
                await settle(pilot, app, 4)
                fresh = [w for w in app.query(Line) if "loading hooks from both" in w.text.plain]
                return len(live), styles, len(replayed), len(after), len(fresh)
            live, styles, replayed, after, fresh = run(box, scenario)
            from ui.theme import DIMMER
            self.assertEqual((live, replayed, after, fresh), (1, 1, 1, 1))
            self.assertEqual(styles, [(str(DIMMER), str(DIMMER))])      # quiet, not yellow
            calls = [c for c in turns(box) if c[0] == "codex"]
            self.assertEqual(len(calls), 4)                            # the notice came with every reply


class Migration(unittest.TestCase):
    def test_a_database_from_05bb1e1_keeps_every_row_and_is_backed_up_first(self):
        import importlib.util
        import sqlite3
        import subprocess
        import tempfile
        root = Path(__file__).resolve().parent.parent
        with Sandbox() as box, tempfile.TemporaryDirectory() as folder:
            old = {}
            for name in ("sessions", "history"):
                path = Path(folder, f"old_{name}.py")
                path.write_text(subprocess.run(["git", "show", f"05bb1e1:{name}.py"], cwd=root, check=True,
                                               capture_output=True, text=True).stdout)
                spec = importlib.util.spec_from_file_location(f"old_{name}", path)
                old[name] = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(old[name])
            made = Path(folder, "old.db")
            db = sqlite3.connect(made)
            db.row_factory = sqlite3.Row
            old["sessions"].initialize(db)
            old["history"].initialize(db)
            for number, agent in enumerate(("claude", "codex", "claude")):
                native = f"00000000-0000-4000-8000-00000000000{number}"
                old["sessions"].create_session(db, agent, str(box.workspace), f"chat {number}", native_id=native)
                log = old["history"].TurnLog(db, native, agent)
                log.event("user", text=f"question {number}")
                log.event("text", text=f"answer {number}")
                log.finish(0, "completed")
            db.commit()
            tables = ("agent_sessions", "turns", "turn_events", "settings")
            before = {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
            db.close()

            import sessions
            import history
            db = sqlite3.connect(made)
            db.row_factory = sqlite3.Row
            sessions.initialize(db)
            history.initialize(db)
            sessions.migrate_conversations(db)
            sessions.migrate_conversations(db)                    # twice: nothing more happens
            after = {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in tables}
            for table in ("turn_events", "settings"):
                self.assertEqual(after[table], before[table])
            for table in ("agent_sessions", "turns"):
                self.assertEqual([r[:-1] for r in after[table]], before[table])      # every old column kept
            self.assertEqual([r["conversation"] for r in db.execute("SELECT * FROM agent_sessions ORDER BY rowid")],
                             [r[0] for r in before["agent_sessions"]])               # one per old session
            self.assertEqual([r["conversation"] for r in db.execute("SELECT * FROM turns ORDER BY id")],
                             [r[1] for r in before["turns"]])
            listed = sessions.list_conversations(db)
            self.assertEqual(sorted(c["title"] for c in listed), ["chat 0", "chat 1", "chat 2"])
            backups = list(Path(folder).glob("old.db.before-conversations-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(oct(backups[0].stat().st_mode & 0o777), "0o600")
            copy = sqlite3.connect(backups[0])
            self.assertEqual([tuple(r) for r in copy.execute("SELECT * FROM turn_events ORDER BY rowid")],
                             before["turn_events"])
            self.assertNotIn("conversation", {r[1] for r in copy.execute("PRAGMA table_info(turns)")})
            copy.close()
            db.close()


class Forms(unittest.TestCase):
    """No bar at the top; the footer's agent and model, the tags and the queue on narrow
    screens, in ASCII and without colour."""

    def scene(self, box, size, last="claude"):
        async def scenario(pilot, app):
            await to(pilot, app, "codex")
            await send(pilot, app, "hi")
            await settle(pilot, app, 1)
            await to(pilot, app, last)
            return plain_screen(app), screen_text(app)
        return run(box, scenario, size=size)

    def test_narrow_screens_drop_the_hints_never_the_agent_and_its_model(self):
        for width in (40, 50, 60, 80, 146):
            with self.subTest(width=width), Sandbox() as box:
                screen, _ = self.scene(box, (width, 24), last="codex")
                footer = screen.splitlines()[-2].rstrip()
                self.assertLessEqual(len(footer), width)
                self.assertTrue(footer.startswith("  Codex gpt-6.2-astra · high effort"), footer)
                self.assertFalse(set(screen) & set("▸━"), "nothing tab-like on screen")
                if width >= 146:
                    self.assertIn("tab agent", footer)

    def test_ascii_form(self):
        with Sandbox(XFRAME_ASCII="1") as box:
            screen, _ = self.scene(box, (146, 32))
            lines = screen.splitlines()
            self.assertTrue(lines[-2].startswith("  Claude Code - hi - ready"), lines[-2])
            self.assertIn("hi  -> Codex", screen)
            self.assertFalse(set(screen) & set("▸→❯━▎●"))

    def test_no_color_form(self):
        with Sandbox(NO_COLOR="1") as box:
            screen, coloured = self.scene(box, (146, 32))
            self.assertTrue(screen.splitlines()[-2].startswith("  Claude Code · hi · ready"))
            self.assertIn("hi  → Codex", screen)
            codes = {code for sgr in re.findall(r"\x1b\[([0-9;]*)m", coloured) for code in sgr.split(";")}
            self.assertFalse(codes & {str(n) for n in range(30, 39)})            # no foreground colour


if __name__ == "__main__":
    unittest.main()
