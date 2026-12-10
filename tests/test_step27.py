"""Step 27: /close, "needs you" lines instead of XFRAME's own trust question, and leaving
XFRAME closes everything it started. Fakes and the stand-in terminal only."""
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402
from test_step17 import Window  # noqa: E402
from test_step26 import tab_step  # noqa: E402


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


def group_alive(group):
    """Any live process in that process group."""
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/stat") as handle:
                    fields = handle.read().split(")")[-1].split()
                if int(fields[2]) == group and fields[0] != "Z":
                    return True
            except (OSError, IndexError, ValueError):
                continue
    return False


def window_pid(app, key):
    state = json.loads(app.windows[key]["status"].read_text())
    return state["pid"]


async def two_codex_entries(pilot, app):
    await to(pilot, app, "codex")
    await send(pilot, app, "first codex")
    await settle(pilot, app, 1)
    await tab_step(pilot, app)
    await send(pilot, app, "second codex")
    await settle(pilot, app, 2)


def visits(box):
    return box.db.execute("SELECT finished, outcome FROM turns WHERE outcome='native'").fetchall()


class Close(unittest.TestCase):
    def test_closing_an_idle_entry_keeps_its_chat_and_it_does_not_come_back_on_reopen(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await two_codex_entries(pilot, app)
                closed = app.ws.session
                await send(pilot, app, "/close")
                await pilot.pause(0.3)
                return app.thread.id, closed, list(app.panes), app.current, plain_screen(app)

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return list(app.panes), plain_screen(app)
            conversation, closed, panes, current, screen = run(box, scenario)
            reopened, shown = run(box, again)
            kept = box.db.execute("SELECT count(*) FROM agent_sessions WHERE native_id=?", (closed,)).fetchone()[0]
        self.assertEqual(panes, ["codex", "claude"])
        self.assertEqual(current, "codex")                                # step 29: the same agent
        self.assertIn("Codex gpt-6.2-sol closed here. Its chat is kept (/sessions). Next message goes to Codex", screen)
        self.assertIn("second codex", screen)                             # what it said stays
        self.assertNotIn("Codex 6.2-sol", screen.splitlines()[-5])        # gone from the line
        self.assertEqual(reopened, ["codex", "claude"])                   # not an entry again
        self.assertIn("second codex", shown)
        self.assertEqual(kept, 1)                                         # its session is kept

    def test_closing_an_agents_first_entry_puts_its_next_one_in_its_place(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await two_codex_entries(pilot, app)
                await to(pilot, app, "codex")
                await send(pilot, app, "/close")
                await pilot.pause(0.3)
                return list(app.panes), plain_screen(app).splitlines()[-5]
            panes, line = run(box, scenario)
        self.assertEqual(panes, ["codex~2", "claude"])                    # Codex still on the left
        self.assertRegex(line, r"^── ●  Codex [^─]+── ●  Claude Code")

    def test_a_running_reply_needs_a_second_close_and_waiting_messages_come_back(self):
        # Keep both messages waiting by having the running agent refuse the mid-reply send.
        with Sandbox(FAKE_DELAY="0.05", FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await two_codex_entries(pilot, app)
                await send(pilot, app, "slow one [fake:slow]")
                await until(pilot, lambda: app.pane.replying)
                await send(pilot, app, "waiting one")
                await send(pilot, app, "waiting two")
                await until(pilot, lambda: app.queue == [("codex~2", "waiting one"), ("codex~2", "waiting two")])
                app.composer.set_value("/close")
                await pilot.press("enter")
                await pilot.pause(0.3)
                first = (list(app.panes), plain_screen(app), app.pane.replying)
                await send(pilot, app, "/close")
                await until(pilot, lambda: "codex~2" not in app.panes, timeout=10)
                await pilot.pause(0.3)
                visible, screen = app.composer.text, plain_screen(app)
                app.composer.set_value("")
                await pilot.press("up")
                return first, list(app.panes), (visible, app.composer.text), list(app.queue), screen
            (before, said, running), panes, text, queue, screen = run(box, scenario, size=(146, 40))
            outcome = box.db.execute("SELECT outcome FROM turns ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertTrue(running)
        self.assertIn("codex~2", before)                                  # the first /close closes nothing
        self.assertIn("Codex gpt-6.2-sol is still working. /close again to stop it and close. "
                      "Its 2 waiting messages come back.", said)
        self.assertEqual(panes, ["codex", "claude"])
        self.assertEqual(text, ("waiting one", "waiting two"))            # separately, oldest first
        self.assertEqual(queue, [])
        self.assertIn("Codex gpt-6.2-sol closed here. Its chat is kept (/sessions).", screen)
        self.assertIn("press Up on an empty input to get it back", screen)
        self.assertNotIn("waiting · enter sends the next", screen)        # no stray pause line
        self.assertNotIn("dropped", screen)
        self.assertNotEqual(outcome, "completed")                         # the reply was stopped

    def test_an_open_window_closes_with_its_entry_and_no_process_is_left(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env()) as box:
                async def scenario(pilot, app):
                    await two_codex_entries(pilot, app)
                    await pilot.press("tab", "left")                      # its own window
                    await until(pilot, lambda: "codex~2" in app.windows and "FAKE CODEX INTERACTIVE" in window.screen(),
                                timeout=20)
                    await pilot.pause(0.5)
                    pid = window_pid(app, "codex~2")
                    group = os.getpgid(pid)
                    await send(pilot, app, "/close")
                    await until(pilot, lambda: "codex~2" not in app.panes, timeout=10)
                    await pilot.pause(0.5)
                    return pid, group, plain_screen(app), dict(app.windows)
                pid, group, screen, windows = run(box, scenario)
                time.sleep(0.5)
                left = visits(box)
        self.assertFalse(alive(pid))
        self.assertFalse(group_alive(group))                              # its program too
        self.assertEqual(windows, {})
        self.assertIn("Codex gpt-6.2-sol closed here (its window too).", screen)
        self.assertTrue(left and all(row[0] is not None for row in left))  # the visit is finished

    def test_the_last_entry_is_refused_and_a_closed_first_entry_comes_back_fresh(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                old = app.ws.session
                await send(pilot, app, "/close")                           # Codex's only entry
                await pilot.pause(0.2)
                after_close = (list(app.panes), app.current)
                await send(pilot, app, "/close")                           # Claude Code: the last one
                await pilot.pause(0.2)
                refused = (list(app.panes), plain_screen(app))
                await send(pilot, app, "/codex")
                await pilot.pause(0.2)
                return old, after_close, refused, list(app.panes), app.current, app.ws.session
            old, after_close, (left, screen), panes, current, session = run(box, scenario)
        self.assertEqual(after_close, (["claude"], "claude"))
        self.assertEqual(left, ["claude"])
        self.assertIn("This is the only one. /new starts a fresh chat.", screen)
        self.assertEqual(panes, ["codex", "claude"])                     # back in its usual place
        self.assertEqual(current, "codex")
        self.assertIsNone(session)                                        # fresh: a new session when used
        self.assertIsNotNone(old)


class CloseKeepsEverything(unittest.TestCase):
    def test_a_working_entry_with_a_message_it_never_had_and_one_waiting_gives_both_back(self):
        with Sandbox(FAKE_STDIN_DELAY="4") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "warm up")
                await settle(pilot, app, 1)
                await tab_step(pilot, app)                                # Claude Code, another model
                await send(pilot, app, "never had it")                   # its stdin is not read yet
                await until(pilot, lambda: app.pane.replying, timeout=10)
                await send(pilot, app, "still waiting")
                app.composer.set_value("typed meanwhile")                # what /close finds typed
                await app.close_entry()
                await pilot.pause(0.2)
                await app.close_entry()                                  # again: stop it and close
                await until(pilot, lambda: len(app.panes) == 2, timeout=15)
                await pilot.pause(1.0)
                drafts, screen = [app.composer.text], plain_screen(app)
                for _ in range(2):
                    app.composer.set_value("")
                    await pilot.press("up")
                    drafts.append(app.composer.text)
                return drafts, screen, list(app.queue), app.current
            text, screen, queue, current = run(box, scenario, size=(146, 40))
            prompts = [c["argv"][-1] for c in box.turn_calls()]
        self.assertEqual(text, ["typed meanwhile", "never had it", "still waiting"])
        self.assertEqual(queue, [])
        self.assertEqual(current, "claude")
        self.assertIn("Claude Code opus 5.5 closed here. Its chat is kept (/sessions). "
                      "Next message goes to Claude Code.", screen)
        self.assertNotIn("enter sends the next", screen)                 # no stray line for anyone
        self.assertNotIn("dropped", screen)
        self.assertNotIn("still waiting", " ".join(prompts))              # never sent

    def test_closing_an_agents_first_entry_keeps_the_chats_title(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await two_codex_entries(pilot, app)
                title = app.conversation_title()
                await to(pilot, app, "codex")
                await send(pilot, app, "/close")
                await pilot.pause(0.3)
                return title, app.conversation_title(), plain_screen(app).splitlines()[-2]
            before, after, footer = run(box, scenario)
        self.assertEqual(before, "first codex")
        self.assertEqual(after, "first codex")
        self.assertIn("first codex", footer)
        self.assertNotIn("new chat", footer)


class NeedsYou(unittest.TestCase):
    def two_visits(self, slow):
        """Not allowed on the first visit, allowed on the second: it goes out once, by itself."""
        import agents
        from unittest import mock
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            adapter = agents.get("claude")
            real = adapter.will_ask

            def slowly(path):                                            # a large record file
                time.sleep(0.6)
                return real(path)
            patch = mock.patch.object(adapter, "will_ask", slowly) if slow else mock.patch.object(adapter, "will_ask", real)
            with patch, Sandbox(trusted=False, **window.env()) as box:
                async def visit(pilot, app, answer):
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "claude" in app.windows and "FAKE CLAUDE INTERACTIVE" in window.screen(),
                                timeout=20)
                    if answer:
                        (box.claude_home / ".claude.json").write_text(json.dumps(
                            {"projects": {str(box.workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
                    await pilot.pause(0.3)
                    window.close()
                    await until(pilot, lambda: "claude" not in app.windows, timeout=20)
                    await pilot.pause(2.0)

                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    app.composer.set_value("hello there")
                    await pilot.press("enter")
                    await until(pilot, lambda: app.queue and app.pane.needs, timeout=20)
                    await visit(pilot, app, answer=False)
                    first = (list(app.queue), len(box.turn_calls()))
                    await visit(pilot, app, answer=True)
                    await until(pilot, lambda: box.turn_calls() and not app.running, timeout=30)
                    await pilot.pause(0.5)
                    return first, plain_screen(app), list(app.queue), app.pane.needs, app.pane.paused
                (queue, finished), screen, left, needs, paused = run(box, scenario)
                prompts = [c["argv"][-1] for c in box.turn_calls()]
        self.assertEqual(queue, [("claude", "hello there")])            # still waiting after the first
        self.assertEqual(finished, 0)
        self.assertEqual(prompts, ["hello there"])                       # out once, by itself
        self.assertEqual((left, needs, paused), ([], None, False))
        self.assertNotIn("enter sends the next", screen)
        self.assertNotIn("waits until Claude Code is allowed", screen)

    def test_it_goes_out_after_a_second_visit(self):
        self.two_visits(slow=False)

    def test_it_goes_out_after_a_second_visit_when_the_record_is_slow_to_read(self):
        self.two_visits(slow=True)

    def test_more_messages_while_it_waits_say_the_line_once(self):
        with Sandbox(trusted=False) as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                for text in ("one", "two", "three"):
                    app.composer.set_value(text)
                    await pilot.press("enter")
                    await pilot.pause(0.3)
                return plain_screen(app), list(app.queue)
            screen, queue = run(box, scenario)
        self.assertEqual(screen.count("Claude Code needs your OK for this folder."), 1)
        self.assertEqual([t for _, t in queue], ["one", "two", "three"])


    def test_a_folder_the_agent_would_ask_about_waits_until_its_window_answered(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(trusted=False, **window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello there")
                    await pilot.pause(0.4)
                    waiting = (list(app.queue), plain_screen(app), app.turns_finished)
                    await pilot.press("tab", "right")                    # its own window
                    await until(pilot, lambda: "claude" in app.windows and "FAKE CLAUDE INTERACTIVE" in window.screen(),
                                timeout=20)
                    # The owner answers Claude's own question in there: its record now trusts it.
                    (box.claude_home / ".claude.json").write_text(json.dumps(
                        {"projects": {str(box.workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
                    window.close()
                    await until(pilot, lambda: app.turns_finished >= 1, timeout=30)
                    await pilot.pause(0.4)
                    return waiting, plain_screen(app), list(app.queue)
                (queue, screen, finished), after, left = run(box, scenario)
                prompts = [p for _, _, p in __import__("test_step16").turns(box)]
                xframe_records = box.db.execute("SELECT count(*) FROM trusted_folders").fetchone()[0]
        self.assertEqual(queue, [("claude", "hello there")])
        self.assertEqual(finished, 0)
        self.assertIn("Claude Code needs your OK for this folder. Press Tab+→ to open its window and answer it there.",
                      screen)
        self.assertRegex(screen, r"waiting  Claude Code 1  hello there +→ Claude Code   waits until Claude Code is "
                                 r"allowed in this folder")
        self.assertRegex(screen.splitlines()[-5], r"●  Claude Code [^─]*needs you")     # its mark on the line
        self.assertNotIn("❯ hello there", screen)                         # no band: it has not gone out
        self.assertNotIn("trust this folder", screen)                     # no question of XFRAME's own
        self.assertEqual(prompts, ["hello there"])                        # sent once, by itself
        self.assertEqual(left, [])
        self.assertIn("❯ hello there", after)
        self.assertEqual(after.count("needs your OK"), 1)
        self.assertEqual(xframe_records, 0)

    def test_still_not_trusted_after_the_window_says_so_once_more_and_keeps_waiting(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(trusted=False, **window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello there")
                    await pilot.pause(0.4)
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "claude" in app.windows, timeout=20)
                    await pilot.pause(0.5)
                    window.close()                                       # answered nothing
                    await until(pilot, lambda: "claude" not in app.windows, timeout=20)
                    await pilot.pause(1.0)
                    queue = list(app.queue)
                    await pilot.press("escape")                          # taken back as usual
                    await pilot.pause(0.2)
                    return plain_screen(app), queue, app.composer.text, app.turns_finished
                screen, queue, text, finished = run(box, scenario)
        self.assertEqual(screen.count("Claude Code needs your OK for this folder."), 2)
        self.assertEqual(queue, [("claude", "hello there")])
        self.assertEqual(text, "hello there")
        self.assertEqual(finished, 0)

    def test_trusted_or_covered_by_a_trusted_parent_goes_out_at_once(self):
        for how in ("folder", "parent"):
            with self.subTest(how=how), Sandbox(trusted=False) as box:
                place = box.workspace.resolve() if how == "folder" else box.workspace.resolve().parent
                (box.claude_home / ".claude.json").write_text(json.dumps(
                    {"projects": {str(place): {"hasTrustDialogAccepted": True}}}))

                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello there")
                    await settle(pilot, app, 1)
                    return plain_screen(app)
                screen = run(box, scenario)
                self.assertNotIn("needs your OK", screen)
                self.assertIn("❯ hello there", screen)

    def test_trust_shows_what_each_agent_says_and_asks_nothing(self):
        with Sandbox(trusted=False) as box:
            (box.workspace / "AGENTS.md").write_text("be nice\n")
            (box.codex_home / "config.toml").write_text(f'[projects."{box.workspace.resolve()}"]\ntrust_level = "trusted"\n')

            async def scenario(pilot, app):
                await send(pilot, app, "/trust")
                await pilot.pause(1.0)
                return plain_screen(app), app.chooser.is_open
            screen, asking = run(box, scenario)
            records = box.db.execute("SELECT count(*) FROM trusted_folders").fetchone()[0]
        self.assertFalse(asking)
        self.assertRegex(screen, r"Codex: trusts this folder · loads [^\n]*AGENTS\.md")
        self.assertIn("Claude Code: will ask in its own window (Tab+→)", screen)
        self.assertIn("nothing was changed", screen)
        self.assertEqual(records, 0)


class Gate(unittest.TestCase):
    def test_the_last_check_before_sending_follows_the_agents_own_record_only(self):
        import asyncio
        import sessions
        import workspace
        from workspace import NeedsTrust
        with Sandbox(trusted=False) as box:
            ws = workspace.Workspace(box.db, box.workspace)
            ws.agent = "claude"
            ws.trust()                                                    # an old yes of XFRAME's own
            self.assertTrue(sessions.folder_record(box.db, str(box.workspace.resolve())))
            with self.assertRaises(NeedsTrust) as caught:
                asyncio.run(ws._require_trust())                          # not consulted any more
            self.assertEqual(str(caught.exception), "Claude Code needs your OK for this folder.")
            (box.claude_home / ".claude.json").write_text(json.dumps(
                {"projects": {str(box.workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
            asyncio.run(ws._require_trust())                              # the agent's own record: fine

    def test_help_says_close_and_trust_in_plain_words(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0].plain
            text = run(box, scenario)
        self.assertRegex(text, r"/close +Close this agent's session here and its window")
        self.assertRegex(text, r"/trust +What this folder would load and whether each agent trusts it; "
                               r"it changes nothing")


class WrapperEnds(unittest.TestCase):
    def test_hup_or_term_to_its_window_ends_the_wrapper_cleanly_and_the_visit_is_recorded(self):
        for number in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(signal=number), tempfile.TemporaryDirectory() as folder:
                window = Window(folder)
                with Sandbox(**window.env()) as box:
                    async def scenario(pilot, app):
                        seen = {}
                        original = app.finish_window

                        def finish(key, code=None):
                            window_ = app.windows.get(key)
                            if window_ is not None and window_["status"].exists():
                                seen["status"] = json.loads(window_["status"].read_text())
                            return original(key, code)
                        app.finish_window = finish
                        await to(pilot, app, "claude")
                        await pilot.press("tab", "right")
                        await until(pilot, lambda: "claude" in app.windows and "FAKE CLAUDE INTERACTIVE" in window.screen(),
                                    timeout=20)
                        await pilot.pause(0.5)
                        pid = window_pid(app, "claude")
                        group = os.getpgid(pid)
                        os.killpg(group, number)                          # the window is closed on it
                        await until(pilot, lambda: "claude" not in app.windows, timeout=20)
                        await pilot.pause(0.3)
                        return pid, group, seen, plain_screen(app)
                    pid, group, seen, screen = run(box, scenario)
                    time.sleep(0.5)
                    left = visits(box)
                self.assertEqual(seen["status"]["state"], "done")          # it wrote its end itself
                self.assertFalse(alive(pid))
                self.assertFalse(group_alive(group))
                self.assertRegex(screen, r"Claude Code( \([^)]+\))? window closed")
                self.assertTrue(left and all(row[0] is not None for row in left))


class Leaving(unittest.TestCase):
    def leave(self, how):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(FAKE_DELAY="0.05", **window.env()) as box:
                async def scenario(pilot, app):
                    await two_codex_entries(pilot, app)
                    await to(pilot, app, "codex")
                    await pilot.press("tab", "left")                      # Codex's first entry: a window
                    await until(pilot, lambda: "codex" in app.windows, timeout=20)
                    await to(pilot, app, "claude")
                    await pilot.press("tab", "right")                     # Claude Code: a window
                    await until(pilot, lambda: "claude" in app.windows, timeout=20)
                    await until(pilot, lambda: all(json.loads(w["status"].read_text() or "{}").get("pid")
                                                   for w in app.windows.values() if w["status"].exists()), timeout=20)
                    await pilot.pause(0.8)
                    programs = [window_pid(app, key) for key in ("codex", "claude")]
                    groups = [os.getpgid(pid) for pid in programs]
                    await to(pilot, app, "codex~2")
                    await send(pilot, app, "a long one [fake:hang]")      # a running reply
                    await until(pilot, lambda: app.panes["codex~2"].ws.turn is not None, timeout=10)
                    await send(pilot, app, "/terminal")
                    await send(pilot, app, "sleep 60")                    # a running terminal command
                    await until(pilot, lambda: app.terminal_run is not None and app.terminal_run.process, timeout=10)
                    command = app.terminal_run.process.pid
                    turn = app.panes["codex~2"].ws.turn.process.pid
                    if how == "sigterm":
                        app.terminate(signal.SIGTERM)
                    else:
                        await send(pilot, app, "/exit")
                        await pilot.pause(0.3)
                        await send(pilot, app, "/exit")                   # the "again" rule while replying
                    for _ in range(100):
                        if not app.is_running:
                            break
                        await pilot.pause(0.1)
                    return programs, groups, command, turn
                programs, groups, command, turn = run(box, scenario, size=(146, 40))
                time.sleep(2.5)
                finished = visits(box)
                grandchildren = [c["pid"] for c in box.calls() if c["agent"] == "grandchild"]
        for pid in (*programs, command, turn):
            self.assertFalse(alive(pid), pid)
        for group in groups:
            self.assertFalse(group_alive(group), group)
        for pid in grandchildren:
            self.assertFalse(alive(pid), pid)
        self.assertEqual(len(finished), 2)
        self.assertTrue(all(row[0] is not None for row in finished))      # both visits finished

    def test_sigterm_closes_everything_it_started(self):
        self.leave("sigterm")

    def test_exit_closes_everything_it_started(self):
        self.leave("/exit")


if __name__ == "__main__":
    unittest.main()
