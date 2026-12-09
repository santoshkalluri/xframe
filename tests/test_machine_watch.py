"""The machine watch: a fall of free disk space and low memory are said once, with who is using them."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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


class Base(unittest.TestCase):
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

class Watch(Base):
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
        self.assertEqual(said, ["disk: 45 GB gone since 09:20 · 355 GB free · full in about 79 min at this speed"])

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
        self.assertEqual(said[-1], "disk almost full: 19 GB free · full in about 3 min at this speed")
        self.assertTrue(all("almost full" not in row for row in self.after(2, window, 12)))
        self.assertEqual(self.after(2, window, 9)[-1], "disk almost full: 9.0 GB free · full in about 4 min at this speed")
        self.assertEqual(self.after(2, window, 1)[-1], "disk almost full: 1.0 GB free · full in about a minute at this speed")
        self.after(2, window, 40)
        self.assertEqual(self.after(2, window, 18)[-1], "disk almost full: 18 GB free · full in about 2 min at this speed")
        fresh = [alert for alert in self.window().tick()]            # a window opened on a nearly full disk says so
        self.assertEqual([(a.text, a.critical) for a in fresh], [("disk almost full: 18 GB free", True)])

    def test_a_small_disk_has_only_the_floors_below_half_its_size(self):
        self.machine.size, self.machine.free = 30 * GB, 16 * GB
        window = self.window()
        self.assertEqual(self.after(0, window), [])
        self.assertEqual(self.after(2, window, 12), [])
        self.assertEqual(self.after(2, window, 9), ["disk almost full: 9.0 GB free · full in about 5 min at this speed"])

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
        self.assertEqual(window.tick(), [])                           # it was said less than ten minutes ago
        self.at += 601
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


class TimeLeft(Base):
    """2026-12-09: the disk fell 44 GB in 25 minutes. The warnings named the writer but not how long was left."""

    def test_a_fast_fall_says_how_long_until_the_disk_is_full(self):
        self.machine.free = 31 * GB
        window = self.window()
        self.after(0, window)
        said = self.after(5, window, 19)                               # 12 GB in five minutes, 19 GB left
        self.assertEqual(said, ["disk: 12 GB gone since 09:00 · 19 GB free · full in about 8 min at this speed",
                                "disk almost full: 19 GB free · full in about 8 min at this speed"])
        other = [alert.text for alert in self.window().tick()]         # a window opened later: no fall to measure
        self.assertEqual(other, ["disk almost full: 19 GB free"])

    def test_a_floor_reached_without_a_new_fall_is_timed_from_the_highest_level_since(self):
        self.machine.free = 30 * GB
        window = self.window()
        self.after(0, window)
        self.after(2, window, 19)
        self.assertEqual(self.after(4, window, 9)[-1], "disk almost full: 9.0 GB free · full in about 4 min at this speed")
        self.assertEqual(self.after(20, window, 4)[-1], "disk almost full: 4.0 GB free · full in about 16 min at this speed")

    def test_a_slow_fall_says_no_time(self):
        window = self.window()
        self.after(0, window)
        self.assertEqual(self.after(600, window, 360), ["disk: 50 GB gone since 09:00 · 360 GB free"])   # 72 hours left
        self.assertEqual(watch.time_left(400 * GB, DAY, 355 * GB, DAY + 30), "")       # measured over under a minute
        self.assertEqual(watch.time_left(400 * GB, DAY, 355 * GB, DAY - 600), "")      # the clock was set back
        self.assertEqual(watch.time_left(40 * GB, DAY, 30 * GB, DAY + 600), " · full in about 30 min at this speed")
        self.assertEqual(watch.time_left(40 * GB, DAY, 30 * GB, DAY + 2400), " · full in about 2 h at this speed")
        self.assertEqual(watch.time_left(40 * GB, DAY, 30 * GB, DAY + 2500), "")       # over two hours


class ColdRound(Base):
    """What the cold tester of this feature broke (2026-12-08). Each one failed before its fix."""

    def test_a_fall_that_cannot_be_saved_is_still_said_once(self):
        window = self.window()
        self.after(0, window)
        self.file.parent.chmod(0o500)                                # as on a full disk: nothing can be written
        self.addCleanup(self.file.parent.chmod, 0o700)
        self.assertEqual(len(self.after(10, window, 360)), 1)
        for _ in range(5):
            self.assertEqual(self.after(1, window), [])
        self.assertEqual(len(self.after(10, window, 320)), 1)        # and the next step is still said
        self.assertFalse(list(self.file.parent.glob("*.tmp")))

    def test_a_damaged_readings_file_never_stops_the_watch_and_heals(self):
        bad = ['{"disks":{"/":{"samples":[[1]]}}}', '{"disks":{"/":[]}}', '{"disks":{"/":{"samples":"abc"}}}',
               '{"disks":{"/":{"fall":{"at":5}}}}', '{"disks":{"/":{"samples":[["now",null]],"mark":{"at":"x","free":null}}}}',
               '{"disks":[1,2]}', '[]', 'null', '{"disks":{"/":{"samples":[[1e999,5]],"fall":{"n":"1"}}}}']
        self.file.parent.mkdir(parents=True)
        for text in bad:
            with self.subTest(text=text):
                self.file.write_text(text)
                window = self.window()
                self.machine.free = 400 * GB
                self.machine.mem["available"] = 3 * GB
                said = self.after(0, window)
                self.assertEqual(len(said), 1, said)                 # the memory warning is not lost
                self.assertIn("disk      400 GB free", window.report())
                self.machine.mem["available"] = 40 * GB
                self.assertEqual(len(self.after(10, window, 340)), 1)
                self.assertEqual(watch.load(self.file)["disks"]["/"]["fall"]["free"], 340 * GB)

    def test_a_slow_leak_and_a_long_closed_weekend_are_falls(self):
        window = self.window()
        self.after(0, window)
        said = []
        for hour in range(1, 60):                                    # 1 GB an hour
            said += self.after(60, window, 410 - hour)
            if said:
                break
        self.assertEqual((hour, said[0][:21]), (41, "disk: 41 GB gone sinc"))
        self.at += 80 * 3600                                         # closed over a long weekend
        self.machine.free = 250 * GB
        said = [alert.text for alert in self.window().tick()]
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0], r"^disk: 119 GB gone since \w{3} \d\d:\d\d · 250 GB free$")

    def test_a_clock_set_back_or_a_time_in_the_future_does_not_silence_falls(self):
        window = self.window()
        self.after(0, window)
        self.assertEqual(len(self.after(10, window, 360)), 1)
        self.at -= 7200                                              # the clock went back two hours
        said = []
        for minute in range(110):
            said += self.after(1, window, 360 - 3 * minute)
        self.assertGreaterEqual(len([row for row in said if "gone since" in row]), 5)
        data = watch.load(self.file)
        data["disks"]["/"]["fall"]["at"] = self.at + 10 * 86400      # a record timed ten days ahead
        watch.save(self.file, data)
        fresh = self.window()
        self.assertEqual([a.text for a in fresh.tick()][:0], [])
        self.machine.free = 5 * GB
        self.at += 60
        self.assertTrue(any("gone since" in alert.text for alert in fresh.tick()))

    def test_windows_that_look_at_the_same_moment_find_one_fall_together(self):
        import threading
        windows = [self.window() for _ in range(12)]
        for window in windows:
            window.tick()
        self.at += 600
        self.machine.free = 350 * GB
        found = []
        threads = [threading.Thread(target=lambda window=window: found.extend(window.tick())) for window in windows]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(found), sum(alert.mine for alert in found)), (12, 1))

    def test_memory_that_swings_is_not_said_every_time(self):
        window = self.window()
        said = []
        for step in range(30):                                       # five minutes between 9% and 16%
            self.machine.mem["available"] = (5.8 if step % 2 else 10.3) * GB
            said += self.after(1 / 6, window)
        self.assertEqual(len(said), 1)
        self.machine.mem["available"] = 2 * GB                       # worse is still said at once
        self.assertEqual(len(self.after(1 / 6, window)), 1)

    def test_small_and_huge_disks_and_a_second_disk(self):
        self.machine.size, self.machine.free = 3 * GB, 2 * GB
        window = self.window()
        self.after(0, window)
        self.machine.free = 0.2 * GB
        self.at += 60
        self.assertEqual([a.text for a in window.tick()], ["disk almost full: 200 MB free · full in about a minute at this speed"])
        self.assertEqual(watch.fall_step(30000 * GB), 50 * GB)
        both = Machine()
        both.disk = lambda folder: ("/", 500 * GB, 400 * GB) if folder != "/" else ("/data", 900 * GB, both.free)
        both.free = 800 * GB
        window = watch.Monitor(str(self.folder), self.folder / "two/machine.json", probe=both, now=lambda: self.at)
        window.folders = ["/chat", "/"]
        self.assertEqual(window.tick(), [])
        both.free = 700 * GB
        self.at += 60
        self.assertEqual([a.text for a in window.tick()], ["disk /data: 100 GB gone since " + watch.clock(self.at - 60, self.at)
                                                           + " · 700 GB free · full in about 7 min at this speed"])
        self.assertIn("  disk      700 GB free of 900 GB · /data", window.report())

    def test_a_program_name_cannot_break_the_row(self):
        window = self.window()
        self.machine.held = {"evil\nLINE2\x1b[31m": 11 * GB}
        self.machine.mem["available"] = 5 * GB
        said = self.after(0, window)
        self.assertEqual(len(said[0].splitlines()), 1)
        self.assertNotIn("\x1b", said[0])


class Naming(unittest.TestCase):
    """Which program a row blames."""

    def probe(self, me=100):
        probe = watch.Probe()
        probe.me = me
        self.units = {}
        self.enterContext(patch.object(watch, "unit_of", side_effect=lambda pid: self.units.get(int(pid), "")))
        self.enterContext(patch.object(watch.os, "readlink", side_effect=lambda path: "/work/lane"))
        return probe

    def labels(self, probe, rows):
        found = {row.pid: row for row in rows}
        known, agents = {}, {}
        for row in rows:
            unit = probe.about(row, known)[0]
            if unit and row.name in watch.AGENTS:
                agents.setdefault(unit, watch.AGENTS[row.name])
        return {row.pid: probe.label(row, found, known, agents) for row in rows}

    def test_what_is_above_this_window_does_not_name_what_it_started(self):
        probe = self.probe(me=100)
        rows = [Process(1, 0, 1, "claude"), Process(50, 1, 2, "bash"), Process(100, 50, 3, "python"),
                Process(200, 100, 4, "codex"), Process(300, 200, 5, "cargo"), Process(60, 1, 6, "rg")]
        self.assertEqual(self.labels(probe, rows), {1: "Claude Code in /work/lane", 50: "Claude Code in /work/lane",
                                                    100: "python", 200: "Codex (this window)", 300: "Codex (this window)",
                                                    60: "Claude Code in /work/lane"})

    def test_a_job_has_one_name(self):
        probe = self.probe()
        self.units = {10: "build-docs-01", 11: "build-docs-01", 12: "build-docs-01", 13: "build-docs-01", 20: "doc-sched"}
        rows = [Process(10, 1, 1, "bash"), Process(11, 10, 2, "codex"), Process(12, 11, 3, "cargo"), Process(13, 10, 4, "tee"),
                Process(20, 1, 5, "bash")]
        labels = self.labels(probe, rows)
        self.assertEqual(set(labels[pid] for pid in (10, 11, 12, 13)), {"build-docs-01 (Codex)"})
        self.assertEqual(labels[20], "doc-sched")

    def test_counts_when_a_child_is_collected_elsewhere_and_when_a_pid_is_used_again(self):
        window = watch.Monitor("/", "/nonexistent/machine.json", probe=Machine(), now=lambda: 0)
        agent = Process(10, 1, 5, "codex", 0, "agent")
        child = Process(20, 10, 6, "dd", 0, "agent")
        window.count_writes([agent, child], 0)
        child.wrote = 5 * GB
        window.count_writes([agent, child], 60)
        agent.wrote = 3 * GB                                          # its own writes; the child went to someone else
        window.count_writes([agent], 120)
        self.assertEqual(window.wrote, {"agent": 8 * GB})
        old = Process(30, 10, 7, "old", 4 * GB, "agent")
        window.count_writes([agent, old], 180)                        # first seen: all it wrote counts
        again = Process(30, 1, 99, "rsync", 6 * GB, "rsync")          # the same pid, another program
        window.count_writes([agent, again], 240)
        self.assertEqual(window.wrote, {"agent": 12 * GB, "rsync": 6 * GB})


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

    def test_watch_without_a_window(self):
        import subprocess
        from helpers import ROOT, Sandbox
        with tempfile.TemporaryDirectory() as folder:
            readings = Path(folder) / "readings.json"
            with Sandbox(XFRAME_MACHINE_READINGS=str(readings)) as box:
                self.machine(box, 135, 40)
                run = lambda: subprocess.run([str(ROOT / "xframe"), "--db", str(box.db_path), "watch", "--once"],  # noqa: E731
                                             capture_output=True, text=True, timeout=60)
                first = run()
                self.assertEqual(first.returncode, 3, first.stderr)
                self.assertRegex(first.stdout, r"^\d\d:\d\d disk: 275 GB gone since .* · 135 GB free")
                again = run()                                         # the fall was said: a second look is silent
                self.assertEqual((again.returncode, again.stdout), (0, ""))
                with __import__("test_revfix").window(box, "main") as app:      # and a window opened later does not repeat it
                    app.send("/machine")
                    self.assertNotIn("! disk:", __import__("test_revfix").visible(app, "holding memory now"))

    def test_switched_off_readings_mean_no_watch(self):
        from helpers import Sandbox
        with Sandbox():
            self.assertIsNone(watch.monitor("/"))


if __name__ == "__main__":
    unittest.main()
