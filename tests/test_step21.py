"""Step 21: Codex and Claude Code reply at the same time; each agent has its own line of
waiting messages and its own pause. Fakes only."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, send, settle, to, turns  # noqa: E402


def logged(box):
    """(agent, prompt, started, finished, outcome) of every turn, in order of start."""
    rows = box.db.execute("SELECT t.agent, t.started, t.finished, t.outcome, e.payload FROM turns t "
                          "JOIN turn_events e ON e.turn_id = t.id AND e.kind = 'user' ORDER BY t.started").fetchall()
    import json
    return [(r["agent"], json.loads(r["payload"])["text"], r["started"], r["finished"], r["outcome"]) for r in rows]


async def all_done(pilot, app, count, timeout=90):
    await until(pilot, lambda: app.turns_finished >= count and not app.running and not app.queue, timeout=timeout)
    await pilot.pause(0.4)


class AtTheSameTime(unittest.TestCase):
    def test_a_codex_message_starts_at_once_while_claude_replies_and_finishes_first(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                from ui.items import ReplyBlock
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.panes["claude"].replying)
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await until(pilot, lambda: app.panes["codex"].replying, timeout=5)
                both = (app.panes["claude"].replying, list(app.queue), plain_screen(app))
                await all_done(pilot, app, 2)
                await to(pilot, app, "claude")        # read its folded reply before inspecting the footer
                await pilot.pause(.3)
                blocks = [(b.agent, next(w.glyph.plain + w.text.plain for w in b.query("Line") if w.meta))
                          for b in app.query(ReplyBlock)]
                return both, blocks
            (claude_running, queue, screen), blocks = run(box, scenario, size=(146, 60))
            rows = logged(box)
        self.assertTrue(claude_running)
        self.assertEqual(queue, [])                                       # it did not wait
        self.assertIn("2 replying", screen)
        self.assertRegex(screen, r"●  Codex [^\n]*working \d+s ── ●  Claude Code [^\n]*working \d+s")
        self.assertEqual([b[0] for b in blocks], ["codex", "claude"])    # finished first: above the other
        self.assertRegex(blocks[1][1], r"^ ●  Claude Code  .*context 35k / 1M$")
        self.assertRegex(blocks[0][1], r"^ ●  Codex  .*context 23k / 258k$")   # each its own numbers
        claude, codex = rows
        self.assertEqual((claude[0], codex[0]), ("claude", "codex"))
        self.assertLess(codex[2], claude[3])                             # Codex started before Claude ended
        self.assertLess(codex[3], claude[3])                             # and finished first
        self.assertEqual({r[4] for r in rows}, {"completed"})

    def test_a_burst_for_both_agents_finishes_in_each_agents_order(self):
        # Codex refuses a send into its reply and keeps a waiting line; Claude Code's stand-in takes the
        # send and never reads it, so its messages run after the reply too.
        with Sandbox(FAKE_DELAY="0.02", FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                for text in ("a1 [fake:slow]", "a2", "a3"):
                    await send(pilot, app, text)
                await to(pilot, app, "claude")
                for text in ("b1 [fake:slow]", "b2", "b3"):
                    await send(pilot, app, text)
                await pilot.pause(0.2)
                shown = plain_screen(app)
                await all_done(pilot, app, 6)
                return shown
            shown = run(box, scenario, size=(146, 40))
            rows = logged(box)
        self.assertRegex(shown, r"  waiting  Codex 1 +a2 +→ Codex")
        self.assertRegex(shown, r"\n {11}Codex 2 +a3 +→ Codex")
        self.assertRegex(shown, r"b2  sent while it works")              # Claude Code takes them into its reply
        for agent, order in (("codex", ["a1 [fake:slow]", "a2", "a3"]), ("claude", ["b1 [fake:slow]", "b2", "b3"])):
            own = [r for r in rows if r[0] == agent]
            self.assertEqual([r[1] for r in own], order)
            for previous, following in zip(own, own[1:]):
                self.assertGreaterEqual(following[2], previous[3])       # one at a time per agent
        first_b = next(r for r in rows if r[1].startswith("b1"))
        last_a = [r for r in rows if r[0] == "codex"][-1]
        self.assertLess(first_b[2], last_a[3])                           # the agents overlapped

    def test_a_failure_pauses_only_that_agents_queue(self):
        # Both agents refuse a send into their reply, so the messages run one after another.
        with Sandbox(FAKE_DELAY="0.03", FAKE_NO_STEER="1") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "c1 [fake:slow]")
                await send(pilot, app, "c2")
                await to(pilot, app, "claude")
                await send(pilot, app, "first [fake:slow]")              # busy: the next two wait
                await send(pilot, app, "boom [fake:exit]")
                await send(pilot, app, "after the failure")
                await until(pilot, lambda: app.panes["claude"].paused, timeout=30)
                await until(pilot, lambda: not app.panes["codex"].replying and not
                            any(a == "codex" for a, _ in app.queue), timeout=60)
                await pilot.pause(0.5)
                state = (list(app.queue), app.panes["claude"].paused, app.panes["codex"].paused)
                await pilot.press("enter")                                # resumes Claude's line
                await all_done(pilot, app, 5)
                return state
            queue, claude_paused, codex_paused = run(box, scenario)
            prompts = [(a, p) for a, _, p in turns(box)]
        self.assertEqual(queue, [("claude", "after the failure")])
        self.assertTrue(claude_paused)
        self.assertFalse(codex_paused)
        self.assertIn(("codex", "c2"), prompts)                          # Codex went on meanwhile
        self.assertEqual(prompts[-1], ("claude", "after the failure"))

    def test_esc_stops_only_the_chosen_agents_reply(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "wait [fake:hang]")
                await to(pilot, app, "codex")
                await send(pilot, app, "wait too [fake:hang]")
                await until(pilot, lambda: app.panes["codex"].ws.turn is not None
                            and app.panes["claude"].ws.turn is not None, timeout=20)
                await pilot.press("escape")                               # Codex is chosen
                await until(pilot, lambda: not app.panes["codex"].ws.busy, timeout=15)
                state = (app.panes["claude"].ws.busy, app.panes["codex"].ws.busy)
                await pilot.press("escape")                               # Codex idle, one other runs: it
                await until(pilot, lambda: not app.panes["claude"].ws.busy, timeout=15)
                return state
            self.assertEqual(run(box, scenario), (True, False))

    def test_a_restart_shows_both_agents_turns_intact(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def first(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.panes["claude"].replying)
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await all_done(pilot, app, 2)
                await to(pilot, app, "claude")
                await pilot.pause(.3)
                from test_step19 import meta_lines
                return meta_lines(app)

            async def again(pilot, app):
                await send(pilot, app, "/sessions")
                await pilot.pause(0.4)
                await pilot.press("enter")
                await pilot.pause(0.6)
                from test_step19 import meta_lines
                from test_step16 import stream
                return meta_lines(app), stream(app)
            before = run(box, first)
            after, shown = run(box, again)
        import re
        same = lambda lines: [re.sub(r" [\d.]+s ", " Ns ", line) for line in lines]
        self.assertEqual(same(after), same(before))
        self.assertEqual(shown, [("user", "hi", "codex"), ("reply", "codex"),           # the order they
                                 ("user", "explain [fake:slow]", "claude"), ("reply", "claude")])   # finished


def exchanges(app):
    """The chat's exchanges in screen order: (agent, the user's text)."""
    from functools import partial
    from ui.items import UserMessage

    result = []
    for row in app.transcript.rows.entries:
        if isinstance(row.widget, UserMessage):
            result.append((row.widget.agent, row.widget.text))
        elif isinstance(row.make, partial) and row.make.func is UserMessage:
            text, _, agent, *_ = row.make.args
            result.append((agent, text))
    return result


class NoMessageIsLost(unittest.TestCase):
    def test_two_overlapping_starts_of_the_waiting_line_never_drop_or_cut_a_message(self):
        # The cause of the lost "a2": two send_next runs at once (a reply ending while another
        # message is queued) both found the same waiting message while the quick folder check
        # was awaited, then each took one: the second started over the first and cancelled it.
        import asyncio
        with Sandbox(FAKE_DELAY="0.02") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                pane = app.panes["codex"]
                real = pane.ws.trusted_by_agent

                async def slow(*args, **kwargs):              # the quick check, on a busy machine
                    await asyncio.sleep(0.2)
                    return await real(*args, **kwargs)
                pane.ws.trusted_by_agent = slow
                app.queue.extend([("codex", "first"), ("codex", "second")])
                await asyncio.gather(app.send_next(), app.send_next())
                await until(pilot, lambda: not app.running and not app.queue, timeout=60)
                await pilot.pause(0.5)
                return list(app.queue)
            queue = run(box, scenario)
            sent = [r[1] for r in logged(box) if r[0] == "codex"]
        self.assertEqual(queue, [])
        self.assertEqual(sent, ["first", "second"])                      # both, once each, in order


    def test_a_start_while_its_reply_runs_waits_first_in_line_and_never_cuts_the_reply(self):
        with Sandbox(FAKE_DELAY="0.03") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "running [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await app.start_turn("came too early", "codex")          # what an overlap did
                queued = list(app.queue)
                await until(pilot, lambda: not app.running and not app.queue, timeout=60)
                await pilot.pause(0.5)
                return queued
            queued = run(box, scenario)
            rows = [(r[1], r[4]) for r in logged(box) if r[0] == "codex"]
        self.assertEqual(queued, [("codex", "came too early")])
        self.assertEqual(rows, [("running [fake:slow]", "completed"), ("came too early", "completed")])

    def test_esc_takes_back_the_newest_waiting_message_and_never_after_a_tab(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "busy [fake:hang]")
                await until(pilot, lambda: app.panes["claude"].ws.turn is not None, timeout=20)
                await send(pilot, app, "claude waits")
                await to(pilot, app, "codex")
                await send(pilot, app, "codex busy [fake:hang]")
                await until(pilot, lambda: app.panes["codex"].ws.turn is not None, timeout=20)
                await send(pilot, app, "codex waits")
                await pilot.press("tab")                                   # a tap: to Claude Code
                await until(pilot, lambda: app.input_target == "claude", timeout=3)
                await pilot.press("escape")                                # only ends the gesture
                await pilot.pause(0.3)
                after_gesture = (list(app.queue), app.composer.text, app.panes["claude"].ws.turn is not None)
                await pilot.press("escape")                                # now: take back
                await pilot.pause(0.3)
                taken = (list(app.queue), app.composer.text, app.current)
                await pilot.press("ctrl+c", "ctrl+c")
                await pilot.pause(0.5)
                return after_gesture, taken
            (queue, text, running), (left, back, current) = run(box, scenario)
        self.assertEqual(queue, [("claude", "claude waits"), ("codex", "codex waits")])   # nothing taken
        self.assertEqual(text, "")
        self.assertTrue(running)                                           # and nothing stopped
        self.assertEqual(left, [("claude", "claude waits")])               # the newest one comes back, whoever it is for
        self.assertEqual(back, "codex waits")
        self.assertEqual(current, "codex")                                 # and its agent is selected


class FinishedGoesToTheBottom(unittest.TestCase):
    def test_a_finished_answer_moves_below_what_came_meanwhile(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                from ui.items import ReplyBlock
                await to(pilot, app, "codex")
                await send(pilot, app, "codex slow [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await to(pilot, app, "claude")
                await send(pilot, app, "claude one")
                await until(pilot, lambda: app.turns_finished >= 1, timeout=30)
                await send(pilot, app, "claude two")
                await until(pilot, lambda: app.turns_finished >= 2, timeout=30)
                await pilot.pause(0.3)
                during = (exchanges(app), app.panes["codex"].replying)
                await all_done(pilot, app, 3)
                await to(pilot, app, "codex")        # open the unread answer at the end
                await pilot.pause(.3)
                blocks = [b.agent for b in app.transcript.children if isinstance(b, ReplyBlock)]
                at_bottom = app.transcript.scroll_y >= app.transcript.max_scroll_y - 1
                return during, exchanges(app), blocks, at_bottom
            (order_during, codex_running), order, blocks, at_bottom = run(box, scenario, size=(146, 40))
            rows = box.db.execute("SELECT agent FROM turns ORDER BY finished").fetchall()
        self.assertTrue(codex_running)
        self.assertEqual(order_during, [("codex", "codex slow [fake:slow]"), ("claude", "claude one"),
                                        ("claude", "claude two")])        # it grows in place, above them
        self.assertEqual(order, [("claude", "claude one"), ("claude", "claude two"),
                                 ("codex", "codex slow [fake:slow]")])     # finished: moved to the bottom
        self.assertEqual(blocks, ["claude", "claude", "codex"])
        self.assertTrue(at_bottom)
        self.assertEqual([r["agent"] for r in rows], ["claude", "claude", "codex"])   # stored: finishing order

    def test_three_agents_every_answer_lands_at_the_bottom_when_it_finishes(self):
        import agents
        from echo_adapter import Echo
        agents.register(Echo())
        try:
            with Sandbox(agents=("claude", "codex", "echo-agent"), FAKE_DELAY="0.04") as box:
                import sessions
                import workspace
                sessions.initialize(box.db)
                workspace.Workspace(box.db, box.workspace).trust()        # Echo keeps no record of its own

                async def scenario(pilot, app):
                    finished = []
                    original = app.settle_exchange

                    def watch(pane, *args):
                        original(pane, *args)
                        finished.append((exchanges(app)[-1], pane.key))
                    app.settle_exchange = watch
                    await to(pilot, app, "codex")
                    await send(pilot, app, "codex slow [fake:slow]")
                    await to(pilot, app, "claude")
                    await send(pilot, app, "claude slow [fake:slow]")
                    await to(pilot, app, "echo")
                    await send(pilot, app, "echo quick")
                    await all_done(pilot, app, 3)
                    return finished, exchanges(app)
                finished, order = run(box, scenario, size=(146, 40))
        finally:
            agents.unregister("echo")
        for last, agent in finished:
            self.assertEqual(last[0], agent)                               # at its finish: the last one
        self.assertEqual([a for a, _ in order], [agent for _, agent in finished])

    def test_scrolled_up_the_view_stays_and_the_footer_says_who_replied(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "codex slow [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await to(pilot, app, "claude")
                for n in range(3):
                    await send(pilot, app, f"claude {n}")
                    await until(pilot, lambda: app.turns_finished >= n + 1, timeout=30)
                await pilot.pause(0.3)
                app.transcript.scroll_home(animate=False)                 # the user scrolls up
                await pilot.pause(0.2)
                view = app.transcript.scroll_y
                await until(pilot, lambda: not app.panes["codex"].replying, timeout=60)
                await pilot.pause(0.4)
                hint = plain_screen(app).splitlines()[-2]
                still = app.transcript.scroll_y
                app.transcript.scroll_end(animate=False)
                await pilot.pause(0.4)
                return view, still, hint, plain_screen(app)
            view, still, hint, later = run(box, scenario, size=(146, 32))
        self.assertEqual(still, view)                                     # the view did not move
        self.assertNotIn("↓ Codex replied", hint)        # another agent's reply: its one line says it
        self.assertIn("▸ ●  Codex replied", later)        # at the bottom, as one line


def folds(app):
    """The one-line exchanges on show, as plain text."""
    from ui.app import Fold
    return [f.line(140).plain for f in app.query(Fold) if f.display and f.is_attached]


def screen_rows(app):
    return plain_screen(app).splitlines()


class OtherAgentsFold(unittest.TestCase):
    """The selected agent is the one being talked with; another agent's exchanges are one line
    until it is selected."""

    def test_a_reply_finishing_for_the_other_agent_is_one_line_and_does_not_move_the_screen(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "explain this function to me")
                await settle(pilot, app, 1)
                await to(pilot, app, "codex")
                await send(pilot, app, "find the bug in the tests [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await to(pilot, app, "claude")
                await send(pilot, app, "and what does the second part do")
                await until(pilot, lambda: app.turns_finished >= 2, timeout=30)
                await pilot.pause(0.4)
                before = screen_rows(app)
                running = folds(app)
                await until(pilot, lambda: not app.panes["codex"].replying, timeout=60)
                await pilot.pause(0.5)
                after = screen_rows(app)
                folded = folds(app)
                await send(pilot, app, "one more for claude")             # said after Codex finished
                await until(pilot, lambda: app.turns_finished >= 4, timeout=30)
                await pilot.pause(0.3)
                await pilot.press("tab")                                  # a lone Tab: to Codex
                await until(pilot, lambda: app.current == "codex", timeout=3)
                await until(pilot, lambda: not app.switch_mode, timeout=3)  # the Tab gesture is over
                await pilot.pause(0.5)
                opened = screen_rows(app)
                bottom = (app.transcript.scroll_y, app.transcript.max_scroll_y)
                return before, running, after, folded, opened, bottom, folds(app)
            before, running, after, folded, opened, bottom, left = run(box, scenario, size=(146, 32))
        self.assertEqual(len(running), 1)
        self.assertRegex(running[0], r'^▸ ●  Codex working \d+s  "find the bug in the tests \[fake:slow\]"$')
        self.assertEqual(len(folded), 1)
        self.assertRegex(folded[0], r'^▸ ●  Codex replied  ".+"  \d+ lines?   tab to read$')
        self.assertNotIn("`", folded[0])                                 # no markdown marks in the quote
        self.assertNotIn(" - ", folded[0])
        chat_after = "\n".join(after)
        self.assertEqual(chat_after.count("▸ ●  Codex replied"), 1)       # exactly one line
        self.assertNotIn("→ Codex", chat_after)                          # its band is not shown
        self.assertRegex(after[-5], r"●  Codex [^─]+  1 new ─")             # the agents line
        # The Claude exchange rows on screen: where they were (at most the line + its blank above).
        mark = next(i for i, row in enumerate(before) if "and what does the second part do" in row)
        moved = next(i for i, row in enumerate(after) if "and what does the second part do" in row)
        self.assertLessEqual(mark - moved, 2)
        self.assertGreaterEqual(mark - moved, 0)
        # Tab to Codex: opened in full at the bottom, "1 new" gone, the view at the bottom.
        text = "\n".join(opened)
        self.assertEqual(left, [])
        self.assertIn("→ Codex", text)
        self.assertLess(text.index("one more for claude"), text.index("find the bug in the tests"))   # at the bottom
        self.assertNotIn("1 new", opened[-5])
        self.assertRegex(text, r"●  Codex  [^\n]*done|●  Codex  [^\n]*\d+(\.\d)?s")
        self.assertGreaterEqual(bottom[0], bottom[1] - 1)

    def test_a_lone_tab_opens_the_folded_replies_when_the_tap_settles(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "explain this function to me")
                await settle(pilot, app, 1)
                await to(pilot, app, "codex")
                await send(pilot, app, "find the bug [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await to(pilot, app, "claude")
                await send(pilot, app, "and what does the second part do")
                await until(pilot, lambda: not app.panes["codex"].replying, timeout=60)
                await pilot.pause(0.4)
                before = folds(app)
                await pilot.press("tab")                                  # a lone Tab: to Codex
                await asyncio.sleep(0.85)
                preview = app.input_target
                pending = folds(app)
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                return before, preview, pending, folds(app), app.current
            import asyncio
            before, preview, pending, after, selected = run(box, scenario, size=(146, 32))
        self.assertEqual(len(before), 1)
        self.assertEqual(preview, "codex")
        self.assertEqual(pending, before)                                 # an arrow could still follow
        self.assertEqual(after, [])
        self.assertEqual(selected, "codex")

    def test_a_running_reply_of_the_other_agent_is_one_live_line_and_opens_running(self):
        with Sandbox(FAKE_DELAY="0.15") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "explain [fake:slow]")
                await until(pilot, lambda: app.panes["claude"].replying)
                await to(pilot, app, "codex")
                await pilot.pause(0.3)
                first = folds(app)
                await pilot.pause(2.2)
                second = folds(app)
                await to(pilot, app, "claude")
                await pilot.pause(0.4)
                opened = plain_screen(app)
                still = app.panes["claude"].replying
                await until(pilot, lambda: not app.panes["claude"].replying, timeout=150)
                return first, second, opened, still, folds(app)
            first, second, opened, still, left = run(box, scenario, size=(146, 32))
        self.assertEqual(len(first), 1)
        self.assertRegex(first[0], r'^▸ ●  Claude Code working (\d+)s  "explain \[fake:slow\]"$')
        seconds = [int(re.search(r"working (\d+)s", f[0]).group(1)) for f in (first, second)]
        self.assertGreater(seconds[1], seconds[0])                        # live seconds
        self.assertTrue(still)
        self.assertIn("→ Claude Code", opened)                            # in full again
        self.assertRegex(opened, r"▎ ●  Claude Code  [^\n]*working \d+s")  # and still running
        self.assertEqual(left, [])                                        # read: never folds again

    def test_a_failed_reply_of_the_other_agent_is_red_and_folded_lines_sit_together(self):
        with Sandbox(FAKE_DELAY="0.1") as box:
            async def scenario(pilot, app):
                from ui.app import Fold
                from ui.theme import meta_style
                await to(pilot, app, "codex")
                await send(pilot, app, "hi")
                await settle(pilot, app, 1)
                await to(pilot, app, "claude")
                await send(pilot, app, "first [fake:slow]")
                await send(pilot, app, "boom [fake:exit]")               # waits for the first
                await to(pilot, app, "codex")
                await until(pilot, lambda: app.turns_finished >= 3 and not app.panes["claude"].replying, timeout=60)
                await pilot.pause(0.5)
                shown = [f for f in app.query(Fold) if f.display]
                lines = [f.line(140) for f in shown]
                red = meta_style("red")
                def circle_red(line):                                     # the circle itself
                    at = line.plain.index("●")
                    return any(span.style == red and span.start <= at < span.end for span in line.spans)
                failed = [circle_red(line) for line in lines]
                adjacent = [False] + [left.region.bottom == right.region.y
                                      for left, right in zip(shown, shown[1:])]
                return ([l.plain for l in lines], failed, adjacent,
                        app.unread_count("claude"), screen_rows(app)[-5])
            lines, red, tight, unread, agents_line = run(box, scenario, size=(146, 32))
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"^▸ ●  Claude Code replied  ")
        self.assertRegex(lines[1], r"^▸ ●  Claude Code failed  ")
        self.assertEqual(red, [False, True])
        self.assertEqual(tight, [False, True])                            # on consecutive lines
        self.assertEqual(unread, 2)
        self.assertIn("2 new", agents_line)

    def test_with_one_agent_in_use_nothing_folds(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "find the bug [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await to(pilot, app, "claude")
                await pilot.pause(0.3)
                running = folds(app)
                await settle(pilot, app, 1)
                return running, folds(app), plain_screen(app)
            running, finished, screen = run(box, scenario)
        self.assertEqual((running, finished), ([], []))
        self.assertIn("→ Codex", screen)
        self.assertNotIn(" new", screen.splitlines()[-5])

    def test_a_reopened_chat_shows_everything_in_full(self):
        with Sandbox(FAKE_DELAY="0.05") as box:
            async def first(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "explain this function to me")
                await settle(pilot, app, 1)
                await to(pilot, app, "codex")
                await send(pilot, app, "find the bug [fake:slow]")
                await until(pilot, lambda: app.panes["codex"].replying)
                await to(pilot, app, "claude")
                await until(pilot, lambda: not app.panes["codex"].replying, timeout=60)
                await pilot.pause(0.4)
                return app.thread.id, folds(app)

            async def again(pilot, app):
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                return folds(app), plain_screen(app)
            conversation, before = run(box, first)
            after, screen = run(box, again, size=(146, 60))
        self.assertEqual(len(before), 1)
        self.assertEqual(after, [])
        self.assertIn("→ Codex", screen)
        self.assertIn("find the bug [fake:slow]", screen)
        self.assertIn("explain this function to me", screen)


if __name__ == "__main__":
    unittest.main()
