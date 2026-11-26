#!/usr/bin/env python3
"""A walk-through of how /simple would work, to be looked at before anything is built.

Nothing here is real: no agent runs, nothing is saved. The "replies" are made-up examples.
Run it in a terminal:  python3 ~/xframe/tools/mock_simple.py
"""
import shutil
import sys
import termios
import tty

from mock_phase2 import B, BAND, COLOUR, DIM, GREEN, RED, X, YELLOW, Demo, Quit, cut

LINE = ["Answer in short plain sentences. Lead with the answer.",
        "Explain any hard word. Do not leave out any detail."]


def band(text, agent="Codex", width=78):
    left, right = f" ❯ {text}", f"→ {agent} "
    return f"{BAND}{left}{' ' * max(1, width - len(left) - len(right))}{COLOUR[agent]}{right}{X}"


FRAMES = [
    ("You type a normal message", [
        "You do nothing special. You just type, like today.",
        "",
        band("how does the login check work?"),
    ]),
    ("xframe adds one line before it goes to the agent", [
        f"{B}What you see in xframe{X}",
        "  " + band("how does the login check work?", width=76),
        "",
        f"{B}What Codex really gets{X}",
        "   how does the login check work?",
        f"   {YELLOW}{LINE[0]}{X}   {DIM}← added by xframe{X}",
        f"   {YELLOW}{LINE[1]}{X}      {DIM}← you do not see this{X}",
        "",
        "The yellow line is the only thing xframe adds. Your own words are not changed.",
    ]),
    ("Every message gets it, so it does not fade in a long chat", [
        f"   message 1   how does the login check work?         {YELLOW}+ the line{X}",
        f"   message 2   and where is the password saved?       {YELLOW}+ the line{X}",
        f"   message 3   show me that file                      {YELLOW}+ the line{X}",
        f"   message 40  is it safe?                            {YELLOW}+ the line{X}",
        "",
        "Agents pay most attention to the newest text. So the line is always fresh.",
        "Both agents get it: Codex and Claude Code.",
        f"{DIM}Cost: about 20 extra words per message. Almost nothing.{X}",
    ]),
    ("What changes in the answer  (made-up example, not a real reply)", [
        f"{RED}Without the line{X}",
        "   The authentication flow leverages a bcrypt-based credential verification",
        "   pipeline wherein the submitted plaintext is hashed with the persisted salt",
        "   and compared in constant time against the stored digest (auth.py:42),",
        "   mitigating timing side channels.",
        "",
        f"{GREEN}With the line{X}",
        "   It compares the password you type with a saved, scrambled copy.",
        "   1. You type the password.",
        "   2. It is scrambled the same way as the saved one. (This is called hashing.)",
        "   3. If the two scrambled texts match, you are in.",
        "   The code is in app/auth.py, line 42.",
        "   The compare takes the same time for a right and a wrong password,",
        "   so nobody can guess the password by measuring time.",
        "",
        "Same details. Easier to read.",
    ]),
    ("You control it with one command", [
        f"   {B}/simple{X}              shows if it is on, and the line it uses",
        f"   {B}/simple off{X}          the agents answer in their own style",
        f"   {B}/simple on{X}           back on",
        f"   {B}/simple{X} {DIM}your words{X}   use your own line, for example:",
        f"                        /simple use bullet points, no code unless I ask",
        "",
        "It is ON from the first start. You do not have to do anything.",
        "",
        "The bottom of the screen always tells you:",
        f"   {DIM}Codex week ▰▰▱▱▱▱▱▱▱▱ 18%   Claude Code week ▰▰▰▱▱▱▱▱▱▱ 30%   disk 215 GB free{X}   {GREEN}simple on{X}",
    ]),
    ("What it cannot do", [
        "• It cannot force an agent. Agents follow the line most of the time, not always.",
        "• It works for messages you send from xframe.",
        "  In an agent's own window (Tab + ← or →) xframe adds nothing.",
        "• Your own rule files (CLAUDE.md, AGENTS.md) are not touched.",
        "",
        "If answers are still not simple enough, tell me and I make the line stricter.",
    ]),
]


def draw(index):
    cols, rows = shutil.get_terminal_size()
    title, body = FRAMES[index]
    lines = [f"{DIM} XFRAME · how /simple would work · sample only, nothing is real · q quits{X}", "",
             f" {B}{index + 1} of {len(FRAMES)} · {title}{X}", ""]
    lines += [" " + line for line in body]
    lines += [""] * max(0, rows - 2 - len(lines))
    last = index == len(FRAMES) - 1
    lines = lines[:rows - 2] + [DIM + "─" * (cols - 1) + X,
                                f" {B}{YELLOW}▶ {'Enter = start over' if last else 'Enter = next'}"
                                f"{'   b = back' if index else ''}   q = quit{X}"]
    sys.stdout.write("\x1b[H" + "\x1b[K\r\n".join(cut(line, cols) for line in lines) + "\x1b[K\x1b[J")
    sys.stdout.flush()


def main():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("Run this in a terminal.")
        return
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    keys = Demo()
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[2J")
        index = 0
        while True:
            draw(index)
            pressed = keys.key(0.5)
            if pressed in ("enter", " "):
                index = (index + 1) % len(FRAMES)
            elif pressed == "b" and index:
                index -= 1
    except (Quit, KeyboardInterrupt):
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
