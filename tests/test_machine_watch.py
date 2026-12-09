"""The machine watch: a fall of free disk space and low memory are said once, with who is using them."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import machine_watch as watch  # noqa: E402
from machine_watch import Process  # noqa: E402

GB = 10 ** 9
DAY = time.mktime((2026, 12, 8, 9, 0, 0, 0, 0, -1))      # a Tuesday morning


class Machine(watch.Probe):
    """A machine a test sets by hand."""

    def __init__(self):
        super().__init__()
        self.free, self.size = 410 * GB, 1900 * GB
        self.mem = {"total": 64 * GB, "available": 40 * GB, "swap_total": 32 * GB, "swap_free": 20 * GB}
        self.running = []                # Process rows
        self.held = {}

    def disk(self, folder):
        return ("/", self.size, self.free) if self.free is not None else None

    def memory(self):
        return self.mem

    def processes(self):
        return [Process(p.pid, p.parent, p.start, p.name, p.wrote, p.label) for p in self.running]

    def holding(self, processes):
        return dict(self.held)


class Watch(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = self.folder / "state/machine.json"
        self.machine = Machine()
        self.at = DAY

    def window(self):
        return watch.Monitor(str(self.folder), self.file, probe=self.machine, now=lambda: self.at)

    def after(self, minutes, window, free=None):
        self.at += minutes * 60
        if free is not None:
            self.machine.free = free * GB
        return [alert.text for alert in window.tick()]

    def test_a_fall_is_said_once_per_step_with_who_wrote(self):
        window = self.window()
        worker = Process(10, 1, 5, "codex", 2 * GB, "build-docs-01 (Codex)")
        other = Process(11, 1, 6, "python", 9 * GB, "python")
        self.machine.running = [worker, other]
        self.assertEqual(self.after(0, window), [])
        self.assertEqual(self.after(10, window, 395), [])            # 15 GB of 410: under a tenth
        worker.wrote += 40 * GB
        other.wrote += 300 * 10 ** 6
        said = self.after(10, window, 365)
        self.assertEqual(said, ["disk: 45 GB gone since 09:00 · 365 GB free · wrote most since 09:00: build-docs-01 (Codex) 40 GB"])
        self.assertEqual(self.after(1, window, 364), [])             # the same fall is not said again
        self.assertEqual(self.after(1, window, 340), [])             # 25 GB of 365: under a tenth
        worker.wrote += 30 * GB
        said = self.after(30, window, 325)
        self.assertEqual(said, ["disk: 40 GB gone since 09:20 · 325 GB free · wrote most since 09:20: build-docs-01 (Codex) 30 GB"])

    def test_space_that_came_back_raises_the_level_the_next_fall_is_counted_from(self):
        window = self.window()
        self.after(0, window)
        self.assertEqual(len(self.after(10, window, 360)), 1)
        self.assertEqual(self.after(10, window, 400), [])            # a clean-up: silent
        said = self.after(10, window, 355)
        self.assertEqual(said, ["disk: 45 GB gone since 09:20 · 355 GB free"])

    def test_a_fall_while_no_window_was_open_is_said_at_the_next_start(self):
        first = self.window()
        self.after(0, first)
        self.at += 14 * 3600                                          # xframe closed; the workers went on
        self.machine.free = 135 * GB
        said = [alert.text for alert in self.window().tick()]
        self.assertEqual(said, ["disk: 275 GB gone since 09:00 · 135 GB free"])
        self.at += 20 * 3600
        self.machine.free = 100 * GB
        said = [alert.text for alert in self.window().tick()]
        self.assertEqual(said, ["disk: 35 GB gone since yesterday 23:00 · 100 GB free"])

    def test_every_open_window_shows_a_fall_once_and_a_later_window_does_not_repeat_it(self):
        one, two = self.window(), self.window()
        self.after(0, one)
        self.assertEqual([a.text for a in two.tick()], [])
        self.at += 600
        self.machine.free = 350 * GB
        mine = one.tick()
        theirs = two.tick()
        self.assertEqual([a.text for a in mine], [a.text for a in theirs])
        self.assertEqual((len(mine), mine[0].mine, theirs[0].mine), (1, True, False))
        self.at += 60
        self.assertEqual(one.tick() + two.tick() + self.window().tick(), [])

    def test_almost_full_is_said_at_each_floor_and_again_after_it_recovered(self):
        self.machine.free = 30 * GB
        window = self.window()
        self.after(0, window)
        said = self.after(2, window, 19)
        self.assertEqual(said[-1], "disk almost full: 19 GB free")
        self.assertTrue(all("almost full" not in row for row in self.after(2, window, 12)))
        self.assertEqual(self.after(2, window, 9)[-1], "disk almost full: 9.0 GB free")
        self.assertEqual(self.after(2, window, 1)[-1], "disk almost full: 1.0 GB free")
        self.after(2, window, 40)
        self.assertEqual(self.after(2, window, 18)[-1], "disk almost full: 18 GB free")
        fresh = [alert for alert in self.window().tick()]            # a window opened on a nearly full disk says so
        self.assertEqual([(a.text, a.critical) for a in fresh], [("disk almost full: 18 GB free", True)])

    def test_a_small_disk_has_only_the_floors_below_half_its_size(self):
        self.machine.size, self.machine.free = 30 * GB, 16 * GB
        window = self.window()
        self.assertEqual(self.after(0, window), [])
        self.assertEqual(self.after(2, window, 12), [])
        self.assertEqual(self.after(2, window, 9), ["disk almost full: 9.0 GB free"])

    def test_memory_low_then_almost_gone_then_quiet_until_it_recovered(self):
        window = self.window()
        self.machine.held = {"build-docs-01 (Codex)": 11 * GB, "chrome": 9 * GB, "bash": 10 ** 6}
        self.assertEqual(self.after(0, window), [])
        self.machine.mem["available"] = 6 * GB
        self.assertEqual(self.after(0.2, window), [
            "memory low: 6.0 GB of 64 GB left · swap 20 GB of 32 GB left · most: build-docs-01 (Codex) 11 GB · chrome 9.0 GB"])
        self.assertEqual(self.after(0.2, window), [])
        self.machine.mem["available"] = 3 * GB
        said = window.tick()
        self.assertEqual((said[0].critical, said[0].text.split(":")[0]), (True, "memory almost gone"))
        self.machine.mem["available"] = 8 * GB                        # better, but not fine yet
        self.assertEqual(window.tick(), [])
        self.machine.mem["available"] = 5 * GB
        self.assertEqual(window.tick(), [])
        self.machine.mem["available"] = 20 * GB
        self.assertEqual(window.tick(), [])
        self.machine.mem["available"] = 5 * GB
        self.assertEqual(len(window.tick()), 1)

    def test_a_count_that_moved_to_the_parent_of_an_ended_program_is_not_counted_twice(self):
        window = self.window()
        agent = Process(10, 1, 5, "codex", 1 * GB, "Codex in ~/work")
        shell = Process(20, 10, 6, "bash", 0, "Codex in ~/work")
        build = Process(30, 20, 7, "cc", 0, "Codex in ~/work")
        manager = Process(2, 1, 1, "systemd", 0, "systemd")
        self.machine.running = [manager, agent, shell, build]
        self.after(0, window)
        build.wrote = 50 * GB
        self.after(1, window)
        self.assertEqual(window.wrote, {"Codex in ~/work": 50 * GB})
        self.machine.running = [manager, agent]                      # the build and its shell ended: the agent collected both
        agent.wrote += 52 * GB                                        # 50 counted before, 2 written at the very end
        manager.wrote += 80 * GB                                      # counts of programs that ended elsewhere
        self.after(1, window)
        self.assertEqual(window.wrote, {"Codex in ~/work": 52 * GB})
        late = Process(40, 10, 9, "tar", 3 * GB, "Codex in ~/work")   # started and wrote within the last minute
        self.machine.running = [manager, agent, late]
        self.after(1, window)
        self.assertEqual(window.wrote, {"Codex in ~/work": 55 * GB})

    def test_no_reading_no_words_and_a_broken_file_is_started_again(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text("{half a file")
        window = self.window()
        self.machine.free, self.machine.mem = None, None
        self.assertEqual(self.after(0, window), [])
        self.machine.free = 400 * GB
        self.assertEqual(self.after(2, window), [])
        self.assertEqual(len(json.loads(self.file.read_text())["disks"]["/"]["samples"]), 1)
        self.assertIn("disk      400 GB free of 1.9 TB", window.report())

    def test_readings_are_kept_for_a_day_and_one_per_five_minutes(self):
        window = self.window()
        for _ in range(30):
            self.after(1, window)
        samples = json.loads(self.file.read_text())["disks"]["/"]["samples"]
        self.assertEqual(len(samples), 6)
        self.after(27 * 60, window)
        self.assertEqual(len(json.loads(self.file.read_text())["disks"]["/"]["samples"]), 1)

    def test_report(self):
        window = self.window()
        self.machine.running = [Process(10, 1, 5, "codex", 2 * GB, "demo-P4 (Codex)")]
        self.machine.held = {"demo-P4 (Codex)": 3 * GB, "java": 5600 * 10 ** 6}
        self.after(0, window)
        self.machine.running[0].wrote += 7 * GB
        self.at += 3600
        self.machine.free = 398 * GB
        self.assertEqual(window.report().splitlines(), [
            "Machine",
            "  disk      398 GB free of 1.9 TB · 12 GB gone since 09:00",
            "  memory    40 GB of 64 GB left · swap 20 GB of 32 GB left",
            "  holding memory now     java 5.6 GB · demo-P4 (Codex) 3.0 GB",
            "  wrote to disk since 09:00   demo-P4 (Codex) 7.0 GB",
        ])


class RealMachine(unittest.TestCase):
    def test_this_machine_can_be_read(self):
        probe = watch.Probe()
        mount, size, free = probe.disk(str(Path.home()))
        self.assertTrue(Path(mount).is_dir() and size > free > 0)
        memory = probe.memory()
        self.assertTrue(memory["total"] > memory["available"] > 0)
        mine = [p for p in probe.processes() if p.pid == probe.me]
        self.assertEqual(len(mine), 1)
        self.assertIn(mine[0].label, probe.holding(mine))

    def test_a_finished_child_is_counted_on_its_parent_by_the_kernel(self):
        # The rule count_writes relies on, asked of the real kernel.
        import subprocess
        code = ("import os,subprocess,sys;t=sys.argv[1];"
                "subprocess.run(['dd','if=/dev/zero','of='+t,'bs=1M','count=8','conv=fsync'],stderr=subprocess.DEVNULL);"
                "d=dict(l.split(': ') for l in open('/proc/self/io').read().splitlines());print(d['write_bytes'])")
        with tempfile.TemporaryDirectory(dir=Path.home()) as folder:
            out = subprocess.run([sys.executable, "-c", code, folder + "/probe.bin"], capture_output=True, text=True, timeout=60)
        self.assertGreaterEqual(int(out.stdout.strip()), 8 * 2 ** 20)

    def test_names(self):
        self.assertEqual(watch.short_folder(str(Path.home() / "a/b")), "~/a/b")
        self.assertEqual(watch.short_folder("/var/tmp/one/two/three/four"), "…/three/four")
        self.assertEqual(watch.names({"a": 3 * GB, "b": 30 * GB, "c": 5 * 10 ** 8}), "b 30 GB · a 3.0 GB")


class OnTheScreen(unittest.TestCase):
    """Real keys in a real terminal, with readings from a file."""

    def machine(self, box, free, available):
        state = box.dir / "state"
        state.mkdir(exist_ok=True)
        (state / "machine.json").write_text(json.dumps(
            {"disks": {"/": {"samples": [[time.time() - 7200, 410 * GB]]}}}))
        Path(os.environ["XFRAME_MACHINE_READINGS"]).write_text(json.dumps({
            "disk": ["/", 1900 * GB, free * GB],
            "memory": {"total": 64 * GB, "available": available * GB, "swap_total": 32 * GB, "swap_free": 9 * GB},
            "processes": [["build-docs-01 (Codex)", 4 * GB, 11 * GB], ["chrome", 0, 9 * GB]]}))

    def test_full_screen_and_plain_mode_say_a_fall_and_low_memory(self):
        from helpers import Sandbox
        from test_revfix import visible, window
        with tempfile.TemporaryDirectory() as folder:
            readings = Path(folder) / "readings.json"
            with Sandbox(XFRAME_MACHINE_READINGS=str(readings)) as box:
                self.machine(box, 135, 5)
                with window(box, "main") as app:
                    screen = visible(app, "! disk: 275 GB gone since")     # the second of the two rows
                    self.assertIn("memory low: 5.0 GB of 64 GB left", screen)
                    self.assertIn("135 GB free", screen)
                    self.assertIn("most: build-docs-01 (Codex) 11 GB · chrome 9.0 GB", screen)
                    app.send("/machine")
                    screen = visible(app, "holding memory now")
                    self.assertIn("disk      135 GB free of 1.9 TB · 275 GB gone since", screen)
                    app.send("Hello [fake:bookquiet]")                # the chat still works under the rows
                    visible(app, "Finished the generated")
                with window(box, "second") as app:                    # a later window does not repeat the fall
                    visible(app, "memory low")
                    app.send("/machine")
                    self.assertNotIn("! disk:", visible(app, "holding memory now"))
            with Sandbox(XFRAME_MACHINE_READINGS=str(readings)) as box:
                self.machine(box, 9, 40)
                with window(box, "plain", plain=True) as app:
                    screen = visible(app, "! disk almost full: 9.0 GB free")   # printed after the fall row
                    self.assertIn("! disk: 401 GB gone since", screen)
                    app.send("/machine")
                    visible(app, "memory    40 GB of 64 GB left")

    def test_switched_off_readings_mean_no_watch(self):
        from helpers import Sandbox
        with Sandbox():
            self.assertIsNone(watch.monitor("/"))


if __name__ == "__main__":
    unittest.main()
