"""New chat entry choices, using a disposable database and stand-in agents."""

import shlex
import unittest

from helpers import FAKES, Sandbox
from test_app import plain_screen, until
from test_part3 import say
from test_step16 import run, send

from agents import profiles
import sessions


PROFILE_MODELS = {
    "claude-api": ("claude", "claude-api-test"),
    "mythos": ("claude", "claude-mythos-test"),
    "openai-api": ("codex", "openai-api-test"),
}


def generated_profiles(box, *, enable=False):
    for runtime in ("claude", "codex"):
        # Provider processes intentionally get a reduced environment. Give the stand-ins
        # their own generated state and log even when run through a provider.
        binary = box.bin / runtime
        binary.unlink()
        variables = {"FAKE_STATE": box.dir / "fake-state", "FAKE_LOG": box.log, "FAKE_DELAY": "0.002"}
        exports = " ".join(f"{key}={shlex.quote(str(value))}" for key, value in variables.items())
        binary.write_text(f"#!/bin/sh\nexport {exports}\nexec {shlex.quote(str(FAKES / runtime))} \"$@\"\n")
        binary.chmod(0o700)
    entries = {}
    for name, (runtime, model) in PROFILE_MODELS.items():
        row, = profiles.manage(box.db, "add", name, runtime=runtime,
                               endpoint="http://127.0.0.1:1/v1", model=model, key_env="RELAY_TEST_KEY")
        entries[name] = row["id"]
        if enable:
            profiles.enable_live(box.db, row["id"])
    profiles.load(box.db)
    return entries


def choices(app):
    return [(p.agent, p.ws.entry_model, p.ws.entry_effort) for p in app.panes.values()]


class StartEntries(unittest.TestCase):
    def setUp(self):
        self.addCleanup(profiles.unload)

    def test_first_start_uses_last_chosen_native_models_without_active_profiles(self):
        with Sandbox() as box:
            ids = generated_profiles(box)
            sessions.initialize(box.db)
            sessions.set_setting(box.db, "model:codex", "gpt-6.2-sol")
            sessions.set_setting(box.db, "model:claude", "sonnet")
            sessions.set_setting(box.db, "default-model:claude", "claude-opus-5-5")
            sessions.set_setting(box.db, "effort:codex", "low")
            sessions.set_setting(box.db, "last_agent", ids["mythos"])

            async def scenario(pilot, app):
                return choices(app), app.current
            self.assertEqual(run(box, scenario), ([("codex", "gpt-6.2-sol", "low"),
                                                   ("claude", "sonnet", "")], "codex"))

    def test_model_effort_and_open_profiles_survive_new_chat_and_restart(self):
        with Sandbox() as box:
            ids = generated_profiles(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/model gpt-6.2-sol")
                await send(pilot, app, "/effort low")
                await pilot.press("f2")
                await pilot.press("down", "down", "enter")
                self.assertEqual(app.pane.agent, ids["mythos"])
                expected = [row for row in choices(app) if row[0] in ("codex", "claude", ids["mythos"])]
                self.assertIn(("codex", "gpt-6.2-sol", "low"), expected)
                await send(pilot, app, "/new")
                self.assertEqual(choices(app), expected)
                return expected
            expected = run(box, scenario)
            profiles.load(box.db)

            async def restart(pilot, app):
                self.assertEqual(choices(app), expected)
                self.assertTrue(all(p.ws.session is None for p in app.panes.values()))
            run(box, restart)

    def test_closed_native_and_provider_entries_stay_closed(self):
        with Sandbox() as box:
            ids = generated_profiles(box)

            async def scenario(pilot, app):
                await send(pilot, app, "/provider-mythos")
                self.assertEqual(app.pane.agent, ids["mythos"])
                await send(pilot, app, "/close")
                await send(pilot, app, "/claude")
                await send(pilot, app, "/close")
                await send(pilot, app, "/new")
                self.assertEqual(list(app.panes), ["codex"])
            run(box, scenario)

            async def restart(pilot, app):
                self.assertEqual(list(app.panes), ["codex"])
                await send(pilot, app, "/claude")
                self.assertEqual(list(app.panes), ["codex", "claude"])
            run(box, restart)

    def test_two_models_of_one_agent_stay_open_and_selectable_after_restart(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await send(pilot, app, "/codex")
                await send(pilot, app, "/model gpt-6.2-astra")
                await say(pilot, app, "first Codex model")
                app.apply_model("gpt-6.2-sol")
                await say(pilot, app, "second Codex model")
            run(box, scenario)

            async def restart(pilot, app):
                self.assertEqual([model for agent, model, _ in choices(app) if agent == "codex"],
                                 ["gpt-6.2-astra", "gpt-6.2-sol"])
                await send(pilot, app, "/model gpt-6.2-sol")
                self.assertEqual(app.current, "codex~2")
                self.assertEqual(app.panes["codex"].ws.entry_model, "gpt-6.2-astra")
                self.assertIn("is already open here: selected it.", plain_screen(app))
            run(box, restart)

    def test_reopen_restores_saved_entries_and_models_after_restart(self):
        with Sandbox(RELAY_TEST_KEY="stand-in-only") as box:
            ids = generated_profiles(box, enable=True)

            async def save(pilot, app):
                await send(pilot, app, "/claude")
                await send(pilot, app, "/model sonnet")
                await say(pilot, app, "saved native reply")
                await send(pilot, app, "/provider-claude-api")
                await say(pilot, app, "saved provider reply")
                self.assertTrue(app.ws.session)
                return app.thread.id, {p.ws.session: (p.agent, p.ws.entry_model)
                                       for p in app.panes.values() if p.ws.session}
            chat, saved = run(box, save)
            self.assertEqual({agent for agent, _ in saved.values()}, {"claude", ids["claude-api"]})

            async def reopen(pilot, app):
                await send(pilot, app, "/provider-mythos")
                await app.resume_conversation(chat)
                self.assertEqual({p.ws.session: (p.agent, p.ws.entry_model)
                                  for p in app.panes.values() if p.ws.session}, saved)
                self.assertNotIn(ids["mythos"], [p.agent for p in app.panes.values()])
                await until(pilot, lambda: "saved provider reply" in plain_screen(app))
                await send(pilot, app, "/new")
                self.assertIn(ids["mythos"], [p.agent for p in app.panes.values()])
            run(box, reopen)
