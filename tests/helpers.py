"""Test isolation: temp database, temp lock dir, fake agents first on PATH.

Nothing here touches database/state.db or ~/.local/state/xframe.
"""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FAKES = ROOT / "tests" / "fakes"
sys.path.insert(0, str(ROOT))


class Sandbox:
    """Context manager: sets env for fakes and gives a fresh db + workspace dir."""

    def __init__(self, agents=("claude", "codex"), trusted=True, *, awareness=False, **env):
        self.agents = agents
        self.trusted = trusted
        self.awareness = awareness
        self.extra = env

    def __enter__(self):
        self.dir = Path(tempfile.mkdtemp(prefix="xframe-test-"))
        self.workspace = self.dir / "work"
        self.workspace.mkdir()
        (self.workspace / "note.txt").write_text("PLUM-204\n")
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        shutil.copy2(FAKES / "engram", self.bin / "engram")
        for agent in self.agents:
            (self.bin / agent).symlink_to(FAKES / agent)
        self.log = self.dir / "fake.log"
        # The agents' own config homes live in the sandbox too (trust records, session files),
        # so tests never read or write the owner's ~/.claude.json or ~/.codex.
        self.claude_home = self.dir / "claude-config"
        self.codex_home = self.dir / "codex-home"
        self.claude_home.mkdir()
        self.codex_home.mkdir()
        if self.trusted:
            (self.claude_home / ".claude.json").write_text(json.dumps(
                {"projects": {str(self.workspace.resolve()): {"hasTrustDialogAccepted": True}}}))
            (self.codex_home / "config.toml").write_text(
                f'[projects."{self.workspace.resolve()}"]\ntrust_level = "trusted"\n')
        self.saved = dict(os.environ)
        self.home = self.dir / "install-home"
        self.home.mkdir()
        from agents import discovery
        self.system_bins = patch.object(discovery, "SYSTEM_BINS", ())
        self.system_bins.start()
        # Never a real terminal window on the owner's screen: no display, no known terminal,
        # no tmux. A test that wants a window sets XFRAME_TERMINAL to the fake terminal.
        for name in ("DISPLAY", "WAYLAND_DISPLAY", "TMUX", "TILIX_ID", "KITTY_WINDOW_ID", "WEZTERM_PANE",
                     "TERM_PROGRAM", "ALACRITTY_WINDOW_ID", "ALACRITTY_SOCKET", "KONSOLE_VERSION",
                     "GNOME_TERMINAL_SERVICE", "GNOME_TERMINAL_SCREEN", "XTERM_VERSION", "XFRAME_TERMINAL"):
            os.environ.pop(name, None)
        os.environ.update({
            "HOME": str(self.home),
            "PYTHONPATH": os.pathsep.join(filter(None, (str(ROOT / "tests/isolated"), os.getenv("PYTHONPATH")))),
            "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "FAKE_STATE": str(self.dir / "fake-state"),
            "FAKE_LOG": str(self.log),
            "FAKE_DELAY": "0.002",
            "XFRAME_STATE_DIR": str(self.dir / "state"),
            "XDG_RUNTIME_DIR": str(self.dir),      # the keepers' reports (agents/keeper.py) stay in the sandbox
            "XFRAME_NO_ANIMATION": "1",
            "XFRAME_NO_VOICE": "1",            # no hidden voice session unless a test asks for one
            "XFRAME_NO_DISK": "1",             # no disk item on the usage line unless a test asks for it
            "XFRAME_NO_MACHINES": "1",         # no container/VM look (real docker...) unless a test asks
            "XFRAME_NO_SIMPLE": "1",           # no /simple line under messages unless a test asks for it
            "COLORTERM": "",                   # the solid banner unless a test asks for truecolor
            "CLAUDE_CONFIG_DIR": str(self.claude_home),
            "CODEX_HOME": str(self.codex_home),
            **self.extra,
        })
        self.db_path = self.dir / "state.db"
        self.db = sqlite3.connect(self.db_path)
        self.db.row_factory = sqlite3.Row
        if not self.awareness:
            # Older tests exercise the original prompt and manual catch-up.
            self.db.executescript("""
                CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO settings VALUES ('aware', 'off');
            """)
        return self

    def __exit__(self, *exc):
        self.system_bins.stop()
        self.db.close()
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.dir, ignore_errors=True)

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def turn_calls(self):
        """One entry per interactive turn: claude -p, codex exec (fallback), or a codex app-server turn."""
        return [c for c in self.calls() if (c["argv"][:1] == ["-p"]
                and "--no-session-persistence" not in c["argv"])
                or c["argv"][:1] == ["app-server:turn/start"]
                or c["argv"][:3] == ["exec", "resume", "--json"]]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers signal 0; check its state.
    try:
        state = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
        return state != "Z"
    except OSError:
        return False
