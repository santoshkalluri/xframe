"""Regression checks for reply evidence, review, and hand-overs."""
import hashlib
import json
import os
import unittest
from unittest.mock import patch

from helpers import Sandbox

import chat_evidence
import history
import review
from test_app import plain_screen, until
from test_catchup import add_entry
from test_chat_evidence import book, plain, repo
from test_p5_send import last_prompt
from test_review import line_mode, plain_source
from test_step16 import run, send, settle, to
from test_team import start_team, team_box
from ui.items import Line


def literal(box, *commands):
    os.environ["FAKE_BOOK_LITERAL"] = json.dumps([(command, str(box.workspace)) for command in commands])
    return plain(box, "bookliteral")[0]


class Truth3(unittest.TestCase):
    def test_look_only_wordings(self):
        reads = (
            "Only read", "Only read notes.txt", "Only read v1.2.cfg",
            "Only read v1.2.cfg. Do not change anything.", "just look at X",
            "read-only: check X", "don't edit anything, just tell me",
            "Read only", "Look only.", "Please only read .env.example.",
            "Can you only look at src/main.py?", "Read-only, please.",
            "Look-only: verify the diff.", "Only inspect the files.",
            "Only read notes.txt and show me what you find.", "Read notes.txt, no changes.",
            "Report the errors without fixing them.", "No edits. Check the new file.",
            "Just check v1.2.cfg.", "Read the notes and explain the warning.",
            "Only read .github/workflows/test.yml.", "Do not change anything in v1.2.cfg",
        )
        edits = (
            "read notes.txt and fix the typo", "only change the tests",
            "look at the failing test and repair it", "Only read and then patch the docs.",
            "Only edit notes.txt.", "Only write a test.", "Only fix the suffix.",
            "Read first, then change it.", "Just look at X and rename it.",
            "Read-only: check X then rewrite it.", "Review this and send the email.",
            "Don't edit anything, but add a new test.", "Check it then apply the patch.",
            "Please only modify the second line.", "Look at the log and restart.",
            "Read .config and update it.", "Please check and delete the old output.",
            "Check it, then deploy.", "Run the migration.", "Read this. Replace the old line.",
            "Look at the docs and improve the intro.", "Read notes.txt then only change the title.",
        )
        for expected, wordings in ((True, reads), (False, edits)):
            for words in wordings:
                with self.subTest(words=words):
                    self.assertIs(chat_evidence.look_only(words), expected)

    def test_named_read_warning_in_review_preview_and_send(self):
        with Sandbox(FAKE_MODE="book") as box:
            source = plain_source(box, "Only read v1.2.cfg. Do not change anything.")
            self.assertIn("you asked for a check", book(box, source.turn_id)["text"])
            add_entry(box, source, "claude")
            output = line_mode(box, f"/resume {source.session}", "/review show", "/review claude")
            warning = "xframe read the owner's message as a request to look only."
            self.assertIn(warning, output)
            self.assertIn(warning, last_prompt(box))

    def test_each_outside_redirect_is_named_once(self):
        with Sandbox() as box:
            for name in ("first", "second"):
                outside = box.dir / name
                outside.mkdir()
                (box.workspace / name).symlink_to(outside)
            (box.workspace / "writer.py").write_text("open('second/by-program.txt', 'w').close()")
            literal(box, "echo a > first/a.txt; echo b > second/b.txt",
                    "cd first && echo c >> a.txt", "python3 writer.py")
            notes = "\n".join(book(box)["notes"])
            self.assertEqual(notes.count("first/a.txt"), 1)
            self.assertEqual(notes.count("second/b.txt"), 1)
            self.assertNotIn("by-program.txt", notes)

    def test_same_bytes_and_mode_are_left_out(self):
        for tracked in (False, True):
            with self.subTest(tracked=tracked), Sandbox() as box:
                path = box.workspace / "note.txt"
                before = path.stat()
                if tracked:
                    repo(box.workspace, "note.txt")
                literal(box, "sleep .2; touch note.txt; printf new > new.txt")
                self.assertNotEqual(path.stat().st_ctime_ns, before.st_ctime_ns)
                saved = book(box)
                self.assertEqual([(row["kind"], row["path"]) for row in saved["files"]], [("new", "new.txt")])
                self.assertIn("1 file changed", saved["text"])

    def test_partial_look_calls_an_unknown_path_written(self):
        with Sandbox() as box:
            (box.workspace / "bulk").mkdir()
            for i in range(50):
                (box.workspace / "bulk" / str(i)).touch()
            original = chat_evidence.folders.snapshot

            def short_look(*args, **kwargs):
                return original(*args, file_limit=30, **kwargs)

            with patch.object(chat_evidence.folders, "snapshot", short_look):
                literal(box, "sleep .15; echo new > zz-added.txt")
            rows = [(row["kind"], row["path"]) for row in book(box)["files"]]
            self.assertIn(("written", "zz-added.txt"), rows)

    def test_git_rename_is_one_row_and_plain_move_is_two(self):
        for form in ("staged", "committed", "plain"):
            with self.subTest(form=form), Sandbox() as box:
                (box.workspace / "old report.txt").write_text("A note\n")
                if form != "plain":
                    repo(box.workspace, "old report.txt")
                command = "mv 'old report.txt' 'new report.txt'"
                if form == "staged":
                    command = "git " + command
                elif form == "committed":
                    command = "git " + command + " && git -c user.name=Fixture -c user.email=a@b commit -qm rename"
                literal(box, "sleep .2; " + command)
                saved = book(box)
                sections = chat_evidence.details(saved)
                rows = [row for heading, rows in sections if heading == "Files changed during this reply"
                        for row in rows]
                expected = ([("new", "new report.txt"), ("removed", "old report.txt")] if form == "plain"
                            else [("renamed", "old report.txt -> new report.txt")])
                self.assertEqual(rows, expected)
                if form != "plain":
                    self.assertIn("1 file changed", saved["text"])

    def test_review_skips_unfinished_and_failed_turns(self):
        for outcome in ("interrupted", "failed", "crashed"):
            with self.subTest(outcome=outcome), Sandbox() as box:
                source = plain_source(box, "Completed source")
                completed = source.turn_id
                add_entry(box, source, "claude")
                later = history.TurnLog(box.db, source.session, source.agent)
                later.event("user", text=f"Unfinished {outcome}")
                later.finish(1, outcome)
                output = line_mode(box, f"/resume {source.session}", "/review show", "/review claude")
                skipped = "was stopped" if outcome == "interrupted" else "failed"
                self.assertIn(f"The newest turn {skipped}; this reviews the reply before it.", output)
                self.assertIn("Owner's message\nCompleted source", last_prompt(box))
                self.assertTrue(list(history.chat_reviews(box.db, completed)))
                self.assertFalse(list(history.chat_reviews(box.db, later.turn_id)))
                evidence = line_mode(box, f"/resume {source.session}", "/evidence")
                status = "Reply stopped" if outcome == "interrupted" else "Reply failed"
                resumed, heading, details = evidence.partition(f"\n  {status}\n")
                verdict = "reviewed by Claude Code: accepted"
                self.assertTrue(heading, evidence)
                self.assertIn(verdict, resumed)
                self.assertIn("xframe has no saved evidence for this reply", details)
                self.assertNotIn(verdict, details)
                earlier = line_mode(box, f"/resume {source.session}", "/evidence earlier", "/evidence 3")
                _, choice, details = earlier.partition("3  Completed source")
                self.assertTrue(choice, earlier)
                self.assertIn(verdict, details)

    def test_review_and_fresh_refuse_a_running_team_job(self):
        with team_box({"build the login form": {"mode": "gate"}}) as box:
            gate = box.dir / "release"
            os.environ["FAKE_GATE"] = str(gate)
            source = plain_source(box, "Completed source")
            add_entry(box, source, "claude")

            async def scenario(pilot, app):
                await app.resume_conversation(source.thread.id)
                await start_team(pilot, app)
                await pilot.press("enter")
                await until(pilot, lambda: app.job_run and app.job_run.ws is not None)
                await to(pilot, app, "codex")
                try:
                    await send(pilot, app, "/review show")
                    await send(pilot, app, "/review claude")
                    await send(pilot, app, "/fresh show")
                    await pilot.pause(.5)
                    screen = plain_screen(app)
                    self.assertEqual(screen.count("/review is for chat replies."), 2)
                    self.assertIn("/fresh is for chat replies.", screen)
                finally:
                    gate.touch()

            run(box, scenario)

    def test_verdict_uses_exact_labels_in_the_reviewers_own_words(self):
        for verdict in ("accepted", "needs revision", "insufficient evidence", "incorrect conclusion",
                        "blocked", "human judgment required"):
            with self.subTest(verdict=verdict):
                answer = f"First sentence.\n\n> Verdict: other\n\n  - **VeRdIcT:** {verdict.upper()}"
                self.assertEqual(review.verdict_for(answer), verdict)
        for alias in ("accept", "approve", "approved", "lgtm", "looks good", "needs changes", "revise",
                      "reject", "rejected", "changes requested"):
            with self.subTest(alias=alias):
                self.assertEqual(review.verdict_for(f"verdict: {alias}"), f"verdict not understood: {alias}")
        self.assertEqual(review.verdict_for("verdict: Need More Time\nverdict: accepted"),
                         "verdict not understood: Need More Time")
        self.assertEqual(review.verdict_for("one\n\ntwo\nthree\nfour\n5. verdict: accepted"), "accepted")
        self.assertEqual(review.verdict_for("Review summary\n“**Verdict**: accepted”"), "none given")
        self.assertEqual(review.verdict_for("one\n\ntwo\nthree\nfour\nfive\n> verdict: accepted"), "none given")
        self.assertEqual(review.verdict_label({"verdict": "insufficient evidence"}), "insufficient evidence")

    def test_handover_pairs_reread_content_with_its_fingerprint(self):
        for command in ("/fresh", "/catchup"):
            with self.subTest(command=command), Sandbox() as box:
                os.environ["FAKE_BOOK_LITERAL"] = json.dumps(
                    [("printf 'OBSERVED-A\n' > note.txt", str(box.workspace))])
                with patch.dict(os.environ, FAKE_MODE="bookliteral"):
                    source = plain_source(box, "TRUTH recorded work")
                target = source if command == "/fresh" else add_entry(box, source, "claude")
                resume = f"/resume {target.session}"
                old = hashlib.sha256(b"OBSERVED-A\n").hexdigest()
                expected = "EXTERNAL-BETWEEN-PREVIEW-AND-SEND-A\n"
                preview = line_mode(box, resume, command + " show")
                self.assertIn(old, preview)
                self.assertIn("OBSERVED-A", preview)
                (box.workspace / "note.txt").write_text(expected)
                line_mode(box, resume, command + (" send " if command == "/catchup" else " ") + "Continue.")
                prompt = last_prompt(box, "codex" if command == "/fresh" else "claude")
                new = hashlib.sha256(expected.encode()).hexdigest()
                self.assertIn(f"SHA-256 {new} · changed again since this reply; shown as it is now", prompt)
                self.assertIn(expected.strip(), prompt)
                self.assertNotIn(old, prompt)

    def test_single_line_pack_cut_counts_removed_characters(self):
        with Sandbox() as box:
            source = plain_source(box, "Completed source")
            ending = "START" + "x" * 14_500 + "END"
            line_mode(box, f"/resume {source.session}", "/fresh " + ending)
            prompt = last_prompt(box, "codex")
            kept_start, marker, kept_end = prompt.strip().rsplit("\n", 3)[-3:]
            self.assertTrue(kept_start.startswith("START"))
            self.assertTrue(kept_end.endswith("END"))
            self.assertEqual(marker, f"cut here: {len(ending) - len(kept_start) - len(kept_end)} more characters")

    def test_rolled_back_fresh_divider_live_and_reopened(self):
        with Sandbox() as box:
            source = plain_source(box, "Completed source")

            async def scenario(pilot, app):
                await app.resume_conversation(source.thread.id)
                await send(pilot, app, "/fresh try this [fake:crash]")
                await settle(pilot, app, 1)
                self.assertIn("fresh session was not kept", plain_screen(app))
                await app.resume_conversation(source.thread.id)
                await pilot.pause(.4)
                screen = plain_screen(app)
                self.assertIn("fresh session was not kept", screen)
                self.assertNotIn("started a fresh session here", screen)
                await send(pilot, app, "/review show")
                await until(pilot, lambda: any("The newest turn failed" in line.text.plain
                                               for line in app.query(Line)))

            run(box, scenario)
