"""Voice: hold Space, speak, release; the words land in XFRAME's input.

It uses Claude Code's own speech-to-text through a hidden Claude Code session (proved with the
real program in tools/voice_trial.py). The hidden session runs in a pseudo-terminal read
through an in-process screen model (pyte); it has no tools, its auto-send is off and a hook
refuses every prompt, so it can never send a message. Only three keys are ever written to
it: Space, Ctrl+U and Backspace (write() is the one place that writes, with an allow-list).
XFRAME never answers any dialog of the hidden program: if its input box does not appear,
voice is off.

Hold detection (Dictation): every Space is passed on to the hidden session at once and typed
into XFRAME's input as usual. Three Spaces, each within HOLD_GAP of the one before (the
keyboard's repeat), confirm a hold: the spaces typed since that press leave the input and the
hidden box is mirrored live at the cursor. No Space for RELEASE seconds ends the hold; the
piece is final when the hidden screen shows neither "listening…" nor "Transcribing…" and its
text has not changed for SETTLE seconds (or GIVE_UP seconds after the release).
"""
import private_files
import asyncio
import atexit
import fcntl
import json
import os
import re
import signal
import struct
import subprocess
import termios
import time

SETTINGS = {
    "voice": {"enabled": True, "mode": "hold", "autoSubmit": False},
    "voiceEnabled": True,
    "hooks": {"UserPromptSubmit": [{"hooks": [{
        "type": "command",
        "command": "echo 'xframe voice: this hidden session never sends messages' >&2; exit 2"}]}]},
}
COLUMNS, ROWS = 110, 30
READY_SECONDS = 30
RULE = re.compile(r"^[─━]{20,}")
METER = re.compile("[\u2581-\u2588]")   # the level meter Claude Code draws in its box while listening
ALLOWED = {"space": b" ", "ctrl_u": b"\x15", "backspace": b"\x7f"}   # nothing else, ever

HOLD_GAP = 0.08          # Spaces closer than this are the keyboard's repeat
HOLD_COUNT = 3           # that many in a row confirm a hold
TAP_WAIT = 0.7           # a Space with no repeat after this long was a typed space
RELEASE = 0.15           # no Space this long while holding: released
SETTLE = 0.25            # the hidden text unchanged this long (and no state shown): final
GIVE_UP = 8.0            # after the release, final whatever is there
STALE = 1.5              # a confirmed hold whose hidden screen shows no voice state by then: stale


def settings_file(folder):
    """The hidden session's settings, in XFRAME's own state folder (the user's ~/.claude
    files are never touched)."""
    private_files.directory(folder)
    path = folder / "voice-settings.json"
    private_files.write_text(path, json.dumps(SETTINGS))
    return path


def box_raw(lines):
    """Everything in Claude Code's input box: what is between its last two rule lines (first
    line after "❯ "), or None when no box is drawn."""
    rules = [i for i, line in enumerate(lines) if RULE.match(line.strip())]
    if len(rules) < 2:
        return None
    body = [line.rstrip() for line in lines[rules[-2] + 1:rules[-1]]]
    if not body:
        return ""
    first = body[0]
    first = first[2:] if first.startswith(("❯ ", "> ")) else first.lstrip("❯> ")
    return " ".join([first.strip(), *(line.strip() for line in body[1:])]).strip()


def prompt_box(lines):
    """The words in Claude Code's input box, or None when no box is drawn. Its grey
    suggestion (Try "…) is empty, and its level meter (U+2581..U+2588) is never text."""
    text = box_raw(lines)
    if text is None:
        return None
    text = " ".join(METER.sub("", text).split())
    return "" if text.startswith('Try "') else text


def meter(lines):
    """The last level-meter character in the box, or "" when there is none."""
    found = METER.findall(box_raw(lines) or "")
    return found[-1] if found else ""


def screen_state(lines):
    """"listening", "transcribing", "holding" (keep holding…) or "" from the hidden screen."""
    text = "\n".join(lines)
    if "Transcribing…" in text:
        return "transcribing"
    if "listening…" in text:
        return "listening"
    if "keep holding…" in text:
        return "holding"
    return ""


def _take_terminal():
    """In the child, after its new session began: the pty on its stdin becomes its
    controlling terminal."""
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class Hidden:
    """The hidden Claude Code session in a pseudo-terminal."""

    def __init__(self, program, settings, env=None, cwd=None, on_change=None):
        self.program = program
        self.settings = settings
        self.env = dict(os.environ if env is None else env)
        self.env["TERM"] = "xterm-256color"
        self.cwd = cwd or os.path.expanduser("~")
        self.on_change = on_change or (lambda: None)
        self.process = None
        self.master = None
        self.screen = None
        self.stream = None
        self.ready = False

    def argv(self):
        return [self.program, "--model", "haiku", "--tools", "", "--strict-mcp-config",
                "--settings", str(self.settings)]

    async def start(self, timeout=READY_SECONDS):
        """Start it and wait for its input box. False (and it is stopped) when the box does not
        appear in time: a login screen, a trust question, an update notice."""
        import pyte
        self.screen = pyte.Screen(COLUMNS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        try:
            # Its own session and process group (stop() ends the group), with the pty as its
            # controlling terminal, as a full-screen program in a real terminal has.
            self.process = subprocess.Popen(self.argv(), stdin=slave, stdout=slave, stderr=slave,
                                            cwd=self.cwd, env=self.env, start_new_session=True,
                                            close_fds=True, preexec_fn=_take_terminal)
        except OSError:
            os.close(master)
            os.close(slave)
            return False
        os.close(slave)
        self.master = master
        os.set_blocking(master, False)
        _running.add(self)
        loop = asyncio.get_running_loop()
        loop.add_reader(master, self._readable)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and self.alive():
            if self.box() is not None:
                self.ready = True
                return True
            await asyncio.sleep(0.1)
        self.stop()
        return False

    def _readable(self):
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            self._close_reader()
            return
        self.stream.feed(data)
        try:
            self.on_change()
        except Exception:
            pass

    def _close_reader(self):
        if self.master is not None:
            try:
                asyncio.get_running_loop().remove_reader(self.master)
            except (RuntimeError, ValueError):
                pass

    def lines(self):
        return list(self.screen.display) if self.screen is not None else []

    def box(self):
        return prompt_box(self.lines())

    def state(self):
        return screen_state(self.lines())

    def meter(self):
        return meter(self.lines())

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def write(self, key):
        """The ONLY place anything is written to the hidden session: Space, Ctrl+U, Backspace."""
        if key not in ALLOWED:
            raise ValueError(f"voice: {key!r} is never written to the hidden session")
        if self.master is None or not self.alive():
            return False
        try:
            os.write(self.master, ALLOWED[key])
        except OSError:
            return False
        return True

    def stop(self, wait=1.0):
        """End its process group: TERM, then KILL when it is still there after `wait` s."""
        self._close_reader()
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            for number, pause in ((signal.SIGTERM, wait), (signal.SIGKILL, 1.0)):
                try:
                    os.killpg(process.pid, number)
                except (ProcessLookupError, PermissionError):
                    break
                deadline = time.monotonic() + pause
                while process.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                if process.poll() is not None:
                    break
        if process is not None:
            try:
                os.killpg(process.pid, signal.SIGKILL)     # anything it left in its group
            except (ProcessLookupError, PermissionError):
                pass
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None
        self.ready = False
        _running.discard(self)


_running = set()


@atexit.register
def _stop_all():
    """A crash path too: no hidden session outlives XFRAME."""
    for hidden in list(_running):
        hidden.stop(wait=0.5)


def wanted(env=None):
    """Voice is not offered over SSH (the microphone is not where the keyboard is)."""
    env = os.environ if env is None else env
    return not env.get("SSH_CONNECTION")


class Dictation:
    """Hold Space in XFRAME's input; the hidden session's words are mirrored at the cursor.
    The app gives: composer (the input), set_chip(text or ""), note(text) for quiet lines."""

    def __init__(self, hidden, composer, set_chip, on_stale=None):
        self.hidden = hidden
        self.composer = composer
        self.set_chip = set_chip
        self.on_stale = on_stale       # on_stale(screen lines): the hidden session did not react to a hold
        self.reacted = False           # the hidden screen showed a voice state during this hold
        self.state = "idle"            # idle, holding, finishing
        self.run = []                  # times of the Spaces in the current row
        self.typed = 0                 # spaces of the current row typed into the input
        self.last_space = 0.0
        self.anchor = None             # (row, column) where the piece starts
        self.piece = ""                # the hidden box's text shown in the input now
        self.lead = ""                 # " " in front of it when it follows a word
        self.changed = 0.0
        self.released = 0.0
        self._timers = []

    # -- keys ------------------------------------------------------------------
    def space(self):
        """A Space in the input. True when it is part of a hold (not typed)."""
        now = time.monotonic()
        self.hidden.write("space")                     # passed on the moment it arrives
        if self.state == "holding":
            self.last_space = now
            self.later(RELEASE, self.check_release)
            return True
        if self.state == "finishing":
            self.finalise()                            # a new press: the last piece is done
        gap = now - self.last_space if self.run else None
        if gap is not None and gap <= HOLD_GAP:
            self.run.append(now)
        else:
            if gap is None or gap > TAP_WAIT:
                self.typed = 0                         # a new press
            self.run = [now]
        self.last_space = now
        if len(self.run) >= HOLD_COUNT:
            self.begin_hold()
            return True
        self.typed += 1
        self.later(TAP_WAIT, self.check_tap)
        return False

    def other_key(self):
        """Any other key: a piece not final yet is final now, with what is there."""
        self.run, self.typed = [], 0
        if self.state != "idle":
            self.finalise()

    # -- the hold ----------------------------------------------------------------
    def begin_hold(self):
        self.state = "holding"
        self.remove_typed_spaces()
        self.anchor = self.composer.cursor_location
        row, column = self.anchor
        line = self.composer.document.get_line(row)
        self.lead = " " if column > 0 and not line[column - 1].isspace() else ""
        self.piece = ""
        self.changed = time.monotonic()
        self.set_chip("listening")
        self.reacted = bool(self.hidden.state())
        self.later(RELEASE, self.check_release)
        self.later(STALE, self.check_stale)

    def remove_typed_spaces(self):
        row, column = self.composer.cursor_location
        line = self.composer.document.get_line(row)
        count = 0
        while count < self.typed and column - count > 0 and line[column - count - 1] == " ":
            count += 1
        if count:
            self.composer.replace("", (row, column - count), (row, column))
        self.typed = 0

    def check_tap(self):
        """No repeat came: that Space was typed; empty the hidden box again."""
        if self.state == "idle" and self.run and time.monotonic() - self.last_space >= TAP_WAIT - 0.01:
            self.run, self.typed = [], 0
            self.hidden.write("ctrl_u")

    def check_release(self):
        if self.state == "holding" and time.monotonic() - self.last_space >= RELEASE - 0.005:
            self.state = "finishing"
            self.released = time.monotonic()
            self.set_chip("transcribing")
            self.later(GIVE_UP, self.check_final)
            self.later(SETTLE, self.check_final)

    def screen_changed(self):
        """Every chunk of the hidden session's output: mirror its box at the cursor."""
        if self.state == "idle":
            return
        if self.hidden.state():
            self.reacted = True
        text = self.hidden.box() or ""
        if text != self.piece:
            self.show(text)
            self.changed = time.monotonic()
            if self.state == "finishing":
                self.later(SETTLE, self.check_final)
        elif self.state == "finishing":
            self.later(SETTLE, self.check_final)

    def check_stale(self):
        """STALE seconds into a hold: the hidden screen never showed "keep holding…",
        "listening…" or "Transcribing…". The hold ends with nothing in the input; the app is told
        (with the screen as it is now) so that it can restart the hidden session."""
        if self.state == "idle" or self.reacted or self.hidden.state():
            return
        lines = list(self.hidden.lines())
        self.show("")
        self.cancel()
        self.state = "idle"
        self.run, self.typed = [], 0
        self.anchor, self.piece, self.lead = None, "", ""
        self.set_chip("")
        if self.on_stale is not None:
            self.on_stale(lines)

    def show(self, text):
        """The piece in place at the cursor (with one space before it after a word), live."""
        if self.anchor is None:
            return
        row, column = self.anchor
        old = self.lead + self.piece if self.piece else ""
        new = self.lead + text if text else ""
        self.composer.replace(new, (row, column), (row, column + len(old)))
        self.piece = text
        self.composer.move_cursor((row, column + len(new)))

    def check_final(self):
        if self.state != "finishing":
            return
        now = time.monotonic()
        if now - self.released >= GIVE_UP - 0.01:
            self.finalise()
            return
        if self.hidden.state() in ("listening", "transcribing"):
            return
        if now - self.changed >= SETTLE - 0.01:
            self.finalise()

    def finalise(self):
        """The words stay in the input (one space before them when needed); the hidden box is
        emptied again."""
        if self.state == "idle":
            return
        current = self.hidden.box() or ""
        if current and current != self.piece:
            self.show(current)
        self.state = "idle"
        self.run, self.typed = [], 0
        self.anchor, self.piece, self.lead = None, "", ""
        self.set_chip("")
        self.clear_box()

    def clear_box(self):
        self.hidden.write("ctrl_u")
        self.later(0.3, self.check_cleared)

    def check_cleared(self):
        left = self.hidden.box()
        if left:
            for _ in range(len(left) + 5):
                self.hidden.write("backspace")

    # -- timers ----------------------------------------------------------------
    def later(self, seconds, callback):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._timers = [t for t in self._timers if not t.cancelled()]
        self._timers.append(loop.call_later(seconds, callback))

    def cancel(self):
        for timer in self._timers:
            timer.cancel()
        self._timers = []


def find_program(env=None):
    import agents
    from agents import discovery
    program = agents.get("claude").program if env is None else discovery.locate("claude", env.get("PATH"))
    return program.path if program else None
