"""Step 29: fixes from the owner and the hands-on tester. Fakes only."""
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


def tall_welcome(box, chats=5, open_tasks=2):
    """A welcome with recent chats and open tasks, as after some use."""
    import sessions
    import tasks
    sessions.initialize(box.db)
    tasks.initialize(box.db)
    for n in range(chats):
        sessions.create_session(box.db, "claude", str(box.workspace), f"chat number {n}")
    for n in range(open_tasks):
        tasks.create(box.db, f"job number {n}", str(box.workspace), "claude")


class WelcomeStaysPut(unittest.TestCase):
    def test_a_list_opened_on_the_first_screen_never_moves_the_welcome(self):
        with Sandbox() as box:
            tall_welcome(box)

            async def scenario(pilot, app):
                await pilot.pause(0.5)
                before = plain_screen(app).splitlines()
                app.composer.set_value("/")
                await pilot.pause(0.5)
                opened = plain_screen(app).splitlines()
                scrolled = (app.transcript.scroll_y, app.transcript.show_vertical_scrollbar)
                await pilot.press("escape")
                await pilot.pause(0.5)
                return before, opened, scrolled, plain_screen(app).splitlines()
            before, opened, (scroll_y, bar), after = run(box, scenario)
        top = next(i for i, row in enumerate(before) if "Claude Code and Codex. One window. One chat." in row)
        self.assertIn("Claude Code and Codex. One window. One chat.", opened[top])       # the banner did not move
        self.assertEqual(opened[:top + 1], before[:top + 1])
        self.assertIn("commands", "\n".join(opened))                       # the list is open
        self.assertEqual(scroll_y, 0)
        self.assertFalse(bar)                                              # no scrollbar
        self.assertEqual(after, before)                                    # all back where it was

    def test_after_resizing_the_welcome_is_drawn_again_in_full_at_the_top(self):
        with Sandbox() as box:
            tall_welcome(box)

            async def scenario(pilot, app):
                await pilot.pause(0.5)
                before = plain_screen(app)
                for size in ((60, 32), (146, 12), (146, 32), (146, 9), (146, 32)):
                    await pilot.resize_terminal(*size)
                    await pilot.pause(0.4)
                return before, plain_screen(app), app.transcript.scroll_y
            before, after, scroll_y = run(box, scenario)
        self.assertEqual(after, before)                                    # in full, at the top again
        self.assertEqual(scroll_y, 0)


HIS_MODELS = ["claude-opus-4-8", "claude-opus-4-6", "claude-opus-4-7", "claude-opus-5-5", "claude-mythos-5-2",
              "claude-mythos-5-1", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2", "claude-fable-5-1"]
PICKER_MODELS = ["opus", "fable", "sonnet", "haiku", "claude-fable-5-1",
                 "claude-haiku-4-5-20251001", "claude-sonnet-5", "claude-opus-5", "claude-fable-5",
                 "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6",
                 "claude-mythos-5-2", "claude-mythos-5-1"]


def claude_records(box, models=HIS_MODELS, age_days=1, project="-home-someone-work"):
    """Session records of Claude Code's own (as in the owner's), in the fake config folder."""
    folder = box.claude_home / "projects" / project
    folder.mkdir(parents=True, exist_ok=True)
    for n, model in enumerate(models):
        path = folder / f"{n:08d}-0000-4000-8000-000000000000.jsonl"
        path.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"
                        + json.dumps({"type": "assistant", "message": {"model": model, "content": []}}) + "\n")
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
    return folder


async def versions_loaded(pilot, app):
    import agents
    await until(pilot, lambda: agents.get("claude").known_versions, timeout=10)
    await pilot.pause(0.2)


async def entry_with(pilot, app, model):
    """Another entry with that model, as Tab+Up/Down makes it (part 3: /model changes the chat's
    own model in place instead)."""
    app.apply_model(model)
    await pilot.pause(0.2)


class ClaudeModelNames(unittest.TestCase):
    def test_family_and_version(self):
        import agents
        claude, codex = agents.get("claude"), agents.get("codex")
        for name, shown in (("claude-opus-4-8", "opus 4.8"), ("claude-haiku-5-5", "haiku 5.5"),
                            ("claude-opus-4-8-20260101", "opus 4.8"), ("opus", "opus"),
                            ("something-else", "something-else"), ("claude-sonnet-5-5[1m]", "sonnet 5.5 [1m]")):
            self.assertEqual(claude.display_model(name), shown)
        self.assertEqual(codex.display_model("gpt-6.2-astra"), "gpt-6.2-astra")

    def test_the_list_has_the_aliases_with_their_versions_then_every_other_version_in_use(self):
        with Sandbox() as box:
            claude_records(box)
            claude_records(box, ["claude-old-1-1"], age_days=40, project="old")   # over 30 days: not read

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await versions_loaded(pilot, app)
                values, _ = app.model_choices()
                app.composer.set_value("/model")
                await pilot.press("enter")
                await pilot.pause(0.3)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                return values, rows
            values, rows = run(box, scenario, size=(146, 40))
        self.assertEqual(values, ["", *PICKER_MODELS])
        self.assertEqual(rows[:16], ["Default", "opus 5.5", "fable 5.2", "sonnet 5.5", "haiku 5.5",
                                     "fable 5.1", "haiku 4.5", "sonnet 5", "opus 5", "fable 5", "opus 4.8",
                                     "opus 4.7", "opus 4.6", "sonnet 4.6", "mythos 5.2", "mythos 5.1"])
        self.assertNotIn("old 1.1", rows)
        self.assertEqual(len(rows), len(set(rows)))                       # no twins

    def test_program_list_is_ready_before_records_are_read_and_nothing_is_written_there(self):
        import agents
        with Sandbox() as box:
            folder = claude_records(box)
            before = sorted((p.name, p.stat().st_mtime) for p in box.claude_home.rglob("*"))
            real = agents.get("claude").scan_versions

            def slow(*args, **kwargs):
                time.sleep(1.5)                                           # a slow disk
                return real(*args, **kwargs)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                early = app.model_choices()[0]
                await versions_loaded(pilot, app)
                return early, app.model_choices()[0]
            agents.get("claude").scan_versions = slow
            try:
                early, later = run(box, scenario)
            finally:
                del agents.get("claude").scan_versions
            cache = json.loads((box.dir / "state" / "claude-models.json").read_text())
            untouched = sorted((p.name, p.stat().st_mtime) for p in box.claude_home.rglob("*")) == before
            # A second start within a day uses the cache: a new record is not read yet.
            claude_records(box, ["claude-zeta-9-9"], project="newer")

            async def again(pilot, app):
                await versions_loaded(pilot, app)
                return app.model_choices()[0]
            second = run(box, again)
        self.assertEqual(early, ["", *PICKER_MODELS])                         # record scan did not delay it
        self.assertIn("claude-opus-4-8", later)
        self.assertEqual(sorted(cache["models"]), sorted(HIS_MODELS))
        self.assertNotIn("claude-zeta-9-9", second)                        # once a day at most
        self.assertTrue(untouched)                                         # nothing written under it

    def test_names_everywhere_and_the_default_step_is_told_apart(self):
        with Sandbox() as box:
            claude_records(box)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await versions_loaded(pilot, app)
                await send(pilot, app, "hello")                           # default: claude-haiku-5-5
                await settle(pilot, app, 1)
                line_default = plain_screen(app).splitlines()[-5]
                await entry_with(pilot, app, "claude-opus-4-8")
                await pilot.pause(0.2)
                placeholder = app.composer.placeholder
                await send(pilot, app, "on opus 4.8")
                await settle(pilot, app, 2)
                return line_default, placeholder, plain_screen(app), app.welcome.facts
            line_default, placeholder, screen, _ = run(box, scenario, size=(146, 40))
            argv = [c["argv"] for c in box.turn_calls()][-1]
        self.assertIn("●  Claude Code default · haiku 5.5", line_default)  # the Default step
        self.assertEqual(placeholder, "Message Claude Code opus 4.8")
        self.assertRegex(screen, r"●  Claude Code  opus 4\.8  ")           # the line under the reply
        self.assertRegex(screen, r"●  Claude Code opus 4\.8 ")              # the agents line
        self.assertNotIn("claude-opus-4-8", screen)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-4-8")   # the full name is sent

    def test_held_tab_and_down_steps_through_the_whole_list(self):
        from test_step26 import gesture, hold_tab
        with Sandbox() as box:
            claude_records(box)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await versions_loaded(pilot, app)
                await send(pilot, app, "hello")                           # its default: claude-haiku-5-5
                await settle(pilot, app, 1)
                values = app.model_choices()[0]
                steps = len(values) - 1
                seen = await gesture(pilot, app, hold_tab() + [(0.05, "down")] + [(0.4, "down")] * (steps - 1))
                return values, [m for _, m, _ in seen]
            values, seen = run(box, scenario, size=(146, 40))
        # "haiku" is the model the default entry runs (haiku 5.5): that entry, never a twin; the
        # next arrow goes on from there.
        expected = ["" if v == "haiku" else v for v in values[1:]]
        self.assertEqual(seen, expected)

    def test_alias_and_version_entries_follow_the_model_they_run(self):
        with Sandbox() as box:
            claude_records(box)

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await versions_loaded(pilot, app)
                await entry_with(pilot, app, "claude-opus-4-8")
                await send(pilot, app, "on opus 4.8")
                await settle(pilot, app, 1)
                four_eight = app.current
                await entry_with(pilot, app, "opus")                     # opus is 5.5, not 4.8
                await pilot.pause(0.2)
                alias_entry = (app.current, app.pane.pending)
                await send(pilot, app, "on opus")
                await settle(pilot, app, 2)
                used_alias = app.current
                await entry_with(pilot, app, "claude-opus-5-5")          # the same model as "opus"
                await pilot.pause(0.2)
                return four_eight, alias_entry, used_alias, app.current, list(app.panes)
            four_eight, (alias_key, pending), used_alias, current, panes = run(box, scenario)
            sent = [c["argv"][c["argv"].index("--model") + 1] for c in box.turn_calls() if "--model" in c["argv"]]
        self.assertNotEqual(alias_key, four_eight)                         # a new entry for opus
        self.assertTrue(pending)
        self.assertEqual(current, used_alias)                              # claude-opus-5-5 = its entry
        self.assertEqual(sent, ["claude-opus-4-8", "opus"])                # an alias row sends the alias
        self.assertEqual(len([p for p in panes if p.startswith("claude")]), 2)   # 4.8 (in place) and opus


class CloseKeepsMessagesWithTheirAgent(unittest.TestCase):
    def test_after_close_the_next_message_goes_to_the_same_agent_and_the_note_says_so(self):
        # The busy agent refuses a send into its reply, so both messages are still waiting at /close.
        with Sandbox(FAKE_DELAY="0.05", FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "on codex")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "on the default")
                await settle(pilot, app, 2)
                await to(pilot, app, "codex")
                await entry_with(pilot, app, "gpt-6.2-sol")                # Codex sol: a new entry
                await send(pilot, app, "on sol")
                await settle(pilot, app, 3)
                await to(pilot, app, "claude")
                await entry_with(pilot, app, "custom-1")                  # right after Codex sol
                await send(pilot, app, "slow one [fake:slow]")
                await until(pilot, lambda: app.pane.replying, timeout=10)
                closed = app.current
                await send(pilot, app, "waiting one")
                await send(pilot, app, "waiting two")
                await send(pilot, app, "/close")
                await send(pilot, app, "/close")
                await until(pilot, lambda: closed not in app.panes, timeout=15)
                await pilot.pause(0.5)
                first, live = app.composer.text, plain_screen(app)
                app.composer.set_value("")
                await pilot.press("up")
                return app.thread.id, closed, app.current, (first, app.composer.text), live

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return plain_screen(app)
            conversation, closed, current, text, live = run(box, scenario, size=(146, 45))
            reopened = run(box, again, size=(146, 60))
        self.assertEqual(current, "claude")                                # Claude Code, not Codex
        self.assertEqual(text, ("waiting one", "waiting two"))
        self.assertIn("Next message goes to Claude Code", live)
        for screen in (live, reopened):
            self.assertRegex(screen, r"slow one \[fake:slow\] +→ Claude Code custom-1")   # never a key
            self.assertNotIn(closed, screen)

    def test_with_no_other_entry_of_that_agent_the_first_entry_is_next(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "hello")
                await settle(pilot, app, 1)
                await send(pilot, app, "/close")
                await pilot.pause(0.3)
                return app.current, list(app.panes)
            current, panes = run(box, scenario)
        self.assertEqual(current, panes[0])


class NewChatModels(unittest.TestCase):
    def test_new_chat_uses_the_open_entry_model_after_a_turn(self):
        import sessions
        with Sandbox() as box:
            sessions.initialize(box.db)
            sessions.set_setting(box.db, "default-model:claude", "claude-opus-5-5")

            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                self.assertIsNone(app.pane.ws.model())                      # the default: nothing is sent
                self.assertIn("opus 5.5", app.display_model(app.current))   # its last known name is only shown
                self.assertEqual(next(w["model"] for w in app.team_workers() if w["agent"] == "claude"),
                                 "claude-opus-5-5")
                await send(pilot, app, "/model sonnet")
                await send(pilot, app, "this chat uses sonnet")
                await settle(pilot, app, 1)
                self.assertEqual(app.pane.ws.model(), "sonnet")
                await send(pilot, app, "/new")
                return app.panes["claude"].ws.model()
            self.assertEqual(run(box, scenario), "sonnet")

    def test_a_refused_model_is_a_chosen_entry_model_but_not_a_successful_model(self):
        import sessions
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "/model bogus-zz")
                await send(pilot, app, "hello")                           # refused by the agent
                await settle(pilot, app, 1)
                refused = sessions.setting(app.ws.db, "model:claude")
                await send(pilot, app, "/new")
                after_refused = app.panes["claude"].ws.entry_model
                await send(pilot, app, "/model sonnet")
                await send(pilot, app, "hello again")                     # this one works
                await settle(pilot, app, 2)
                await send(pilot, app, "/new")
                return refused, after_refused, app.panes["claude"].ws.entry_model
            refused, after_refused, after_good = run(box, scenario)
        self.assertNotEqual(refused, "bogus-zz")
        self.assertEqual(after_refused, "bogus-zz")
        self.assertEqual(after_good, "sonnet")                             # a model that worked is kept


class SmallOnes(unittest.TestCase):
    def test_voice_with_an_unknown_word_says_how_and_changes_nothing(self):
        import sessions
        with Sandbox() as box:
            async def scenario(pilot, app):
                before = sessions.setting(app.ws.db, "voice")
                await send(pilot, app, "/voice maybe")
                await pilot.pause(0.2)
                return before, sessions.setting(app.ws.db, "voice"), plain_screen(app)
            before, after, screen = run(box, scenario)
        self.assertEqual(after, before)
        self.assertIn("/voice turns voice on or off: /voice on, /voice off, or /voice alone to switch.", screen)

    def test_help_says_what_tab_does_now(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.help_text()[0].plain
            text = run(box, scenario)
        self.assertRegex(text, r"tab +step to the next entry on the agents line")
        self.assertNotIn("choose the other agent", text)

    def test_the_take_back_hint_shows_whenever_esc_would_take_back(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await until(pilot, lambda: app.ws.turn is not None, timeout=20)
                await send(pilot, app, "waiting")
                empty = app.hints()
                app.composer.set_value("typing something")
                typing = app.hints()
                await to(pilot, app, "codex")
                app.composer.set_value("")
                other = app.hints()
                await pilot.press("ctrl+c", "ctrl+c")
                return empty, typing, other
            empty, typing, other = run(box, scenario)
        self.assertIn("esc take back last waiting", empty)
        self.assertNotIn("esc take back last waiting", typing)
        self.assertIn("esc take back last waiting", other)                 # Esc takes back the newest, for any agent

    def test_a_drag_past_the_chat_selects_only_chat_text(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.items import UserMessage
                await to(pilot, app, "claude")
                await send(pilot, app, "copy me please")
                await settle(pilot, app, 1)
                band = app.query(UserMessage).last()
                status = app.query_one("#status")
                await pilot.mouse_down(band, offset=(2, 0))
                await pilot.hover(status, offset=(60, 1))                 # down into the frame
                await pilot.mouse_up(status, offset=(60, 1))
                await pilot.pause(0.3)
                return app.selected_text()
            text = run(box, scenario, size=(146, 32))
        self.assertIn("copy me please", text)
        for frame in ("% used", "% left", "tab agent", "ready", "Message Claude Code", "─────", "── ●"):
            self.assertNotIn(frame, text)

    def test_window_notes_in_a_reopened_chat_have_no_reply_bar(self):
        from test_step17 import Window
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env()) as box:
                async def first(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello")
                    await settle(pilot, app, 1)
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "claude" in app.windows, timeout=20)
                    await pilot.pause(0.5)
                    window.close()
                    await until(pilot, lambda: "claude" not in app.windows, timeout=20)
                    return app.thread.id

                async def again(pilot, app):
                    from ui.items import ReplyBlock, Line
                    await app.resume_conversation(conversation)
                    await pilot.pause(0.6)
                    inside = [w.text.plain for b in app.query(ReplyBlock) for w in b.query(Line)]
                    outside = [w.text.plain for w in app.transcript.children if isinstance(w, Line)]
                    return inside, outside
                conversation = run(box, first)
                inside, outside = run(box, again)
        self.assertFalse([t for t in inside if "window closed" in t])
        self.assertTrue([t for t in outside if "window closed" in t])

    def test_usage_bars_do_not_touch(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                return app.usage_report()[0].plain
            text = run(box, scenario)
        self.assertNotIn("█", text)
        self.assertIn("▱", text)


class QuickWindowCloses(unittest.TestCase):
    def run_quick_window(self, how):
        from test_step17 import Window
        from test_step27 import alive, group_alive, window_pid
        import sessions
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(FAKE_NATIVE_QUICK="1", **window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await send(pilot, app, "hello")
                    await settle(pilot, app, 1)
                    await pilot.press("tab", "right")
                    await until(pilot, lambda: "Press Enter to close this window." in window.screen(), timeout=20)
                    await pilot.pause(0.5)
                    pid = window_pid(app, "claude")
                    group = os.getpgid(pid)
                    session = app.ws.session
                    if how == "close":
                        await send(pilot, app, "/codex")
                        await send(pilot, app, "hi codex")
                        await settle(pilot, app, 2)
                        await to(pilot, app, "claude")
                        await send(pilot, app, "/close")
                        await until(pilot, lambda: "claude" not in app.windows, timeout=10)
                    else:
                        app.terminate(signal.SIGTERM)
                        for _ in range(100):
                            if not app.is_running:
                                break
                            await pilot.pause(0.1)
                    return pid, group, session
                pid, group, session = run(box, scenario)
                time.sleep(0.5)
                locked = sessions.is_locked(session)
        self.assertFalse(alive(pid))
        self.assertFalse(group_alive(group))
        self.assertFalse(locked)                                           # its lock is gone

    def test_close_ends_a_window_whose_program_ended_at_once(self):
        self.run_quick_window("close")

    def test_leaving_ends_a_window_whose_program_ended_at_once(self):
        self.run_quick_window("leave")


if __name__ == "__main__":
    unittest.main()


# -- item 8: disk space on the usage line ------------------------------------------------
def his_statuses(claude=29.0, codex=29.0, claude_days=2.5, codex_days=7.4):
    """Both agents with week readings as long as his real ones: Claude "29% · resets Mon 20:00"
    (within six days: the weekday), Codex "71% left · resets Dec 02 09:03"."""
    from agents.base import Status
    now = time.time()

    def row(percent, days):
        return {"window": "7d", "percent": percent, "status": "allowed", "resets_at": now + days * 86400,
                "observed": now, "reset": False}
    return [Status("claude", "Claude Code", True, "", [], [row(claude, claude_days)]),
            Status("codex", "Codex", True, "", [], [row(codex, codex_days)])]


HIS_DISK = {"used": 96.0, "free": 74e9, "change": 1.2e9}


def usage_line(width, disk=HIS_DISK, statuses=None):
    from ui.items import footer_usage
    from ui.theme import Glyphs
    return footer_usage(statuses or his_statuses(), Glyphs(True), width, disk)


class DiskOnUsageLine(unittest.TestCase):
    def test_the_full_line_includes_both_reset_clocks(self):
        line = usage_line(160).plain
        self.assertLessEqual(len(line), 160)
        self.assertRegex(line, r"^  Claude Code week ▰{3}▱{7} 29% · resets \w{3} \d\d:\d\d   "
                               r"Codex week ▰{7}▱{3} 71% left · resets \w{3} \d\d \d\d:\d\d   "
                               r"disk ▰{9}▱ 74 GB free · 1\.2 GB gone$")
        self.assertNotIn("used", line)                     # dropped from the week bars, to make room
        self.assertNotRegex(usage_line(146).plain, r"\d\d:\d\d")  # "left" takes five more columns

    def steps(self):
        """The line from the full reading down, one form per shortening step."""
        forms, width = [], 160
        while width > 40:
            line = usage_line(width).plain
            self.assertLessEqual(len(line), width)          # never cut, never wider
            if not forms or forms[-1] != line:
                forms.append(line)
            width -= 1
        return forms

    def test_each_shortening_step_in_order(self):
        forms = self.steps()
        full, no_clock, no_change, no_bar, no_disk = forms[:5]
        self.assertRegex(full, r"resets \w{3} \d\d:\d\d   Codex .* resets \w{3} \d\d \d\d:\d\d   disk")
        # 1. the reset day stays, its clock time goes
        self.assertRegex(no_clock, r"Claude Code week ▰{3}▱{7} 29% · resets \w{3}   Codex week ▰{7}▱{3} 71% left · "
                                   r"resets \w{3} \d\d   disk")
        self.assertNotRegex(no_clock, r"\d\d:\d\d")
        self.assertIn("disk ▰▰▰▰▰▰▰▰▰▱ 74 GB free · 1.2 GB gone", no_clock)
        # 2. the gone/freed part goes
        self.assertTrue(no_change.endswith("disk ▰▰▰▰▰▰▰▰▰▱ 74 GB free"))
        # 3. the disk bar goes: "disk 74 GB free" stays
        self.assertTrue(no_bar.endswith("   disk 74 GB free"))
        # 4. the disk item goes; the week bars keep their place
        self.assertNotIn("disk", no_disk)
        self.assertRegex(no_disk, r"Claude Code week ▰{3}▱{7} 29% · resets \w{3}   Codex week ▰{7}▱{3} 71% left")
        for before, after in zip(forms, forms[1:5]):
            self.assertLess(len(after), len(before))

    def test_far_out_resets_lose_the_clock_times_at_146_columns(self):
        both = his_statuses(claude_days=6.5)
        self.assertEqual(len(usage_line(400, statuses=both).plain), 153)
        line = usage_line(146, statuses=both).plain
        self.assertRegex(line, r"29% · resets \w{3} \d\d   Codex .* 71% left · resets \w{3} \d\d   disk .* · 1\.2 GB gone$")

    def test_gone_freed_or_nothing(self):
        from ui.items import disk_amount, disk_change
        gone = usage_line(200, dict(HIS_DISK, change=1.2e9)).plain
        freed = usage_line(200, dict(HIS_DISK, change=-0.4e9)).plain
        nothing = usage_line(200, dict(HIS_DISK, change=0.09e9)).plain
        also_nothing = usage_line(200, dict(HIS_DISK, change=-0.09e9)).plain
        self.assertTrue(gone.endswith("74 GB free · 1.2 GB gone"))
        self.assertTrue(freed.endswith("74 GB free · 0.4 GB freed"))
        self.assertTrue(nothing.endswith("74 GB free"))
        self.assertTrue(also_nothing.endswith("74 GB free"))
        self.assertEqual(disk_change(12.4e9), "12 GB gone")
        # Free space: whole GB from 10 GB, one decimal below, MB below 1 GB.
        self.assertEqual([disk_amount(n) for n in (74.4e9, 7.44e9, 0.74e9)], ["74 GB", "7.4 GB", "740 MB"])

    def test_bar_is_the_share_used_coloured_by_how_full(self):
        from ui.items import footer_disk
        from ui.theme import Glyphs, meta_style
        g = Glyphs(True)
        for used, colour in ((79.9, "green"), (80, "yellow"), (89.9, "yellow"), (90, "red"), (96, "red")):
            item = footer_disk(dict(HIS_DISK, used=used), g)
            start = item.plain.index("▰")
            styles = [span.style for span in item.spans if span.start <= start < span.end]
            self.assertIn(meta_style(colour), styles, (used, colour))
        self.assertIn("▰▰▰▰▰▱▱▱▱▱", footer_disk(dict(HIS_DISK, used=50), g).plain)

    def test_no_disk_reading_leaves_the_line_as_it_was(self):
        line = usage_line(146, disk=None).plain
        self.assertNotIn("disk", line)
        self.assertIn("29% used", line)                     # nothing made room for it

    def app_footer(self, readings, steps):
        """The app with the disk on (as outside the tests), shutil.disk_usage giving `readings`
        one after another; `steps` runs inside it."""
        from collections import namedtuple
        from unittest import mock
        Usage = namedtuple("Usage", "total used free")
        calls = []

        def fake(path):
            calls.append(path)
            reading = readings[min(len(calls), len(readings)) - 1]
            if isinstance(reading, Exception):
                raise reading
            if callable(reading):
                return reading()
            free, used = reading
            return Usage(free + used, used, free)
        with Sandbox() as box, mock.patch("shutil.disk_usage", fake):
            os.environ.pop("XFRAME_NO_DISK")
            return run(box, lambda pilot, app: steps(pilot, app, calls), size=(146, 32)), str(box.workspace)

    def test_the_app_shows_it_and_counts_from_its_start(self):
        async def steps(pilot, app, calls):
            await until(pilot, lambda: "disk" in plain_screen(app).splitlines()[-1], timeout=5)
            first = plain_screen(app).splitlines()[-1]
            app.next_disk()                                   # what the 10 s timer does
            await until(pilot, lambda: "gone" in plain_screen(app).splitlines()[-1], timeout=5)
            gone = plain_screen(app).splitlines()[-1]
            app.next_disk()
            await until(pilot, lambda: "freed" in plain_screen(app).splitlines()[-1], timeout=5)
            return first, gone, plain_screen(app).splitlines()[-1], list(calls)
        (first, gone, freed, calls), folder = self.app_footer(
            [(80e9, 1520e9), (78.8e9, 1521.2e9), (80.4e9, 1519.6e9)], steps)
        self.assertTrue(first.rstrip().endswith("disk ▰▰▰▰▰▰▰▰▰▱ 80 GB free"))    # nothing yet
        self.assertTrue(gone.rstrip().endswith("disk ▰▰▰▰▰▰▰▰▰▱ 79 GB free · 1.2 GB gone"))
        self.assertTrue(freed.rstrip().endswith("80 GB free · 0.4 GB freed"))
        self.assertEqual(set(calls), {folder})                 # the folder XFRAME runs in

    def test_no_reading_no_item_and_a_slow_disk_never_holds_the_screen(self):
        import threading
        release = threading.Event()

        def slow():
            release.wait(10)
            raise OSError("gone away")

        async def steps(pilot, app, calls):
            await pilot.pause(0.5)
            for _ in range(5):
                app.next_disk()                               # while the reading hangs
            app.composer.set_value("")
            await pilot.press("h", "i")                       # the screen still answers
            typed = app.composer.text
            screen = plain_screen(app)
            release.set()
            await until(pilot, lambda: not app.disk_reading, timeout=5)
            await pilot.pause(0.3)
            return typed, screen, len(calls), plain_screen(app), app.disk
        (typed, screen, count, after, disk), _ = self.app_footer([slow], steps)
        self.assertEqual(typed, "hi")
        self.assertEqual(count, 1)                             # one reading at a time, no pile-up
        self.assertNotIn("disk", screen.splitlines()[-1])
        self.assertNotIn("disk", after.splitlines()[-1])       # no reading: simply not shown
        self.assertIsNone(disk)
        self.assertIn("Claude Code", after.splitlines()[-1])

    def test_narrower_still_keeps_the_same_look(self):
        forms = self.steps()
        later = forms[5:]
        self.assertTrue(later)
        for line in later:
            self.assertNotIn("used", line)                 # "used" does not come back
            self.assertNotIn("disk", line)
            self.assertRegex(line, r"Claude Code week .*29%")
        self.assertIn("▰", later[0])                       # the bars are the last to go


# -- coordinator's check: the scan must read every record of the last 30 days ------------
class ScanReadsEveryRecentRecord(unittest.TestCase):
    def records(self, root, models, project="-home-someone-work", filler=0, start=0):
        folder = Path(root) / "projects" / project
        folder.mkdir(parents=True, exist_ok=True)
        now = time.time()
        paths = []
        for n, model in enumerate(models):
            path = folder / f"{start + n:08d}-0000-4000-8000-000000000000.jsonl"
            with open(path, "w") as out:
                out.write(json.dumps({"type": "user", "message": {"content": "x" * filler}}) + "\n")
                out.write(json.dumps({"type": "assistant", "message": {"model": model}}) + "\n")
            stamp = now - 3600 - (start + n) * 60          # the first is the newest
            os.utime(path, (stamp, stamp))
            paths.append(path)
        return paths

    def test_old_files_far_down_the_list_are_read_too(self):
        from agents.claude import Claude
        with tempfile.TemporaryDirectory() as root:
            self.records(root, ["claude-opus-5-5"] * 900)
            self.records(root, ["claude-opus-4-7", "claude-mythos-5-1", "claude-fable-5-1"], start=900)
            self.records(root, ["claude-opus-4-4"], project="a/b/subagents", start=903)   # deeper too
            found = Claude.scan_versions(root)
        self.assertEqual(found, ["claude-fable-5-1", "claude-mythos-5-1", "claude-opus-4-4", "claude-opus-4-7",
                                 "claude-opus-5-5"])

    def test_a_big_record_is_read_whole_in_pieces(self):
        from unittest import mock
        from agents.claude import Claude
        with tempfile.TemporaryDirectory() as root:
            self.records(root, ["claude-fable-5-1"], filler=6 << 20)            # the name after 6 MB
            self.assertEqual(Claude.scan_versions(root), ["claude-fable-5-1"])
            small = tempfile.mkdtemp(dir=root)
            self.records(small, ["claude-fable-5-1"])
            reads = []
            real_open = open

            def watched(path, mode="r", *args, **kwargs):
                handle = real_open(path, mode, *args, **kwargs)
                if "b" in mode:
                    real_read = handle.read

                    def read(size=-1):
                        reads.append(size)
                        return real_read(size)
                    handle.read = read
                return handle
            for size in range(23, 140):                    # some of these cut the name in two
                with mock.patch("builtins.open", watched), mock.patch.object(Claude, "SCAN_CHUNK", size):
                    found = Claude.scan_versions(small)
                self.assertEqual(found, ["claude-fable-5-1"], size)   # a cut name is still found
                self.assertTrue(reads)
                self.assertNotIn(-1, reads)                 # never the whole file at once
                self.assertEqual(set(reads), {size})
                reads.clear()

    def test_a_record_that_vanishes_during_the_walk_is_passed_over(self):
        from unittest import mock
        from agents.claude import Claude
        with tempfile.TemporaryDirectory() as root:
            paths = self.records(root, ["claude-opus-4-7", "claude-opus-4-8", "claude-opus-4-6"])
            real_open = open

            def vanishing(path, *args, **kwargs):
                if Path(path) == paths[1]:
                    Path(path).unlink()                     # gone between the walk and the read
                return real_open(path, *args, **kwargs)
            with mock.patch("builtins.open", vanishing):
                found = Claude.scan_versions(root)
        self.assertEqual(found, ["claude-opus-4-6", "claude-opus-4-7"])

    def test_it_stops_after_its_time_and_keeps_what_it_found(self):
        from unittest import mock
        from agents.claude import Claude
        with tempfile.TemporaryDirectory() as root:
            self.records(root, [f"claude-opus-4-{n}" for n in range(20)])
            real_open = open

            def slow(path, *args, **kwargs):
                time.sleep(0.1)                             # a slow disk
                return real_open(path, *args, **kwargs)
            started = time.monotonic()
            with mock.patch("builtins.open", slow), mock.patch.object(Claude, "SCAN_SECONDS", 0.45):
                found = Claude.scan_versions(root)
            took = time.monotonic() - started
        self.assertLess(took, 1.0)
        self.assertIn("claude-opus-4-0", found)             # the newest first
        self.assertLess(len(found), 20)
        self.assertGreater(len(found), 1)


class WelcomeNamesTheVersion(unittest.TestCase):
    def test_an_alias_on_the_welcome_has_its_version_like_the_agents_line(self):
        with Sandbox() as box:
            (box.claude_home / "settings.json").write_text(json.dumps({"model": "fable", "effortLevel": "high"}))
            claude_records(box)

            async def scenario(pilot, app):
                await versions_loaded(pilot, app)
                await until(pilot, lambda: "fable 5.2" in plain_screen(app).split("here")[0], timeout=5)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 32))
        welcome = screen.split("here")[0]
        self.assertIn("Claude Code 2.1.331 · fable 5.2 · high effort", welcome)
        self.assertIn("Claude Code default · fable 5.2", screen.splitlines()[-5].replace("●  ", ""))
