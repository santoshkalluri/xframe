"""Hand fixes after cold test round 3. Stand-ins only."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
from test_app import until  # noqa: E402
from test_step16 import run, send, settle, to  # noqa: E402


def saved_attachments(app):
    """The attachment of every saved draft, read from the database as another window would."""
    rows = app.entry_db.execute("SELECT value FROM settings WHERE key LIKE 'draft:%'").fetchall()
    return [json.loads(value).get("attachment") for (value,) in rows if value]


class AttachmentIsSavedAtOnce(unittest.TestCase):
    def test_attach_and_remove_reach_the_saved_draft_with_no_wait(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "source reply [fake:lines]")
                await settle(pilot, app, 1)
                await to(pilot, app, "codex")
                await pilot.pause(1.5)               # the switch has settled; no save is pending
                before = saved_attachments(app)
                app.action_relay()                   # Ctrl+R, and not one moment later:
                attached = saved_attachments(app)
                app.action_escape()                  # Esc removes it, and not one moment later:
                removed = saved_attachments(app)
                return before, attached, removed
            before, attached, removed = run(box, scenario)
        self.assertEqual([a for a in before if a], [])
        self.assertEqual(len([a for a in attached if a]), 1, attached)
        self.assertEqual([a for a in removed if a], [])


class EscThenEnter(unittest.TestCase):
    def test_an_esc_pressed_before_the_message_never_stops_it(self):
        """One Esc with text in the input acts after its double-tap window. A message sent inside
        that window started after the Esc: its reply runs on."""
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                app.composer.set_value("a draft")
                await pilot.press("escape")
                await pilot.pause(0.15)
                app.composer.set_value("sent right after esc [fake:hang]")
                await pilot.press("enter")
                await pilot.pause(1.0)               # the old window is long over
                running, left = app.panes["claude"].ws.busy, app.composer.text
                app.panes["claude"].ws.interrupt()
                await until(pilot, lambda: not app.running, timeout=10)
                return running, left
            running, left = run(box, scenario)
        self.assertTrue(running)                     # the reply ran on
        self.assertEqual(left, "")                   # and the message was not given back


class SlashWithTheProviderListOpen(unittest.TestCase):
    def test_slash_on_the_empty_filter_opens_the_commands(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await pilot.press("f2")
                await pilot.pause(0.3)
                opened = app.chooser.is_open and app.chooser.picker.kind
                await pilot.press("/")
                await pilot.pause(0.2)
                return opened, app.chooser.is_open and app.chooser.picker.kind, app.composer.text
            self.assertEqual(run(box, scenario), ("providers", "palette", "/"))

    def test_a_held_draft_is_never_lost_to_the_slash(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                app.composer.set_value("my chat draft")
                await pilot.press("f2")
                await pilot.pause(0.3)
                await pilot.press("/")
                await pilot.pause(0.2)
                during = app.chooser.is_open and app.chooser.picker.kind
                await pilot.press("escape")
                await pilot.pause(0.5)
                return during, app.chooser.is_open, app.composer.text
            self.assertEqual(run(box, scenario), ("providers", False, "my chat draft"))


if __name__ == "__main__":
    unittest.main()
