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
FILES = 2340

# stage, what, who works, who checks
STAGES = [
    ("1", "map the code, list the risky parts", "Codex · sol", ""),
    ("2", "hunt: login, sessions, passwords", "Claude · opus", "Codex checks"),
    ("3", "hunt: payments, orders, refunds", "Codex · sol", "Claude checks"),
    ("4", "hunt: file upload, admin pages", "Claude · sonnet", "Codex checks"),
]

# what the panel shows at each moment: (state per stage, tasks done, of, sent back, files looked at)
MOMENTS = [
    (["working", "waits", "waits", "waits"], 0, 19, 0, 0),
    (["done", "working", "working", "working"], 5, 19, 0, 420),
    (["done", "done", "needs you", "working"], 12, 19, 1, 1130),
    (["done", "done", "working", "working"], 15, 19, 2, 1390),
    (["done", "done", "done", "done"], 19, 19, 2, 1570),
]

PLAN_MENU = ["start", "edit: tell the supervisor what to change", "drop"]
OFF_MENU = ["drop this claim", "let the worker try once more", "details"]
END_MENU = ["accept", "reject: tell the supervisor what to fix", "details (check it yourself)"]

BUGS = [
    ("ok", "login", "a password reset link works twice", "xframe ran proofs/reset_twice.py: it shows the bug"),
    ("ok", "payments", "a refund can be bigger than the order", "xframe ran proofs/refund_over.py: it shows the bug"),
    ("ok", "upload", "a file can be saved outside its folder", "xframe ran proofs/upload_path.py: it shows the bug"),
    ("claim", "sessions", "an old login stays valid after logout", "the worker gave no proof that runs"),
    ("gone", "orders", "SQL injection in the order search", "its proof failed 3 times when xframe ran it"),
]

# folder, files looked at, files in it
LOOKED = [
    ("login/", 212, 212), ("payments/", 301, 380), ("upload/", 88, 96), ("admin/", 140, 290),
    ("everything else", 829, 888), ("billing/legacy/", 0, 164), ("vendor/", 0, 310),
]


def bar(part, whole, width=10):
    full = round(width * part / whole) if whole else 0
    return "▰" * full + "▱" * (width - full)


class Big(Try):
    def start(self):
        self.chat = [("band", f"/team {JOB}", "team"),
                     f"{SUP}◐ the supervisor is reading the code first …{X}  {DIM}({FILES:,} files){X}"]
        self.to = "Codex"
        self.typed = ""
        self.menu = None            # (which menu, selected row) or None
        self.view = None            # "plan" | "off" | "end": a details page is open
        self.over = False
        self.phase = "reading"      # reading, planned, running, off, end
        self.moment = 0
        self.extra = False          # billing/legacy was looked at after his reject
        self.dropped = None         # what he did with the claim that was off
        self.tip = "Press Enter: time passes."

    # ---- drawing ----
    def plan_box(self):
        out = [f" {B}the supervisor's plan · {JOB}{X}"]
        for number, what, who, check in STAGES:
            out.append(f"   stage {number}  {what:<38} {who:<16} {DIM}{check}{X}")
        out += [f"   {DIM}stages 2, 3 and 4 run side by side · each in its own copy of the code{X}",
                f"   {DIM}rule: a bug counts only with a proof that xframe can run itself{X}"]
        return out

    def panel(self, wide):
        states, done, of, back, looked = MOMENTS[self.moment]
        if self.extra:
            looked += 164
        title = f" ─ team · {JOB} "
        right = f" {done} of {of} tasks · {done - back} accepted by the supervisor · {back} sent back ─"
        out = [f"{DIM}{title}{'─' * max(1, wide - vis(title) - vis(right))}{right}{X}"]
        for (number, what, who, _), state in zip(STAGES, states):
            if state == "needs you" and self.dropped:
                state = "working"
            mark, colour = {"done": ("✓", GREEN), "working": ("◐", CL), "waits": ("·", DIM),
                            "needs you": ("⚠", YELLOW)}[state]
            said = {"done": "done · the supervisor accepted it", "working": "working", "waits": "waits its turn",
                    "needs you": "one thing needs you · the rest goes on"}[state]
            out.append(f"   {colour}{mark}{X} stage {number}  {what:<38} {who:<16} {colour}{said}{X}")
        out.append(f"   {DIM}looked at {bar(looked, FILES)} {looked:,} of {FILES:,} files{X}")
        return out

    def details(self, wide):
        if self.view == "off":
            return [f" {B}details · the claim that is off{X}",
                    f"   the worker said      SQL injection in the order search (payments/orders/search.py)",
                    f"   its proof            python3 proofs/order_sqli.py",
                    f"   xframe ran it        3 times  →  {RED}failed 3 times{X}   {DIM}(the order list came back normal){X}",
                    f"   Codex checked it     \"I could not make it work either\"",
                    f"   the supervisor says  drop it"]
        out = [f" {B}details · {JOB}{X}", f" {B}bugs{X}"]
        for kind, where, what, why in BUGS:
            if kind == "gone" and self.dropped != "drop":
                continue
            mark = {"ok": f"{GREEN}✓ proven    {X}", "claim": f"{YELLOW}◆ claim only{X}", "gone": f"{DIM}✗ dropped   {X}"}[kind]
            out.append(f"   {mark}  {where:<9} {what:<40} {DIM}{why}{X}")
        if self.extra:
            out.append(f"   {GREEN}✓ proven    {X}  {'billing':<9} {'an old invoice page needs no login':<40} "
                       f"{DIM}xframe ran proofs/invoice_open.py: it shows the bug{X}")
        out.append(f" {B}looked at{X}  {DIM}(from xframe's own record, not from what the agents say){X}")
        for folder, part, whole in LOOKED:
            if folder == "billing/legacy/" and self.extra:
                part = whole
            never = f"   {RED}never opened{X}" if part == 0 else ""
            out.append(f"   {folder:<16} {bar(part, whole)} {part:>4} of {whole:<4}{never}")
        out += [f" {B}words against facts{X}",
                f"   Claude · sonnet said \"I ran the tests\" 2 times · xframe saw a test run 1 time",
                f" {DIM}used: 3 h 10 min · 4.1M tokens · 19 tasks: 17 accepted by the supervisor, 2 sent back{X}"]
        return out

    def draw(self):
        cols, rows = shutil.get_terminal_size()
        wide = min(cols - 1, 132)
        head = [f"{DIM} XFRAME · try it: a really big job · sample only, nothing is real · Ctrl+C quits{X}", ""]
        body = []
        for line in self.chat:
            body.append(self.band(line[1], line[2], wide) if isinstance(line, tuple) else " " + line)
        foot = []
        if self.view == "plan":
            foot += [""] + self.plan_box()
        elif self.view:
            foot += [""] + self.details(wide)
        elif self.menu is not None:
            which, row = self.menu
            rows_, title = {"plan": (PLAN_MENU, "the supervisor's plan"), "off": (OFF_MENU, "one thing needs you"),
                            "end": (END_MENU, "the job: your call")}[which]
            if which == "plan":
                foot += [""] + self.plan_box()
            foot += ["", f" {DIM}┌─ {title} {'─' * (47 - len(title))}┐{X}"]
            for i, label in enumerate(rows_):
                mark = f"{GREEN}❯{X}" if i == row else " "
                look = B if i == row else ""
                foot.append(f" {DIM}│{X} {mark} {look}{label:<44}{X}   {DIM}│{X}")
            foot.append(f" {DIM}└──────────────────────────────────────────────────┘{X}")
        if self.phase in ("running", "off", "end") and not self.view:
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
    def says(self, *lines, hint):
        self.chat += ["", f"{SUP}● Supervisor{X}   {lines[0]}"]
        self.chat += [f"               {line}" for line in lines[1:]]
        self.chat.append(f"   {DIM}Alt+T: {hint}{X}")

    def time_passes(self):
        if self.phase == "reading":
            self.chat[1] = f"{DIM}● the supervisor read the code for 4 minutes · {FILES:,} files in 14 parts{X}"
            self.says("Plan ready boss: 4 stages, 3 workers side by side.", hint="see the plan and start it")
            self.phase = "planned"
            self.tip = "Nothing popped up. Type anything (it goes to Codex), or Alt+T to see the plan."
        elif self.phase == "running":
            self.moment += 1
            if self.moment == 1:
                self.tip = "Stage 1 is done. The supervisor accepted it. Nobody asked you. Enter: time passes."
            elif self.moment == 2:
                self.says("Boss, one thing needs you. A worker says there is a bug in orders,",
                          "but its proof failed 3 times when xframe ran it. I say drop it.",
                          hint="drop it or let it try again")
                self.phase = "off"
                self.tip = "You are asked ONLY because something is off. The other work goes on. Press Alt+T."
            elif self.moment == 4:
                self.end_message()
            else:
                self.tip = "Still working. You can chat with Codex meanwhile. Enter: time passes."
        elif self.phase == "off":
            self.tip = "This one waits for you. Press Alt+T. (The other stages keep working.)"

    def end_message(self):
        self.phase = "end"
        proven = 4 if self.extra else 3
        looked = 1570 + (164 if self.extra else 0)
        missing = "vendor/." if self.extra else "billing/legacy/ and vendor/."
        self.says(f"Done boss ✅ {proven} bugs are proven. 1 more is only a claim, with no proof.",
                  f"We looked at {looked:,} of {FILES:,} files. Never opened: {missing}",
                  hint="accept or reject")
        self.tip = "One message for the whole job. Alt+T: accept, reject, or details."

    def send(self):
        text = self.typed.strip()
        self.typed = ""
        if text == "/tasks":
            self.open_menu()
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
            self.tip = "The supervisor told you again, with the new numbers. Alt+T: accept or reject."
            return
        if not text:
            self.time_passes()
            return
        self.chat += [("band", text, "Codex"), f"{CX}● Codex{X}   Sure boss 👍 (a sample answer)"]
        self.tip = "That went to Codex. The big job goes on by itself. Enter (empty line): time passes."

    def open_menu(self):
        which = {"planned": "plan", "off": "off", "end": "end"}.get(self.phase)
        if which is None:
            self.tip = "Nothing waits for you right now. Enter: time passes."
            return
        self.menu = (which, 0)
        self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu (nothing is lost)."

    def pick(self, which, row):
        self.menu = None
        if which == "plan":
            if row == 0:
                self.chat += [f"{GREEN}✓ plan started by you{X}"]
                self.phase = "running"
                self.tip = "It runs. You are free. Type to Codex, or press Enter: time passes."
            elif row == 1:
                self.chat += [f"{DIM}(sample: here you would tell the supervisor what to change in the plan){X}"]
                self.tip = "Sample only. Alt+T opens the plan again."
            else:
                self.chat += [f"{DIM}plan dropped by you · nothing ran{X}"]
                self.over = True
                self.tip = "Dropped. Enter = start over · Ctrl+C = quit"
        elif which == "off":
            if row == 2:
                self.view = "off"
                self.tip = "This is what xframe saw. Any key goes back."
                return
            self.dropped = "drop" if row == 0 else "again"
            self.chat += [f"{DIM}✗ claim dropped by you{X}" if row == 0 else
                          f"{DIM}↻ the worker tries that proof once more (your call){X}"]
            self.phase = "running"
            self.tip = "Done. The job goes on. Enter: time passes."
        else:
            if row == 0:
                self.chat += [f"{GREEN}✓ job accepted by you{X}", f"{DIM}job done · the supervisor is closed{X}"]
                self.over = True
                self.tip = "Accepted. That is the whole thing. Enter = start over · Ctrl+C = quit"
            elif row == 1:
                self.to = "supervisor"
                self.tip = "Tell the supervisor what is missing, then Enter. (Enter alone: \"look at billing/legacy too\")"
            else:
                self.view = "end"
                self.tip = "Only if you want to check: xframe's own facts. Any key goes back."

    def step(self, pressed):
        if pressed is None:
            return
        if self.over:
            if pressed == "enter":
                self.start()
            return
        if self.view:
            which = self.view
            self.view, self.menu = None, (which, 2)
            self.tip = "↑ ↓ and Enter pick a row. Esc closes the menu (nothing is lost)."
            return
        if self.menu is not None:
            which, row = self.menu
            count = 3
            if pressed == "up":
                self.menu = (which, (row - 1) % count)
            elif pressed == "down":
                self.menu = (which, (row + 1) % count)
            elif pressed == "enter":
                self.pick(which, row)
            elif pressed in ("esc", "alt+t"):
                self.menu = None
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
