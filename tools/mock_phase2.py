#!/usr/bin/env python3
"""A walk-through of the Phase 2 screen, to be looked at before anything is built.

Nothing here is real: no agent runs, no command runs, nothing is saved. Sample data only.
Run it in a terminal:  python3 ~/xframe/tools/mock_phase2.py
"""
import os
import re
import select
import shutil
import sys
import termios
import time
import tty

X = "\x1b[0m"
B = "\x1b[1m"
DIM = "\x1b[2m"
GREEN = "\x1b[32m"
YELLOW = "\x1b[33m"
RED = "\x1b[31m"
BAND = "\x1b[48;5;237m"
COLOUR = {"Codex": "\x1b[36m", "Claude Code": "\x1b[38;5;208m"}
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
JOB = "add a login page to my app"

TASKS = [
    {"text": "build the login form", "agent": "Codex", "check": "pytest tests/test_form.py", "after": ""},
    {"text": "check the password", "agent": "Codex", "check": "pytest tests/test_password.py", "after": ""},
    {"text": "write the tests", "agent": "Claude Code", "check": "pytest", "after": "1, 2"},
]

# What each try of each task "does": lines the agent prints, its claim, what the check gave.
TRIES = [
    [{"work": ["read app/routes.py", "wrote app/login.py", "wrote templates/login.html"],
      "said": "Done. The form is in app/login.py and the tests pass.",
      "ok": True, "saw": "passed, 4 of 4", "changed": "app/login.py, templates/login.html",
      "detail": ["test_form_shows          passed", "test_form_has_fields     passed",
                 "test_form_posts          passed", "test_form_needs_name     passed"]}],
    [{"work": ["read app/login.py", "wrote app/auth.py", "wrote tests/test_password.py"],
      "said": "Done. Password check added, all tests pass.",
      "ok": False, "saw": "1 FAILED, 2 passed", "changed": "app/auth.py, tests/test_password.py",
      "detail": ["test_right_password      passed", "test_wrong_password      passed",
                 "test_empty_password      FAILED   wanted \"refused\", got a crash"]},
     {"work": ["read your reject note", "fixed app/auth.py (empty password)"],
      "said": "Fixed the empty password case. Tests pass.",
      "ok": True, "saw": "passed, 3 of 3", "changed": "app/auth.py",
      "detail": ["test_right_password      passed", "test_wrong_password      passed",
                 "test_empty_password      passed"]}],
    [{"work": ["read app/login.py, app/auth.py", "wrote tests/test_login_page.py", "ran the tests once"],
      "said": "Done. Seven tests for the whole login page, all pass.",
      "ok": True, "saw": "passed, 14 of 14", "changed": "tests/test_login_page.py",
      "detail": ["tests/test_form.py          4 passed", "tests/test_password.py      3 passed",
                 "tests/test_login_page.py    7 passed"]}],
]
MAX_TRIES = 3


class Quit(Exception):
    pass


def vis(text):
    return len(ANSI.sub("", text))


def cut(text, cols):
    if vis(text) <= cols:
        return text
    out, shown, i = [], 0, 0
    while i < len(text) and shown < cols:
        code = ANSI.match(text, i)
        if code:
            out.append(code.group())
            i = code.end()
            continue
        out.append(text[i])
        shown += 1
        i += 1
    return "".join(out) + X


class Demo:
    def __init__(self):
        self.reset()

    def reset(self):
        self.chat = []          # str, or ("band", text, agent) for the owner's own message
        self.card = []          # the box at the end of the chat that waits for a key
        self.tasks = []         # filled when the list is approved
        self.typed = ""
        self.hint = ""
        self.clock = 0

    # ---- drawing ----
    def band(self, text, agent, cols):
        left = f" ❯ {text}"
        right = f"→ {agent} "
        gap = max(1, cols - len(left) - len(right))
        return f"{BAND}{left}{' ' * gap}{COLOUR[agent]}{right}{X}"

    def panel(self, cols):
        if not self.tasks:
            return []
        done = sum(task["state"] == "accepted" for task in self.tasks)
        left = f" ─ job · {JOB} "
        right = f" {done} of {len(self.tasks)} accepted ─"
        lines = [DIM + left + "─" * max(0, cols - 1 - len(left) - len(right)) + right + X]
        for number, task in enumerate(self.tasks, 1):
            state = task["state"]
            if state == "working":
                mark, note = YELLOW + "◐", f"{YELLOW}working {self.clock // 60}m {self.clock % 60:02d}s"
            elif state == "review":
                mark, note = B + "◆", f"{B}waits for you"
            elif state == "accepted":
                mark, note = GREEN + "✓", f"{GREEN}accepted by you"
            elif state == "cut":
                mark, note = RED + "!", f"{RED}cut off, not restarted"
            elif state == "failed":
                mark, note = RED + "✗", f"{RED}failed, no tries left"
            else:
                mark, note = DIM + "·", DIM + task["wait"]
            tries = f"{DIM}   try {task['try']} of {MAX_TRIES}{X}" if task["try"] > 1 else ""
            lines.append(f"   {mark}{X} {number}  {task['text']:<24}{COLOUR[task['agent']]}{task['agent']:<14}{X}"
                         f"{note}{X}{tries}")
        return lines

    def draw(self):
        cols, rows = shutil.get_terminal_size()
        head = f"{DIM} XFRAME · Phase 2 screen demo · sample data · no agent runs, nothing is saved · q quits{X}"
        body = []
        for item in self.chat:
            body.append(self.band(item[1], item[2], cols) if isinstance(item, tuple) else item)
        if self.card:
            body += [""] + self.card
        panel = self.panel(cols)
        foot = [DIM + "─" * (cols - 1) + X, f" ❯ {self.typed}\x1b[7m \x1b[0m",
                f" {B}{YELLOW}▶ {self.hint}{X}" if self.hint else ""]
        room = max(0, rows - 1 - len(panel) - len(foot))
        body = body[-room:] if room else []
        body += [""] * (room - len(body))
        lines = ([head] + body + panel + foot)[:rows]
        sys.stdout.write("\x1b[H" + "\x1b[K\r\n".join(cut(line, cols) for line in lines) + "\x1b[K\x1b[J")
        sys.stdout.flush()

    # ---- keys ----
    def key(self, wait):
        ready, _, _ = select.select([sys.stdin], [], [], wait)
        if not ready:
            return None
        data = os.read(sys.stdin.fileno(), 64)
        if data in (b"\x03", b"q", b"Q"):
            raise Quit
        if data == b"\x1b":
            return "esc"
        if data in (b"\r", b"\n"):
            return "enter"
        if data.startswith(b"\x1b"):
            return "other"
        return data[:1].decode("ascii", "replace").lower()

    def ask(self, keys, hint):
        self.hint = hint
        while True:
            self.draw()
            pressed = self.key(0.5)
            if pressed in keys:
                self.hint = ""
                return pressed

    def pause(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.draw()
            self.key(0.1)

    # ---- the story ----
    def waits(self):
        """The grey words for tasks that are not started yet."""
        turn_given = False
        for task in self.tasks:
            if task["state"] != "waiting":
                continue
            if task["after"] and not all(self.tasks[int(n) - 1]["state"] == "accepted"
                                         for n in task["after"].split(", ")):
                task["wait"] = f"locked until {task['after']} are accepted"
            elif not turn_given and not any(t["state"] in ("working", "review") for t in self.tasks):
                task["wait"], turn_given = "next", True
            else:
                task["wait"] = "waits its turn (one job per folder)"

    def work(self, index, attempt, watch=()):
        task = self.tasks[index]
        agent = task["agent"]
        task["state"] = "working"
        self.waits()
        self.chat += ["", f" {COLOUR[agent]}● {agent}{X}{DIM} · task {index + 1} · try {task['try']}{X}"]
        lines, shown, start, length = attempt["work"], 0, time.time(), 4.5
        while True:
            passed = time.time() - start
            if passed >= length:
                break
            self.clock = int(passed * 28)
            while shown < len(lines) and passed >= (shown + 1) * length / (len(lines) + 1):
                self.chat.append(f"   {DIM}{lines[shown]}{X}")
                shown += 1
            self.draw()
            pressed = self.key(0.1)
            if pressed in watch:
                return pressed
        return None

    def review_card(self, index, attempt):
        task = self.tasks[index]
        agent = task["agent"]
        colour = GREEN if attempt["ok"] else RED
        return [
            f" {B}◆ task {index + 1} waits for you · {task['text']}{X}",
            f"   {COLOUR[agent]}{agent} said{X}".ljust(30 + len(COLOUR[agent]) + len(X))
            + f"{attempt['said']}   {DIM}(a claim, not checked){X}",
            f"   xframe saw".ljust(30) + f"{task['check']}  →  {colour}{attempt['saw']}{X}   {DIM}(xframe ran it){X}",
            f"   changed".ljust(30) + attempt["changed"],
            f"   {DIM}a accept  ·  r reject and try again (try {task['try']} of {MAX_TRIES})  ·  v view the work{X}",
        ]

    def view(self, index, attempt):
        task = self.tasks[index]
        agent = task["agent"]
        colour = GREEN if attempt["ok"] else RED
        keep = self.chat, self.card, self.tasks
        self.chat = ["", f" {B}task {index + 1} · {task['text']} · try {task['try']}{X}", "",
                     f" {B}files changed{X} {DIM}(xframe saw them change){X}"]
        self.chat += [f"   {name.strip()}" for name in attempt["changed"].split(",")]
        self.chat += ["", f" {B}check command, run by xframe{X}   {task['check']}"]
        self.chat += [f"   {colour if 'FAILED' in line or attempt['ok'] else ''}{line}{X}" for line in attempt["detail"]]
        self.chat += ["", f" {B}what {agent} did{X} {DIM}(xframe saw this){X}"]
        self.chat += [f"   {line}" for line in attempt["work"]]
        self.chat += ["", f" {B}what {agent} said{X} {DIM}(a claim, not checked){X}", f"   \"{attempt['said']}\""]
        self.card, self.tasks = [], []
        self.ask({"enter", "esc", "v", " "}, "press Enter to go back")
        self.chat, self.card, self.tasks = keep

    def do_task(self, index):
        """Runs one task until the owner accepts it. False = the job stops here."""
        task = self.tasks[index]
        agent = task["agent"]
        while True:
            attempt = TRIES[index][min(task["try"], len(TRIES[index])) - 1]
            watch = ("k",) if index == 2 and not task.get("was_cut") else ()
            if watch:
                self.hint = "press k to pull the plug now (shows a crash), or just wait"
            if self.work(index, attempt, watch) == "k":
                self.hint = ""
                if not self.crash(index):
                    return False
                continue
            self.hint = ""
            self.chat.append(f"   {COLOUR[agent]}{agent}:{X} {attempt['said']}")
            task["state"] = "review"
            self.waits()
            self.card = self.review_card(index, attempt)
            while True:
                pressed = self.ask({"a", "r", "v"}, "your call:  a = accept   r = reject   v = view the work")
                if pressed != "v":
                    break
                self.view(index, attempt)
            self.card = []
            if pressed == "a":
                task["state"] = "accepted"
                self.chat.append(f" {GREEN}✓ task {index + 1} accepted by you.{X}")
                self.waits()
                return True
            if task["try"] >= MAX_TRIES:
                task["state"] = "failed"
                self.chat.append(f" {RED}✗ task {index + 1} rejected. No tries left: it is marked failed "
                                 f"and the tasks after it stay locked.{X}")
                return False
            task["try"] += 1
            self.chat.append(f" {RED}✗ task {index + 1} rejected by you.{X} Sent back to {agent} "
                             f"(try {task['try']} of {MAX_TRIES}). The first try is kept.")

    def crash(self, index):
        task = self.tasks[index]
        agent = task["agent"]
        sys.stdout.write("\x1b[2J\x1b[H\r\n  xframe was killed.\r\n\r\n  $ xframe\r\n")
        sys.stdout.flush()
        time.sleep(2.2)
        task["state"], task["was_cut"] = "cut", True
        self.chat.append(f" {RED}! xframe was closed while task {index + 1} was running "
                         f"({agent}, {self.clock // 60}m {self.clock % 60:02d}s in).{X} Nothing was restarted.")
        self.card = [
            f" {B}! task {index + 1} was cut off · {task['text']}{X}",
            f"   {agent} may have changed files before it stopped. xframe does not start it again by itself.",
            f"   {DIM}s start it again  ·  l leave it for now{X}",
        ]
        pressed = self.ask({"s", "l"}, "your call:  s = start it again   l = leave it")
        self.card = []
        if pressed == "l":
            self.chat.append(f" {DIM}Left as it is. It stays in /tasks until you come back.{X}")
            return False
        task["try"] += 1
        self.chat.append(f" {DIM}Started again by you (try {task['try']} of {MAX_TRIES}; the cut-off try is kept).{X}")
        return True

    def play(self):
        self.reset()
        self.typed = f"/tasks {JOB}"
        self.ask({"enter"}, "this is what you would type. Press Enter to send it")
        self.chat.append(("band", self.typed, "Codex"))
        self.typed = ""
        self.card = [f" {COLOUR['Codex']}◐ Codex{X} is making the list…"]
        self.pause(1.6)
        self.card = [f" {COLOUR['Codex']}● Codex{X}   plan for \"{JOB}\""]
        for number, task in enumerate(TASKS, 1):
            after = f"(after {task['after']})" if task["after"] else ""
            self.card.append(f"   {number}  {task['text']:<22}{after:<14}{COLOUR[task['agent']]}{task['agent']:<14}{X}"
                             f"{DIM}check:{X} {task['check']}")
        self.card.append(f"   {DIM}Enter start (this also allows the 3 check commands)  ·  e edit  ·  Esc drop{X}")
        while True:
            pressed = self.ask({"enter", "e", "esc"}, "the agent made this list. Enter = start   e = edit   Esc = drop")
            if pressed != "e":
                break
            self.card[-1] = f"   {DIM}(edit: here you would change a line, the agent, or a check. Not in this demo.){X}"
        if pressed == "esc":
            self.card = []
            self.chat.append(f" {DIM}List dropped. Nothing ran.{X}")
            return
        self.card = []
        self.chat.append(f" {GREEN}✓ You approved the list and its 3 check commands.{X}")
        self.tasks = [dict(task, state="waiting", wait="", **{"try": 1}) for task in TASKS]
        self.waits()
        for index in range(len(self.tasks)):
            if not self.do_task(index):
                return
        self.chat += ["", f" {GREEN}{B}✓ job done · 3 of 3 accepted by you.{X}"]

    def run(self):
        while True:
            self.play()
            self.ask({"enter"}, "end of the demo. Enter = play again   q = quit")


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Run this in a terminal.")
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        Demo().run()
    except (Quit, KeyboardInterrupt):
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
