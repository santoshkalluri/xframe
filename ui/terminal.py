"""Terminal mode: shell commands typed in XFRAME run in the conversation's folder and are shown
in the chat. The agents never see them; nothing is sent to an agent or stored in its session.

Each command runs on its own ($SHELL -c, else /bin/sh), stdin from /dev/null, in its own
process group, with the user's normal environment. Only `cd` is kept between commands (by the
mode itself); other shell state is not. Output (stdout and stderr together, as it arrives) is
made safe by the same cleaner as agent output and kept to the last MAX_LINES lines /
MAX_BYTES."""

import asyncio
import codecs
import os
import signal
import time
from pathlib import Path

from rich.style import Style
from rich.text import Text
from textual.containers import Vertical
from textual.widgets import Static

import redact
from ui.items import STOPPING

MAX_LINES = 400
MAX_BYTES = 200_000
STOP_GRACE = 2.0


def shell():
    """The user's shell, or /bin/sh."""
    own = os.environ.get("SHELL", "")
    return own if own and os.path.isabs(own) and os.access(own, os.X_OK) else "/bin/sh"


def change_folder(line, cwd, previous):
    """`cd`, handled by the mode: (new folder, new previous folder, None) or (cwd, previous,
    error) when it does not exist. Returns None when the line is not a `cd`."""
    import shlex
    try:
        words = shlex.split(line)
    except ValueError:
        return None
    if not words or words[0] != "cd" or len(words) > 2:
        return None
    target = words[1] if len(words) == 2 else "~"
    if target == "-":
        if not previous:
            return cwd, previous, "cd: no previous folder"
        target = previous
    path = Path(os.path.expanduser(target))
    if not path.is_absolute():
        path = Path(cwd) / path
    try:
        path = path.resolve()
    except OSError:
        pass
    if not path.is_dir():
        return cwd, previous, f"cd: {target}: no such folder"
    return str(path), cwd, None


class CommandOutput(Vertical):
    """A command's output on a neutral grey bar, then its last line (circle, "terminal", time,
    done / exit N / stopped)."""
    DEFAULT_CSS = """
    CommandOutput { height: auto; width: 1fr; margin-top: 1; border-left: wide $xf-muted; }
    CommandOutput > .out { height: auto; width: 1fr; padding: 0 0 0 1; margin-bottom: 1; }
    CommandOutput > .end { height: 1; width: 1fr; }
    """

    def __init__(self, glyphs, text="", end=None, cut=False):
        text = redact.terminal(text)
        """end: (state, seconds, code) of a stored command; None while it runs."""
        super().__init__()
        self.glyphs = glyphs
        self.lines = text.split("\n") if text else []
        self.cut = cut
        self.partial = ""
        self.started = time.monotonic()
        self.stored_end = end
        self.stopping = False

    def compose(self):
        yield Static(self.render_output(), classes="out")
        yield Static(Text(""), classes="end")

    def on_mount(self):
        self.refresh_output()
        if self.stored_end:
            self.show_end(*self.stored_end)
        else:
            self.show_end("running")

    def render_output(self):
        from ui.theme import DIMMER, PLAIN
        out = Text()
        if self.cut:
            out.append("… earlier output not shown\n", style=DIMMER)
        shown = self.lines + ([self.partial] if self.partial else [])
        out.append("\n".join(shown), style=PLAIN)
        return out

    def add(self, text):
        """More output (already cleaned)."""
        if not text:
            return
        pieces = (self.partial + text).split("\n")
        self.partial = pieces.pop()
        self.lines.extend(pieces)
        self.trim()
        self.refresh_output()

    def finish_output(self):
        if self.partial:
            self.lines.append(self.partial)
            self.partial = ""
        while self.lines and not self.lines[-1].strip():
            self.lines.pop()
        self.trim()
        self.refresh_output()

    def trim(self):
        if len(self.lines) > MAX_LINES:
            del self.lines[:len(self.lines) - MAX_LINES]
            self.cut = True
        while sum(len(line) + 1 for line in self.lines) > MAX_BYTES and len(self.lines) > 1:
            del self.lines[0]
            self.cut = True

    def output_text(self):
        return "\n".join(self.lines)

    def refresh_output(self):
        try:
            out = self.query_one(".out", Static)
            out.update(self.render_output())
            out.display = bool(self.lines or self.partial or self.cut)     # no output: no empty row
        except Exception:
            pass

    def tick(self):
        if not self.stopping:
            self.show_end("running")

    def show_end(self, state, seconds=None, code=None):
        """state: None/"running", "stopping", "done", "exit", "stopped"; or a stored text."""
        from ui.app import meta_style
        from ui.theme import DIM
        g = self.glyphs
        self.stopping = state == "stopping"
        if isinstance(state, Text):
            line = state
        else:
            seconds = time.monotonic() - self.started if seconds is None else seconds
            colour = {"done": "grey", "stopped": "grey", "exit": "red"}.get(state or "", "green")
            line = Text(" ")
            line.append(g.dot_on, style=meta_style(colour))
            line.append("  terminal", style=meta_style("green", bold=True) if state in (None, "running", "stopping")
                        else Style(bold=True))
            if state in (None, "running"):
                line.append(f"  running {int(seconds)}s", style=meta_style("green"))
            elif self.stopping:
                line.append(f"  {STOPPING}", style=meta_style("green"))
            else:
                from ui.app import duration
                line.append(f"  {duration(seconds)}", style=DIM)
                words = {"done": "done", "stopped": "stopped"}.get(state, f"exit {code}")
                line.append(f"  {words}", style=meta_style("red") if state == "exit" else DIM)
        self.end_text = line
        try:
            self.query_one(".end", Static).update(line)
        except Exception:
            pass


class Run:
    """One running command."""

    def __init__(self, command, cwd, output):
        self.command = command
        self.cwd = cwd
        self.output = output
        self.process = None
        self.stopped = False
        self.started = time.time()

    async def go(self):
        """Run it to the end; (state, code)."""
        try:
            self.process = await asyncio.create_subprocess_exec(
                shell(), "-c", self.command, cwd=self.cwd, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=True)
        except OSError as exc:
            self.output.add(redact.terminal(f"could not start the shell: {exc.strerror or exc}\n"))
            self.output.finish_output()
            return "exit", 127
        cleaner = redact.Stream(tab=4)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            chunk = await self.process.stdout.read(4096)
            if not chunk:
                break
            self.output.add(cleaner.feed(decoder.decode(chunk)))
        self.output.add(cleaner.feed(decoder.decode(b"", final=True)) + cleaner.end())
        code = await self.process.wait()
        self.output.finish_output()
        if self.stopped:
            return "stopped", code
        return ("done", 0) if code == 0 else ("exit", code)

    def stop(self):
        """TERM to its process group now, KILL after STOP_GRACE seconds."""
        process = self.process
        if process is None or process.returncode is not None:
            return
        self.stopped = True
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return

        def kill():
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        asyncio.get_running_loop().call_later(STOP_GRACE, kill)

    def kill_now(self):
        process = self.process
        if process is not None and process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
