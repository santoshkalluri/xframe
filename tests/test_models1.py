"""Claude Code model discovery from its initialize control request. Fakes only."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import unittest
from unittest.mock import patch

from helpers import ROOT, Sandbox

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


def capture_models2(name, screen):
    if os.environ.get("MODELS2_CAPTURE"):
        folder = Path(__file__).resolve().parents[1] / "docs" / "screens" / "models2"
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

    def test_model_request_runs_beside_the_old_probe_and_late_rows_appear(self):
        with Sandbox(agents=("claude",)) as box:
            adapter = Claude()
            path = adapter.detect()
            original = adapter.initialize_models

            def slow_models(*args):
                time.sleep(.35)
                return original(*args)

            with patch.object(adapter, "initialize_models", side_effect=slow_models):
                started = time.monotonic()
                facts = adapter.probe_now(path, box.workspace)
                elapsed = time.monotonic() - started
                self.assertLess(elapsed, .25)
                self.assertNotIn("models", facts)
                deadline = time.monotonic() + 2
                while "models" not in facts and time.monotonic() < deadline:
                    time.sleep(.01)
        self.assertEqual([row["value"] for row in facts["models"]], ["default", *PROGRAM_VALUES])

    def test_unexpected_model_worker_failure_keeps_the_old_probe_usable(self):
        with Sandbox(agents=("claude",)) as box:
            adapter = Claude()
            path = adapter.detect()
            with patch.object(adapter, "initialize_models", side_effect=RuntimeError("broken worker")):
                facts = adapter.probe_now(path, box.workspace)
                deadline = time.monotonic() + 1
                while "models_unavailable" not in facts and time.monotonic() < deadline:
                    time.sleep(.01)
        self.assertEqual(facts["version"], "2.1.331")
        self.assertEqual(facts["models_unavailable"], "2.1.331")

    def test_no_usable_list_is_cached_until_the_program_version_changes(self):
        with Sandbox(agents=("claude",)) as box:
            sessions.initialize(box.db)
            adapter = Claude()
            path = adapter.detect()
            adapter.capabilities(box.db, probe=False)
            os.environ["FAKE_CLAUDE_INITIALIZE"] = "garbage"
            adapter.probe_now(path, box.workspace)
            key = f"probe:claude:{path}"
            deadline = time.monotonic() + 2
            cached = None
            while time.monotonic() < deadline:
                value = sessions.setting(box.db, key)
                cached = json.loads(value) if value else None
                if cached and cached.get("models_unavailable") == "2.1.331":
                    break
                time.sleep(.01)
            self.assertEqual(cached["models_unavailable"], "2.1.331")
            first = sum("--no-session-persistence" in call["argv"] for call in box.calls())

            same = Claude()
            same.capabilities(box.db, probe=False)
            same.probe_now(same.detect(), box.workspace)
            time.sleep(.1)
            self.assertEqual(sum("--no-session-persistence" in call["argv"] for call in box.calls()), first)

            os.environ["FAKE_CLAUDE_VERSION"] = "2.1.332"
            changed = Claude()
            changed.capabilities(box.db, probe=False)
            changed.probe_now(changed.detect(), box.workspace)
            deadline = time.monotonic() + 2
            while sum("--no-session-persistence" in call["argv"] for call in box.calls()) == first \
                    and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(sum("--no-session-persistence" in call["argv"] for call in box.calls()), first + 1)

    def test_hostile_model_fields_are_dropped_individually_and_good_rows_are_capped(self):
        def row(value, resolved=None, levels=None):
            model = {"value": value, "resolvedModel": resolved or value}
            if levels is not None:
                model["supportedEffortLevels"] = levels
            return model

        models = [
            row("good-first", "claude-good-first"),
            row("-leading", "claude-leading"),
            row("line\nbreak", "claude-line-break"),
            row("escape\x1bname", "claude-escape-name"),
            row("x" * 101, "claude-too-long"),
            row("bad resolved", "bad resolved"),
            {"value": "missing-resolved"},
            "not a row",
            row("good:[one]", "claude-good:[one]", ["low", "-bad", "x\x1bhigh", "xhigh"]),
            row("good-last", "claude-good-last"),
            *(row(f"model-{number:03d}", f"claude-model-{number:03d}") for number in range(205)),
        ]
        packet = json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": "init-1", "response": {"models": models}}}) + "\n"
        result = subprocess.CompletedProcess([], 0, packet, "")
        adapter = Claude()
        with patch("agents.claude.subprocess.run", return_value=result):
            accepted = adapter.initialize_models("/stand-in/claude", "/tmp")

        self.assertEqual(len(accepted), 200)
        self.assertEqual([entry["value"] for entry in accepted[:3]],
                         ["good-first", "good:[one]", "good-last"])
        self.assertEqual(accepted[1]["supportedEffortLevels"], ["low", "xhigh"])
        self.assertEqual(accepted[-1]["value"], "model-196")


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


class PlainModel(unittest.TestCase):
    def test_plain_model_lists_marks_matches_and_keeps_unknown_unchanged(self):
        with Sandbox(XFRAME_PLAIN="1") as box:
            records = box.claude_home / "projects" / "plain-model"
            records.mkdir(parents=True)
            (records / "models.jsonl").write_text(json.dumps({"model": "claude-record-7-7"}) + "\n")
            result = subprocess.run(
                [os.fspath(Path(os.sys.executable)), os.fspath(ROOT / "cli.py"), "--db", os.fspath(box.db_path)],
                cwd=box.workspace,
                input="\n".join(("/help", "/model", "/model sonnet", "/model opus 4.6",
                                  "/model claude-opus-4-7", "/model no-such-model", "/model", "/exit", "")),
                capture_output=True, text=True, check=True, timeout=15,
                env={**os.environ, "TERM": "xterm-256color"})
        output = result.stdout
        self.assertIn("/model [NAME]", output)
        for label in ("Default", "opus 5.5", "haiku 4.5", "record 7.7", "other..."):
            self.assertIn("  " + label, output)
        self.assertIn("Model for this chat with Claude Code: sonnet 5.5, from your next message ", output)
        self.assertIn("Model for this chat with Claude Code: opus 4.6, from your next message ", output)
        self.assertIn("Model for this chat with Claude Code: opus 4.7, from your next message ", output)
        self.assertIn("No model matches 'no-such-model'; unchanged.", output)
        tail = output.rsplit("No model matches 'no-such-model'; unchanged.", 1)[1]
        current = next(line for line in tail.splitlines() if "opus 4.7" in line)
        self.assertTrue(current.endswith("  current"), current)
        capture_models2("plain-model", output)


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

                app.keys(*(["Down"] * 15))        # the list opens on Default, which is in use
                lower_rows = visible(app, "sonnet 4.6")
                self.assertIn("mythos 5.1", lower_rows)
                capture_screen("model-list-lower-146x32", lower_rows)

                app.type("claude-opus-4-7")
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

    def test_hanging_model_request_does_not_block_ready_model_or_send(self):
        with Sandbox(FAKE_CLAUDE_INITIALIZE="nothing") as box:
            with window(box, "models2-hanging") as app:
                app.wait(lambda: app.screen() if "Claude Code 2.1.331" in app.screen()
                         and "new chat · ready" in app.screen() else None, "ready without model answer", timeout=10)
                app.send("/claude")
                visible(app, "Message Claude Code")
                app.send("/model")
                screen = visible(app, "fable")
                self.assertIn("Default", screen)
                self.assertNotIn("opus 4.7", screen)
                capture_models2("hanging-ready-old-list", screen)
                app.keys("Escape")
                app.wait(lambda: (screen if "model for Claude Code" not in (screen := app.screen())
                                  and "Message Claude Code" in screen else None), "closed model list")
                app.send("models2 hanging send proof")
                app.wait(lambda: next((call for call in box.turn_calls()
                                       if "models2 hanging send proof" in call["argv"]), None), "send while list hangs")

    def test_hostile_initialize_rows_never_reach_the_window(self):
        with Sandbox() as box:
            fixture = box.dir / "hostile-models.json"
            fixture.write_text(json.dumps({"type": "control_response", "response": {
                "subtype": "success", "request_id": "init-1", "response": {"models": [
                    {"value": "default", "resolvedModel": "default"},
                    {"value": "good-first", "resolvedModel": "good-first"},
                    {"value": "-leading", "resolvedModel": "leading"},
                    {"value": "line\nbreak", "resolvedModel": "line-break"},
                    {"value": "escape\x1bname", "resolvedModel": "escape-name"},
                    {"value": "x" * 5000, "resolvedModel": "too-long"},
                    {"value": "good-last", "resolvedModel": "good-last"},
                ]}}}))
            os.environ["FAKE_CLAUDE_INITIALIZE_FILE"] = os.fspath(fixture)
            with window(box, "models2-hostile") as app:
                app.wait(lambda: app.screen() if "Claude Code 2.1.331" in app.screen() else None,
                         "completed Claude install check")
                time.sleep(.1)
                app.send("/claude")
                visible(app, "Message Claude Code")
                app.send("/model")
                screen = visible(app, "good-last")
                self.assertIn("good-first", screen)
                self.assertNotIn("-leading", screen)
                self.assertNotIn("line\nbreak", screen)
                self.assertNotIn("escape", screen)
                self.assertNotIn("x" * 101, screen)
                capture_models2("hostile-rows-dropped", screen)

    def test_model_list_opens_on_alias_full_and_record_only_current_rows(self):
        with Sandbox() as box:
            records = box.claude_home / "projects" / "long-list"
            records.mkdir(parents=True)
            (records / "models.jsonl").write_text("".join(
                json.dumps({"model": f"claude-list-1-{number}"}) + "\n" for number in range(120)))
            with window(box, "models2-current") as app:
                app.wait(lambda: app.screen() if "Claude Code 2.1.331" in app.screen() else None,
                         "completed Claude install check")
                app.send("/claude")
                visible(app, "Message Claude Code")
                for kind, query, label in (("alias", "haiku 5.5", "haiku 5.5"),
                                           ("full", "mythos 5.1", "mythos 5.1"),
                                           ("record", "list 1.57", "list 1.57")):
                    app.send("/model")
                    visible(app, "model for Claude Code")
                    app.type(query)

                    def filtered_row():
                        screen = app.screen()
                        return screen if (any(label in line for line in screen.splitlines())
                                          and "no match for" not in screen) else None

                    app.wait(filtered_row, f"filtered {label}")
                    app.keys("Enter")
                    visible(app, f"Model for this chat with Claude Code: {label}")
                    for width, height in ((146, 32), (90, 24)):
                        app.tmux("resize-window", "-t", "chat", "-x", str(width), "-y", str(height))
                        app.send("/model")

                        def selected_row():
                            screen = app.screen()
                            line = next((line for line in screen.splitlines()
                                         if label in line and "current" in line), "")
                            return (screen, line) if line else None

                        screen, line = app.wait(selected_row, f"visible current row for {label}")
                        self.assertTrue(line.startswith("❯ "), line)
                        capture_models2(f"current-{kind}-{width}x{height}", screen)
                        app.keys("Escape")
                        visible(app, "Message Claude Code")

    def test_entry_header_omits_effort_that_the_selected_model_will_not_send(self):
        with Sandbox() as box:
            sessions.initialize(box.db)
            sessions.set_setting(box.db, "effort:claude", "xhigh")
            with window(box, "models2-effort") as app:
                app.wait(lambda: app.screen() if "Claude Code 2.1.331" in app.screen() else None,
                         "completed Claude install check")
                app.send("/claude")
                visible(app, "Message Claude Code")
                for label, prompt in (("haiku 4.5", "models2 haiku effort proof"),
                                      ("opus 4.6", "models2 opus effort proof")):
                    app.send("/model")
                    visible(app, "model for Claude Code")
                    app.type(label)
                    app.keys("Enter")
                    screen = visible(app, f"Model for this chat with Claude Code: {label}")
                    header = next(line for line in screen.splitlines()
                                  if line.startswith("──") and f"Claude Code {label}" in line)
                    self.assertNotIn("xhigh", header)
                    app.send(prompt)
                    call = app.wait(lambda: next((call for call in box.turn_calls()
                                                  if prompt in call["argv"]), None), prompt)
                    self.assertNotIn("--effort", call["argv"])
                    capture_models2(f"effort-{label.replace(' ', '-').replace('.', '-')}",
                                    visible(app, prompt))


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
