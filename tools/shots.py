#!/usr/bin/env python3
"""Drive the real app headless with the fake agents and save PNG screenshots.

Run with the project venv:  XTERM_DIR=... .venv/bin/python tools/shots.py [OUTDIR]
Everything runs in temp dirs: a temp database, temp lock dir, temp fake state.
The PNG step uses tools/render_png.py under the system python3 (playwright).
"""

import asyncio
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from rich.console import Console  # noqa: E402

if "--light" in sys.argv:
    os.environ["XFRAME_BACKGROUND"] = "light"
import sessions  # noqa: E402
from ui.app import XframeApp  # noqa: E402

SEED = [  # agent, title, minutes ago, workspace (None = this one)
    ("codex", "Fix the stream parser so the last line is never lost", 14, None),
    ("claude", "Explain how session locks work across two XFRAME windows", 95, None),
    ("claude", "Write a benchmark trial for case B and record the prediction", 60 * 26, None),
    ("codex", "Port the welcome block to the compact layout", 60 * 50, "~/library"),
    ("claude", "Why does the Codex exec path refuse untrusted directories?", 60 * 75, "~/tools/parser"),
    ("codex", "Rename the coverage controller units", 60 * 24 * 6, "~/shop"),
    ("claude", "Draft the phase 2 task list", 60 * 24 * 9, None),
]


def ansi_of(app):
    width, height = app.size
    console = Console(width=width, height=height, file=io.StringIO(), force_terminal=True,
                      color_system="truecolor", record=True, legacy_windows=False)
    console.print(app.screen._compositor.render_update(full=True))
    lines = console.export_text(styles=True).split("\n")[:height]
    return "\r\n".join(lines)


class Shooter:
    def __init__(self, out):
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="xframe-shots-"))
        self.jobs = []
        os.environ.update(FAKE_STATE=str(self.tmp / "fake"), XFRAME_STATE_DIR=str(self.tmp / "state"),
                          FAKE_DELAY="0.004")
        os.environ["PATH"] = str(ROOT / "tests/fakes") + os.pathsep + os.environ["PATH"]

    def database(self, seed=True):
        path = self.tmp / f"db-{len(self.jobs)}-{time.monotonic_ns()}.db"
        db = sqlite3.connect(path)
        db.row_factory = sqlite3.Row
        sessions.initialize(db)
        if seed:
            now = time.time()
            for number, (agent, title, minutes, where) in enumerate(SEED):
                workspace = str(ROOT) if where is None else where.replace("~", str(Path.home()), 1)
                native = f"{number:02x}{'a3f9c1e7'[number % 8]}5d2c1-7b40-4e8a-9c1d-{number:012x}"
                db.execute("INSERT INTO agent_sessions VALUES (?, ?, ?, ?, NULL, ?, 0)",
                           (native, agent, workspace, title, now - minutes * 60))
            db.commit()
        return db

    def save(self, app, name, themes=("aubergine",)):
        ansi = self.tmp / f"{name}.ansi"
        ansi.write_text(ansi_of(app))
        width, height = app.size
        for theme in themes:
            suffix = "" if theme == "aubergine" else f"-{theme}"
            self.jobs.append({"ansi": str(ansi), "cols": width, "rows": height, "theme": theme,
                              "out": str(self.out / f"{name}{suffix}.png")})

    async def until(self, pilot, check, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await pilot.pause(0.05)
            if check():
                return
        raise TimeoutError("state not reached")

    async def welcome(self, size, name, themes=("aubergine",), seed=True):
        app = XframeApp(self.database(seed), ROOT)
        async with app.run_test(size=size) as pilot:
            await self.until(pilot, lambda: app.welcome.agents is not None)
            await pilot.pause(0.2)
            self.save(app, name, themes)

    async def palette(self):
        app = XframeApp(self.database(), ROOT)
        async with app.run_test(size=(120, 34)) as pilot:
            await self.until(pilot, lambda: app.welcome.agents is not None)
            await pilot.press("/", "s", "e")
            await pilot.pause(0.2)
            self.save(app, "palette-filter-120")

    async def sessions(self):
        app = XframeApp(self.database(), ROOT)
        async with app.run_test(size=(120, 34)) as pilot:
            await self.until(pilot, lambda: app.welcome.agents is not None)
            for key in "/sessions":
                await pilot.press(key)
            await pilot.press("enter")
            await pilot.pause(0.1)
            await pilot.press("down", "down")
            await pilot.pause(0.2)
            self.save(app, "sessions-picker-120")

    async def chat(self, mode, name, size=(120, 34), themes=("aubergine",), prompt=None, wait_idle=True):
        app = XframeApp(self.database(), ROOT)
        async with app.run_test(size=size) as pilot:
            await self.until(pilot, lambda: app.welcome.agents is not None)
            text = prompt or "Why does the parser drop the last line of a stream?"
            app.composer.set_value(f"{text} [fake:{mode}]")
            await pilot.press("enter")
            if wait_idle:
                await self.until(pilot, lambda: app.busy_since is None and app.last_item is not None
                                 and not app.ws.busy, timeout=15)
            else:
                await pilot.pause(2.2)
            await pilot.pause(0.4)
            self.save(app, name, themes)
            if not wait_idle:
                app.ws.interrupt()
                await self.until(pilot, lambda: not app.ws.busy, timeout=8)

    async def help(self):
        app = XframeApp(self.database(), ROOT)
        async with app.run_test(size=(100, 34)) as pilot:
            await self.until(pilot, lambda: app.welcome.agents is not None)
            app.composer.set_value("/help")
            await pilot.press("enter")
            await pilot.pause(0.4)
            self.save(app, "help-100x34")

    def render(self):
        jobs = self.tmp / "jobs.json"
        jobs.write_text(json.dumps(self.jobs))
        subprocess.run(["python3", str(ROOT / "tools/render_png.py"), str(jobs)], check=True)


async def main(out, light):
    shooter = Shooter(out)
    if light:
        # A separate process: the grey levels are chosen when ui.theme is imported.
        await shooter.welcome((120, 34), "welcome-120x34-light", themes=("light",))
        await shooter.chat("showcase", "chat-120x40-light", size=(120, 40), themes=("light",))
        for job in shooter.jobs:
            job["out"] = job["out"].replace("-light-light", "-light")
        shooter.render()
        return
    await shooter.welcome((80, 24), "welcome-80x24")
    await shooter.welcome((120, 34), "welcome-120x34", themes=("aubergine", "black"))
    await shooter.welcome((160, 45), "welcome-160x45")
    await shooter.welcome((50, 14), "welcome-50x14")
    await shooter.welcome((80, 24), "welcome-first-run-80x24", seed=False)
    await shooter.palette()
    await shooter.sessions()
    await shooter.chat("showcase", "chat-120x40", size=(120, 40), themes=("aubergine", "black"))
    await shooter.chat("working", "turn-running-120x34", wait_idle=False)
    await shooter.chat("exit", "error-120x34", prompt="Run the migration")
    await shooter.help()
    shooter.render()
    subprocess.run([sys.executable, __file__, str(out), "--light"], check=True,
                   env={**os.environ, "XFRAME_BACKGROUND": "light"})


if __name__ == "__main__":
    os.environ.setdefault("XFRAME_BACKGROUND", "dark")
    target = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "docs/screens")
    asyncio.run(main(target, "--light" in sys.argv))
