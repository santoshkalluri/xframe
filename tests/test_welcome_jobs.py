"""The start screen: the jobs part is ONE line ("0 working · 0 needs you · 5 done · 2 old cards
alt+t: all jobs"), and the subtitle under the big logo is the logo's rainbow, bold. Stand-ins only."""

import json
import os
import sqlite3
import unittest
from unittest import mock

from helpers import Sandbox

from controller.store import Store
from test_step16 import run
from ui.app import jobs_here
from ui.items import SUBTITLE, rainbow_subtitle
from ui.theme import ACCENT, DIM, WARN, Glyphs

FOLDER = "/w"


def job(state="active", needs=False, running=False):
    return {"state": state, "description": "a job", "total": 1, "accepted": 0, "needs": needs,
            "running": running}


def welcome(jobs, cards=0, width=146):
    """The welcome's body (and its jobs line alone) for these facts, drawn by the real app."""
    with Sandbox() as box:
        async def scenario(pilot, app):
            w = app.welcome
            w.facts = {**w.facts, "jobs": jobs, "tasks": (cards, 0, 0), "chats": 3}
            return w.body(width), (w.jobs_line(jobs, cards, width - 13) if jobs or cards else None)
        return run(box, scenario, size=(146, 40))


def span_style(text, words):
    start = text.plain.index(words)
    from rich.style import Style
    return next((s.style for s in text.spans if s.start <= start and s.end >= start + len(words)),
                Style())                                     # no span: the plain style (DIM may be that)


class JobsLine(unittest.TestCase):
    def test_nothing_open_and_nothing_done_is_zero_zero(self):
        body, line = welcome([job("done")], cards=0)
        self.assertIn("jobs       0 working · 0 needs you · 1 done · 0 old cards   alt+t: all jobs", body.plain)
        self.assertEqual(span_style(line, "0 working"), DIM)
        self.assertEqual(span_style(line, "0 needs you"), DIM)

    def test_a_working_job_and_one_that_needs_him(self):
        body, line = welcome([job(running=True), job(needs=True), job("done"), job("done")], cards=2)
        self.assertIn("jobs       1 working · 1 needs you · 2 done · 2 old cards   alt+t: all jobs", body.plain)
        self.assertEqual(span_style(line, "1 working"), ACCENT)
        self.assertEqual(span_style(line, "1 needs you"), WARN)
        self.assertEqual(body.plain.count("a job"), 0)                # no row per job any more

    def test_one_old_card_is_singular(self):
        body, _ = welcome([], cards=1)
        self.assertIn("0 working · 0 needs you · 0 done · 1 old card   alt+t: all jobs", body.plain)

    def test_nothing_at_all_no_line_and_here_has_only_chats(self):
        body, line = welcome([], cards=0)
        self.assertIsNone(line)
        self.assertNotIn("jobs ", body.plain)
        here = next(row for row in body.plain.splitlines() if row.strip().startswith("here"))
        self.assertTrue(here.rstrip().endswith("· 3 chats"), here)
        self.assertNotIn("open job", body.plain)

    def test_a_narrow_window_cuts_it_from_the_right(self):
        body, line = welcome([job(needs=True), job("done")], cards=2, width=40)
        row = next(r for r in body.plain.splitlines() if r.strip().startswith("jobs"))
        self.assertLessEqual(len(row), 40)
        self.assertNotIn("alt+t", row)                                # it goes first
        self.assertIn("1 needs you", row)
        self.assertTrue(row.endswith("…"), row)
        self.assertEqual(sum(r.strip().startswith(("jobs", "0 working", "1 needs")) for r in body.plain.splitlines()),
                         1)                                            # never wraps


class NeedsYouRule(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.store = Store(self.db)

    def make(self, states, team=False, advice=None, tries=1):
        task = {"description": "t", "agent": "codex"}
        job_id = self.store.create_job("j", FOLDER, [task] * len(states),
                                       team={"supervisor": ["codex", ""], "workers": "all"} if team else None)
        self.db.execute("UPDATE jobs SET state='active' WHERE id=?", (job_id,))
        for (task_id,), state in zip(self.db.execute("SELECT id FROM job_tasks WHERE job_id=? ORDER BY id",
                                                     (job_id,)).fetchall(), states):
            self.db.execute("UPDATE job_tasks SET state=?, max_tries=? WHERE id=?", (state, tries, task_id))
            if state == "awaiting_review":
                self.db.execute("INSERT INTO attempts(task_id, number, workspace, agent, turn_id, started, outcome, "
                                "advice) VALUES (?, 1, ?, 'codex', 1, 0, 'ended', ?)",
                                (task_id, FOLDER, json.dumps(advice) if advice is not None else None))
        return job_id

    def needs(self):
        return [j["needs"] for j in jobs_here(self.db, FOLDER)][::-1]    # oldest first

    def test_the_rule(self):
        self.make(["running"])                                          # working
        self.make(["completed", "pending"])                              # working (the next one starts)
        self.make(["awaiting_review"])                                   # a normal job: his review
        self.make(["failed"])                                            # start it again or close
        self.make(["interrupted"])
        self.make(["awaiting_review"], team=True)                        # the supervisor still looks: working
        self.make(["awaiting_review"], team=True, advice={"asking": True})
        self.make(["awaiting_review"], team=True, advice={"none": "its answer was not in the asked form"})
        self.make(["awaiting_review"], team=True, advice={"verdict": "reject", "note": "x"}, tries=1)   # used up
        self.make(["awaiting_review"], team=True, advice={"verdict": "reject", "note": "x"}, tries=3)  # goes back
        self.make(["completed", "completed"], team=True)                 # its end message waits for him
        self.make(["completed", "completed"])                            # a normal job like this is done already
        self.assertEqual(self.needs(), [False, False, True, True, True, False, False, True, True, False, True,
                                        False])

    def test_done_and_cancelled_jobs_are_never_open(self):
        done = self.make(["completed"])
        self.db.execute("UPDATE jobs SET state='done' WHERE id=?", (done,))
        gone = self.make(["failed"])
        self.db.execute("UPDATE jobs SET state='cancelled' WHERE id=?", (gone,))
        self.assertEqual([(j["state"], j["needs"]) for j in jobs_here(self.db, FOLDER)], [("done", False)])


class Subtitle(unittest.TestCase):
    def test_the_logo_rainbow_bold_in_logo_mode_plain_without_colour(self):
        fancy = Glyphs(True)
        reported = {"fg": "#d0d0d0", "bg": "#1e1e1e"}                 # the terminal told its colours
        with mock.patch("ui.opening.mode", return_value="logo"), mock.patch.dict(os.environ), \
                mock.patch("ui.theme.KNOWN", True), mock.patch.dict("ui.theme.REPORTED", reported):
            os.environ.pop("NO_COLOR", None)
            coloured = rainbow_subtitle(fancy)
            os.environ["NO_COLOR"] = "1"
            plain = rainbow_subtitle(fancy)
        with mock.patch("ui.opening.mode", return_value="logo"), mock.patch("ui.theme.KNOWN", False):
            unreported = rainbow_subtitle(fancy)                        # no colour it could keep readable
        with mock.patch("ui.opening.mode", return_value="mark"):
            no_logo = rainbow_subtitle(fancy)
        self.assertEqual(coloured.plain, SUBTITLE)
        colours = {str(s.style.color) for s in coloured.spans}
        self.assertGreater(len(colours), 3)
        self.assertTrue(all(s.style.bold for s in coloured.spans))
        for text in (plain, unreported, no_logo, rainbow_subtitle(Glyphs(False))):
            self.assertEqual(text.plain, SUBTITLE)
            self.assertFalse([s for s in text.spans if getattr(s.style, "color", None)])


if __name__ == "__main__":
    unittest.main()
