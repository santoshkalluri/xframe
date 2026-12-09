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

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import private_files

AGENTS = {"claude": "Claude Code", "codex": "Codex"}

STEP_SHARE = 0.10            # a fall of a tenth of the space that was free ...
STEP_LEAST = 10e9            # ... and of at least 10 GB is said
FLOORS = (20e9, 10e9, 5e9, 2e9)
KEEP_SECONDS = 26 * 3600
SAMPLE_SECONDS = 300
SCAN_SECONDS = 60            # processes and the shared readings file: once a minute
MEMORY_LOW = 0.10
MEMORY_CRITICAL = 0.05
MEMORY_FINE = 0.15           # above this a new memory warning can be given again
NAMED_FROM = 1e9             # a program is named from 1 GB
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
    return time.strftime("%a ", then) + words


def names(sums, least=NAMED_FROM, limit=NAMES):
    """'A 28 GB · B 2.1 GB': the biggest first, only those worth naming."""
    top = sorted(((size, label) for label, size in sums.items() if size >= least), reverse=True)[:limit]
    return " · ".join(f"{label} {amount(size)}" for size, label in top)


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
        for process in found.values():
            process.label = self.label(process, found, known)
        self.known = known
        return list(found.values())

    def about(self, process, known):
        """[unit, folder] of a process, read once while it lives (the folder only when it is asked for)."""
        key = process.pid, process.start
        entry = self.known.get(key) or [unit_of(process.pid), None]
        known[key] = self.known[key] = entry
        return entry

    def label(self, process, found, known):
        unit = self.about(process, known)[0]
        root, ours, seen = None, False, process
        for _ in range(64):              # up the family: the topmost agent, and whether this window started it
            if seen.name in AGENTS:
                root = seen
            ours = ours or seen.pid == self.me
            seen = found.get(seen.parent)
            if seen is None:
                break
        if root is None:
            return unit or process.name
        agent = AGENTS[root.name]
        if unit:
            return f"{unit} ({agent})"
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

def load(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data.get("disks"), dict) else {"disks": {}}
    except (OSError, ValueError, AttributeError):
        return {"disks": {}}


def save(path, data):
    """Whole file or nothing: a window that reads while another writes never sees half of it."""
    path = Path(path)
    try:
        private_files.directory(path.parent)
        scratch = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        private_files.write_text(scratch, json.dumps(data, separators=(",", ":")))
        os.replace(scratch, path)
    except OSError:
        pass                             # a full or read-only disk: the watch still works in this window


def fall_step(free):
    return max(STEP_LEAST, free * STEP_SHARE)


def record(disk, free, now):
    """Add the reading to one disk's shared record. Returns the fall this reading shows (a new record), or None.
    disk: {"samples": [[stamp, free], ...], "fall": {"at", "free", "from", "since"}}."""
    samples = [row for row in disk.get("samples", []) if now - KEEP_SECONDS <= row[0] <= now]
    fall = disk.get("fall")
    since = fall["at"] if fall and now - KEEP_SECONDS <= fall["at"] <= now else now - KEEP_SECONDS
    levels = [row for row in samples if row[0] >= since]
    if fall and since == fall["at"]:
        levels.append([fall["at"], fall["free"]])
    found = None
    if levels:
        top = max(row[1] for row in levels)
        stamp = min(row[0] for row in levels if row[1] == top)       # the highest level, the first time it was seen
        if top - free >= fall_step(top):
            found = disk["fall"] = {"at": now, "free": free, "from": top, "since": stamp}
    if found or not samples or now - samples[-1][0] >= SAMPLE_SECONDS:
        samples.append([now, free])
    disk["samples"] = samples
    return found


class Monitor:
    """One per window. tick() is called every few seconds from a thread that is not the screen's;
    it returns the warnings to show now (nearly always none)."""

    def __init__(self, folder, state_file, *, probe=None, now=time.time):
        self.folder = folder
        self.state_file = Path(state_file)
        self.probe = probe or Probe()
        self.now = now
        self.lock = threading.Lock()
        self.next_scan = 0.0
        self.shown_fall = None           # the newest fall this window has shown (None: not looked yet)
        self.floors = set()              # floors already said
        self.memory_said = 0             # 0 nothing, 1 low, 2 critical
        self.wrote = {}                  # name -> bytes written since `wrote_since`
        self.wrote_since = None
        self.last = {}                   # (pid, start) -> (the write count, the parent) at the last look
        self.parents = {}                # pid -> parent at the last look
        self.disk = None                 # the newest readings, for the report
        self.memory = None
        self.fall = None

    # -- who wrote ---------------------------------------------------------------------------
    def count_writes(self, processes, now):
        """Add what each program wrote since the last look. The kernel moves the whole count of a process
        that ended onto the parent that collected it; that part was counted while it lived, so it is taken
        off the parent again (through every ended parent in between)."""
        first = self.wrote_since is None
        if first:
            self.wrote_since = now
        last, alive = {}, {process.pid for process in processes}
        living = {(process.pid, process.start) for process in processes}
        moved = {}                       # pid of a living parent -> counts that only moved onto it
        for key, (wrote, parent) in self.last.items():
            if key in living:
                continue
            for _ in range(64):          # up to the first parent that still lives
                if parent in alive or parent not in self.parents:
                    break
                parent = self.parents[parent]
            moved[parent] = moved.get(parent, 0) + wrote
        for process in processes:
            key = process.pid, process.start
            last[key] = process.wrote, process.parent
            if process.name == "systemd":            # it only collects the counts of programs that ended
                continue
            # A process first seen after the first look started in the last minute: all it wrote counts.
            before = self.last.get(key, (process.wrote if first else 0, 0))[0]
            new = process.wrote - before - moved.get(process.pid, 0)
            if new > 0:
                self.wrote[process.label] = self.wrote.get(process.label, 0) + new
        self.last = last
        self.parents = {process.pid: process.parent for process in processes}

    def writers(self, now):
        who = names(self.wrote)
        return f" · wrote most since {clock(self.wrote_since, now)}: {who}" if who and self.wrote_since else ""

    # -- the looks -----------------------------------------------------------------------------
    def tick(self):
        with self.lock:
            now = self.now()
            out = []
            processes = None
            memory = self.probe.memory()
            if memory and memory.get("total"):
                self.memory = memory
                out += self.look_at_memory(memory)
            if now >= self.next_scan:
                self.next_scan = now + SCAN_SECONDS
                processes = self.probe.processes()
                self.count_writes(processes, now)
                disk = self.probe.disk(self.folder)
                if disk:
                    self.disk = disk
                    out += self.look_at_disk(*disk, now)
            return out

    def look_at_memory(self, memory):
        share = memory["available"] / memory["total"]
        if share > MEMORY_FINE:
            self.memory_said = 0
            return []
        level = 2 if share < MEMORY_CRITICAL else 1 if share < MEMORY_LOW else 0
        if level <= self.memory_said:
            return []
        self.memory_said = level
        text = f"memory {'almost gone' if level == 2 else 'low'}: {amount(memory['available'])} of {amount(memory['total'])} left"
        if memory.get("swap_total"):
            text += f" · swap {amount(memory['swap_free'])} of {amount(memory['swap_total'])} left"
        who = names(self.probe.holding(self.probe.processes()))
        return [Alert("memory", level == 2, text + (f" · most: {who}" if who else ""))]

    def look_at_disk(self, mount, size, free, now):
        data = load(self.state_file)
        disk = data["disks"].setdefault(mount, {})
        before = (disk.get("fall") or {}).get("at")
        if self.shown_fall is None:
            self.shown_fall = before or 0.0          # what other windows said before this one opened is not repeated
        count = len(disk.get("samples", []))
        found = record(disk, free, now)
        if found or len(disk["samples"]) != count or count == 0:
            save(self.state_file, data)
        out = []
        fall = self.fall = disk.get("fall")
        if fall and fall["at"] > self.shown_fall:
            self.shown_fall = fall["at"]
            text = (f"disk: {amount(fall['from'] - fall['free'])} gone since {clock(fall['since'], now)}"
                    f" · {amount(free)} free" + self.writers(now))
            out.append(Alert("disk", False, text, mine=found is not None))
            self.wrote, self.wrote_since = {}, now   # the next fall names who wrote after this one
        self.floors = {level for level in self.floors if free <= level * 1.5}
        under = [level for level in FLOORS if level < size / 2 and free < level and level not in self.floors]
        if under:
            self.floors.update(level for level in FLOORS if level >= min(under))
            out.append(Alert("disk", True, f"disk almost full: {amount(free)} free" + self.writers(now)))
        return out

    # -- /machine ------------------------------------------------------------------------------
    def report(self):
        """The readings now, as a few rows of text."""
        with self.lock:
            now = self.now()
            processes = self.probe.processes()
            self.count_writes(processes, now)
            disk = self.probe.disk(self.folder) or self.disk
            memory = self.probe.memory() or self.memory
            rows = ["Machine"]
            if disk:
                mount, size, free = disk
                row = f"  disk      {amount(free)} free of {amount(size)}"
                samples = load(self.state_file)["disks"].get(mount, {}).get("samples") or []
                if samples and (top := max(samples, key=lambda item: item[1]))[1] - free >= 1e9:
                    row += f" · {amount(top[1] - free)} gone since {clock(top[0], now)}"
                rows.append(row)
            else:
                rows.append("  disk      no reading")
            if memory and memory.get("total"):
                row = f"  memory    {amount(memory['available'])} of {amount(memory['total'])} left"
                if memory.get("swap_total"):
                    row += f" · swap {amount(memory['swap_free'])} of {amount(memory['swap_total'])} left"
                rows.append(row)
            else:
                rows.append("  memory    no reading")
            holding = names(self.probe.holding(processes), limit=5)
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
    if not program or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    try:
        subprocess.Popen([program, "-a", "xframe", "-u", "critical" if warning.critical else "normal",
                          "xframe", warning.text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass
