"""Regressions from the second terminal pass over /review."""
import json
import time
import unittest
from unittest.mock import patch

from helpers import Sandbox

import catchup
import fresh
import history
import reply_pack
from test_app import plain_screen, until
from test_catchup import HEADINGS, add_entry, part, show
from test_chat_evidence import fixture, plain, repo
from test_review import line_mode, plain_source, preview
from test_step16 import run, send, settle, to
from ui.items import Line


def section(pack, heading):
    return pack.split(heading + "\n", 1)[1].split("\n\n", 1)[0]


def owner_section(pack):
    return pack.split("Owner's message\n", 1)[1].split("\n\nReview instructions", 1)[0]


class Review1(unittest.TestCase):
    def test_first_review_line_survives_steering(self):
        long_rationale = "Generated review rationale. " * 35
        with Sandbox(FAKE_REVIEW_FIRST=f"verdict: needs revision\n{long_rationale}", FAKE_DELAY=".03") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await send(pilot, app, "Read only. Check the generated note [fake:bookquiet]")
                await settle(pilot, app, 1)
                source = app.ws.turn_id
                await send(pilot, app, "/review codex")
                await until(pilot, lambda: "verdict:" in plain_screen(app))
                await to(pilot, app, "codex")
                app.composer.set_value("Explain the rationale.")
                await pilot.press("alt+s")
                await settle(pilot, app, 2)
                self.assertIn("[got mid-run: Explain the rationale.]", plain_screen(app))
                result, = history.chat_reviews(box.db, source)
                self.assertEqual(result["verdict"], "needs revision")

            run(box, scenario)

    def test_steered_owner_words_are_listed_in_order(self):
        with Sandbox() as box:
            ws = plain_source(box, "Check the open path SOURCE_REQUIREMENT_ONE [fake:bookquiet]")
            prompts = (
                {"shown": "Also check SOURCE_REQUIREMENT_THREE", "relay": "Claude Code", "mid_order": 2,
                 "text": "Also check SOURCE_REQUIREMENT_THREE\n\n[Reply from Claude Code:]\nAttached account."},
                {"text": "Check SOURCE_REQUIREMENT_TWO", "mid_order": 1},
            )
            with box.db:
                for seq, prompt in enumerate(prompts, 100):
                    box.db.execute(
                        "INSERT INTO turn_events (turn_id, seq, stamp, kind, payload) VALUES (?, ?, ?, 'user', ?)",
                        (ws.turn_id, seq, time.time(), json.dumps({**prompt, "mid": True})))
            owner = owner_section(preview(box, ws))
            self.assertEqual(owner, "Check the open path SOURCE_REQUIREMENT_ONE [fake:bookquiet]\n\n"
                             "(sent during the reply)\nCheck SOURCE_REQUIREMENT_TWO\n\n"
                             "(sent during the reply)\nAlso check SOURCE_REQUIREMENT_THREE")

    def test_review_preserves_both_ends_of_long_owner_words(self):
        with Sandbox() as box:
            ws = plain_source(box, "FIRST REQUIREMENT [fake:bookquiet]\n" +
                              "Generated context for the reviewer to read.\n" * 500 + "REQUIRED AT END")
            owner = owner_section(preview(box, ws))
            self.assertTrue(owner.startswith("FIRST REQUIREMENT"))
            self.assertRegex(owner, r"cut here: [1-9][0-9]* more lines")
            self.assertTrue(owner.endswith("REQUIRED AT END"))
            self.assertLessEqual(len(owner), 8000)

    def test_catchup_and_handover_preserve_both_ends_when_cut(self):
        words = "FIRST REQUIREMENT\n" + "Generated context.\n" * 2900 + "REQUIRED AT END"
        for kind, build in (("saved messages", lambda: catchup._owner_messages([(1, "Codex", words)], lambda: None)),
                            ("catch-up instructions", lambda: catchup.Request(catchup.Pack("Context", "Codex"), words)),
                            ("hand-over instructions", lambda: fresh.Request(catchup.Pack("Context", "Codex"),
                                                                             words.replace("\n", " "), None)),
                            ("waiting instructions", lambda: section(
                                fresh._build(catchup.Preview("Codex"), ["Waiting for Codex\n" + words]).text,
                                "What is unfinished"))):
            with self.subTest(kind=kind):
                text = build()
                self.assertLessEqual(len(text), 7025)
                self.assertIn("FIRST REQUIREMENT", text)
                unit = "characters" if kind == "hand-over instructions" else "lines"
                self.assertRegex(text, rf"cut here: [1-9][0-9]* more {unit}")
                self.assertTrue(text.endswith("REQUIRED AT END"))

    def test_large_file_list_leaves_room_for_newest_diffs(self):
        with Sandbox() as box:
            for index in range(450):
                (box.workspace / f"generated-{index:04d}.txt").write_text("before\n")
            repo(box.workspace, ".")
            command = ("sleep .1; for f in generated-*.txt; do printf 'changed %s\\n' \"$f\" > \"$f\"; done; "
                       "sleep .03; printf 'latest edit\\n' > generated-0000.txt")
            with patch.dict("os.environ", FAKE_BOOK_LITERAL=json.dumps([(command, str(box.workspace))])):
                ws, _ = plain(box, "bookliteral")
            packet = preview(box, ws)
            self.assertIn("+latest edit", packet)
            self.assertRegex(packet, r"\b[1-9][0-9]* more file names")
            first_diff = packet[packet.index("diff --git"):].splitlines()[0]
            self.assertEqual(first_diff, "diff --git a/generated-0000.txt b/generated-0000.txt")

    def test_commit_in_nested_git_folder_has_its_diff(self):
        with Sandbox() as box:
            council = box.workspace / "council"
            council.mkdir()
            (council / "shell.txt").write_text("before\n")
            repo(council, "shell.txt")
            command = ("sleep .15; printf 'updated shell\\n' > shell.txt; "
                       "git -c user.name=Fixture -c user.email=fixture@example.test commit -qam Generated")
            with patch.dict("os.environ", FAKE_BOOK_LITERAL=json.dumps([(command, str(council))])):
                ws, _ = plain(box, "bookliteral")
            packet = preview(box, ws)
            self.assertIn("changed council/shell.txt", packet)
            self.assertIn("-before\n+updated shell", packet)

    def test_directories_do_not_count_as_returned_files(self):
        with Sandbox() as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            ws, _ = plain(box)
            (box.workspace / "added.txt").unlink()
            (box.workspace / "added.txt").mkdir()
            (box.workspace / "removed.txt").mkdir()
            packet = preview(box, ws)
            self.assertNotIn("removed.txt\nthere again now", packet)
            self.assertIn("added.txt\nno longer there", packet)

    def test_mode_edit_is_marked_as_changed_again(self):
        with Sandbox() as box:
            fixture(box)
            repo(box.workspace, "note.txt", "removed.txt")
            ws, _ = plain(box)
            (box.workspace / "note.txt").chmod(0o755)
            packet = preview(box, ws)
            self.assertIn("note.txt\nchanged again since the reply\ndiff --git", packet)
            self.assertIn("old mode 100644\nnew mode 100755", packet)

    def test_catchup_and_fresh_labels_stay_out_of_owner_words(self):
        for kind, label, fields in (
                ("catch-up", "catch-up sent to Codex: 1 turn · 0 files · 0 commands", {"catchup_turns": [1]}),
                ("fresh", "fresh session for Codex: 1 turn · 0 files · 0 commands",
                 {"fresh_divider": "Codex started a fresh session here"})):
            for words in ("OWNER_REQ_LINE_1: check open\nOWNER_REQ_LINE_2: check close", ""):
                with self.subTest(kind=kind, words=words), Sandbox() as box:
                    ws = plain_source(box, "Read the first generated note. [fake:bookquiet]")
                    saved = {**fields, ("fresh_words" if kind == "fresh" else "catchup_words"): words,
                             "text": label + (" · " + " ".join(words.split()) if words else "")}
                    with box.db:
                        box.db.execute("UPDATE turn_events SET payload=? WHERE turn_id=? AND kind='user'",
                                       (json.dumps(saved), ws.turn_id))
                    output = line_mode(box, f"/resume {ws.session}", "/review show", "/evidence earlier")
                    self.assertIn("No finished reply to review.", output)
                    self.assertIn("  1  " + label, output)
                    other = add_entry(box, ws, "claude")
                    owner = f"To Codex:\n{words}" if words else "No saved owner messages in these turns."
                    self.assertEqual(part(show(box, other), HEADINGS[1]), owner)

    def test_preview_and_send_match_after_a_slow_file(self):
        with Sandbox() as box:
            for index in range(6):
                (box.workspace / f"file-{index}.txt").write_text("before\n")
            repo(box.workspace, ".")
            command = "sleep .1; for f in file-*.txt; do printf 'changed\\n' > \"$f\"; done"
            original = reply_pack._change
            first = True

            def slow_first(*args, **kwargs):
                nonlocal first
                result = original(*args, **kwargs)
                if first:
                    first = False
                    time.sleep(.55)
                return result

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "Change the generated files [fake:bookliteral]")
                await settle(pilot, app, 1)

                def previews():
                    return [item.text.plain for item in app.query(Line)
                            if item.text.plain.startswith("Owner's message\n")]

                with patch.object(reply_pack, "GIT_SECONDS", .5), patch.object(reply_pack, "_change", slow_first):
                    await send(pilot, app, "/review show")
                    await until(pilot, previews)
                    shown = previews()[0]
                await send(pilot, app, "/review claude")
                await settle(pilot, app, 2)
                self.assertEqual(shown, box.turn_calls()[-1]["argv"][-1])
                self.assertIn("diff --git a/file-5.txt b/file-5.txt", shown)

            with patch.dict("os.environ", FAKE_BOOK_LITERAL=json.dumps([(command, str(box.workspace))])):
                run(box, scenario)

    def test_quiet_look_only_turn_keeps_its_classification(self):
        with Sandbox() as box:
            ws = plain_source(box, "Check the generated folder [fake:bookquiet]. Do not edit it.")
            packet = preview(box, ws)
            self.assertIn("xframe read the owner's message as a request to look only.", packet)
            self.assertIn("No file changes observed.", packet)
