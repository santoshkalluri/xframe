#!/usr/bin/env python3
"""Try it yourself: what happens when a task is done. Nothing here is real.

No agent runs, nothing is saved. All text and numbers are made-up samples.
Run it in a terminal:  python3 ~/xframe/tools/mock_card.py
"""
import os
import select
import shutil
import sys
import termios
import time
import tty

from mock_phase2 import B, BAND, COLOUR, DIM, GREEN, X, YELLOW, cut, vis

CX, CL = COLOUR["Codex"], COLOUR["Claude Code"]
TASK = "make a small website"
MENU = ["accept", "reject: tell the supervisor what to fix", "details (check it yourself)"]
SUP = "\x1b[35m"
DETAILS = [
    f"{B}details · task 1 · {TASK}{X}",
    f"   xframe's check       python3 check_site.py  →  {GREEN}passed{X}   {DIM}(xframe ran it){X}",
    f"   files changed        index.html, style.css, server.py",
    f"   the worker said      Work done. I made the page, the style file and a small server.",
    f"   supervisor advises   accept · the page loads and the check passed",
    f"   used                 41k tokens · 12 KB on disk",
]


class Quit(Exception):
    pass


class Try:
    def __init__(self):
        self.waiting = []          # keys read but not handled yet
        self.start()

    def start(self):
        self.chat = [("band", f"/team {TASK}", "team"),
                     f"{CL}◐ the worker (Claude Code · sonnet) is working on task 1 …{X}"]
        self.to = "Codex"          # who gets what you type
        self.typed = ""
        self.menu = None           # the open menu's selected row, or None
        self.details = False
        self.over = False
        self.tip = "Press Enter: the worker finishes its task."
        self.phase = "working"

    # ---- drawing ----
    def band(self, text, to, cols):
        colour = SUP if to == "supervisor" else CX if to == "Codex" else YELLOW
        left, right = f" ❯ {text}", f"→ {to} "
        return f"{BAND}{left}{' ' * max(1, cols - vis(left) - vis(right))}{colour}{right}{X}"

    def draw(self):
        cols, rows = shutil.get_terminal_size()
        wide = min(cols - 1, 110)
        head = [f"{DIM} XFRAME · try it: a task is done · sample only, nothing is real · Ctrl+C quits{X}", ""]
        body = []
        for line in self.chat:
            body.append(self.band(line[1], line[2], wide) if isinstance(line, tuple) else " " + line)
        foot = []
        if self.details:
            foot += [""] + [" " + line for line in DETAILS]
        elif self.menu is not None:
            foot += ["", f" {DIM}┌─ task 1: your call ─────────────────────────────┐{X}"]
            for i, label in enumerate(MENU):
                mark = f"{GREEN}❯{X}" if i == self.menu else " "
                look = B if i == self.menu else ""
                foot.append(f" {DIM}│{X} {mark} {look}{label:<42}{X}   {DIM}│{X}")
            foot.append(f" {DIM}└────────────────────────────────────────────────┘{X}")
        colour = SUP if self.to == "supervisor" else CX
        right = f"→ {self.to} "
        left = f" ❯ {self.typed}{B}▌{X}"
        foot += [f"{DIM}{'─' * wide}{X}", f"{left}{' ' * max(1, wide - vis(left) - vis(right))}{colour}{right}{X}",
                 "", f" {B}{YELLOW}▶ {self.tip}{X}"]
        room = rows - len(head) - len(foot)
        body = body[-room:] if room > 0 else []
        lines = head + body + [""] * max(0, room - len(body)) + foot
        sys.stdout.write("\x1b[H" + "\x1b[K\r\n".join(cut(line, cols) for line in lines[:rows]) + "\x1b[K\x1b[J")
        sys.stdout.flush()

    # ---- keys ----
    KEYS = [(b"\x1b[A", "up"), (b"\x1b[B", "down"), (b"\x1bOA", "up"), (b"\x1bOB", "down"),
            (b"\x1bt", "alt+t"), (b"\x1bT", "alt+t"), (b"\r", "enter"), (b"\n", "enter"),
            (b"\x7f", "back"), (b"\x08", "back")]

    def key(self, wait=0.5):
        """The next key. Keys that arrive together (a held arrow) are handed out one by one."""
        if not self.waiting:
            ready, _, _ = select.select([sys.stdin], [], [], wait)
            if not ready:
                return None
            data = os.read(sys.stdin.fileno(), 256)
            while data:
                if data[:1] == b"\x03":
                    raise Quit
                for raw, name in self.KEYS:
                    if data.startswith(raw):
                        self.waiting.append(name)
                        data = data[len(raw):]
                        break
                else:
                    if data[:1] == b"\x1b":
                        if len(data) == 1:
                            self.waiting.append("esc")
                        data = data[1:] if len(data) == 1 else data[3:]     # an unknown key: skip it
                    else:
                        text = data.decode("utf-8", "ignore")[:1]
                        self.waiting.append(text)
                        data = data[len(text.encode()) or 1:]
        return self.waiting.pop(0) if self.waiting else None

    def pause(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.draw()
            self.key(0.1)

    # ---- the story ----
    def done_message(self, said, files, again=""):
        self.chat += ["", f"{SUP}● Supervisor{X}   {said}",
                      f"   {DIM}Alt+T: accept or reject{X}"]
        self.phase = "done"

    def finish_work(self):
        self.chat[1] = f"{DIM}● the worker (Claude Code · sonnet) worked on task 1 for 25 seconds{X}"
        self.done_message("Done boss ✅ The small website is ready. I checked it and it works. I say accept.", "")
        self.tip = "The supervisor told you. Nothing popped up. Type anything (it goes to Codex), or Alt+T."

    def send(self):
        text = self.typed.strip()
        self.typed = ""
        if text == "/tasks":
            self.menu = 0
            self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu."
            return
        if self.to == "Codex":
            if not text:
                return
            self.chat += [("band", text, "Codex"), f"{CX}● Codex{X}   Sure boss 👍 (a sample answer)"]
            self.tip = "That went to Codex. The task still waits. Press Alt+T for the menu."
            return
        text = text or "make the title blue"
        self.chat += [("band", text, "supervisor"), f"{SUP}● Supervisor{X}   On it boss. I told the worker.",
                      f"{CL}◐ the worker is fixing it …{X}"]
        self.tip = "The supervisor passed it to the worker …"
        self.pause(1.8)
        self.chat[-1] = f"{DIM}● the worker fixed it in 8 seconds{X}"
        self.done_message(f"Fixed ✅ \"{text[:40]}\" is done. I checked again, it works. I say accept.", "")
        self.to = "Codex"
        self.tip = "The supervisor told you again. Alt+T: accept or reject."

    def pick(self, row):
        self.menu = None
        if row == 0:
            self.chat += [f"{GREEN}✓ task 1 accepted by you{X}",
                          f"{DIM}job done · the supervisor is closed{X}"]
            self.to, self.typed, self.over = "Codex", "", True
            self.tip = "Accepted. That is the whole thing. Enter = start over · Ctrl+C = quit"
        elif row == 1:
            self.to, self.typed = "supervisor", ""
            self.tip = "Tell the supervisor what is wrong, then Enter. (Enter alone uses a sample.)"
        else:
            self.details = True
            self.tip = "Only if you do not trust it: this is what xframe saw. Any key goes back."

    def step(self, pressed):
        if pressed is None:
            return
        if self.over:
            if pressed == "enter":
                self.start()
            return
        if self.phase == "working":
            if pressed == "enter":
                self.finish_work()
            return
        if self.details:
            self.details, self.menu = False, 2
            self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu."
            return
        if self.menu is not None:
            if pressed == "up":
                self.menu = (self.menu - 1) % len(MENU)
            elif pressed == "down":
                self.menu = (self.menu + 1) % len(MENU)
            elif pressed == "enter":
                self.pick(self.menu)
            elif pressed in ("esc", "alt+t"):
                self.menu = None
                self.tip = "Menu closed. You are back in your chat. Alt+T opens it again."
            return
        if pressed == "alt+t":
            self.menu = 0
            self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu."
        elif pressed == "enter":
            self.send()
        elif pressed == "back":
            self.typed = self.typed[:-1]
        elif pressed == "esc":
            if self.to != "Codex":
                self.to = "Codex"
                self.tip = "You talk to Codex again. Alt+T opens the menu."
        elif len(pressed) == 1 and pressed.isprintable():
            self.typed += pressed
            if self.to == "Codex":
                self.tip = "See? Your letters go to Codex. Nothing is accepted by mistake. Enter sends · Alt+T = menu"


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Run this in a terminal.")
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    demo = Try()
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        while True:
            demo.draw()
            demo.step(demo.key())
    except (Quit, KeyboardInterrupt):
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
