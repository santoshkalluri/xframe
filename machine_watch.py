"""Watch the machine: free disk space and free memory, and which program is using them.

The footer already shows the free space. Nobody reads a footer all day, so a fall went unseen
until the disk was nearly full. This module says it in words, once per step:

  disk: 41 GB gone since 20:10 · 132 GB free · wrote most since 20:55: build-docs-01 (Codex) 28 GB
  disk almost full: 9.4 GB free
  memory low: 4.1 GB of 62 GB left · most: build-docs-01 (Codex) 11 GB · chrome 9 GB

A program is named the way its owner started it: the systemd unit it runs in (a worker job), else
the agent it belongs to and that agent's folder, else its own name. Disk writes are the kernel's
count for the process and the children it has collected, so a shell an agent ran counts for the agent.

Free-space readings are kept for a day in one small file in xframe's state folder. Every window
reads the same file, so a fall that happened while no window was open is still seen at the next
start, and a warning one window made is shown once in each open window.

Linux only (it reads /proc). Elsewhere, or when a reading fails, nothing is said.
"""

import fcntl
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import private_files
from textsafe import one_line

AGENTS = {"claude": "Claude Code", "codex": "Codex"}

STEP_SHARE = 0.10            # a fall of a tenth of the space that was free ...
STEP_LEAST = 10e9            # ... and of at least 10 GB is said;
STEP_MOST = 50e9             # on a big disk every 50 GB
FLOORS = (20e9, 10e9, 5e9, 2e9)
KEEP_SECONDS = 26 * 3600
SAMPLE_SECONDS = 300
SCAN_SECONDS = 60            # processes and the shared readings file: once a minute
MEMORY_LOW = 0.10
MEMORY_CRITICAL = 0.05
MEMORY_FINE = 0.15           # above this a new memory warning can be given again ...
MEMORY_QUIET = 600           # ... but not the same one within ten minutes (memory that swings)
NAMED_FROM = 1e9             # a program is named from 1 GB
FULL_SOON = 2 * 3600         # a fall that fills the disk within two hours says how long is left
NAMES = 3


@dataclass(frozen=True)
class Alert:
    kind: str                # "disk" or "memory"
    critical: bool
    text: str
    mine: bool = True        # this window found it (it sends the desktop notice); False: another window did


@dataclass
class Process:
    pid: int
    parent: int
    start: int
    name: str
    wrote: int = 0
    label: str = ""


def amount(count):
    """As the footer writes it: whole GB from 10 GB, one decimal below, MB below 1 GB; TB from 1000 GB."""
    gb = count / 1e9
    if gb >= 1000:
        return f"{gb / 1000:.1f} TB"
    if gb >= 10:
        return f"{gb:.0f} GB"
    if gb >= 1:
        return f"{gb:.1f} GB"
    return f"{max(0, count) / 1e6:.0f} MB"


def clock(stamp, now):
    """'20:10' today, 'yesterday 20:10', else 'Mon 20:10'."""
    then, today = time.localtime(stamp), time.localtime(now)
    words = time.strftime("%H:%M", then)
    if (then.tm_year, then.tm_yday) == (today.tm_year, today.tm_yday):
        return words
    before = time.localtime(now - 86400)
    if (then.tm_year, then.tm_yday) == (before.tm_year, before.tm_yday):
        return "yesterday " + words
    if 0 <= now - stamp < 6 * 86400:
        return time.strftime("%a ", then) + words
    return time.strftime("%d %b ", then).lstrip("0") + words


def names(sums, least=NAMED_FROM, limit=NAMES):
    """'A 28 GB · B 2.1 GB': the biggest first, only those worth naming."""
    top = sorted(((size, label) for label, size in sums.items() if size >= least), reverse=True)[:limit]
    return " · ".join(f"{one_line(label, 48)} {amount(size)}" for size, label in top)


# -- reading the machine ---------------------------------------------------------------------

def short_folder(path):
    home = str(Path.home())
    if path == home or path.startswith(home + "/"):
        path = "~" + path[len(home):]
    parts = path.split("/")
    return path if len(parts) <= 4 else "…/" + "/".join(parts[-2:])


def unit_of(pid):
    """The systemd service the process runs in ('build-docs-01'), or '' (a terminal, the desktop)."""
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8", errors="replace") as handle:
            leaf = handle.read().strip().splitlines()[-1].rsplit("/", 1)[-1]
    except (OSError, IndexError):
        return ""
    return service_name(leaf)


def service_name(leaf):
    if not leaf.endswith(".service") or leaf.startswith(("user@", "gnome-terminal-server", "tmux", "dbus")):
        return ""
    return leaf[:-len(".service")]


class Probe:
    """Everything read from the machine, in one place (tests give their own)."""

    def __init__(self):
        self.known = {}          # (pid, start) -> (unit, folder) read once per process
        self.me = os.getpid()

    def disk(self, folder):
        """(mount point, size, free) of the disk that holds the folder, or None."""
        try:
            path = os.path.realpath(folder)
            device = os.stat(path).st_dev
            while path != "/" and os.stat(os.path.dirname(path)).st_dev == device:
                path = os.path.dirname(path)
            space = os.statvfs(path)
            return path, space.f_frsize * (space.f_blocks - space.f_bfree + space.f_bavail), space.f_frsize * space.f_bavail
        except OSError:
            return None

    def memory(self):
        """{"total", "available", "swap_total", "swap_free"} in bytes, or None."""
        try:
            with open("/proc/meminfo", encoding="ascii", errors="replace") as handle:
                rows = dict(line.split(":", 1) for line in handle)
            read = lambda key: int(rows[key].split()[0]) * 1024  # noqa: E731
            return {"total": read("MemTotal"), "available": read("MemAvailable"),
                    "swap_total": read("SwapTotal"), "swap_free": read("SwapFree")}
        except (OSError, KeyError, ValueError, IndexError):
            return None

    def processes(self):
        """This user's processes, each with what it wrote to disk and the name its owner knows it by."""
        user = os.getuid()
        found = {}
        try:
            entries = os.listdir("/proc")
        except OSError:
            return []
        for entry in entries:
            if not entry.isdigit():
                continue
            try:
                if os.stat(f"/proc/{entry}").st_uid != user:
                    continue
                with open(f"/proc/{entry}/stat", encoding="utf-8", errors="replace") as handle:
                    head, tail = handle.read().rsplit(")", 1)
                fields = tail.split()
                process = Process(int(entry), int(fields[1]), int(fields[19]), head.split("(", 1)[1])
                with open(f"/proc/{entry}/io", encoding="ascii", errors="replace") as handle:
                    io = dict(line.split(": ") for line in handle.read().splitlines())
                process.wrote = max(0, int(io["write_bytes"]) - int(io["cancelled_write_bytes"]))
            except (OSError, ValueError, IndexError, KeyError):
                continue                 # it ended while we looked, or it is not ours to read
            found[process.pid] = process
        known = {}
        agents = {}                      # unit -> the agent that runs in it: the whole job gets one name
        for process in found.values():
            unit = self.about(process, known)[0]
            if unit and process.name in AGENTS:
                agents.setdefault(unit, AGENTS[process.name])
        for process in found.values():
            process.label = self.label(process, found, known, agents)
        self.known = known
        return list(found.values())

    def about(self, process, known):
        """[unit, folder] of a process, read once while it lives (the folder only when it is asked for)."""
        key = process.pid, process.start
        entry = self.known.get(key) or [unit_of(process.pid), None]
        known[key] = self.known[key] = entry
        return entry

    def label(self, process, found, known, agents=None):
        unit = self.about(process, known)[0]
        if unit:
            agent = (agents or {}).get(unit)
            return f"{unit} ({agent})" if agent else unit
        root, ours, seen = None, False, process
        for _ in range(64):              # up the family: the topmost agent, and whether this window started it
            if seen.pid == self.me:
                ours = True              # what is above this window (a shell, an agent it was started from)
                break                    # did not start this program: stop here
            if seen.name in AGENTS:
                root = seen
            seen = found.get(seen.parent)
            if seen is None:
                break
        if root is None:
            return process.name
        agent = AGENTS[root.name]
        if ours:
            return f"{agent} (this window)"
        entry = self.about(root, known)
        if entry[1] is None:
            try:
                entry[1] = short_folder(os.readlink(f"/proc/{root.pid}/cwd"))
            except OSError:
                entry[1] = ""
        return f"{agent} in {entry[1]}" if entry[1] else agent

    def holding(self, processes):
        """{name: bytes of memory it holds and nobody shares} (in RAM or pushed to swap), read now."""
        sums = {}
        for process in processes:
            try:
                with open(f"/proc/{process.pid}/status", encoding="ascii", errors="replace") as handle:
                    rows = dict(line.split(":", 1) for line in handle if line.startswith(("RssAnon", "VmSwap")))
                held = sum(int(value.split()[0]) for value in rows.values()) * 1024
            except (OSError, ValueError, IndexError):
                continue
            sums[process.label] = sums.get(process.label, 0) + held
        return sums


class FileProbe(Probe):
    """Readings from a JSON file, read again at every look (XFRAME_MACHINE_READINGS, for checks by hand):
    {"disk": [mount, size, free], "memory": {...}, "processes": [[name, wrote, holding], ...]}."""

    def __init__(self, path):
        super().__init__()
        self.path = path

    def _data(self):
        try:
            return json.loads(Path(self.path).read_text())
        except (OSError, ValueError):
            return {}

    def disk(self, folder):
        return tuple(self._data().get("disk") or ()) or None

    def memory(self):
        return self._data().get("memory")

    def processes(self):
        return [Process(index + 1, 0, 0, row[0], int(row[1]), row[0])
                for index, row in enumerate(self._data().get("processes") or [])]

    def holding(self, processes):
        return {row[0]: int(row[2]) for row in self._data().get("processes") or []}


# -- the readings every window shares ----------------------------------------------------------

def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")


def tidy(data):
    """Only what has the right shape is kept: a damaged file costs readings, never the watch."""
    disks = {}
    raw = data.get("disks") if isinstance(data, dict) else None
    for mount, disk in (raw.items() if isinstance(raw, dict) else ()):
        if not isinstance(disk, dict):
            continue
        rows = disk.get("samples") if isinstance(disk.get("samples"), list) else []
        kept = {"samples": [[row[0], row[1]] for row in rows
                            if isinstance(row, list) and len(row) == 2 and number(row[0]) and number(row[1])]}
        mark, fall = disk.get("mark"), disk.get("fall")
        if isinstance(mark, dict) and number(mark.get("at")) and number(mark.get("free")):
            kept["mark"] = {"at": mark["at"], "free": mark["free"]}
        if isinstance(fall, dict) and all(number(fall.get(key)) for key in ("n", "at", "free", "from", "since")):
            kept["fall"] = {key: fall[key] for key in ("n", "at", "free", "from", "since")}
        disks[str(mount)] = kept
    return {"disks": disks}


def load(path):
    try:
        return tidy(json.loads(Path(path).read_text()))
    except (OSError, ValueError):
        return {"disks": {}}


def save(path, data):
    """Whole file or nothing: a window that reads while another writes never sees half of it.
    False when it could not be written (a full or read-only disk)."""
    path = Path(path)
    scratch = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        private_files.directory(path.parent)
        private_files.write_text(scratch, json.dumps(data, separators=(",", ":")))
        os.replace(scratch, path)
        return True
    except OSError:
        try:
            os.unlink(scratch)
        except OSError:
            pass
        return False


@contextmanager
def one_at_a_time(path):
    """One window at a time reads the shared readings, decides and writes: the next one then sees
    the fall as already found. Without the lock (a read-only folder) each window decides alone."""
    handle = None
    try:
        private_files.directory(Path(path).parent)
        handle = private_files.open_file(Path(str(path) + ".lock"), "a")
        for _ in range(25):
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.02)
    except OSError:
        pass
    try:
        yield
    finally:
        if handle is not None:
            handle.close()


def fall_step(free):
    return min(STEP_MOST, max(STEP_LEAST, free * STEP_SHARE))


def record(disk, free, now):
    """Add the reading to one disk's shared record. Returns the fall this reading shows (a new record), or None.
    disk: {"samples": [[stamp, free], ...], "mark": {"at", "free"}, "fall": {"n", "at", "free", "from", "since"}}.
    mark is the highest level seen since the last fall was said. It has no time limit and does not
    depend on the clock, so a slow leak, a fall while xframe was closed for days and a clock that
    was set back are all still falls. The samples (one day) are only for /machine."""
    samples = [row for row in disk.get("samples", []) if now - KEEP_SECONDS <= row[0] <= now + 60]
    mark = disk.get("mark")
    if mark is None and samples:               # a record from before the mark existed
        top = max(row[1] for row in samples)
        mark = {"at": min(row[0] for row in samples if row[1] == top), "free": top}
    if not samples or now - samples[-1][0] >= SAMPLE_SECONDS:
        samples.append([now, free])
    disk["samples"] = samples
    found = None
    if mark is None or free > mark["free"]:
        mark = {"at": now, "free": free}
    elif mark["free"] - free >= fall_step(mark["free"]):
        found = disk["fall"] = {"n": int((disk.get("fall") or {}).get("n", 0)) + 1, "at": now, "free": free,
                                "from": mark["free"], "since": mark["at"]}
        mark = {"at": now, "free": free}
    disk["mark"] = mark
    return found


def time_left(top, since, free, now):
    """Gives " · full in about N min at this speed", when the fall from `top` (free at `since`) to `free` would
    empty the disk within FULL_SOON. Nothing for a slow fall, a fall measured over under a minute, or a clock set back."""
    seconds, gone = now - since, top - free
    if not (number(seconds) and number(gone)) or seconds < 60 or gone <= 0:
        return ""
    left = free / (gone / seconds)
    if left > FULL_SOON:
        return ""
    if left < 90:
        return " · full in about a minute at this speed"
    if left < 5400:
        return f" · full in about {round(left / 60)} min at this speed"
    return f" · full in about {round(left / 3600)} h at this speed"


def floors_of(size):
    """The levels at which a disk is called almost full: the fixed ones that are under half its size;
    for a small disk a tenth and a twentieth of it."""
    return [level for level in FLOORS if level < size / 2] or [size * 0.10, size * 0.05]


class Monitor:
    """One per window. tick() is called every few seconds from a thread that is not the screen's;
    it returns the warnings to show now (nearly always none). It never raises."""

    def __init__(self, folder, state_file, *, probe=None, now=time.time):
        self.folders = [folder, str(Path.home()), "/"]      # the chat's disk first, then the home and system disks
        self.state_file = Path(state_file)
        self.probe = probe or Probe()
        self.now = now
        self.lock = threading.Lock()
        self.next_scan = None
        self.shown = {}                  # mount -> the number of the newest fall this window has shown
        self.unsaved = {}                # mount -> its record, when it could not be written (a full disk)
        self.floors = {}                 # mount -> floors already said
        self.memory_said = 0             # 0 nothing, 1 low, 2 critical
        self.memory_at = {}              # level -> when it was last said
        self.wrote = {}                  # name -> bytes written since `wrote_since`
        self.wrote_since = None
        self.last = {}                   # (pid, start) -> (the write count, the parent) at the last look
        self.starts = {}                 # pid -> start at the last look
        self.disks = []                  # the newest readings, for the report
        self.memory = None

    # -- who wrote ---------------------------------------------------------------------------
    def count_writes(self, processes, now):
        """Add what each program wrote since the last look. The kernel moves the whole count of a process
        that ended onto the parent that collected it; that part was counted while it lived, so it is taken
        off the parent again (through every ended parent in between). When the parent's count did not
        rise by that much, it was collected by someone else and nothing is taken off."""
        first = self.wrote_since is None
        if first:
            self.wrote_since = now
        living = {(process.pid, process.start) for process in processes}
        moved = {}                       # pid of a living parent -> counts that only moved onto it
        for key, (wrote, parent) in self.last.items():
            if key in living:
                continue
            for _ in range(64):          # up to the first parent that still lives
                if (parent, self.starts.get(parent)) in living or parent not in self.starts:
                    break
                parent = self.last.get((parent, self.starts[parent]), (0, None))[1]
            if (parent, self.starts.get(parent)) in living:
                moved[parent] = moved.get(parent, 0) + wrote
        last = {}
        for process in processes:
            key = process.pid, process.start
            last[key] = process.wrote, process.parent
            if process.name == "systemd":            # it only collects the counts of programs that ended
                continue
            # A process first seen after the first look started in the last minute: all it wrote counts.
            new = process.wrote - self.last.get(key, (process.wrote if first else 0, 0))[0]
            if new >= moved.get(process.pid, 0):
                new -= moved.get(process.pid, 0)
            if new > 0:
                self.wrote[process.label] = self.wrote.get(process.label, 0) + new
        self.last = last
        self.starts = {process.pid: process.start for process in processes}

    def writers(self, now):
        who = names(self.wrote)
        return f" · wrote most since {clock(self.wrote_since, now)}: {who}" if who and self.wrote_since else ""

    # -- the looks -----------------------------------------------------------------------------
    def read_disks(self):
        seen, out = set(), []
        for folder in self.folders:
            disk = self.probe.disk(folder)
            if disk and len(disk) == 3 and disk[0] not in seen and number(disk[1]) and number(disk[2]) and disk[1] > 0:
                seen.add(disk[0])
                out.append(tuple(disk))
        return out

    def tick(self):
        with self.lock:
            now = self.now()
            out = []
            try:
                memory = self.probe.memory()
                if isinstance(memory, dict) and number(memory.get("total")) and memory["total"] > 0 \
                        and number(memory.get("available")):
                    self.memory = memory
                    out += self.look_at_memory(memory, now)
            except Exception:
                logging.getLogger(__name__).debug("The memory look failed", exc_info=True)
            if self.next_scan is None or now >= self.next_scan or self.next_scan - now > SCAN_SECONDS:   # due, or the clock was set back
                self.next_scan = now + SCAN_SECONDS
                try:
                    self.count_writes(self.probe.processes(), now)
                except Exception:
                    logging.getLogger(__name__).debug("The process look failed", exc_info=True)
                try:
                    self.disks = self.read_disks()
                except Exception:
                    self.disks = []
                said = False
                for index, (mount, size, free) in enumerate(self.disks):
                    try:
                        alerts = self.look_at_disk(mount, size, free, now, "disk" if index == 0 else f"disk {mount}")
                    except Exception:
                        logging.getLogger(__name__).debug("The disk look failed", exc_info=True)
                        continue
                    out += alerts
                    said = said or any(not alert.critical for alert in alerts)
                if said:
                    self.wrote, self.wrote_since = {}, now   # the next fall names who wrote after this one
            return out

    def look_at_memory(self, memory, now):
        share = memory["available"] / memory["total"]
        if share > MEMORY_FINE:
            self.memory_said = 0
            return []
        level = 2 if share < MEMORY_CRITICAL else 1 if share < MEMORY_LOW else 0
        if level <= self.memory_said or 0 <= now - self.memory_at.get(level, -MEMORY_QUIET) < MEMORY_QUIET:
            return []
        self.memory_said = level
        for said in range(1, level + 1):
            self.memory_at[said] = now
        text = f"memory {'almost gone' if level == 2 else 'low'}: {amount(memory['available'])} of {amount(memory['total'])} left"
        if number(memory.get("swap_total")) and memory["swap_total"] > 0 and number(memory.get("swap_free")):
            text += f" · swap {amount(memory['swap_free'])} of {amount(memory['swap_total'])} left"
        try:
            who = names(self.probe.holding(self.probe.processes()))
        except Exception:
            who = ""
        return [Alert("memory", level == 2, text + (f" · most: {who}" if who else ""))]

    def look_at_disk(self, mount, size, free, now, word="disk"):
        with one_at_a_time(self.state_file):
            data = load(self.state_file)
            disk = data["disks"].setdefault(mount, {})
            kept = self.unsaved.get(mount)
            if kept and (disk.get("fall") or {}).get("n", 0) <= (kept.get("fall") or {}).get("n", 0):
                disk = data["disks"][mount] = kept       # what this window decided and could not write
            if mount not in self.shown:
                self.shown[mount] = (disk.get("fall") or {}).get("n", 0)   # said before this window opened: not repeated
            before = json.dumps(disk, sort_keys=True)
            found = record(disk, free, now)
            if json.dumps(disk, sort_keys=True) != before:
                if save(self.state_file, data):
                    self.unsaved.pop(mount, None)
                else:
                    self.unsaved[mount] = disk
        out = []
        fall = disk.get("fall")
        if fall and (found is not None or fall["n"] > self.shown[mount]):
            self.shown[mount] = fall["n"]
            text = (f"{word}: {amount(fall['from'] - fall['free'])} gone since {clock(fall['since'], now)}"
                    f" · {amount(free)} free" + time_left(fall["from"], fall["since"], fall["free"], fall["at"])
                    + self.writers(now))
            out.append(Alert("disk", False, text, mine=found is not None))
        said = self.floors.setdefault(mount, set())
        said.intersection_update({level for level in said if free <= level * 1.5})
        levels = floors_of(size)
        under = [level for level in levels if free < level and level not in said]
        if under:
            said.update(level for level in levels if level >= min(under))
            # How fast: the fall just found, else the fall since the highest level after the last one said.
            top = fall if found is not None else disk.get("mark") or {}
            speed = (time_left(top["from"], top["since"], free, now) if found is not None
                     else time_left(top.get("free"), top.get("at"), free, now) if top else "")
            out.append(Alert("disk", True, f"{word} almost full: {amount(free)} free" + speed + self.writers(now)))
        return out

    # -- /machine ------------------------------------------------------------------------------
    def report(self):
        """The readings now, as a few rows of text. Never raises."""
        with self.lock:
            now = self.now()
            rows = ["Machine"]
            try:
                processes = self.probe.processes()
                self.count_writes(processes, now)
            except Exception:
                processes = []
            try:
                disks = self.read_disks() or self.disks
                stored = load(self.state_file)["disks"]
            except Exception:
                disks, stored = self.disks, {}
            for index, (mount, size, free) in enumerate(disks):
                row = f"  disk      {amount(free)} free of {amount(size)}" + ("" if index == 0 else f" · {mount}")
                samples = (self.unsaved.get(mount) or stored.get(mount) or {}).get("samples") or []
                if samples and (top := max(samples, key=lambda item: item[1]))[1] - free >= 1e9:
                    row += f" · {amount(top[1] - free)} gone since {clock(top[0], now)}"
                rows.append(row)
            if not disks:
                rows.append("  disk      no reading")
            try:
                memory = self.probe.memory() or self.memory
            except Exception:
                memory = self.memory
            if isinstance(memory, dict) and number(memory.get("total")) and number(memory.get("available")):
                row = f"  memory    {amount(memory['available'])} of {amount(memory['total'])} left"
                if number(memory.get("swap_total")) and memory["swap_total"] > 0 and number(memory.get("swap_free")):
                    row += f" · swap {amount(memory['swap_free'])} of {amount(memory['swap_total'])} left"
                rows.append(row)
            else:
                rows.append("  memory    no reading")
            try:
                holding = names(self.probe.holding(processes), limit=5)
            except Exception:
                holding = ""
            rows.append("  holding memory now     " + (holding or "nothing above 1 GB"))
            wrote = names(self.wrote, limit=5)
            since = clock(self.wrote_since, now) if self.wrote_since else "now"
            rows.append(f"  wrote to disk since {since}   " + (wrote or "nothing above 1 GB"))
            return "\n".join(rows)


def monitor(folder):
    """The window's monitor, or None where there is nothing to read (not Linux; switched off for tests)."""
    import sessions
    fake = os.environ.get("XFRAME_MACHINE_READINGS")
    if os.environ.get("XFRAME_NO_DISK") and not fake:
        return None
    if not fake and not os.path.isdir("/proc/self"):
        return None
    return Monitor(folder, sessions.state_dir() / "machine.json", probe=FileProbe(fake) if fake else None)


def notice(warning):
    """A desktop notice, when the desktop has one. Never waited for; never an error."""
    import shutil
    import subprocess
    if os.environ.get("XFRAME_MACHINE_READINGS") or os.environ.get("XFRAME_NO_NOTICE"):
        return
    program = shutil.which("notify-send")
    if not program:
        return
    try:
        # A user service can start before the desktop exports display variables.
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
                or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
                or (runtime and (Path(runtime) / "bus").is_socket())):
            return
        subprocess.Popen([program, "-a", "xframe", "-u", "critical" if warning.critical else "normal",
                          "xframe", warning.text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass
