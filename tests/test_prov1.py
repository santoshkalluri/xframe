"""Regression tests for F2, provider startup, the footer and mid-reply messages."""
import json
import os
import shlex
import time
import unittest
from unittest.mock import patch

from helpers import FAKES, Sandbox
import agents
from agents import profiles
from agents.base import Status
import sessions
from test_app import plain_screen, until
from test_send_now import running_gate, users
from test_step16 import run, send, settle
from ui import theme
from ui.items import footer_usage


KEY = "TEST_PROFILE_KEY"
CHANGED = "the key changed: make a new revision in F2"


def add(box, name, runtime="codex"):
    row, = profiles.manage(box.db, "add", name, runtime=runtime,
                           endpoint="http://127.0.0.1:49152/v1", model="m-" + name, key_env=KEY)
    return row["id"]


class ProviderScreens(unittest.TestCase):
    def setUp(self):
        self.addCleanup(profiles.unload)

    def test_changed_key_blocks_only_its_revision(self):
        for runtime in ("claude", "codex"):
            with self.subTest(runtime=runtime), Sandbox(TEST_PROFILE_KEY="old-local-dummy") as box:
                key = add(box, "petal", runtime)
                profiles.enable_live(box.db, key)
                profiles.load(box.db)
                agents.get(key).process_env()
                os.environ[KEY] = "new-local-dummy"
                profiles.load(box.db)

                async def scenario(pilot, app):
                    await pilot.press("f2")
                    self.assertIn(CHANGED, plain_screen(app))
                    await pilot.press("down", "enter")
                    await until(pilot, lambda: app.ws.agent == key)
                    await send(pilot, app, "this must stay blocked")
                    self.assertIn(CHANGED, plain_screen(app))
                    self.assertNotIn(os.environ[KEY], plain_screen(app))
                    self.assertFalse(box.turn_calls())
                    await pilot.press("f2", "down", "down", "down", "enter", "enter", "enter")
                    await until(pilot, lambda: app.ask is not None)
                    for _ in range(3):
                        await pilot.press("enter")
                        await pilot.pause()
                    updated = profiles.manage(box.db, "list")[0]
                    self.assertNotEqual(updated["id"], key)
                    self.assertFalse(updated["live_enabled"])
                    await send(pilot, app, "/codex")
                    await send(pilot, app, "native still works [fake:lines]")
                    await settle(pilot, app, 1)
                    self.assertIn("SECOND: COBALT", plain_screen(app))

                run(box, scenario)
                self.assertNotIn(os.environ[KEY], box.log.read_text())

    def test_broken_binding_does_not_break_startup(self):
        with Sandbox(TEST_PROFILE_KEY="local-dummy") as box:
            key = add(box, "petal")
            profiles.enable_live(box.db, key)
            profiles.load(box.db)
            adapter = agents.get(key)
            adapter.directory.mkdir(parents=True)
            (adapter.directory / "credential.binding").mkdir()

            async def scenario(pilot, app):
                await pilot.press("f2")
                self.assertIn("cannot check this provider's key binding", plain_screen(app))
                await pilot.press("escape")
                await send(pilot, app, "native still works [fake:lines]")
                await settle(pilot, app, 1)
                self.assertIn("SECOND: COBALT", plain_screen(app))

            run(box, scenario)

    def test_provider_probe_masks_a_key_echoed_in_an_error(self):
        with Sandbox(TEST_PROFILE_KEY="local-dummy-without-a-recognized-prefix") as box:
            codex = box.bin / "codex"
            codex.unlink()
            codex.write_text(
                '#!/bin/sh\n'
                'if [ -n "${XFRAME_PROVIDER_KEY:-}" ] && [ "$1" = --version ]; then\n'
                '    printf "gateway refused %s\\n" "$XFRAME_PROVIDER_KEY" >&2\n'
                '    exit 1\n'
                'fi\n'
                f'exec {shlex.quote(str(FAKES / "codex"))} "$@"\n')
            codex.chmod(0o700)
            key = add(box, "petal")
            profiles.enable_live(box.db, key)
            profiles.load(box.db)

            async def scenario(pilot, app):
                reason = app.ws.status(key).reason
                self.assertIn("gateway refused", reason)
                self.assertNotIn(os.environ[KEY], reason)
                await pilot.press("f2", "down", "enter")
                await until(pilot, lambda: app.ws.agent == key)
                self.assertNotIn(os.environ[KEY], plain_screen(app))
                self.assertNotIn(os.environ[KEY], "\n".join(box.db.iterdump()))

            run(box, scenario)

    def test_filter_picks_the_highlight_without_sending_the_query(self):
        with Sandbox() as box:
            add(box, "apricot")
            berry = add(box, "berry")
            profiles.load(box.db)

            async def scenario(pilot, app):
                await pilot.press("f2", "down", *"berry")
                self.assertIn("❯ berry", app.chooser.render().plain)
                await pilot.press("enter")
                await until(pilot, lambda: app.ws.agent == berry)
                self.assertEqual(app.composer.text, "")
                await pilot.press("enter")
                self.assertFalse(box.turn_calls())

            run(box, scenario)

    def test_f2_form_and_filter_keep_the_chat_draft(self):
        with Sandbox() as box:
            add(box, "petal")
            profiles.load(box.db)
            original = "ORIGINAL APPOINTMENT DRAFT"

            async def scenario(pilot, app):
                app.composer.set_value(original)
                await pilot.press("f2", "down", "down", "enter", "down", "enter")
                await until(pilot, lambda: app.ask is not None)
                await send(pilot, app, "indigo")
                await send(pilot, app, "http://127.0.0.1:49351/v1")
                app.composer.set_value("UNFINISHED_MODEL")
                await pilot.pause(0.35)
                self.assertEqual(json.loads(sessions.setting(box.db, app.draft_slot))["text"], original)
                await pilot.press("escape", "f2", *"petal")
                app.save_draft()
                self.assertEqual(json.loads(sessions.setting(box.db, app.draft_slot))["text"], original)
                await pilot.press("escape")
                self.assertEqual(app.composer.text, original)

            run(box, scenario)

    def test_provider_colours_are_distinct_and_keep_creation_order(self):
        with Sandbox() as box:
            names = ("zulu", "mango", "amber", "tango", "peach", "delta", "bravo", "yarrow",
                     "apricot", "berry")
            with patch.object(theme, "KNOWN", False), patch.dict(theme._AGENT_COLOURS, clear=True), \
                    patch.dict(getattr(theme, "_PROVIDER_PLACES", {}), clear=True):
                before = {key: theme.agent_colour(key) for key in ("claude", "codex")}
                for name in names:
                    key = add(box, name)
                    profiles.load(box.db)
                    before[key] = theme.agent_colour(key)

                # Simulate a new process, drawing the registered agents in a different order.
                profiles.load(box.db)
                theme._AGENT_COLOURS.clear()
                getattr(theme, "_PROVIDER_PLACES", {}).clear()
                after = {key: theme.agent_colour(key) for key in reversed(agents.ids())}
                with self.subTest("stable"):
                    self.assertEqual(before, after)
                with self.subTest("distinct"):
                    self.assertEqual(len(set(after.values())), len(after))
                old = next(key for key in before if agents.name(key) == "zulu")
                new, = profiles.manage(box.db, "edit", "zulu", new_revision=True)
                profiles.load(box.db, keep=(old,))
                with self.subTest("retired entry visible alongside its replacement"):
                    self.assertEqual(theme.agent_colour(new["id"]), before[old])
                    visible = [theme.agent_colour(key) for key in agents.ids()]
                    self.assertEqual(len(set(visible)), len(visible))

    def test_f2_colours_each_provider_name(self):
        with Sandbox() as box:
            keys = {name: add(box, name) for name in ("amber", "mango", "zulu")}
            profiles.load(box.db)

            async def scenario(pilot, app):
                await pilot.press("f2")
                menu = app.chooser.render()
                for name, key in keys.items():
                    start = menu.plain.index(name)
                    self.assertIn(theme.agent_style(key).color,
                                  [span.style.color for span in menu.spans
                                   if span.start <= start < span.end and not isinstance(span.style, str)])
                await pilot.press("down")
                self.assertEqual(app.chooser.current().value[1]["id"], keys["amber"])
                menu = app.chooser.render()
                start = menu.plain.index("amber")
                self.assertIn(theme.agent_style(keys["amber"]).color,
                              [span.style.color for span in menu.spans
                               if span.start <= start < span.end and not isinstance(span.style, str)])

            run(box, scenario)


class UsageAndSending(unittest.TestCase):
    def test_idle_footer_repaints_after_reset(self):
        now = int(time.time())
        with Sandbox(FAKE_CODEX_USED="100", FAKE_CODEX_RESET=str(now + 3600)) as box:
            # Move the clock used for usage readings only. No keys after /usage.
            with patch("usage.time") as usage_clock:
                usage_clock.time.return_value = now

                async def scenario(pilot, app):
                    await send(pilot, app, "/codex")
                    await send(pilot, app, "/usage")
                    await until(pilot, lambda: "limit reached" in plain_screen(app).splitlines()[-1])
                    usage_clock.time.return_value = now + 3601
                    with patch("ui.app.time") as app_clock, patch("agents.base.time") as status_clock:
                        for clock in (app_clock, status_clock):
                            clock.time.return_value = now + 3601
                            clock.monotonic.side_effect = time.monotonic
                        await pilot.pause(0.6)
                        status, footer = plain_screen(app).splitlines()[-2:]
                    self.assertIn("ready", status)
                    self.assertIn("reset, no reading since", footer)

                run(box, scenario)

    def test_autosend_appends_simple_to_both_followups(self):
        for runtime in ("claude", "codex"):
            with self.subTest(runtime=runtime), Sandbox(XFRAME_NO_SIMPLE="") as box:
                gate = box.dir / "gate"
                os.environ["FAKE_GATE"] = str(gate)
                line = "Explain it in violet."

                async def scenario(pilot, app):
                    await send(pilot, app, "/simple " + line)
                    await send(pilot, app, "/autosend on")
                    await running_gate(pilot, app, box, runtime)
                    await send(pilot, app, "first")
                    await send(pilot, app, "second")
                    await until(pilot, lambda: not app.queue)
                    gate.touch()
                    await settle(pilot, app, 1)
                    reply = " ".join(plain_screen(app).replace("▎", " ").replace("│", " ").split())
                    self.assertIn(f"[got mid-run: first {line}]", reply)
                    self.assertIn(f"[got mid-run: second {line}]", reply)
                    self.assertEqual([text for _, text, mid in users(box) if mid], ["first", "second"])

                run(box, scenario)

    def test_footer_drops_the_last_whole_item_at_146_columns(self):
        names = ("Claude Code", "Codex", "amber", "delta", "mango", "peach", "tango", "zulu")
        statuses = [Status(str(i), name, True, "", [], []) for i, name in enumerate(names)]
        footer = footer_usage(statuses, theme.Glyphs(True), 146).plain.strip()
        self.assertTrue(footer.endswith("no reading yet"), footer)
        self.assertNotIn("…", footer)
        self.assertNotIn("zulu", footer)
        self.assertTrue(footer.endswith("mango  no reading yet"), footer)
        self.assertNotIn("peach", footer)


if __name__ == "__main__":
    unittest.main()
