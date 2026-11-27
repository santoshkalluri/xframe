#!/usr/bin/env python3
"""Try it yourself: a really big job run by the supervisor. Nothing here is real.

No agent runs, nothing is saved. All text and numbers are made-up samples.
Run it in a terminal:  python3 ~/xframe/tools/mock_big.py
"""
import shutil
import sys
import termios
import tty

from mock_card import CL, CX, SUP, Quit, Try
from mock_phase2 import B, DIM, GREEN, RED, X, YELLOW, cut, vis

JOB = "find security bugs in shop-backend"
SMALL = "fix the typo on the login page"
FILES = 2340
FACT = "\x1b[97m"           # xframe's own lines: plain bright, no agent's colour

STAGES = [
    ("1", "map the code, list the risky parts", "Codex · sol"),
    ("2", "hunt: login, sessions, passwords", "Claude · opus"),
    ("3", "hunt: payments, orders, refunds", "Codex · sol"),
    ("4", "hunt: file upload, admin pages", "Claude · sonnet"),
]

# what the panel shows at each moment: (state per stage, tasks done, of, sent back, blocked accepts)
MOMENTS = [
    (["working", "waits", "waits", "waits"], 0, 19, 0, 0),
    (["done", "working", "waits", "waits"], 6, 19, 1, 1),
    (["done", "done", "needs you", "waits"], 12, 19, 1, 1),
    (["done", "done", "done", "working"], 16, 19, 2, 1),
    (["done", "done", "done", "done"], 19, 19, 2, 1),
]

MENUS = {
    "plan": ("the supervisor's plan", ["start", "edit: tell the supervisor what to change",
                                       "change who works and who checks", "drop"]),
    "who": ("who works and who checks", ["the supervisor picks (as now)", "the other model checks every stage",
                                         "I pick each worker myself"]),
    "small": ("a small job", ["start with one agent", "use the team anyway", "drop"]),
    "off": ("one thing needs you", ["keep it as an open lead", "let the worker try once more", "drop it", "details"]),
    "end": ("the job: your call", ["accept", "reject: tell the supervisor what to fix", "details (check it yourself)"]),
}

# kind, where, what, why
BUGS = [
    ("yes", "payments", "a refund can be bigger than the order", "xframe ran the proof · pass rule by Claude, not the worker"),
    ("yes", "login", "a password reset link works twice", "xframe ran the proof · pass rule by Codex, not the worker"),
    ("seen", "upload", "a file can be saved outside its folder", "xframe saw it happen · not yet checked as a real bug"),
]
MARK = {"yes": f"{GREEN}✓ confirmed {X}", "seen": f"{CL}◐ reproduced{X}", "lead": f"{YELLOW}◆ open lead {X}"}

# folder, files in it, opened, read by an agent, really tested
PARTS = [
    ("login/", 212, 212, 198, 150), ("payments/", 380, 301, 240, 210), ("upload/", 96, 88, 80, 60),
    ("admin/", 290, 140, 90, 40), ("everything else", 888, 829, 410, 150),
    ("billing/legacy/", 164, 0, 0, 0), ("vendor/", 310, 0, 0, 0),
]


class Big(Try):
    def start(self):
        self.chat = [f"{DIM}Two samples: a really big job, and a small one.{X}"]
        self.to = "Codex"
        self.typed = ""
        self.menu = None            # (which menu, selected row) or None
        self.view = None            # "off" | "end": a details page is open
        self.over = False
        self.phase = "choose"       # choose, reading, planned, running, off, end
        self.big = True
        self.moment = 0
        self.extra = False          # billing/legacy was looked at after his reject
        self.lead = None            # what he did with the claim that was off: "lead", "again", "drop"
        self.who = MENUS["who"][1][0]
        self.tip = "Press 1 for the really big job, or 2 for the small job."

    def begin(self, big):
        self.big = big
        job = JOB if big else SMALL
        count = f"{FILES:,} files" if big else "it opens what the job needs"
        self.chat = [("band", f"/team {job}", "team"),
                     f"{SUP}◐ the supervisor is reading the code first …{X}  {DIM}({count}){X}"]
        self.phase = "reading"
        self.tip = "The supervisor looks at the code before it plans. Press Enter: time passes."

    # ---- numbers (all from the sample "record") ----
    def parts(self):
        return [(n, a, a, a - 14, a - 74) if n == "billing/legacy/" and self.extra else (n, a, b, c, d)
                for n, a, b, c, d in PARTS]

    def bugs(self):
        out = list(BUGS)
        if self.extra:
            out.append(("yes", "billing", "an old invoice page needs no login",
                        "xframe ran the proof · pass rule by Codex, not the worker"))
        if self.lead in ("lead", "again"):
            out.append(("lead", "orders", "SQL injection in the order search",
                        "signs in the code · the proof did not show it (3 runs)"))
        return out

    def counted(self):
        bugs, parts = self.bugs(), self.parts()
        kinds = [sum(b[0] == k for b in bugs) for k in ("yes", "seen", "lead")]
        tested = sum(p[4] for p in parts)
        never = ", ".join(p[0] for p in parts if p[2] == 0)
        first = f"{kinds[0]} confirmed · {kinds[1]} reproduced · {kinds[2]} open lead{'s' if kinds[2] != 1 else ''}"
        return first, f"really tested {tested:,} of {FILES:,} files · never opened: {never}"

    # ---- drawing ----
    def plan_box(self):
        out = [f" {B}the supervisor's plan · {JOB}{X}   {DIM}(made after reading the code: {FILES:,} files, 14 parts){X}"]
        for number, what, who in STAGES:
            out.append(f"   stage {number}  {what:<38} {who}")
        out += [f"   {DIM}who works and who checks: {self.who}{X}",
                f"   {DIM}the supervisor accepts or rejects each task itself · xframe blocks an accept when a check failed{X}",
                f"   {DIM}a bug counts only when xframe ran a proof whose pass rule was not written by the worker{X}"]
        return out

    def panel(self, wide):
        states, done, of, back, blocked = MOMENTS[self.moment]
        title = f" ─ team · {JOB} "
        right = f" {done} of {of} tasks · {done - back} accepted by the supervisor · {back} sent back ─"
        out = [f"{DIM}{title}{'─' * max(1, wide - vis(title) - vis(right))}{right}{X}"]
        for (number, what, who), state in zip(STAGES, states):
            if state == "needs you" and self.lead:
                state = "working"
            mark, colour = {"done": ("✓", GREEN), "working": ("◐", CL), "waits": ("·", DIM),
                            "needs you": ("⚠", YELLOW)}[state]
            said = {"done": "done · the supervisor accepted it", "working": "working", "waits": "waits its turn",
                    "needs you": "one thing needs you · its other tasks go on"}[state]
            out.append(f"   {colour}{mark}{X} stage {number}  {what:<38} {who:<16} {colour}{said}{X}")
        if blocked:
            out.append(f"   {FACT}▪ xframe{X} {DIM}blocked {blocked} accept: the check had failed → back to the worker{X}")
        return out

    def details(self):
        if self.view == "off":
            return [f" {B}details · the claim that is off{X}",
                    f"   the worker said      SQL injection in the order search (payments/orders/search.py)",
                    f"   the proof            python3 proofs/order_sqli.py",
                    f"   the pass rule        written by Claude, not by the worker",
                    f"   xframe ran it        3 times  →  {RED}did not show it{X}   {DIM}(the order list came back normal){X}",
                    f"   signs in the code    search.py line 88 builds the query from the typed text",
                    f"   the supervisor says  keep it as an open lead"]
        out = [f" {B}details · {JOB}{X}   {DIM}every number here is counted by xframe from its own record{X}",
               f" {B}bugs{X}"]
        for kind, where, what, why in self.bugs():
            out.append(f"   {MARK[kind]}  {where:<9} {what:<40} {DIM}{why}{X}")
        out.append(f" {B}files{X}                {'in it':>6} {'opened':>8} {'read by an agent':>18} {'really tested':>15}"
                   f"   {DIM}(really tested = a test or a proof ran on it){X}")
        for name, inside, opened, read, tested in self.parts():
            never = f"   {RED}never opened{X}" if opened == 0 else ""
            out.append(f"   {name:<19} {inside:>6} {opened:>8} {read:>18} {tested:>15}{never}")
        out += [f" {B}words against facts{X}",
                f"   Claude · sonnet said \"I ran the tests\" 2 times · xframe saw a test run 1 time",
                f"   the supervisor tried to accept 1 task whose check had failed · xframe blocked it",
                f" {B}used{X}   3 h 10 min · Claude 2.9M tokens (0.5M of it loading its setup) · Codex tokens: {YELLOW}unknown{X}",
                f" {DIM}xframe can stop: an accept when a check failed, the job itself · "
                f"xframe can only notice: commands run, files touched{X}"]
        return out

    def draw(self):
        cols, rows = shutil.get_terminal_size()
        wide = min(cols - 1, 132)
        head = [f"{DIM} XFRAME · try it: a really big job · sample only, nothing is real · Ctrl+C quits{X}", ""]
        body = []
        for line in self.chat:
            body.append(self.band(line[1], line[2], wide) if isinstance(line, tuple) else " " + line)
        foot = []
        if self.view:
            foot += [""] + self.details()
        elif self.menu is not None:
            which, row = self.menu
            title, labels = MENUS[which]
            if which in ("plan", "who"):
                foot += [""] + self.plan_box()
            foot += ["", f" {DIM}┌─ {title} {'─' * (47 - len(title))}┐{X}"]
            for i, label in enumerate(labels):
                mark = f"{GREEN}❯{X}" if i == row else " "
                look = B if i == row else ""
                foot.append(f" {DIM}│{X} {mark} {look}{label:<44}{X}   {DIM}│{X}")
            foot.append(f" {DIM}└──────────────────────────────────────────────────┘{X}")
        if self.big and self.phase in ("running", "off", "end") and not self.view:
            foot += [""] + self.panel(wide)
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

    # ---- the story ----
    def says(self, *lines, hint, facts=()):
        self.chat += ["", f"{SUP}● Supervisor{X}   {lines[0]}"]
        self.chat += [f"               {line}" for line in lines[1:]]
        for n, fact in enumerate(facts):
            self.chat.append((f"{FACT}▪ xframe{X}       " if n == 0 else "               ") + fact)
        self.chat.append(f"   {DIM}Alt+T: {hint}{X}")

    def time_passes(self):
        if self.phase == "reading" and not self.big:
            self.chat[1] = f"{DIM}● the supervisor read the code for 20 seconds · it opened 3 files{X}"
            self.says("Boss, this is small: one word in one file.", "One agent is enough. No team needed.",
                      hint="start it with one agent")
            self.phase = "planned"
            self.tip = "It did not split a small job. Alt+T to start it."
        elif self.phase == "reading":
            self.chat[1] = f"{DIM}● the supervisor read the code for 4 minutes · {FILES:,} files in 14 parts{X}"
            self.says("Plan ready boss: 4 stages.", hint="see the plan and start it")
            self.phase = "planned"
            self.tip = "Nothing popped up. Type anything (it goes to Codex), or Alt+T to see the plan."
        elif self.phase == "running" and not self.big:
            self.chat[-1] = f"{DIM}● Claude · sonnet worked for 40 seconds{X}"
            self.phase = "end"
            self.says("Done boss ✅ The typo is fixed.", hint="accept or reject",
                      facts=["the check passed · 1 file changed: templates/login.html"])
            self.tip = "The supervisor's words, then xframe's own facts. Alt+T: accept or reject."
        elif self.phase == "running":
            self.moment += 1
            if self.moment == 1:
                self.tip = ("The supervisor wanted to accept a task whose check failed. xframe blocked it. "
                            "Nobody asked you. Enter: time passes.")
            elif self.moment == 2:
                self.says("Boss, one thing needs you. A worker says there is a bug in orders.",
                          "The proof did not show it, but there are signs in the code. I say keep it as an open lead.",
                          hint="keep it, try again or drop it")
                self.phase = "off"
                self.tip = "You are asked ONLY because something is off. Press Alt+T."
            elif self.moment == 4:
                self.end_message()
            else:
                self.tip = "Still working. You can chat with Codex meanwhile. Enter: time passes."
        elif self.phase == "off":
            self.tip = "This one waits for you. Press Alt+T."

    def end_message(self):
        self.phase = "end"
        words = ("I looked at billing/legacy too: one more bug there, confirmed." if self.extra else
                 "Two parts were never opened, so I cannot say anything about them.")
        self.says("Done boss ✅ The worst one is the refund bug in payments. I would fix that first.", words,
                  hint="accept or reject", facts=self.counted())
        self.tip = "One message for the whole job: the supervisor's words, then xframe's own numbers. Press Alt+T."

    def send(self):
        text = self.typed.strip()
        self.typed = ""
        if text == "/tasks":
            self.open_menu()
            return
        if self.phase == "choose":
            if text in ("1", "2"):
                self.begin(text == "1")
            return
        if self.to == "supervisor" and not self.big:
            text = text or "a sample"
            self.chat += [("band", text, "supervisor"), f"{SUP}● Supervisor{X}   On it boss.",
                          f"{DIM}● Claude · sonnet worked for 15 seconds{X}"]
            self.to = "Codex"
            self.says("Fixed ✅ I changed it the way you said.", hint="accept or reject",
                      facts=["the check passed · 1 file changed: templates/login.html"])
            self.tip = "The supervisor told you again. Alt+T: accept or reject."
            return
        if self.to == "supervisor":
            text = text or "look at billing/legacy too"
            self.chat += [("band", text, "supervisor"), f"{SUP}● Supervisor{X}   On it boss. A worker is on it.",
                          f"{CL}◐ a worker is on it …{X}"]
            self.tip = "The supervisor passed it to a worker …"
            self.pause(1.8)
            self.chat[-1] = f"{DIM}● a worker looked at billing/legacy/ for 22 minutes · 164 files{X}"
            self.extra, self.to = True, "Codex"
            self.end_message()
            self.tip = "The supervisor told you again, and xframe counted again. Alt+T: accept or reject."
            return
        if not text:
            self.time_passes()
            return
        self.chat += [("band", text, "Codex"), f"{CX}● Codex{X}   Sure boss 👍 (a sample answer)"]
        self.tip = "That went to Codex. The job goes on by itself. Enter (empty line): time passes."

    def open_menu(self):
        which = {"planned": "plan" if self.big else "small", "off": "off", "end": "end"}.get(self.phase)
        if which is None:
            self.tip = "Nothing waits for you right now. Enter: time passes."
            return
        self.menu = (which, 0)
        self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu (nothing is lost)."

    def pick(self, which, row):
        self.menu = None
        if which == "who":
            self.who = MENUS["who"][1][row]
            self.menu = ("plan", 2)
            self.tip = "Changed (see the plan above). Now pick start."
        elif which in ("plan", "small"):
            label = MENUS[which][1][row]
            if label.startswith("start"):
                self.chat += [f"{GREEN}✓ started by you{X}"]
                self.phase = "running"
                if not self.big:
                    self.chat.append(f"{CL}◐ Claude · sonnet is working …{X}")
                self.tip = "It runs. You are free. Type to Codex, or press Enter: time passes."
            elif label.startswith("change who"):
                self.menu = ("who", 0)
                self.tip = "Three ways to pick models. ↑ ↓ and Enter."
            elif label == "drop":
                self.chat += [f"{DIM}dropped by you · nothing ran{X}"]
                self.over = True
                self.tip = "Dropped. Enter = start over · Ctrl+C = quit"
            else:
                self.chat += [f"{DIM}(sample only: this row is not played out here){X}"]
                self.tip = "Sample only. Alt+T opens the menu again."
        elif which == "off":
            if row == 3:
                self.view = "off"
                self.tip = "This is what xframe saw. Any key goes back."
                return
            self.lead = ("lead", "again", "drop")[row]
            self.chat += [(f"{DIM}◆ kept as an open lead by you (it stays in the end report){X}",
                           f"{DIM}↻ the worker tries that proof once more (your call){X}",
                           f"{DIM}✗ claim dropped by you{X}")[row]]
            self.phase = "running"
            self.tip = "Done. The job goes on. Enter: time passes."
        else:
            if row == 0:
                self.chat += [f"{GREEN}✓ job accepted by you{X}", f"{DIM}job done · the supervisor is closed{X}"]
                self.over = True
                self.tip = "Accepted. That is the whole thing. Enter = start over · Ctrl+C = quit"
            elif row == 1:
                self.to = "supervisor"
                sample = "look at billing/legacy too" if self.big else "a sample"
                self.tip = f"Tell the supervisor what is missing, then Enter. (Enter alone: \"{sample}\")"
            elif self.big:
                self.view = "end"
                self.tip = "Only if you want to check: xframe's own record. Any key goes back."
            else:
                self.chat += [f"{DIM}(sample only: the small job has no details page here){X}"]

    def step(self, pressed):
        if pressed is None:
            return
        if self.over:
            if pressed == "enter":
                self.start()
            return
        if self.phase == "choose":
            if pressed in ("1", "2"):
                self.begin(pressed == "1")
            return
        if self.view:
            which = self.view
            self.view, self.menu = None, (which, len(MENUS[which][1]) - 1)
            self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu (nothing is lost)."
            return
        if self.menu is not None:
            which, row = self.menu
            count = len(MENUS[which][1])
            if pressed == "up":
                self.menu = (which, (row - 1) % count)
            elif pressed == "down":
                self.menu = (which, (row + 1) % count)
            elif pressed == "enter":
                self.pick(which, row)
            elif pressed in ("esc", "alt+t"):
                self.menu = ("plan", 2) if which == "who" else None
                self.tip = "Menu closed. Nothing is lost. Alt+T opens it again."
            return
        if pressed == "alt+t":
            self.open_menu()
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


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Run this in a terminal.")
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    demo = Big()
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
