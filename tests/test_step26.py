"""Step 26: an ENTRY is an agent + a model + its own session. Every model used in a chat is its
own entry on the agents line. Fakes only."""
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402


async def tab_step(pilot, app, key="down"):
    """Tab + Down (or Up): the model of the selected entry's agent, as a quick combo."""
    await pilot.press("tab", key)
    await until(pilot, lambda: not app.switch_mode, timeout=3)
    await pilot.pause(0.1)


async def lone_tab(pilot, app):
    before = app.current
    await pilot.press("tab")
    await until(pilot, lambda: app.current != before and not app.switch_mode, timeout=3)
    await pilot.pause(0.1)


def turn_starts(box):
    """(thread id, model) of every Codex turn, as the fake app-server got them."""
    return [(c["argv"][1], c["argv"][2]) for c in box.calls()
            if c["agent"] == "codex" and c["argv"][:1] == ["app-server:turn/start"]]


def agents_line(app):
    return plain_screen(app).splitlines()[-5]


class Entries(unittest.TestCase):
    def test_tab_down_then_a_message_makes_a_second_codex_entry_with_its_own_session(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                import sessions
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                first = app.panes["codex"].ws.session
                context = sessions.context_of(app.ws.db, first)
                await tab_step(pilot, app)
                pending = (app.current, app.pane.pending, agents_line(app))
                await send(pilot, app, "hello again")
                await settle(pilot, app, 2)
                return (first, context, pending, app.current, app.ws.session, app.panes["codex"].ws.session,
                        sessions.context_of(app.ws.db, first), agents_line(app), plain_screen(app))
            (first, context, (pending_key, pending, line), current, second, still, context_after,
             line_after, screen) = run(box, scenario, size=(146, 40))
            starts = turn_starts(box)
            rows = box.db.execute("SELECT native_id, model FROM agent_sessions WHERE agent='codex' "
                                  "ORDER BY rowid").fetchall()
        self.assertEqual(pending_key, "codex~2")
        self.assertTrue(pending)
        self.assertRegex(line, r"●  Codex \S+ \S+ ── ●  Claude Code [^─]+ ── ●  Codex \S+( \S+)? new ")
        self.assertEqual(current, "codex~2")
        self.assertNotEqual(first, second)
        self.assertEqual(still, first)                                    # the first keeps its session
        self.assertEqual(context_after, context)                          # and its context reading
        self.assertEqual(len(starts), 2)
        self.assertNotEqual(starts[0][0], starts[1][0])                   # two threads
        self.assertNotEqual(starts[0][1], starts[1][1])                   # two models
        self.assertEqual([r[0] for r in rows], [first, second])
        self.assertEqual(rows[1][1], starts[1][1])                        # the entry keeps its model
        self.assertNotIn(" new ", line_after)
        self.assertRegex(screen, r"hello again +→ Codex gpt-6\.2-\w+")       # names tell them apart

    def test_a_lone_tab_steps_through_every_entry_and_back(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await tab_step(pilot, app)
                await send(pilot, app, "two")
                await settle(pilot, app, 2)
                seen = [app.current]
                for _ in range(3):
                    await lone_tab(pilot, app)
                    seen.append(app.current)
                return seen, list(app.panes)
            seen, order = run(box, scenario)
        self.assertEqual(order, ["codex", "claude", "codex~2"])           # the order first used
        self.assertEqual(seen, ["codex~2", "codex", "claude", "codex~2"])

    def test_stepping_back_drops_an_entry_not_used_and_leaving_it_keeps_the_chosen_model(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await tab_step(pilot, app, "down")
                made = list(app.panes)
                await tab_step(pilot, app, "up")                          # back to the model in use
                back = (app.current, list(app.panes))
                await tab_step(pilot, app, "down")
                await lone_tab(pilot, app)                                # left without a message
                return made, back, list(app.panes), app.current
            made, back, after, current = run(box, scenario)
        self.assertEqual(made, ["codex", "claude", "codex~2"])
        self.assertEqual(back, ("codex", ["codex", "claude"]))
        self.assertEqual(after, ["codex", "claude", "codex~2"])   # a chosen model waits for him (it survives reopening too)
        self.assertEqual(current, "codex")

    def test_two_codex_entries_reply_at_the_same_time(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "warm up")
                await settle(pilot, app, 1)
                await send(pilot, app, "slow one [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await tab_step(pilot, app)
                await send(pilot, app, "quick one")
                await until(pilot, lambda: app.panes["codex~2"].replying, timeout=10)
                both = app.panes["codex"].replying and app.panes["codex~2"].replying
                line = agents_line(app)
                await settle(pilot, app, 3)
                return both, line, list(app.queue)
            both, line, queue = run(box, scenario, size=(146, 40))
        self.assertTrue(both)
        self.assertEqual(len(re.findall(r"working \d+s", line)), 2)
        self.assertEqual(queue, [])

    def test_reopening_restores_every_entry(self):
        with Sandbox() as box:
            async def first(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await tab_step(pilot, app)
                await send(pilot, app, "two")
                await settle(pilot, app, 2)
                await to(pilot, app, "claude")
                await send(pilot, app, "three")
                await settle(pilot, app, 3)
                return app.thread.id, {k: p.ws.session for k, p in app.panes.items()}

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return ({k: p.ws.session for k, p in app.panes.items()},
                        {k: p.ws.entry_model for k, p in app.panes.items()}, app.current, plain_screen(app))
            conversation, before = run(box, first)
            after, models, current, screen = run(box, again, size=(146, 60))
        self.assertEqual(after, before)
        self.assertEqual(set(after), {"codex", "codex~2", "claude"})
        self.assertNotEqual(models["codex"], models["codex~2"])
        self.assertEqual(current, "claude")                               # who spoke last
        self.assertRegex(screen, r"two +→ Codex gpt-6\.2-\w+")

    def test_at_most_eight_entries(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                # (The fake Codex has two models, and an entry is never made twice for one.)
                app.MAX_ENTRIES = 2
                await to(pilot, app, "codex")
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await tab_step(pilot, app)                                # a third: refused
                await pilot.pause(0.2)
                return list(app.panes), plain_screen(app)
            panes, screen = run(box, scenario)
        from ui.app import XframeApp
        self.assertEqual(XframeApp.MAX_ENTRIES, 8)
        self.assertEqual(panes, ["codex", "claude"])
        self.assertIn("At most 2 models in one chat: no new one is added.", screen)


def key_event(app, key, char=None):
    """A key as the terminal delivers it, without waiting for the screen (a real hold)."""
    from textual import events
    event = events.Key(key, char)
    event.set_sender(app)
    app._driver.send_message(event)


async def keyboard(app, steps):
    """Key events as a real keyboard sends them: steps are (seconds to wait first, key)."""
    import asyncio
    for wait, key in steps:
        if wait:
            await asyncio.sleep(wait)
        key_event(app, key, "\t" if key == "tab" else None)


def hold_tab(delay=0.5, repeats=8):
    """Tab down: the press, the keyboard's repeat delay, then a repeat every 30 ms."""
    return [(0, "tab")] + [(delay, "tab")] + [(0.03, "tab")] * (repeats - 1)


async def gesture(pilot, app, steps):
    """The steps, then what each arrow left selected; waits until the gesture is over."""
    import asyncio
    seen = []
    for wait, key in steps:
        if wait:
            await asyncio.sleep(wait)
        key_event(app, key, "\t" if key == "tab" else None)
        if key in ("up", "down"):
            await asyncio.sleep(0.05)
            seen.append((app.current, app.ws.entry_model, sum(p.pending for p in app.panes.values())))
    await until(pilot, lambda: not app.switch_mode, timeout=4)
    await pilot.pause(0.1)
    return seen


async def used_claude(pilot, app):
    await to(pilot, app, "claude")
    await send(pilot, app, "hello")                              # a used chat
    await settle(pilot, app, 1)
    return app.model_choices()[0]


class HeldTabBrowsesTheModels(unittest.TestCase):
    """What a keyboard sends: Tab, after the repeat delay a Tab every 30 ms, and once an arrow
    is pressed NO Tab at all any more (the repeat stops for good)."""

    def test_after_one_tab_and_down_more_arrows_keep_scrolling_without_any_tab(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                values = await used_claude(pilot, app)
                arrows = [(0.05, "down")] + [(gap, "down") for gap in (0.3, 0.8, 0.5, 0.6, 0.4)]
                down = await gesture(pilot, app, hold_tab() + arrows)
                up = await gesture(pilot, app, hold_tab() + [(0.05, "up"), (0.5, "up"), (0.7, "up")])
                return values, down, up, list(app.panes)
            values, down, up, panes = run(box, scenario, size=(146, 32))
        # The program's list; its default reports "claude-haiku-5-5": "haiku" IS that entry's model.
        self.assertEqual(values[:5], ["", "opus", "fable", "sonnet", "haiku"])
        self.assertIn("claude-opus-4-7", values)
        self.assertEqual(len(values), len(set(values)))
        models = [m for _, m, _ in down]
        self.assertEqual(models, ["opus", "fable", "sonnet", "", "claude-fable-5-1",
                                  "claude-haiku-4-5-20251001"])
        at_default = models.index("")
        self.assertEqual(down[at_default][0], "claude")                   # its own entry, no twin "haiku"
        self.assertEqual(down[at_default][2], 0)
        self.assertTrue(all(pending <= 1 for _, _, pending in down + up))
        self.assertEqual([m for _, m, _ in up], ["claude-fable-5-1", "", "sonnet"])  # back again
        self.assertLessEqual(len(panes), 3)

    def test_the_same_model_under_its_alias_selects_the_entry_that_runs_it(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await used_claude(pilot, app)                            # its default: claude-haiku-5-5
                await tab_step(pilot, app)                               # another entry: fable
                await send(pilot, app, "on fable")
                await settle(pilot, app, 2)
                await send(pilot, app, "/model haiku")                  # the default's own model
                await pilot.pause(0.3)
                return app.current, list(app.panes), app.ws.entry_model
            current, panes, model = run(box, scenario)
        self.assertEqual(current, "claude")                               # selected, not a twin
        self.assertEqual(panes, ["codex", "claude", "claude~2"])
        self.assertEqual(model, "")

    def test_the_input_names_every_step_of_a_browse(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await used_claude(pilot, app)
                placeholders = []
                for wait, key in hold_tab() + [(0.05, "down"), (0.5, "down"), (0.5, "down")]:
                    if wait:
                        await asyncio.sleep(wait)
                    key_event(app, key, "\t" if key == "tab" else None)
                    if key == "down":
                        await asyncio.sleep(0.05)
                        placeholders.append((app.composer.placeholder, app.ws.entry_model,
                                             app.ws.adapter.model_label(app.ws.entry_model)))
                return placeholders
            import asyncio
            seen = run(box, scenario)
        for placeholder, model, label in seen:
            self.assertEqual(placeholder, f"Message Claude Code {label}")

    def test_an_arrow_long_after_is_input_history_again(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                values = await used_claude(pilot, app)
                import asyncio
                values = values
                seen = []
                for wait, key in hold_tab() + [(0.05, "down")]:
                    if wait:
                        await asyncio.sleep(wait)
                    key_event(app, key, "\t" if key == "tab" else None)
                await asyncio.sleep(0.05)
                first = [(app.current, app.ws.entry_model)]
                model = app.ws.entry_model
                await asyncio.sleep(1.3)
                over = not app.switch_mode                               # ended 1.2 s after the arrow
                await keyboard(app, [(0.2, "up")])                       # 1.5 s later: not the gesture
                await pilot.pause(0.2)
                return values, first, model, app.ws.entry_model, app.composer.text, over
            values, first, model, after, text, over = run(box, scenario)
        self.assertTrue(over)
        self.assertEqual(first[0][1], values[1])
        self.assertEqual(after, model)                                    # the model did not move
        self.assertEqual(text, "hello")                                   # Up recalled the last input

    def test_the_fast_combo_tab_then_an_arrow_before_any_repeat(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                values = await used_claude(pilot, app)
                seen = await gesture(pilot, app, [(0, "tab"), (0.2, "down"), (0.5, "down"), (0.6, "down")])
                return values, seen
            values, seen = run(box, scenario)
        self.assertEqual([m for _, m, _ in seen], values[1:4])            # Claude Code's own list
        self.assertTrue(all(app_key.startswith("claude") for app_key, _, _ in seen))   # the tap was undone

    def test_a_slow_repeat_delay_still_acts_on_the_entry_selected_before(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                values = await used_claude(pilot, app)
                seen = await gesture(pilot, app, hold_tab(delay=0.66) + [(0.05, "down"), (0.5, "down")])
                return values, seen, app.panes["codex"].ws.entry_model
            values, seen, codex = run(box, scenario)
        self.assertEqual([m for _, m, _ in seen], values[1:3])
        self.assertTrue(all(key.startswith("claude") for key, _, _ in seen))   # not the other agent
        self.assertFalse(codex)                                            # Codex's model untouched

    def test_holding_tab_without_an_arrow_leaves_the_selection_where_it_was(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await used_claude(pilot, app)
                before = app.current
                await gesture(pilot, app, hold_tab(repeats=30))              # about a second held
                return before, app.current
            before, after = run(box, scenario)
        self.assertEqual(after, before)                                    # the repeats are no taps

    def test_any_other_key_or_a_click_ends_the_gesture_at_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                import asyncio
                await used_claude(pilot, app)
                seen = {}
                for how in ("x", "click"):
                    await keyboard(app, [(0, "tab")])
                    await asyncio.sleep(0.05)
                    tapped = app.current
                    if how == "click":
                        await pilot.click("#transcript")
                    else:
                        await keyboard(app, [(0, how)])
                    await asyncio.sleep(0.05)
                    seen[how] = (app.switch_mode, tapped)
                    await until(pilot, lambda: not app.switch_mode, timeout=3)
                return seen, app.composer.text
            seen, text = run(box, scenario)
        self.assertEqual(seen["x"][0], False)
        self.assertEqual(seen["click"][0], False)
        self.assertEqual(text, "x")                                        # typed for the tapped entry

    def test_taps_step_once_each_however_quick(self):
        for count in (3, 4):
            with self.subTest(entries=count), Sandbox() as box:
                async def scenario(pilot, app):
                    import asyncio
                    for n in range(count - 2):
                        app.make_pane(app.new_entry_key("claude"), "claude", model=f"model-{n}")
                    await pilot.pause(0.2)
                    order = list(app.panes)
                    app.current = order[0]
                    seen = []
                    for gap in (0.1, 0.2, 0.3):
                        await keyboard(app, [(0, "tab")])
                        await pilot.pause(0.02)
                        seen.append(app.input_target)
                        await asyncio.sleep(gap)
                    await until(pilot, lambda: not app.switch_mode, timeout=3)
                    return order, seen, app.current
                order, seen, selected = run(box, scenario)
                self.assertEqual(seen, [order[i % count] for i in (1, 2, 3)])   # one step per tap
                self.assertEqual(selected, seen[-1])

    def test_a_model_with_its_own_entry_selects_it_and_separate_gestures_go_on(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                values = await used_claude(pilot, app)
                await gesture(pilot, app, hold_tab() + [(0.05, "down"), (0.5, "down")])
                second = app.ws.entry_model
                await send(pilot, app, "make it used")
                await settle(pilot, app, 2)
                used_key = app.current
                await to(pilot, app, "claude")
                one = await gesture(pilot, app, hold_tab() + [(0.05, "down")])
                two = await gesture(pilot, app, hold_tab() + [(0.05, "down")])
                return values, second, used_key, one, two, list(app.panes)
            values, second, used_key, one, two, panes = run(box, scenario, size=(146, 32))
        self.assertEqual(second, values[2])
        self.assertEqual(one[0][1], values[1])                            # from the first entry: one on
        self.assertEqual(two[0][:2], (used_key, values[2]))              # its own entry, selected
        self.assertEqual(two[0][2], 0)                                    # not a second one
        self.assertEqual(len(panes), 3)                                   # codex, claude, its entry


class ReopenedOrder(unittest.TestCase):
    def test_a_reopened_chat_starts_with_codex_then_claude_then_the_rest_as_first_used(self):
        with Sandbox() as box:
            async def first(pilot, app):
                await to(pilot, app, "claude")                            # Claude Code speaks first
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await tab_step(pilot, app)
                await send(pilot, app, "two")
                await settle(pilot, app, 2)
                await to(pilot, app, "codex")
                await send(pilot, app, "three")
                await settle(pilot, app, 3)
                await tab_step(pilot, app)
                await send(pilot, app, "four")
                await settle(pilot, app, 4)
                return app.thread.id, list(app.panes)

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                seen = [app.current]
                for _ in range(4):
                    await lone_tab(pilot, app)
                    seen.append(app.current)
                return list(app.panes), agents_line(app), seen
            conversation, live = run(box, first)
            order, line, tabs = run(box, again)
        self.assertEqual(live, ["codex", "claude", "claude~2", "codex~2"])
        self.assertEqual(order, ["codex", "claude", "claude~2", "codex~2"])   # not who spoke first
        self.assertRegex(line, r"^── ●  Codex .* ── ●  Claude Code .* ── ●  Claude Code .* ── ●  Codex ")
        self.assertEqual(tabs, ["codex~2", "codex", "claude", "claude~2", "codex~2"])   # the same order


class AgentsLineFits(unittest.TestCase):
    def test_six_entries_stay_on_one_line_and_voice_and_terminal_chips_win(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                from ui.app import AgentsLine
                for model in ("opus", "sonnet", "fable"):
                    app.make_pane(app.new_entry_key("claude"), "claude", model=model, effort="high")
                app.make_pane(app.new_entry_key("codex"), "codex", model="gpt-6.2-sol", effort="high")
                line = app.query_one(AgentsLine)
                full = line.lines(200)
                wide = line.lines(146)
                app.terminal_mode = True
                app.voice_chip = "listening"
                narrow = line.lines(90)
                app.current = list(app.panes)[-1]
                selected = line.lines(70)
                app.terminal_mode = False
                app.voice_chip = ""
                return [[r.plain for r in rows] for rows in (full, wide, narrow, selected)]
            full, wide, narrow, selected = run(box, scenario)
        self.assertIn("opus 5.5 high", full[0])                           # room enough: everything
        for rows, width in ((wide, 146), (narrow, 90), (selected, 70)):
            self.assertEqual(len(rows), 1)                                # never a second line
            self.assertLessEqual(len(rows[0]), width)
        self.assertNotIn(" high", wide[0])                                # the effort goes first
        shown = re.findall(r"●  Claude Code (\S+)", wide[0])
        self.assertEqual(len(shown), len(set(shown)))                     # still told apart
        self.assertIn("terminal mode", narrow[0])
        self.assertIn("● listening", narrow[0])
        self.assertRegex(narrow[0], r"── \+\d+ ──")                       # the rest as +N
        self.assertRegex(selected[0], r"Codex (gpt-)?(6\.2-)?sol")         # the selected one stays
        for rows in (wide, narrow, selected):
            self.assertNotIn("…", rows[0])                                # never cut in the middle
        self.assertRegex(narrow[0], r"●  Claude (opus|default|fable|sonnet)")   # "Claude Code" -> "Claude"

    def test_short_model_names(self):
        import agents
        claude, codex = agents.get("claude"), agents.get("codex")
        # Step 29: a Claude model is shown as family and version, also on a crowded line.
        self.assertEqual(claude.short_model("claude-haiku-5-5"), "haiku 5.5")
        self.assertEqual(claude.short_model("claude-opus-5-5"), "opus 5.5")
        self.assertEqual(claude.short_model("opus"), "opus")
        self.assertEqual(codex.short_model("gpt-6.2-astra"), "6.2-astra")
        self.assertEqual(claude.short_name, "Claude")
        self.assertEqual(codex.short_name, "Codex")
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.panes["claude"].ws.entry_model = "claude-opus-5-5"
                app.make_pane(app.new_entry_key("claude"), "claude", model="claude-opus-5-6")
                app.make_pane(app.new_entry_key("claude"), "claude", model="claude-haiku-5-5")
                app.panes["codex"].ws.entry_model = "gpt-6.2-astra"
                app.make_pane(app.new_entry_key("codex"), "codex", model="")
                app.make_pane(app.new_entry_key("claude"), "claude", model="claude-opus-4-8")
                app.make_pane(app.new_entry_key("claude"), "claude", model="claude-opus-4-8-20260101")
                return app.short_models()
            names = run(box, scenario)
        self.assertEqual(names["claude"], "opus 5.5")
        self.assertEqual(names["claude~2"], "opus 5.6")
        self.assertEqual(names["claude~3"], "haiku 5.5")
        self.assertEqual(names["codex"], "6.2-astra")
        self.assertEqual(names["codex~2"], "default")                    # follows his setting
        self.assertEqual((names["claude~4"], names["claude~5"]),           # would read the same: full
                         ("claude-opus-4-8", "claude-opus-4-8-20260101"))


class Bands(unittest.TestCase):
    def test_every_band_keeps_its_own_entrys_model_after_more_entries_and_after_reopening(self):
        with Sandbox() as box:
            async def first(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "to the first")
                await settle(pilot, app, 1)
                alone = plain_screen(app)
                sent = []
                for n in range(2):
                    await tab_step(pilot, app)
                    sent.append(app.ws.entry_model)
                    await send(pilot, app, f"to entry {n + 2}")
                    await settle(pilot, app, n + 2)
                await tab_step(pilot, app)                                # a fourth one appears, unused
                return app.thread.id, sent, alone, plain_screen(app), app.display_model("claude")

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return plain_screen(app)
            conversation, models, alone, live, default = run(box, first, size=(146, 60))
            reopened = run(box, again, size=(146, 60))
        self.assertRegex(alone, r"to the first +→ Claude Code *[│|]? *\n")   # one entry: just the agent
        for screen in (live, reopened):
            self.assertRegex(screen, rf"to the first +→ Claude Code {re.escape(default)}")
            for n, model in enumerate(models):
                self.assertRegex(screen, rf"to entry {n + 2} +→ Claude Code {re.escape(model)}")


class Effort(unittest.TestCase):
    def test_effort_belongs_to_the_selected_entry(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "one")
                await settle(pilot, app, 1)
                await tab_step(pilot, app)
                await send(pilot, app, "two")
                await settle(pilot, app, 2)
                app.ws.set_effort("low")                                  # what /effort low does
                await to(pilot, app, "codex")
                await send(pilot, app, "three")
                await settle(pilot, app, 3)
                await to(pilot, app, "codex~2")
                await send(pilot, app, "four")
                await settle(pilot, app, 4)
                return {k: p.ws.entry_effort for k, p in app.panes.items()}, app.panes["codex~2"].ws.session
            efforts, second = run(box, scenario)
            stored = box.db.execute("SELECT effort FROM agent_sessions WHERE native_id=?", (second,)).fetchone()[0]
            efforts_sent = [c["argv"][3] for c in box.calls()
                            if c["agent"] == "codex" and c["argv"][:1] == ["app-server:turn/start"]]
        self.assertEqual(efforts["codex~2"], "low")
        self.assertNotEqual(efforts["codex"], "low")
        self.assertEqual(stored, "low")
        self.assertEqual(efforts_sent[-1], "low")                         # the entry's turn used it
        self.assertNotEqual(efforts_sent[-2], "low")                      # the other entry's did not


class Migration(unittest.TestCase):
    def test_an_old_database_gets_one_entry_per_agent_after_a_backup(self):
        import sessions
        import history
        with tempfile.TemporaryDirectory() as folder:
            made = Path(folder) / "old.db"
            db = sqlite3.connect(made)
            db.executescript("""
                CREATE TABLE agent_sessions (native_id TEXT PRIMARY KEY, agent TEXT NOT NULL,
                    workspace TEXT NOT NULL, title TEXT NOT NULL, task_id INTEGER UNIQUE,
                    updated REAL NOT NULL, last_exit INTEGER, conversation TEXT);
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO agent_sessions VALUES ('s1', 'codex', '/w', 'chat', NULL, 1, NULL, 'c1');
                INSERT INTO agent_sessions VALUES ('s2', 'claude', '/w', 'chat', NULL, 2, NULL, 'c1');
                INSERT INTO settings VALUES ('model:codex', 'gpt-6.2-astra');
            """)
            db.commit()
            db.close()
            db = sqlite3.connect(made)
            db.row_factory = sqlite3.Row
            sessions.initialize(db)
            history.initialize(db)
            sessions.migrate_conversations(db)
            sessions.migrate_conversations(db)                            # twice: nothing more happens
            rows = [tuple(r) for r in db.execute("SELECT native_id, agent, model, effort FROM agent_sessions")]
            listed = sessions.list_conversations(db)
            backups = list(Path(folder).glob("old.db.before-entries-*"))
            copy = sqlite3.connect(backups[0]) if backups else None
            kept = copy.execute("SELECT count(*) FROM agent_sessions").fetchone()[0] if copy else None
            columns = [r[1] for r in copy.execute("PRAGMA table_info(agent_sessions)")] if copy else []
            db.close()
            if copy:
                copy.close()
        self.assertEqual(rows, [("s1", "codex", "gpt-6.2-astra", ""), ("s2", "claude", "", "")])
        self.assertEqual(len(backups), 1)
        self.assertEqual(kept, 2)
        self.assertNotIn("model", columns)                                # the copy is from before
        self.assertEqual([(e["agent"], e["session"], e["model"]) for e in listed[0]["entries"]],
                         [("codex", "s1", "gpt-6.2-astra"), ("claude", "s2", "")])
        self.assertEqual(listed[0]["agents"], ["codex", "claude"])


if __name__ == "__main__":
    unittest.main()
