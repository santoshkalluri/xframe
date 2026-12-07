"""Step 18: no bar at the top (the selected agent and its model lead the footer), and Tab +
an arrow with real timing: the arrow always acts on the agent selected before Tab went down,
however long Tab was held, and the selection stays. Up/Down go round the model list. Fakes only."""
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import plain_screen, until  # noqa: E402
from test_step16 import run, to  # noqa: E402
from test_step17 import Window  # noqa: E402


def footer(app):
    """The agents line and the footer's first line."""
    from test_app import agents_and_footer
    return agents_and_footer(plain_screen(app))


async def hold_tab(pilot, first_wait, repeat_for=0.0, every=0.03):
    """Tab down, nothing for first_wait seconds, then the key repeat (a Tab every 30 ms)."""
    await pilot.press("tab")
    await pilot.pause(first_wait)
    end = time.monotonic() + repeat_for
    while time.monotonic() < end:
        await pilot.press("tab")
        await pilot.pause(every)


class TabAndArrow(unittest.TestCase):
    def arrow_after(self, first_wait, repeat_for, arrow):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                before = (app.panes["codex"].ws.model(), app.panes["claude"].ws.model())
                await hold_tab(pilot, first_wait, repeat_for)
                await pilot.press(arrow)
                await pilot.pause(0.1)
                shown = footer(app)
                after = (app.panes["codex"].ws.model(), app.panes["claude"].ws.model())
                await pilot.pause(1.5)                           # the mode ends by itself
                return before, after, shown, app.current
            return run(box, scenario)

    def test_tab_wait_then_an_arrow_changes_the_first_agents_model_and_keeps_it_selected(self):
        # The held Tab repeats from 0.45 s here.
        for first_wait, repeat_for, arrow in ((0.3, 0, "down"), (0.45, 0.5, "down"), (0.05, 0, "up"),
                                              (0.45, 2.5, "down")):     # held 3 s
            with self.subTest(wait=first_wait, repeat=repeat_for, arrow=arrow):
                before, after, shown, current = self.arrow_after(first_wait, repeat_for, arrow)
                self.assertEqual(current, "codex")                     # the selection did not move
                self.assertEqual(before, (None, None))
                self.assertTrue(after[0])                              # Codex's model changed
                self.assertIsNone(after[1])                            # Claude Code's did not
                self.assertIn(f"●  Codex {after[0]}", shown)                    # on the agents line at once

    def test_a_lone_tab_selects_the_other_agent_and_two_taps_come_back(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.press("tab")
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                one = app.current
                await pilot.press("tab")
                await pilot.pause(0.5)
                await pilot.press("tab")
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                return one, app.current, footer(app)
            one, two, shown = run(box, scenario)
            self.assertEqual(one, "claude")
            self.assertEqual(two, "claude")                            # tap, tap: back to Claude Code
            self.assertIn("●  Claude Code", shown)

    def test_two_separate_taps_from_codex_are_back_at_codex(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.pause(1.6)
                await pilot.press("tab")
                await pilot.pause(0.5)
                await pilot.press("tab")
                await until(pilot, lambda: not app.switch_mode, timeout=3)
                return app.current
            self.assertEqual(run(box, scenario), "codex")

    def test_a_long_hold_then_left_opens_codex_and_keeps_the_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            window = Window(folder)
            with Sandbox(**window.env()) as box:
                async def scenario(pilot, app):
                    await to(pilot, app, "claude")
                    await hold_tab(pilot, 0.45, 0.5)
                    await pilot.press("left")
                    await until(pilot, lambda: "FAKE CODEX INTERACTIVE" in window.screen(), timeout=20)
                    current = app.current
                    window.close()
                    await until(pilot, lambda: "codex" not in app.windows, timeout=20)
                    return current, len(window.calls())
                current, calls = run(box, scenario)
            self.assertEqual((current, calls), ("claude", 1))


class ModelRound(unittest.TestCase):
    def test_up_and_down_go_round_and_every_press_changes_the_name(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                import re as _re
                names = [_re.search(r"●  Codex (\S+)", footer(app)).group(1)]
                for arrow in ["down"] * 6 + ["up"] * 2:
                    await pilot.press("tab")
                    await pilot.pause(0.05)
                    await pilot.press(arrow)
                    await pilot.pause(0.1)
                    names.append(_re.search(r"●  Codex (\S+)", footer(app)).group(1))
                    await pilot.press("escape")
                values = app.model_choices()[0]
                return names, values
            names, values = run(box, scenario)
            for previous, following in zip(names, names[1:]):
                self.assertNotEqual(previous, following)               # every press shows a change
            self.assertIn(names[0], names[1:])                         # round the list, back again


class WelcomeModel(unittest.TestCase):
    def test_the_welcome_agents_line_shows_the_footers_model_at_once(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.pause(0.2)
                start = plain_screen(app)
                await pilot.press("tab")
                await pilot.pause(0.3)
                await pilot.press("down")
                await pilot.pause(0.15)
                return start, plain_screen(app), app.shown_model("codex")
            start, after, model = run(box, scenario)
            agents_line = next(line for line in start.splitlines() if line.strip().startswith("agents"))
            self.assertIn("Codex 0.167.0 · gpt-6.2-astra · high effort", agents_line)
            self.assertIn("●  Codex gpt-6.2-astra", start.splitlines()[-5])
            agents_line = next(line for line in after.splitlines() if line.strip().startswith("agents"))
            self.assertEqual(model, "gpt-6.2-sol · high effort")
            self.assertIn(f"Codex 0.167.0 · {model}", agents_line)            # the welcome, at once
            self.assertIn(f"●  Codex {model.split(' · ')[0]}", after.splitlines()[-5])   # the agents line, the same

    def test_recent_dots_are_packed_left_and_titles_line_up(self):
        import sessions
        import history
        import time as _time
        with Sandbox() as box:
            sessions.initialize(box.db)
            history.initialize(box.db)
            sessions.migrate_conversations(box.db)
            now = _time.time()
            for number, (agents_in, title) in enumerate(((("codex",), "only codex"), (("claude",), "only claude"),
                                                         (("codex", "claude"), "both"))):
                conversation = f"c{number}"
                for index, agent in enumerate(agents_in):
                    sessions.create_session(box.db, agent, str(box.workspace), title,
                                            native_id=f"0000000{number}-0000-4000-8000-00000000000{index}",
                                            conversation=conversation)
            box.db.commit()

            async def scenario(pilot, app):
                await pilot.pause(0.3)
                return plain_screen(app)
            screen = run(box, scenario)
            rows = {title: line for line in screen.splitlines() for title in ("only codex", "only claude", "both")
                    if f" {title} " in line + " "}
            self.assertRegex(rows["only codex"], r"●   only codex")
            self.assertRegex(rows["only claude"], r"●   only claude")
            self.assertRegex(rows["both"], r"●●  both")
            self.assertEqual(len({line.index(t) for t, line in rows.items()}), 1)     # titles line up


class NoBar(unittest.TestCase):
    def test_nothing_above_the_chat_and_the_selected_agent_leads_the_footer(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await pilot.pause(0.3)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 32))
            lines = screen.splitlines()
            from test_step16 import outside_box
            self.assertFalse(set("\n".join(outside_box(lines))) & set("▸━"))   # (the context box marks its own)
            self.assertNotIn("Claude Code", lines[0])                  # no entry per agent at the top
            self.assertTrue(lines[-2].startswith("  new chat · ready"), lines[-2])
            self.assertTrue(lines[-5].startswith("── ●  Codex gpt-6.2-astra high ── ●  Claude Code default ──"), lines[-5])
            self.assertEqual(sum("Claude Code" in line for line in lines[-2:-1]), 0)   # only the selected one


if __name__ == "__main__":
    unittest.main()
