"""Provider selection is persistent. Paid turns must stop before a CLI or worker starts."""
import asyncio
import itertools
import os
import subprocess
import unittest

from helpers import ROOT, Sandbox
import agents
import history
from controller.store import Refused, Store
from sessions import ProtocolError, create_session
from workspace import Workspace


class ProviderProfiles(unittest.TestCase):
    def test_codex_profile_approves_only_previewed_workspace_edits(self):
        from agents import profiles

        with Sandbox(XFRAME_OPENAI_KEY="dummy-local-test-key") as box:
            self.addCleanup(profiles.unload)
            row, = profiles.manage(box.db, "add", "openai-api", runtime="codex",
                                   endpoint="https://api.openai.com/v1",
                                   model="gpt-5.4", key_env="XFRAME_OPENAI_KEY")
            profiles.enable_live(box.db, row["id"])
            profiles.load(box.db)
            turn = agents.get(row["id"]).send_message("thread", True, "Edit the sample.", box.workspace)
            proposed = []

            async def decide(name, tool, path):
                proposed.append((name, tool, path))
                return len(proposed) == 1

            async def exercise():
                turn.permission_handler = decide
                method = "item/fileChange/requestApproval"
                turn._turn_id = "turn"
                self.assertEqual(turn.turn_options()["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
                for item_id, path, expected in (
                    ("first", "sample.txt", "accept"),
                    ("denied", "other.txt", "decline"),
                    ("outside", "../outside.txt", "decline"),
                    ("unknown", None, "decline"),
                ):
                    params = {"itemId": item_id, "threadId": "thread", "turnId": "turn"}
                    if path:
                        turn.observe_item("item/started", {"item": {"id": item_id, "type": "fileChange",
                            "changes": [{"path": path, "kind": {"type": "add"}}]}})
                    answer, _ = await turn.answer_server_request(method, params)
                    self.assertEqual(answer["result"]["decision"], expected)
                answer, _ = await turn.answer_server_request("item/commandExecution/requestApproval", {})
                self.assertEqual(answer["result"]["decision"], "decline")

            asyncio.run(exercise())
            self.assertEqual(proposed, [("openai-api", "Edit", "sample.txt"),
                                        ("openai-api", "Edit", "other.txt")])

    def test_permission_picker_allows_one_workspace_write_or_denies(self):
        from unittest.mock import patch
        from agents import profiles
        from test_app import ready, until, plain_screen
        from ui.app import XframeApp

        with Sandbox(SILK_API_KEY="dummy-local-test-key") as box:
            self.addCleanup(profiles.unload)
            row, = profiles.manage(box.db, "add", "silk", runtime="claude",
                                   endpoint="https://api.silkcompute.com",
                                   model="ergo-1.0-cyber", key_env="SILK_API_KEY")
            profiles.enable_live(box.db, row["id"])
            profiles.load(box.db)

            async def choose():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(135, 34)) as pilot:
                    await ready(pilot, app)
                    approve = asyncio.create_task(app.prompt_provider_permission(
                        "silk", "Write", "fixture.txt"))
                    await until(pilot, lambda: "fixture.txt" in plain_screen(app))
                    await pilot.press("down", "enter")
                    self.assertTrue(await approve)
                    deny = asyncio.create_task(app.prompt_provider_permission(
                        "silk", "Write", "fixture.txt"))
                    await until(pilot, lambda: app.chooser.is_open)
                    await pilot.press("escape")
                    self.assertFalse(await deny)

            with patch("agents.profiles.read_silk_balance", return_value=(0, 10, None)):
                asyncio.run(choose())

    def test_silk_balance_polls_updates_and_keeps_the_last_reading(self):
        from unittest.mock import patch
        from agents import profiles
        from test_app import until, plain_screen
        from ui.app import XframeApp

        with Sandbox(SILK_API_KEY="dummy-local-test-key") as box:
            self.addCleanup(profiles.unload)
            silk, = profiles.manage(box.db, "add", "silk", runtime="claude",
                                    endpoint="https://api.silkcompute.com",
                                    model="ergo-1.0-cyber", key_env="SILK_API_KEY")
            profiles.enable_live(box.db, silk["id"])
            profiles.load(box.db)
            readings = itertools.chain([(0, 70.00, None), (0, 69.50, None)],
                                       itertools.repeat(OSError("fixture disconnected")))

            async def poll():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(140, 34)) as pilot:
                    await until(pilot, lambda: "$70.00" in plain_screen(app))
                    await until(pilot, lambda: "$69.50" in plain_screen(app))
                    await until(pilot, lambda: "last known" in plain_screen(app))
                    self.assertIn("$69.50", plain_screen(app))
                    report, _ = app.usage_report()
                    self.assertIn("$69.50", report.plain)
                    self.assertEqual(box.turn_calls(), [])

            with patch("agents.profiles.read_silk_balance", side_effect=readings, create=True) as read, \
                    patch.object(XframeApp, "SILK_BALANCE_SECONDS", 1):
                asyncio.run(poll())
                self.assertGreaterEqual(read.call_count, 3)

    def test_live_approval_is_scoped_to_one_revision(self):
        from agents import profiles
        from test_app import plain_screen, ready, send
        from ui.app import XframeApp

        with Sandbox(SILK_API_KEY="dummy-local-test-key") as box:
            self.addCleanup(profiles.unload)
            silk, = profiles.manage(box.db, "add", "silk", runtime="claude",
                                    endpoint="https://api.silkcompute.com",
                                    model="ergo-1.0-cyber", key_env="SILK_API_KEY")
            self.assertEqual(profiles.launch_reason(box.db, silk["id"]), profiles.SPENDING_GATE)
            self.assertTrue(hasattr(profiles, "enable_live"), "The approved revision needs a live opt-in")
            profiles.enable_live(box.db, silk["id"])
            profiles.load(box.db)
            self.assertEqual(profiles.launch_reason(box.db, silk["id"]), "")
            self.assertEqual(agents.get(silk["id"]).process_env()["ANTHROPIC_BASE_URL"], silk["endpoint"])

            async def submit():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(120, 34)) as pilot:
                    await ready(pilot, app)
                    await pilot.press("f2", "enter")
                    await send(pilot, app, "Read note.txt")
                    self.assertIn("PLUM-204", plain_screen(app))

            from unittest.mock import patch
            with patch("agents.profiles.read_silk_balance", return_value=(0, 10, None), create=True):
                asyncio.run(submit())
            records = profiles.usage_records(box.db, "silk")
            self.assertEqual([row["outcome"] for row in records], ["completed"])
            os.environ.pop("SILK_API_KEY")
            self.assertIn("SILK_API_KEY", profiles.launch_reason(box.db, silk["id"]))
            edited, = profiles.manage(box.db, "edit", "silk", model="different-model")
            self.assertEqual(profiles.launch_reason(box.db, edited["id"]), profiles.SPENDING_GATE)

    def test_f2_selects_silk_and_persists_without_shell_commands(self):
        from agents import profiles
        from test_app import plain_screen, ready
        from ui.app import XframeApp

        with Sandbox(trusted=False) as box:
            self.addCleanup(profiles.unload)
            async def first_launch():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(110, 34)) as pilot:
                    await ready(pilot, app)
                    await pilot.press("f2")
                    self.assertEqual(app.chooser.picker.title, "API providers")
                    self.assertIn("live requests disabled", plain_screen(app))
                    await pilot.press("enter")
                    await pilot.pause()
                    self.assertEqual(app.ws.name, "silk")
                    self.assertEqual(app.ws.status().model, "ergo-1.0-cyber")
                    self.assertEqual(app.ws.status().state, "spending blocked")
                    app.composer.set_value("Read the local note")
                    await pilot.press("enter", "enter")
                    await app.open_window(app.current).wait()
                    await pilot.pause()
                    screen = plain_screen(app)
                    self.assertNotIn("silk needs your OK", screen)
                    self.assertEqual(screen.count(profiles.SPENDING_GATE), 1)
                    self.assertEqual(app.composer.text, "Read the local note")
                    self.assertEqual(app.queue, [])
                    self.assertFalse(app.windows)
                    self.assertEqual(box.turn_calls(), [])
            asyncio.run(first_launch())
            profiles.load(box.db)
            self.assertEqual(Workspace(box.db, box.workspace).name, "silk")

    def test_custom_profile_menu(self):
        from agents import profiles
        from test_app import ready
        from ui.app import XframeApp

        with Sandbox() as box:
            self.addCleanup(profiles.unload)
            async def exercise():
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(110, 34)) as pilot:
                    await ready(pilot, app)

                    async def choose(label):
                        labels = [row.cells[0][0] for row in app.chooser.matches]
                        await pilot.press(*(["down"] * labels.index(label)), "enter")

                    async def answer(value):
                        app.composer.set_value(value)
                        await pilot.press("enter")

                    await pilot.press("tab", "f2", "down")
                    self.assertEqual(app.chooser.current().cells[0][0], "Add custom provider")
                    await pilot.press("up")
                    await choose("Add custom provider")
                    await choose("Codex")
                    for value in ("local-test", "https://fixture.invalid", "fixture-one", "FIXTURE_KEY"):
                        await answer(value)
                    first, = profiles.manage(box.db, "list")
                    self.assertEqual(app.ws.agent, first["id"])
                    self.assertEqual(first["runtime"], "codex")
                    await pilot.press("f2")
                    await choose("Edit provider")
                    await choose("local-test")
                    await choose("Codex")
                    await pilot.press("enter")
                    await answer("fixture-two")
                    await pilot.press("enter")
                    updated, = profiles.manage(box.db, "list")
                    self.assertNotEqual(updated["id"], first["id"])
                    self.assertEqual(app.ws.status().model, "fixture-two")
                    await pilot.press("f2")
                    await choose("Remove provider")
                    await choose("local-test")
                    await choose("Remove profile")
                    self.assertEqual(profiles.manage(box.db, "list"), [])
                    self.assertEqual(box.turn_calls(), [])
            asyncio.run(exercise())

    def test_zero_reported_supervisor_tokens(self):
        from agents.base import Done
        from ui.team import Team

        self.assertEqual(Team.turn_tokens(Done(ok=True, tokens_in=0, tokens_out=0)), 0)
        self.assertIsNone(Team.turn_tokens(Done(ok=True)))

    def test_management_selection_and_spending_gate(self):
        from agents import profiles

        with Sandbox(FIXTURE_CREDENTIAL="secret-that-must-stay-in-memory") as box:
            def command(*words):
                return subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), "provider", *words],
                                      capture_output=True, text=True, timeout=10)

            settings = ("--runtime", "claude", "--endpoint", "https://fixture.invalid",
                        "--model", "test-model", "--key-env", "FIXTURE_CREDENTIAL")
            added = command("add", "my-model", *settings)
            self.assertEqual(added.returncode, 0, added.stderr)
            self.assertNotEqual(command("add", "my-model", *settings).returncode, 0)
            self.assertIn("test-model", command("list").stdout)
            self.addCleanup(profiles.unload)
            profiles.load(box.db)
            selected = agents.commands()["/provider-my-model"]
            self.assertNotIn("FIXTURE_CREDENTIAL", agents.get("claude").process_env())
            self.assertNotIn("FIXTURE_CREDENTIAL", agents.get("codex").process_env())
            ws = Workspace(box.db, box.workspace)
            ws.set_agent(selected)
            self.assertEqual(ws.status().model, "test-model")
            async def send():
                return [event async for event in ws.send("Read note.txt")]
            with self.assertRaisesRegex(ProtocolError, "spending"):
                asyncio.run(send())
            with self.assertRaisesRegex(ProtocolError, "spending"):
                asyncio.run(ws.prepare_native())
            self.assertEqual(box.turn_calls(), [])

            store = Store(box.db)
            job = store.create_job("Read the receipt", box.workspace,
                                   [{"description": "read note", "agent": selected}],
                                   team={"supervisor": [selected, ""], "workers": "all"})
            store.approve_job(job, by="you")
            task = store.tasks(job)[0]
            with self.assertRaisesRegex(Refused, "spending"):
                store.start_try(task["id"])
            self.assertEqual(store.attempts(task["id"]), [])

            # A historical session still carries its original binding across edits and re-addition.
            create_session(box.db, selected, str(box.workspace), "previous", native_id="fixture-session")
            log = history.TurnLog(box.db, "fixture-session", selected)
            log.event("result", tokens_in=0, tokens_out=12, cost=None)
            log.finish(0, "completed")
            async def select_in_app():
                from test_app import ready
                from ui.app import XframeApp
                app = XframeApp(box.db, box.workspace)
                async with app.run_test(size=(110, 32)) as pilot:
                    await ready(pilot, app)
                    await app.command("/provider-my-model", "")
                    self.assertEqual(app.ws.agent, selected)
                    self.assertTrue(any(w["agent"] == selected for w in app.team_workers()))
            asyncio.run(select_in_app())
            self.assertEqual(command("edit", "my-model", "--model", "another").returncode, 0)
            profiles.load(box.db)
            updated = agents.commands()["/provider-my-model"]
            self.assertNotEqual(selected, updated)
            self.assertEqual(Workspace(box.db, box.workspace).agent, selected)
            self.assertIn("tokens in 0, out 12", command("usage", "my-model").stdout)
            with self.assertRaises(ProtocolError):
                ws.resume("fixture-session")
            self.assertEqual(command("remove", "my-model").returncode, 0)
            self.assertEqual(command("add", "my-model", *settings).returncode, 0)
            profiles.load(box.db)
            self.assertNotIn(agents.commands()["/provider-my-model"], (selected, updated))
            self.assertNotIn(os.environ["FIXTURE_CREDENTIAL"], "\n".join(box.db.iterdump()))
