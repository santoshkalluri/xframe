"""The owner's clean-up decisions, parts 2 and 3, and the end of a team job: a container or VM a
try left running is listed on the card and stopped only on his yes; the view says how much disk
the try used and its biggest new files; a done job says its tokens; a done team job closes its
supervisor's entry. Stand-in agents and stand-in docker/podman/virsh/VBoxManage only."""

import json
import os
import sqlite3
import unittest

from helpers import FAKES, Sandbox

from controller.store import Store
from test_app import plain_screen, until
from test_step16 import run
from test_team import card, start_team, team_box

TOOLS = ("docker", "podman", "virsh", "VBoxManage")


def machine_box(script, running=None, **env):
    box = Sandbox(FAKE_DELAY="0.005", FAKE_JOB_SCRIPT=json.dumps(script), XFRAME_NO_MACHINES="", **env)
    return box, running or {}


def with_tools(box, running):
    """The stand-in tools first on PATH (the real ones are never reached), and what runs already."""
    for tool in TOOLS:
        (box.bin / tool).symlink_to(FAKES / tool)
    state = box.dir / "machines.json"
    state.write_text(json.dumps(running))
    os.environ["FAKE_MACHINES"] = str(state)
    return state


async def one_task(pilot, app, box, description="first"):
    store = Store(sqlite3.connect(box.db_path))
    job = store.create_job("tidy", box.workspace, [{"description": description, "agent": "codex"}])
    store.approve_job(job, by="you")
    await app.job_next(job)
    from test_phase2_screen import card as opened
    await opened(pilot, app, "review", 1, timeout=30)
    await pilot.pause(0.4)
    return store


class LeftRunning(unittest.TestCase):
    def test_a_new_container_is_listed_and_stopped_only_on_yes_never_one_from_before(self):
        box, running = machine_box({"first": {"machine": [["docker", "c9", "web"], ["docker", "c8", "cache"]]}},
                                   running={"docker": [["c1", "db"]]}, FAKE_MACHINE_FAIL="podman")
        with box:
            state = with_tools(box, running)

            async def scenario(pilot, app):
                await one_task(pilot, app, box)
                screen = plain_screen(app)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                stopped_before_yes = json.loads(state.read_text())
                index = rows.index("stop the docker container web")        # the second of the two
                for _ in range(index):
                    await pilot.press("down")
                await pilot.press("enter")
                await until(pilot, lambda: "Stopped the docker container web." in plain_screen(app), timeout=20)
                await pilot.pause(0.3)
                return screen, rows, stopped_before_yes, plain_screen(app), [c.cells[0][0] for c in app.chooser.matches]
            screen, rows, before_yes, after, rows_after = run(box, scenario, size=(146, 50))
            self.assertIn("2 containers left running", screen)          # named on the task's line (a red fact)
            self.assertIn("stop the docker container web", rows)
            self.assertIn("keep them running", rows)
            self.assertFalse(any("db" in r for r in rows))
            self.assertEqual(before_yes["docker"], [["c1", "db"], ["c9", "web"], ["c8", "cache"]])   # none stopped
            self.assertEqual(json.loads(state.read_text())["docker"], [["c1", "db"], ["c8", "cache"]])  # only web
            self.assertNotIn("stop the docker container web", rows_after)
            self.assertIn("stop the docker container cache", rows_after)             # still his to decide
            stops = [c["argv"] for c in box.calls() if c.get("agent") == "machine" and c["argv"][1] != "ps"
                     and c["argv"][1] != "list"]
            self.assertEqual(stops, [["docker", "stop", "c9"]])
            looked = {c["argv"][0] for c in box.calls() if c.get("agent") == "machine"}
            self.assertEqual(looked, set(TOOLS))                     # podman errored: skipped silently
            self.assertNotIn("podman", after)
            self.assertNotIn("ghost", after)                         # a failed tool's output never counts

    def test_keep_leaves_it_running_and_is_not_asked_again(self):
        box, running = machine_box({"first": {"machine": ["VBoxManage", "u-7", "lab vm"]}})
        with box:
            state = with_tools(box, running)

            async def scenario(pilot, app):
                await one_task(pilot, app, box)
                rows = [c.cells[0][0] for c in app.chooser.matches]
                for _ in range(rows.index("keep it running")):
                    await pilot.press("down")
                await pilot.press("enter")
                await pilot.pause(0.5)
                return plain_screen(app), [c.cells[0][0] for c in app.chooser.matches]
            screen, rows_after = run(box, scenario, size=(146, 50))
            self.assertIn("It keeps running.", screen)
            self.assertFalse(any(r.startswith(("stop the", "keep it")) for r in rows_after))
            self.assertEqual(json.loads(state.read_text())["VBoxManage"], [["u-7", "lab vm"]])

    def test_nothing_is_looked_at_when_switched_off_and_no_tool_means_no_row(self):
        with Sandbox(FAKE_DELAY="0.005") as box:                     # XFRAME_NO_MACHINES=1 (the default in tests)
            async def scenario(pilot, app):
                await one_task(pilot, app, box)
                return plain_screen(app)
            self.assertNotIn("left running", run(box, scenario, size=(146, 50)))
            self.assertFalse([c for c in box.calls() if c.get("agent") == "machine"])


class DiskOfATry(unittest.TestCase):
    def test_the_view_says_the_disk_used_and_the_biggest_new_files(self):
        script = {"first": {"write": ["big.bin", "small.txt", "deep/mid.dat"],
                            "bytes": {"big.bin": 2_500_000, "deep/mid.dat": 40_000}}}
        with Sandbox(FAKE_DELAY="0.005", FAKE_JOB_SCRIPT=json.dumps(script)) as box:
            async def scenario(pilot, app):
                await one_task(pilot, app, box)
                await pilot.press("v")
                await pilot.pause(0.6)
                return plain_screen(app)
            view = run(box, scenario, size=(146, 110))
            self.assertRegex(view, r"disk \(free space on this folder's disk before and after the try")
            self.assertRegex(view, r"about [\d.]+ (bytes|KB|MB|GB) (used|freed)\s+\([\d.]+ \w+ free before")
            self.assertRegex(view, r"biggest new files in the job folder:\s*\n\s+2\.5 MB  big\.bin\s*\n\s+40\.0 KB  "
                                   r"deep/mid\.dat\s*\n\s+\d+ bytes  small\.txt")
            self.assertNotIn("note.txt", view.split("biggest new files")[1].split("xframe never deletes")[0])
            self.assertIn("xframe never deletes a file.", view)
            self.assertTrue((box.workspace / "big.bin").exists())


class EndOfAJob(unittest.TestCase):
    def test_tokens_of_tries_and_advice_are_added_up_unknown_said_never_guessed(self):
        with Sandbox() as box:
            store = Store(box.db)
            job = store.create_job("j", box.workspace, [{"description": f"t{n}", "agent": "codex"} for n in range(3)])
            store.approve_job(job, by="you")
            tokens = [1200, None, 3000]
            for n, task in enumerate(store.tasks(job)):
                store.db.execute("UPDATE job_tasks SET state='ready' WHERE id=?", (task["id"],))
                store.db.commit()
                attempt = store.start_try(task["id"])
                store.end_try(attempt, "ended", tokens=tokens[n], turn_id=None if n == 1 else None)
            store.db.execute("UPDATE attempts SET turn_id=1 WHERE tokens IS NULL")      # it reached its agent
            store.db.execute("UPDATE attempts SET advice=? WHERE id=1", (json.dumps({"verdict": "accept",
                                                                                    "tokens": 500}),))
            store.db.execute("UPDATE attempts SET advice=? WHERE id=3", (json.dumps({"none": "busy"}),))
            store.db.commit()
            self.assertEqual(store.job_tokens(job), (4700, 1))

    def test_a_done_team_job_says_its_tokens_and_keeps_his_own_supervisor_entry(self):
        script = {"build the login form": {"write": "form.html", "report": "yes,yes,yes"},
                  "polish the form": {"report": "yes,yes,yes"}}
        with team_box(script) as box:
            async def scenario(pilot, app):
                await start_team(pilot, app)
                await pilot.press("enter")
                await card(pilot, app, 1)
                await pilot.press("a")
                await card(pilot, app, 2)
                supervisor_open_midway = "codex" in app.panes
                await until(pilot, lambda: not app.panes["codex"].replying, timeout=30)   # its advice turn ended
                await pilot.press("a")
                await until(pilot, lambda: "2 tasks accepted" in " ".join(plain_screen(app).split())
                            and not app.panes["codex"].replying, timeout=30)          # the job's one message
                midway_end = "codex" in app.panes                                     # still open: it waits for him
                await pilot.press("alt+t")
                await pilot.pause(0.3)
                await pilot.press("a")                                                # he accepts the job
                await until(pilot, lambda: "job done" in plain_screen(app), timeout=20)
                await pilot.pause(0.6)
                store = Store(sqlite3.connect(box.db_path))
                return supervisor_open_midway and midway_end, "codex" in app.panes, plain_screen(app), store.job_tokens(1)
            midway, still_open, screen, (total, unknown) = run(box, scenario, size=(146, 50))
            self.assertTrue(midway)                                        # not while tasks are open, nor at its end
            self.assertTrue(still_open)                    # his Codex entry was there before the job: it stays
            self.assertGreater(total, 0)
            self.assertRegex(screen, rf"job done · accepted by you\.\s+{total // 1000}k tokens used by its "
                                     rf"tries and advice")
            self.assertNotIn("closed here", screen)        # (an entry xframe opened for the job: test_supervisor)


if __name__ == "__main__":
    unittest.main()
