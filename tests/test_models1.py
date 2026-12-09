"""Claude Code model discovery from its initialize control request. Fakes only."""

import json
import os
from pathlib import Path
import shutil
import time
import unittest

from helpers import Sandbox

from agents.base import PROBE_VERSION
from agents.claude import Claude
import sessions

from test_revfix import visible, window


FIXTURE = Path(__file__).parent / "fixtures" / "claude_initialize_models.json"
PROGRAM_VALUES = [
    "opus", "fable", "sonnet", "haiku", "claude-fable-5-1",
    "claude-haiku-4-5-20251001", "claude-sonnet-5", "claude-opus-5",
    "claude-fable-5", "claude-opus-4-8", "claude-opus-4-7",
    "claude-opus-4-6", "claude-sonnet-4-6", "claude-mythos-5-2",
    "claude-mythos-5-1",
]


def capture_screen(name, screen):
    if os.environ.get("MODELS1_CAPTURE"):
        folder = Path(__file__).resolve().parents[1] / "docs" / "screens" / "models1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.txt").write_text(screen)


def probed(box, **env):
    os.environ.update(env)
    adapter = Claude()
    path = adapter.detect()
    facts = adapter.probe_now(path, box.workspace)
    return adapter, facts


class InitializeProbe(unittest.TestCase):
    def test_fixture_is_the_supervisors_model_answer(self):
        response = json.loads(FIXTURE.read_text())
        models = response["response"]["response"]["models"]
        self.assertEqual([row["value"] for row in models], ["default", *PROGRAM_VALUES])
        self.assertEqual(models[0]["resolvedModel"], "claude-opus-5-5")

    def test_probe_keeps_only_ordered_model_identity_and_effort_facts(self):
        with Sandbox(agents=("claude",)) as box:
            adapter, facts = probed(box)
        self.assertNotIn("error", facts)
        self.assertEqual([row["value"] for row in facts["models"]], ["default", *PROGRAM_VALUES])
        self.assertEqual(set(facts["models"][1]), {"value", "resolvedModel", "supportedEffortLevels"})
        haiku = next(row for row in facts["models"] if row["value"].startswith("claude-haiku-4-5"))
        self.assertEqual(haiku, {"value": "claude-haiku-4-5-20251001",
                                 "resolvedModel": "claude-haiku-4-5-20251001"})

    def test_each_initialize_failure_silently_keeps_the_help_and_record_list(self):
        expected = ["fable", "opus", "sonnet", "haiku", "claude-mythos-5-2"]
        for mode in ("nothing", "garbage", "nonzero", "no-models", "old"):
            with self.subTest(mode=mode), Sandbox(agents=("claude",)) as box:
                started = time.monotonic()
                adapter, facts = probed(box, FAKE_CLAUDE_INITIALIZE=mode)
                adapter.known_versions = ["claude-opus-4-8", "claude-mythos-5-2", "claude-sonnet-5"]
                elapsed = time.monotonic() - started
                self.assertNotIn("models", facts)
                self.assertNotIn("error", facts)
                self.assertEqual(adapter.model_rows(adapter.aliases(facts)), expected)
                self.assertEqual(adapter.model_label("sonnet"), "sonnet")
                self.assertLess(elapsed, 3.8)

    def test_cached_facts_from_the_previous_probe_version_are_reprobed(self):
        with Sandbox(agents=("claude",)) as box:
            adapter = Claude()
            path = adapter.detect()
            sessions.initialize(box.db)
            sessions.set_setting(box.db, f"probe:claude:{path}", json.dumps({
                "probe": PROBE_VERSION - 1,
                "version": "old",
                "model_flag": True,
                "model_aliases": ["opus"],
            }))
            self.assertIsNone(adapter.capabilities(box.db, probe=False))
            caps = adapter.capabilities(box.db, probe=True)
            facts = adapter._facts[path]
        self.assertNotEqual(caps.version, "old")
        self.assertEqual(facts["probe"], PROBE_VERSION)
        self.assertEqual([row["value"] for row in facts["models"]], ["default", *PROGRAM_VALUES])


class ProgramModelRows(unittest.TestCase):
    def test_program_order_then_record_only_version_without_twins(self):
        with Sandbox(agents=("claude",)) as box:
            adapter, facts = probed(box)
            adapter.known_versions = [
                "claude-opus-5-5", "claude-opus-4-7", "claude-mythos-5-0",
            ]
            rows = adapter.model_rows(adapter.aliases(facts))
            resolved = [adapter.canonical(adapter.alias_version(row) if not row.startswith("claude-") else row)
                        for row in rows]
        self.assertEqual(rows[:len(PROGRAM_VALUES)], PROGRAM_VALUES)
        self.assertEqual(rows[len(PROGRAM_VALUES):], ["claude-mythos-5-0"])
        self.assertEqual(len(resolved), len(set(resolved)))

    def test_labels_drop_claude_prefix_and_snapshot_date(self):
        adapter = Claude()
        self.assertEqual(adapter.display_model("claude-haiku-4-5-20251001"), "haiku 4.5")
        self.assertEqual(adapter.display_model("claude-sonnet-5"), "sonnet 5")

    def test_real_turn_alias_resolution_wins_over_initialize(self):
        with Sandbox(agents=("claude",)) as box:
            adapter, _ = probed(box)
            self.assertEqual(adapter.alias_version("opus"), "claude-opus-5-5")
            adapter.alias_seen["opus"] = "claude-opus-6-1"
            self.assertEqual(adapter.alias_version("opus"), "claude-opus-6-1")


class ModelEffort(unittest.TestCase):
    def test_effort_rows_follow_the_selected_program_model(self):
        with Sandbox(agents=("claude",)) as box:
            adapter, facts = probed(box)
            caps = adapter.report(facts)
            self.assertEqual(adapter.effort_levels_for("claude-opus-4-6", caps),
                             ("low", "medium", "high", "max"))
            self.assertEqual(adapter.effort_levels_for("claude-haiku-4-5-20251001", caps), ())
            self.assertIn("xhigh", adapter.effort_levels_for("opus", caps))

    def test_an_unsupported_stored_effort_is_not_sent(self):
        with Sandbox(agents=("claude",)) as box:
            adapter, _ = probed(box)
            argv = adapter.turn_argv("00000000-0000-4000-8000-000000000001", True, "hello",
                                     "claude-opus-4-6", "xhigh")
        self.assertIn("--model", argv)
        self.assertNotIn("--effort", argv)


@unittest.skipUnless(shutil.which("tmux"), "tmux is required")
class FullWindow(unittest.TestCase):
    def test_real_keys_filter_pick_and_send_opus_4_7(self):
        with Sandbox() as box:
            sessions.initialize(box.db)
            sessions.set_setting(box.db, "default-model:claude", "claude-haiku-5-5")
            with window(box, "models1") as app:
                app.wait(lambda: next((screen for screen in [app.screen()]
                                       if "Claude Code 2.1.331 · haiku 5.5" in screen), None),
                         "completed Claude install check")
                app.send("/claude")
                visible(app, "Message Claude Code")
                app.send("/model")
                all_rows = visible(app, "opus 4.7")
                self.assertIn("Default", all_rows)
                self.assertIn("haiku 4.5", all_rows)
                self.assertNotIn("Default (recommended)", all_rows)
                capture_screen("model-list-146x32", all_rows)

                app.keys(*(["Down"] * 15))
                lower_rows = visible(app, "sonnet 4.6")
                self.assertIn("mythos 5.1", lower_rows)
                capture_screen("model-list-lower-146x32", lower_rows)

                app.type("opus 4.7")
                filtered = app.wait(lambda: (screen if "opus 4.7" in (screen := app.screen())
                                             and "opus 4.8" not in screen else None),
                                    "filtered opus 4.7 row")
                capture_screen("model-filter-opus-4-7-146x32", filtered)

                app.keys("Enter")
                selected = visible(app, "Model for this chat with Claude Code: opus 4.7")
                self.assertIn("Claude Code opus 4.7", selected)
                capture_screen("model-selected-opus-4-7-146x32", selected)
                app.send("models1 terminal proof")
                call = app.wait(lambda: next((call for call in box.turn_calls()
                                              if "models1 terminal proof" in call["argv"]), None),
                                "Claude turn with selected model")
                sent = visible(app, "models1 terminal proof")
                capture_screen("model-sent-opus-4-7-146x32", sent)
        model_at = call["argv"].index("--model")
        self.assertEqual(call["argv"][model_at + 1], "claude-opus-4-7")


if __name__ == "__main__":
    unittest.main()


class FamilyName(unittest.TestCase):
    def test_a_family_name_and_enter_picks_the_newest_of_that_family(self):
        """Seen by the supervisor with the real program: "sonnet" + Enter picked "sonnet 5", the shortest
        name, above "sonnet 5.5". The list's own order (the program's: newest first) decides now."""
        with Sandbox() as box:
            sessions.initialize(box.db)
            with window(box, "models1-family") as app:
                app.wait(lambda: app.screen() if "Claude Code 2.1.331" in app.screen() else None,
                         "completed Claude install check")
                app.send("/claude")
                visible(app, "Message Claude Code")
                for typed, picked in (("sonnet", "sonnet 5.5"), ("opus", "opus 5.5"), ("fable", "fable 5.2")):
                    app.send("/model")
                    visible(app, "model for Claude Code")
                    app.type(typed)
                    app.wait(lambda: (screen if "haiku 4.5" not in (screen := app.screen()) else None),
                             f"rows filtered by {typed}")
                    app.keys("Enter")
                    visible(app, f"Model for this chat with Claude Code: {picked}")
