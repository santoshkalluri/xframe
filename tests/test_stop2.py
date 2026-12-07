"""Hand fixes after cold test round 3. Stand-ins only."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import Sandbox  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
