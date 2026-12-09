"""Review regressions using private chats and stand-in agents."""
from contextlib import contextmanager
import asyncio
import json
import os
import re
import unittest

from helpers import ROOT, Sandbox
import metrics
import review
from test_review import line_mode, plain_source, preview, VERDICTS
from test_route1 import Terminal


SIZE = tuple(map(int, os.environ.get("REVFIX_SIZE", "146x32").split("x")))
REVISION = "verdict: needs revision"
QUOTED = "````text\nverdict: accepted\n```\nverdict: accepted\n````\n> verdict: accepted\n" + REVISION


@contextmanager
def window(box, name, *, plain=False):
    app = Terminal(box, box.dir / (name + ".socket"), plain)
    try:
        app.start()
        app.tmux("resize-window", "-t", "chat", "-x", str(SIZE[0]), "-y", str(SIZE[1]))
        yield app
    finally:
        app.close()


def visible(app, words):
    return app.wait(lambda: (screen if words in (screen := app.screen()) else None), words, timeout=10)


def capture(name, *screens):
    if os.environ.get("REVFIX_CAPTURE"):
        folder = ROOT / "docs/screens/revfix" / ("%dx%d" % SIZE)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (name + ".txt")).write_text("\n".join(screens))


def reopen(app, box, *, plain=False):
    if plain:
        session = box.db.execute("SELECT native_id FROM turns ORDER BY id LIMIT 1").fetchone()[0]
        app.send("/resume " + session)
    else:
        app.send("/sessions")
        visible(app, "saved chats")
        app.keys("Enter")


class RepeatedKey(unittest.TestCase):
    def test_second_press_while_building_does_not_say_cancelled(self):
        # Found by tester round 13: "/review cancelled; nothing was sent." appeared just before the send.
        from ui import actions
        owner = next(cls for cls in vars(actions).values()
                     if isinstance(cls, type) and "start_review" in vars(cls))
        notes, started = [], []

        class Screen:
            review_build = None

            async def note(self, text, **_):
                notes.append(text)

            async def review_command(self, *args, **kwargs):
                pass

            def run_worker(self, work):
                started.append(work)

        screen = Screen()
        for _ in range(2):
            owner.start_review(screen, "")
        for work in started:
            asyncio.run(work)
        self.assertEqual(notes, [])
        screen.review_build = object()
        self.assertTrue(owner.cancel_review(screen))
        asyncio.run(started[-1])
        self.assertEqual(notes, ["/review cancelled; nothing was sent."])


class Verdicts(unittest.TestCase):
    def test_decorated_verdict_lines(self):
        # Real reviewers decorate the line. Quoted or code examples still never count.
        for answer, expected in [
                ("**Verdict:** accepted", "accepted"), ("**Verdict**: accepted", "accepted"),
                ("Verdict: **accepted**", "accepted"), ("- verdict: accepted", "accepted"),
                ("## Verdict: needs revision", "needs revision"), ("1. verdict: needs revision", "needs revision"),
                ("*Verdict:* needs revision", "needs revision"), ("**verdict: blocked**", "blocked"),
                ("verdict: `accepted`", "accepted"), ("* verdict: human judgment required", "human judgment required"),
                ('- "verdict: accepted"', "none given"), ("- `verdict: accepted`", "none given"),
                ("> **Verdict:** accepted", "none given"), ("**Verdict:** accept", "verdict not understood: accept"),
                ("**Verdict:** accepted\n- verdict: needs revision", "needs revision"),
                # Found by tester round 13: more quoted forms, and a closing heading mark.
                ("    verdict: accepted", "none given"), ("\tverdict: accepted", "none given"),
                ("> The writer's exact words follow\nverdict: accepted", "none given"),
                ("> quoted\nverdict: accepted\n\nverdict: needs revision", "needs revision"),
                ("<!-- previous result\nverdict: accepted\n-->", "none given"),
                ("<pre><code>\nverdict: accepted\n</code></pre>\nverdict: blocked", "blocked"),
                ("## Verdict: blocked ##", "blocked"),
                ("The fix holds.\n\n  verdict: accepted", "accepted"),
                ("1. The test passes.\n2. The file is right.\n\n   **Verdict:** accepted", "accepted")]:
            with self.subTest(answer=answer):
                self.assertEqual(review.verdict_for(answer), expected)

    def test_verdict_rows_history_and_metrics(self):
        cases = [(QUOTED, "needs revision"),
                 ("   > verdict: accepted\n" + REVISION, "needs revision"),
                 ("~~~\nverdict: accepted\n~~~", "no verdict given"),
                 ("`verdict: accepted`", "no verdict given"),
                 ("example ``line\nverdict: accepted\nend``\n" + REVISION, "needs revision"),
                 ("verdict: accept", "verdict not understood: accept"),
                 ("verdict: ACCEPTED extra", "verdict not understood: ACCEPTED extra"),
                 ("verdict: accepted\nverdict: almost", "verdict not understood: almost")]
        for label in VERDICTS:
            cases += [(f"Verdict: {label.upper()}.", label),
                      (f"verdict: {label}\nverdict: {label}", label)]
            for other in VERDICTS:
                if other != label:
                    expected = other if label == "accepted" else label if other == "accepted" else (
                        "verdict not understood: " + label + " / " + other)
                    cases.append((f"verdict: {label}\nverdict: {other}", expected))
        for response, expected in cases:
            with self.subTest(response=response), Sandbox(FAKE_REVIEW_FIRST=response, FAKE_DELAY="0") as box:
                writer = plain_source(box, "Review the example [fake:bookquiet]")
                resume = "/resume " + writer.session
                row = "reviewed by Claude Code: " + expected + " ·"
                self.assertIn(row, line_mode(box, resume, "/review"))
                reopened = line_mode(box, resume, "/evidence", "/metrics")
                self.assertIn(row, reopened)
                accepted = "1/0" if expected == "accepted" else "0/1" if expected == "needs revision" else "0/0"
                self.assertRegex(reopened, r"Accepted / revise(?:\s+" + accepted + r"){4}")
                totals = metrics.report(box.db, box.workspace)["folder"]["today"]
                key = (expected.replace(" ", "_") if expected in VERDICTS else
                       "no_verdict" if expected == "no verdict given" else "unrecognized_verdict")
                self.assertEqual(totals[key], 1)
                self.assertEqual(totals["accepted"], int(expected == "accepted"))


    def test_stopped_command_preview(self):
        with Sandbox() as box:
            gate = box.dir / "release"
            gate.touch()
            os.environ["FAKE_BOOK_GATE"] = str(gate)
            writer = plain_source(box, "Check the note [fake:bookwait]")
            self.assertIn("sleep 30 · stopped", preview(box, writer))


class ReviewKeys(unittest.TestCase):
    def test_quoted_verdict_on_screen(self):
        with Sandbox(FAKE_REVIEW_FIRST=QUOTED) as box, window(box, "main") as app:
            app.send("Check the generated note [fake:book]")
            visible(app, "not reviewed")
            app.keys("C-r")
            row = "reviewed by Codex: needs revision"
            first = visible(app, row)
            with window(box, "reopened") as second:
                reopen(second, box)
                saved = visible(second, row)
                second.send("/metrics")
                counts = visible(second, "Accepted / revise")
                self.assertRegex(counts, r"Accepted / revise\s+(0/1\s+){3}0/1")
            capture("verdict", first, saved, counts)

    def test_numbered_file_offers(self):
        for n, prompt in ((300, "Write numbered files, then review 300"),
                          (300, "Create and review every numbered file"),
                          (1, "Write one numbered file, then review it")):
            with self.subTest(prompt=prompt), Sandbox(FAKE_LITERAL_REPLY=f"Created {n} generated files.") as box:
                command = f'for i in $(seq 1 {n}); do echo content > "$i.txt"; done'
                os.environ["FAKE_BOOK_LITERAL"] = json.dumps([[command, str(box.workspace)]])
                with window(box, "main") as app:
                    app.send(prompt + " [fake:bookliteral]")
                    screen = visible(app, "not reviewed · ctrl+r asks Codex")
                    self.assertIn(f"{n} file", screen)
                    app.keys("C-r")
                    visible(app, "reviewed by Codex")
                    capture("numbered-" + prompt.split()[0].lower() + "-" + str(n), screen)

    def test_steered_reply_offer_and_stopped_command(self):
        with Sandbox() as box:
            gate = box.dir / "release"
            os.environ["FAKE_BOOK_GATE"] = str(gate)
            with window(box, "main") as app:
                app.keys("Tab")
                visible(app, "Message Codex")
                app.send("Original assignment [fake:bookwait]")
                app.wait(gate.with_suffix(".ready").exists, "waiting command")
                app.send("Also check the note")
                visible(app, "waiting  Codex")
                app.keys("M-s")
                app.wait(lambda: any(c["argv"][:1] == ["app-server:turn/steer"] for c in box.calls()),
                         "steering delivered")
                gate.touch()
                app.wait(lambda: box.db.execute("SELECT 1 FROM turn_events WHERE kind='user' "
                         "AND json_extract(payload,'$.mid')").fetchone(), "read mid-reply")
                screen = visible(app, "not reviewed · ctrl+r asks Claude Code")
                app.keys("C-r")
                visible(app, "reviewed by Claude Code")
                packet = box.turn_calls()[-1]["argv"][-1]
                self.assertIn("Also check the note", packet)
                self.assertIn("sleep 30 · stopped", packet)
                capture("steered", screen)

    def test_stale_key(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox(FAKE_REVIEW_FIRST=REVISION) as box:
                with window(box, "first", plain=plain) as first, window(box, "second", plain=plain) as second:
                    second.send("Change the generated note [fake:book]")
                    before = visible(second, "not reviewed")
                    reopen(first, box, plain=plain)
                    if plain:
                        visible(first, "resumed Claude Code")
                        first.send("/review")
                    else:
                        visible(first, "not reviewed")
                        first.keys("C-r")
                    visible(first, "reviewed by Codex: needs revision")
                    second.keys("C-r")
                    visible(second, "saved review changed")
                    changed = visible(second, "ctrl+r sends the reviewer")
                    self.assertEqual(len(box.turn_calls()), 2)
                    second.keys("C-r")
                    after = visible(second, "revision ready")
                    self.assertIn("Revise your reply", box.turn_calls()[-1]["argv"][-1])
                    capture("stale-plain" if plain else "stale", before, changed, after)

    def test_done_while_reviewing(self):
        with Sandbox(FAKE_REVIEW_FIRST=REVISION, FAKE_REVIEW_COMMAND="sleep 4") as box, window(box, "main") as app:
            app.send("Check the generated note [fake:book]")
            visible(app, "not reviewed")
            app.keys("C-r")
            app.wait(lambda: len(box.turn_calls()) == 2, "review started")
            app.send("/review done")
            busy = visible(app, "reviewer is still working")
            visible(app, "reviewed by Codex: needs revision")
            app.send("/review done")
            closed = visible(app, "closed by the owner")
            capture("close", busy, closed)

    def test_job_refuses_review(self):
        plan = [{"task": "check the note", "agent": "codex", "after": [], "check": "true"}]
        with Sandbox(FAKE_PLAN=json.dumps(plan)) as box, window(box, "main") as app:
            app.send("Earlier ordinary work [fake:book]")
            visible(app, "not reviewed")
            app.send("/tasks Check the generated note")
            visible(app, "creates the job")
            app.keys("Enter")
            visible(app, "accept or reject")
            before = len(box.turn_calls())
            app.send("/review")
            capture("job", visible(app, "/review is for chat replies."))
            self.assertEqual(len(box.turn_calls()), before)
            # Older jobs have the saved plan but no conversation id in the creation event.
            with box.db:
                box.db.execute("UPDATE job_events SET payload=json_remove(payload,'$.conversation') "
                               "WHERE kind='job.created'")
            session = box.db.execute("SELECT native_id FROM turns ORDER BY id LIMIT 1").fetchone()[0]
            self.assertIn("/review is for chat replies.", line_mode(box, "/resume " + session, "/review"))
            unrelated = plain_source(box, "Read another note [fake:bookquiet]")
            self.assertIn("reviewed by Claude Code", line_mode(box, "/resume " + unrelated.session, "/review"))

    def test_plain_resume_verdict(self):
        with Sandbox(FAKE_REVIEW_FIRST=REVISION) as box:
            writer = plain_source(box, "Check the generated note [fake:book]")
            line_mode(box, "/resume " + writer.session, "/review")
            with window(box, "restart", plain=True) as app:
                reopen(app, box, plain=True)
                screen = visible(app, "ctrl+r sends the reviewer")
                self.assertIn("1 review open", screen)
                self.assertIn("reviewed by Claude Code: needs revision", screen)
                capture("resume-plain", screen)

    def test_successful_output_in_packet(self):
        with Sandbox() as box:
            for n in range(6):
                (box.workspace / f"output{n}").write_text("discarded-start" + "." * 400
                    + f" END-{n}\nAPI_KEY=generated_result_secret\n")
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([[f"cat output{i}", str(box.workspace)] for i in range(6)])
            with window(box, "main", plain=True) as app:
                app.send("/codex")
                app.send("Check the saved output [fake:bookliteral]")
                visible(app, "6 commands")
                app.send("/review show")
                screen = visible(app, "cut here: saved output omitted")
                app.send("/review")
                visible(app, "reviewed by Claude Code")
                packet = box.turn_calls()[-1]["argv"][-1]
                seen = packet.split("Commands xframe saw (run by the first agent)\n")[1].split("\n\nThe first agent")[0]
                blocks = re.split(r"(?m)^\d+\. ", seen)[1:]
                excerpts = [block.split("Saved output:\n")[1].rstrip("\n") for block in blocks if "Saved output:\n" in block]
                self.assertTrue(excerpts)
                self.assertIn("END-0", excerpts[0])
                self.assertIn("[redacted:", excerpts[0])
                self.assertNotIn("generated_result_secret", seen)
                self.assertNotIn("discarded-start", seen)
                self.assertIn("cut here:", excerpts[0])
                self.assertTrue(all(len(x) <= 300 for x in excerpts))
                self.assertLessEqual(sum(map(len, excerpts)), 1200)
                self.assertIn("cut here: saved output omitted", blocks[-1])
                capture("packet", screen)
