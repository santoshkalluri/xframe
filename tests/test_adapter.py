"""The adapter seam: a third agent registered from the tests works across XFRAME,
and its unsupported capabilities are refused with its own reasons, never simulated."""

import asyncio
import json
import unittest

from helpers import Sandbox
from test_app import items, plain_screen, ready, send, until

import agents  # noqa: E402
from echo_adapter import Echo  # noqa: E402
import history  # noqa: E402
from ui.app import XframeApp  # noqa: E402
from ui.items import Line  # noqa: E402


class EchoSeamTest(unittest.TestCase):
    def setUp(self):
        agents.register(Echo())

    def tearDown(self):
        agents.unregister("echo")

    def test_a_third_agent_needs_no_change_outside_the_tests(self):
        with Sandbox(agents=("claude", "codex", "echo-agent")) as box:
            # Echo keeps no trust record of its own, so the folder is trusted the XFRAME way
            # (what /trust records); an agent without any record is never trusted by itself.
            import sessions
            sessions.initialize(box.db)
            import workspace
            workspace.Workspace(box.db, box.workspace).trust()

            async def scenario(pilot, app):
                welcome = plain_screen(app)
                # One command per registered agent (step 10): Echo gets /echo from the registry.
                picker = " ".join(str(c.cells[1][0]) for c in app.palette().choices if c.value == "/echo")
                app.composer.set_value("/echo")
                await pilot.press("enter")
                await pilot.pause(0.2)
                app.ws.set_model("some-model")     # stored, but Echo has no model choice: must not be passed
                palette_names = [c.value for c in app.palette().choices]
                await send(pilot, app, "hello seam")
                chat = plain_screen(app)
                await pilot.press("ctrl+t")
                await until(pilot, lambda: "not supported by Echo" in plain_screen(app))
                await pilot.press(*"/open", "enter")
                await pilot.pause(0.2)
                app.composer.set_value("/model")
                await pilot.press("enter")
                await pilot.pause(0.2)
                app.composer.set_value("/usage")
                await pilot.press("enter")
                await pilot.pause(0.2)
                notes = " ".join(str(line.text) for line in items(app, Line))
                return welcome, picker, palette_names, chat, notes, plain_screen(app), app.ws.session

            welcome, picker, palette_names, chat, notes, last, session = asyncio.run(self._run(box, scenario))
            # it shows up like the others
            self.assertIn("●  Echo 1.0", welcome)
            self.assertIn("switch to Echo", picker)
            # a streamed turn end to end, with the common footer
            self.assertIn("echo: hello seam", chat)
            self.assertIn("●  Echo", chat)
            # history saved through the same event log
            turns, _ = history.load(box.db, session)
            row, logged = turns[0]
            self.assertEqual((row["agent"], row["outcome"]), ("echo", "completed"))
            self.assertEqual([k for k, _ in logged], ["wake_context", "user", "text", "result", "exit", "chat_evidence"])
            self.assertEqual(logged[-1][1]["text"], "")
            # what Echo cannot do is not offered, and refused with Echo's own reason when asked
            for hidden in ("/model", "/effort", "/native", "/usage"):
                self.assertNotIn(hidden, palette_names)
            self.assertNotIn("ctrl+t native", last.splitlines()[-2])
            self.assertEqual(notes.count("A native terminal is not supported by Echo: "
                                         "Echo has no terminal of its own."), 2)   # ctrl+t and /open
            self.assertIn("Model choice is not supported by Echo: Echo has no model choice.", notes)
            self.assertIn("Usage reporting is not supported by Echo: Echo does not report usage.", notes)
            self.assertNotIn("Echo 1.0 ·", welcome)                              # no usage on its line
            # the capability report is explicit
            report = agents.get("echo").capabilities(box.db).report()
            self.assertEqual(report["native"], (False, "Echo has no terminal of its own"))
            self.assertEqual(report["interactive"], (True, ""))
            self.assertEqual(json.loads(json.dumps(report))["usage"], [False, "Echo does not report usage"])

    async def _run(self, box, scenario):
        app = XframeApp(box.db, box.workspace)
        async with app.run_test(size=(120, 50)) as pilot:
            await ready(pilot, app)
            await pilot.pause(0.2)
            return await scenario(pilot, app)

    def test_status_and_unknown_stored_ids(self):
        with Sandbox(agents=("claude", "codex", "echo-agent")) as box:
            app_db = box.db
            import workspace
            ws = workspace.Workspace(app_db, box.workspace)
            status = agents.get("echo").get_status(app_db, ws.path)
            self.assertEqual((status.installed, status.version, status.running, status.usage), (True, "1.0", [], []))
            agents.unregister("echo")
            agents.register(Echo())
            import os
            os.environ["PATH"] = "/usr/bin:/bin"
            self.assertFalse(agents.get("echo").get_status(app_db, ws.path).installed)
            # a row stored by an agent that is not registered any more does not break anything
            agents.unregister("echo")
            self.assertEqual(agents.name("echo"), "echo")


if __name__ == "__main__":
    unittest.main()
