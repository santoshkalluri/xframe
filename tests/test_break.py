"""Break-it attacks on rendering, input, processes, storage and environment.

Each test states the attack and what must hold afterwards.
"""

import asyncio
import os
import resource
import sqlite3
import subprocess
import time
import unittest

from helpers import ROOT, Sandbox
from test_app import items, plain_screen, ready, send, until

from agents import base as ev  # noqa: E402
import sessions  # noqa: E402
from textual import events  # noqa: E402
from ui.app import XframeApp  # noqa: E402
from ui.items import Reply, ToolRow, UserMessage  # noqa: E402
from workspace import Workspace  # noqa: E402


def lines_of(app):
    return [line for line in plain_screen(app).split("\n")]


def run_app(box, size, scenario, **env):
    async def main():
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=size) as pilot:
            await ready(pilot, app)
            return await scenario(pilot, app)
    return asyncio.run(main())


def cells(text):
    from rich.text import Text
    return Text(text).cell_len


class RenderingAttacks(unittest.TestCase):
    def test_unicode_keeps_columns_aligned(self):
        """Emoji, CJK and combining characters in titles, replies, tool rows and paths."""
        with Sandbox() as box:
            sessions.initialize(box.db)
            titles = ["修复解析器：最后一行丢失 🐛", "Café ☕ menu — naïve résumé", "é plain ascii title"]
            for title in titles:
                sessions.create_session(box.db, "claude", str(box.workspace), title)

            async def scenario(pilot, app):
                welcome = lines_of(app)                        # before the first message
                await send(pilot, app, "naïve 🐛 修复 [fake:unicode]")
                app.composer.set_value("/sessions")
                await pilot.press("enter")
                await pilot.pause(0.2)
                return welcome, lines_of(app)
            before, screen = run_app(box, (120, 40), scenario)
            welcome = [line for line in before if any(t[:6] in line for t in titles)]
            listed = screen[next(i for i, line in enumerate(screen) if "saved chats" in line):]
            picker = [line for line in listed if any(t[:6] in line for t in titles)]
            self.assertEqual((len(welcome), len(picker)), (3, 3), (welcome, picker))
            for block in (welcome, picker):
                # the age column starts at the same display column on every row
                starts = {cells(line[:line.index("just now")]) for line in block}
                self.assertEqual(len(starts), 1, block)
            self.assertTrue(any("最后一行" in line for line in screen))

    def test_long_line_wraps_inside_the_screen(self):
        """One 5,000-character word in user text and in a reply."""
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "B" * 5000 + " [fake:longline]")
                return lines_of(app), items(app, Reply)[-1].source
            screen, source = run_app(box, (80, 30), scenario)
            self.assertTrue(all(cells(line) <= 80 for line in screen))
            self.assertEqual(len(source), 5000)

    def test_huge_reply_stays_responsive(self):
        """A 20,000-line reply: the view is capped, the app keeps responding, memory stays sane."""
        with Sandbox() as box:
            async def scenario(pilot, app):
                before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                started = time.monotonic()
                await send(pilot, app, "dump [fake:huge]")
                took = time.monotonic() - started
                await pilot.press(*"still typing")
                await pilot.pause(0.1)
                after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                return took, app.composer.text, (after - before) / 1024, plain_screen(app)
            took, typed, grew_mb, screen = run_app(box, (100, 30), scenario)
            self.assertLess(took, 30)
            self.assertEqual(typed, "still typing")
            self.assertLess(grew_mb, 400)
            self.assertIn("more characters not shown here", screen)

    def test_tables_nested_lists_and_unclosed_fence_at_interrupt(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "show [fake:tables]")
                tables = plain_screen(app)
                app.composer.set_value("code [fake:fence]")
                await pilot.press("enter")
                await until(pilot, lambda: "unfinished" in plain_screen(app), timeout=10)
                await pilot.press("escape")
                await until(pilot, lambda: app.busy_since is None)
                return tables, plain_screen(app), items(app, Reply)[-1].source
            tables, screen, source = run_app(box, (100, 40), scenario)
            for word in ("alpha", "22", "deeper i", "outer two"):
                self.assertIn(word, tables)
            self.assertIn("def unfinished", screen)
            self.assertIn("interrupted", screen)
            self.assertIn("return 1", source)

    def test_follows_the_stream_unless_the_user_scrolled_up(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                transcript = app.transcript
                app.composer.set_value("long [fake:markdown]")
                await pilot.press("enter")
                await until(pilot, lambda: transcript.max_scroll_y > 5, timeout=20)
                await pilot.pause(0.3)
                following = transcript.scroll_y >= transcript.max_scroll_y - 1
                await pilot.press("pageup")
                await pilot.pause(0.2)
                held = transcript.scroll_y
                await until(pilot, lambda: app.busy_since is None, timeout=20)
                stayed = abs(transcript.scroll_y - held) <= 1 and transcript.scroll_y < transcript.max_scroll_y - 1
                await pilot.press("ctrl+end")
                await pilot.pause(0.2)
                return following, stayed, transcript.scroll_y >= transcript.max_scroll_y - 1
            following, stayed, bottom = run_app(box, (80, 16), scenario)
            self.assertTrue(following)
            self.assertTrue(stayed)
            self.assertTrue(bottom)

    def test_resizing_while_streaming_and_with_an_overlay(self):
        with Sandbox(FAKE_DELAY="0.01") as box:
            async def scenario(pilot, app):
                finished = app.turns_finished
                app.composer.set_value("go [fake:showcase]")
                await pilot.press("enter")
                for size in [(40, 10), (160, 50), (20, 5), (90, 30)] * 4:
                    await pilot.resize_terminal(*size)
                    await pilot.pause(0.03)
                await until(pilot, lambda: app.turns_finished > finished, timeout=20)
                full = items(app, Reply)[-1].source
                await pilot.resize_terminal(20, 5)
                await pilot.pause(0.2)
                tiny = lines_of(app)
                app.composer.set_value("")
                await pilot.press("/")
                await pilot.resize_terminal(30, 8)
                await pilot.pause(0.1)
                await pilot.resize_terminal(120, 34)
                await pilot.pause(0.1)
                await pilot.press("s", "e", "enter")
                await pilot.pause(0.2)
                return full, tiny, app.chooser.picker.kind if app.chooser.is_open else None
            full, tiny, kind = run_app(box, (90, 30), scenario)
            self.assertTrue(full.rstrip().endswith("must stay visible."))
            self.assertEqual(len(tiny), 5)
            self.assertTrue(all(cells(line) <= 20 for line in tiny))
            self.assertEqual(kind, "sessions")


class InputAttacks(unittest.TestCase):
    def test_paste_of_200_lines_and_escape_sequences(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                text = "\n".join(f"pasted line {n}" for n in range(200))
                app.composer.post_message(events.Paste(text + "\n\x1b[31mred\x1b[0m \x1b]0;title\x07end"))
                await pilot.pause(0.3)
                value = app.composer.text
                height = app.composer.size.height
                await pilot.press("enter")
                await until(pilot, lambda: app.turns_finished > 0)
                return value, height
            value, height = run_app(box, (100, 30), scenario)
            self.assertEqual(value.count("\n"), 200)
            self.assertNotIn("\x1b", value)
            self.assertTrue(value.endswith("red title end") or value.endswith("red end"))
            self.assertLessEqual(height, 6)
            prompt = box.turn_calls()[-1]["argv"][-1]
            self.assertNotIn("\x1b", prompt)
            self.assertIn("pasted line 199", prompt)

    def test_slash_rules_and_empty_enter(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press("enter")                     # empty: nothing happens
                await pilot.pause(0.1)
                nothing = items(app, UserMessage)
                await pilot.press(*"/unknown", "enter")
                await pilot.pause(0.2)
                unknown = plain_screen(app)
                await send(pilot, app, "//compact is a word I mean literally")
                return nothing, unknown
            nothing, unknown = run_app(box, (110, 30), scenario)
            self.assertEqual(nothing, [])
            self.assertIn("/unknown is not a command", unknown)          # kept, not sent, not lost
            self.assertEqual(box.turn_calls()[-1]["argv"][-1], "/compact is a word I mean literally")

    def test_ctrl_c_and_ctrl_d_in_every_state(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                states = {}
                await pilot.press(*"typing")
                await pilot.press("ctrl+d")                   # typing: deletes right, does not exit
                await pilot.press("home", "ctrl+d")
                states["ctrl+d typing"] = app.composer.text
                await pilot.press("ctrl+c")                   # typing: clears
                states["ctrl+c typing"] = app.composer.text
                await pilot.press("/")
                await pilot.press("ctrl+c")                   # overlay: closes
                states["ctrl+c overlay"] = app.chooser.is_open
                await pilot.press("/", "ctrl+d")              # overlay: ctrl+d does not exit
                states["ctrl+d overlay"] = app.is_running
                await pilot.press("escape")
                app.composer.set_value("slow [fake:working]")
                await pilot.press("enter")
                await until(pilot, lambda: any(r.state == "running" for r in items(app, ToolRow)))
                await pilot.press(*"next one", "enter")      # waits its turn
                states["queued"] = [text for _, text in app.queue]
                await pilot.press("ctrl+d")                   # running, empty input: arms, does not exit
                states["ctrl+d running"] = app.is_running
                await pilot.press("right")                    # another key disarms
                await pilot.press("ctrl+c")                   # running: interrupts
                await until(pilot, lambda: app.busy_since is None)
                await pilot.pause(0.2)
                states["paused after interrupt"] = ([text for _, text in app.queue], app.composer.text)
                await pilot.press("escape")                   # takes the waiting one back
                states["draft after interrupt"] = app.composer.text
                await pilot.press("ctrl+c")                   # typing: clears
                await pilot.press("ctrl+c")                   # idle: arms
                states["armed"] = "ctrl+c again to exit" in plain_screen(app)
                await pilot.press("ctrl+c")                   # idle again: exits
                await pilot.pause(0.2)
                states["exited"] = not app.is_running
                return states
            states = run_app(box, (110, 30), scenario)
            self.assertEqual(states["ctrl+d typing"], "yping")
            self.assertEqual(states["ctrl+c typing"], "")
            self.assertFalse(states["ctrl+c overlay"])
            self.assertTrue(states["ctrl+d overlay"])
            self.assertEqual(states["queued"], ["next one"])
            self.assertTrue(states["ctrl+d running"])
            self.assertEqual(states["paused after interrupt"], (["next one"], ""))   # not sent, not lost
            self.assertEqual(states["draft after interrupt"], "next one")
            self.assertTrue(states["armed"])
            self.assertTrue(states["exited"])

    def test_queued_message_is_sent_after_a_clean_turn(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                app.composer.set_value("first [fake:slow]")
                await pilot.press("enter")
                await until(pilot, lambda: app.busy_since is not None)
                await pilot.press(*"second", "enter")
                queued = plain_screen(app)
                await until(pilot, lambda: app.turns_finished >= 2, timeout=60)    # slow under load
                return queued
            queued = run_app(box, (110, 30), scenario)
            self.assertRegex(queued, r"waiting  Claude Code 1  second")
            self.assertEqual([c["argv"][-1] for c in box.turn_calls()], ["first [fake:slow]", "second"])


class ProcessAttacks(unittest.TestCase):
    def test_agent_binary_vanishes_between_turns(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "hello")
                (box.bin / "claude").unlink()
                await send(pilot, app, "are you there")
                return plain_screen(app)
            screen = run_app(box, (110, 30), scenario)
            self.assertIn("Claude Code is not installed", screen)

    def test_flood_unknown_events_no_result_and_stderr_only(self):
        cases = {
            "flood": ("Still here after the flood.", None),
            "unknown": ("Unknown events were ignored.", None),
            "noresult": ("I will stop without a result event.", "stopped before finishing the turn"),
            "stderr": (None, "API key expired"),
        }
        for mode, (reply, error) in cases.items():
            with self.subTest(mode=mode), Sandbox() as box:
                ws = Workspace(box.db, box.workspace)
                ws.set_agent("claude")

                async def collect():
                    return [e async for e in ws.send(f"go [fake:{mode}]")]
                started = time.monotonic()
                got = asyncio.run(collect())
                self.assertLess(time.monotonic() - started, 60)
                texts = " ".join(e.text for e in got if isinstance(e, ev.Text))
                errors = " ".join(e.text + " " + e.detail for e in got if isinstance(e, ev.Error))
                if reply:
                    self.assertIn(reply, texts)
                if error:
                    self.assertIn(error, errors)
                else:
                    self.assertEqual(errors, "")
                turn = box.db.execute("SELECT outcome FROM turns ORDER BY id DESC").fetchone()
                expected = {"flood": "completed", "unknown": "completed",
                            "noresult": "crashed", "stderr": "crashed"}[mode]
                self.assertEqual(turn["outcome"], expected)   # no result event: never 'completed'

    def test_second_window_on_the_same_session_is_refused_both_ways(self):
        with Sandbox() as box:
            first = Workspace(box.db, box.workspace)
            first.set_agent("claude")
            asyncio.run(self._drain(first, "start"))
            second_db = sqlite3.connect(box.db_path)
            second_db.row_factory = sqlite3.Row
            second = Workspace(second_db, box.workspace)
            second.resume(first.session)

            async def interactive_then_others():
                task = asyncio.create_task(self._drain(first, "hold [fake:hang]"))
                while first.turn is None or first.turn.process is None:   # busy starts before the turn exists
                    await asyncio.sleep(0.05)
                with self.assertRaisesRegex(sessions.ProtocolError, "open in another XFRAME window"):
                    await self._drain(second, "me too")
                with self.assertRaisesRegex(sessions.ProtocolError, "open in another XFRAME window"):
                    await second.prepare_native()
                first.interrupt()
                await task
            asyncio.run(interactive_then_others())

            async def native_then_interactive():
                argv, cwd, lock = await second.prepare_native()      # native holds it now
                try:
                    with self.assertRaisesRegex(sessions.ProtocolError, "open in another XFRAME window"):
                        await self._drain(first, "blocked")
                finally:
                    second.finish_native(lock, 0, 0)
                await self._drain(first, "free again")
            asyncio.run(native_then_interactive())

    async def _drain(self, ws, prompt):
        return [e async for e in ws.send(prompt)]


class StorageAttacks(unittest.TestCase):
    def xframe(self, box, *args, **kwargs):
        return subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), *args], text=True,
                              capture_output=True, timeout=30, **kwargs)

    def test_read_only_and_locked_database_give_a_plain_message(self):
        import pty
        with Sandbox() as box:
            sessions.initialize(box.db)
            box.db.commit()
            box.db.close()
            os.chmod(box.db_path, 0o444)

            def run_in_pty():
                master, slave = pty.openpty()
                process = subprocess.Popen([str(ROOT / "xframe"), "--db", str(box.db_path)], stdin=slave,
                                           stdout=slave, stderr=slave, close_fds=True)
                os.close(slave)
                code = process.wait(timeout=30)
                output = b""
                try:
                    while True:
                        chunk = os.read(master, 65536)
                        if not chunk:
                            break
                        output += chunk
                except OSError:
                    pass
                os.close(master)
                return code, output.decode(errors="replace")
            code, output = run_in_pty()
            self.assertEqual(code, 1)
            self.assertIn("readonly", output)
            self.assertIn("--db PATH", output)
            os.chmod(box.db_path, 0o644)
            locker = sqlite3.connect(box.db_path)
            locker.execute("BEGIN EXCLUSIVE")
            started = time.monotonic()
            code, output = run_in_pty()
            locker.rollback()
            self.assertEqual(code, 1)
            self.assertIn("locked", output)
            self.assertLess(time.monotonic() - started, 10)
            box.db = sqlite3.connect(box.db_path)

    def test_database_locked_mid_session_and_disk_full_do_not_break_a_turn(self):
        with Sandbox() as box:
            box.db.close()
            box.db = sqlite3.connect(box.db_path, timeout=0.5)
            box.db.row_factory = sqlite3.Row
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            asyncio.run(self._drain(ws, "first"))
            # disk full: no page can be added any more
            pages = box.db.execute("PRAGMA page_count").fetchone()[0]
            box.db.execute(f"PRAGMA max_page_count={pages}")
            got = asyncio.run(self._drain(ws, "a long reply that needs space " + "x" * 20000))
            self.assertTrue(any(isinstance(e, ev.Done) for e in got))
            self.assertTrue(any(isinstance(e, ev.Notice) and "could not save this reply" in e.text for e in got))
            box.db.execute("PRAGMA max_page_count=1073741823")
            # locked by another process for the whole turn
            locker = sqlite3.connect(box.db_path)
            locker.execute("BEGIN EXCLUSIVE")
            try:
                got = asyncio.run(self._drain(ws, "while locked"))
            finally:
                locker.rollback()
            self.assertTrue(any(isinstance(e, ev.Done) for e in got))

    async def _drain(self, ws, prompt):
        return [e async for e in ws.send(prompt)]

    def test_upgrade_from_a_0_2_0_database(self):
        """The baseline schema with real-looking rows opens, keeps its rows, gains the new tables."""
        with Sandbox() as box:
            box.db.executescript("""
                CREATE TABLE runs (id TEXT PRIMARY KEY, case_id TEXT, agent TEXT, config TEXT, stage TEXT,
                    started REAL, finished REAL, packet TEXT, expected TEXT, prediction TEXT,
                    evidence TEXT, answer TEXT, quote TEXT, scores TEXT);
                CREATE TABLE tasks (id INTEGER PRIMARY KEY, objective TEXT NOT NULL, workspace TEXT NOT NULL,
                    agent TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open');
                CREATE TABLE task_events (id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
                    stamp TEXT NOT NULL, message TEXT NOT NULL);
                CREATE TABLE agent_sessions (native_id TEXT PRIMARY KEY, agent TEXT NOT NULL,
                    workspace TEXT NOT NULL, title TEXT NOT NULL, task_id INTEGER UNIQUE,
                    updated REAL NOT NULL, last_exit INTEGER);
            """)
            box.db.execute("INSERT INTO agent_sessions VALUES ('2e788ed3-c77d-47b9-89e2-88955cb59e75', "
                           "'claude', ?, 'an old conversation', NULL, ?, 0)", (str(box.workspace), time.time()))
            box.db.execute("INSERT INTO tasks(objective, workspace, agent) VALUES ('old task', ?, 'codex')",
                           (str(box.workspace),))
            box.db.execute("INSERT INTO runs(id, case_id, agent, config, stage, started) "
                           "VALUES ('r1', 'a', 'manual', 'x', 'predict', 1)")
            box.db.commit()

            async def scenario(pilot, app):
                text = plain_screen(app)
                app.composer.set_value("/sessions")
                await pilot.press("enter")
                await pilot.press("enter")
                await pilot.pause(0.3)
                # (the context box may cover the top line of the chat: read what was said)
                return text, plain_screen(app) + " ".join(str(w.text) for w in app.query("Line"))
            welcome, resumed = run_app(box, (120, 34), scenario)
            self.assertIn("an old conversation", welcome)
            self.assertIn("0 done · 1 old card", welcome)          # the old open task: on the jobs line
            # Step 9 (D6): the true reason, not "turns typed in the agent's terminal".
            self.assertIn("from an older XFRAME that kept no history", resumed)
            tables = {r[0] for r in box.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue({"turns", "turn_events", "settings", "input_history"} <= tables)
            self.assertEqual(box.db.execute("SELECT count(*) FROM runs").fetchone()[0], 1)

    def test_lock_directory_not_writable(self):
        with Sandbox() as box:
            state = box.dir / "state"
            state.mkdir()
            os.chmod(state, 0o500)
            try:
                async def scenario(pilot, app):
                    await send(pilot, app, "hello")
                    return plain_screen(app)
                screen = run_app(box, (120, 30), scenario)
            finally:
                os.chmod(state, 0o700)
            self.assertIn("Cannot create the session lock", screen)
            self.assertNotIn("Turn failed inside XFRAME", screen)


class EnvironmentAttacks(unittest.TestCase):
    def test_no_agents_installed(self):
        with Sandbox(agents=()) as box:
            async def scenario(pilot, app):
                welcome = plain_screen(app)
                await send(pilot, app, "hello?")
                return welcome, plain_screen(app)
            welcome, after = run_app(box, (110, 30), scenario)
            self.assertIn("No agent CLI found on PATH", welcome)
            self.assertIn("not installed", welcome)
            self.assertIn("is not installed", after)

    def test_lang_c_gets_ascii(self):
        with Sandbox(LANG="C", LC_ALL="", LC_CTYPE="") as box:
            async def scenario(pilot, app):
                return plain_screen(app)
            screen = run_app(box, (110, 30), scenario)
            self.assertNotIn("██", screen)
            self.assertNotIn("❯", screen)
            self.assertNotIn("─", screen)
            self.assertTrue(all(ord(c) < 128 for c in screen), [c for c in screen if ord(c) >= 128][:5])


if __name__ == "__main__":
    unittest.main()
