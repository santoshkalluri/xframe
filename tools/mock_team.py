#!/usr/bin/env python3
"""A walk-through of team mode, step A (a supervisor agent plus workers), before anything is built.

Nothing here is real: no agent runs, nothing is saved. All text and numbers are made-up samples.
Run it in a terminal:  python3 ~/xframe/tools/mock_team.py
"""
import shutil
import sys
import termios
import tty

from mock_phase2 import B, BAND, COLOUR, DIM, GREEN, RED, X, YELLOW, Demo, Quit, cut

CX, CL = COLOUR["Codex"], COLOUR["Claude Code"]
SUP = "\x1b[35m"            # the supervisor's colour in this mock


def band(text, to="supervisor", width=96):
    left, right = f" ❯ {text}", f"→ {to} "
    return f"{BAND}{left}{' ' * max(1, width - len(left) - len(right))}{SUP}{right}{X}"


FRAMES = [
    ("You start a team and pick who does what", [
        band("/team add a login page to my app", to="team"),
        "",
        f"{B}who is the supervisor?{X}   {DIM}(it questions you, plans, and reviews){X}",
        f" {GREEN}❯ Claude Code · opus 5.5{X}        {DIM}week 35% used{X}",
        f"   Claude Code · sonnet 5.5      {DIM}week 35% used{X}",
        f"   Codex · gpt-6.2-sol           {DIM}week 0% used{X}",
        "",
        f"{B}who may work?{X}   {DIM}(space ticks, enter is done){X}",
        f"   [x] Codex · gpt-6.2-sol       {DIM}good at: small edits, shell work · cheap{X}",
        f"   [x] Claude Code · sonnet 5.5  {DIM}good at: tests, careful reading · medium{X}",
        f"   [ ] Claude Code · opus 5.5    {DIM}good at: hard design · costly{X}",
        f"   [ ] let the supervisor pick from all of them",
    ]),
    ("The supervisor questions you first, with proof", [
        f"{SUP}● Supervisor{X} {DIM}Claude Code · opus 5.5 · looked at the folder, changed nothing{X}",
        "   Before I plan, three things:",
        "   1. You said \"my app\". I see two: app/ (Flask) and old_app/ (Django). Which one?",
        f"      {DIM}proof: app/main.py line 3 \"from flask import Flask\" · old_app/manage.py exists{X}",
        "   2. There is already a login form in app/templates/login.html. Replace it or finish it?",
        f"      {DIM}proof: the file is 41 lines and has no password field{X}",
        "   3. Where do the passwords live? I found no database setup.",
        f"      {DIM}a guess, not a fact: you may want a simple file for now{X}",
        "",
        band("app/ only. finish the form. a simple file is fine"),
        "",
        f"{SUP}● Supervisor{X}  Clear. I have what I need. Here is the plan.",
    ]),
    ("The plan: each task has a worker, and the reason for that worker", [
        f"{SUP}● Supervisor{X}   plan for \"add a login page to my app\"",
        f"   1  Finish app/templates/login.html: add the password field and the submit button.",
        f"      {CX}Codex · gpt-6.2-sol{X}          {DIM}why: a small edit in one file; the cheapest that can do it{X}",
        f"      {DIM}check:{X} grep -q 'type=\"password\"' app/templates/login.html",
        f"   2  Add check_password() in app/auth.py, reading users from users.txt.",
        f"      {CX}Codex · gpt-6.2-sol{X}          {DIM}why: plain code, clear rule; cheap{X}",
        f"      {DIM}check:{X} python3 -m pytest tests/test_auth.py",
        f"   3  Write tests for the whole login page (after 1, 2).",
        f"      {CL}Claude Code · sonnet 5.5{X}     {DIM}why: tests need careful reading of both files; worth medium cost{X}",
        f"      {DIM}check:{X} python3 -m pytest",
        f"   {DIM}Enter start (also allows the 3 checks)  ·  e edit  ·  w change a worker  ·  Esc drop{X}",
    ]),
    ("While it runs: the panel shows the team", [
        f"{CX}● Codex · task 1 · try 1{X}",
        f"   {DIM}read app/templates/login.html{X}",
        f"   {DIM}edited app/templates/login.html{X}",
        "",
        f"{DIM} ─ team · add a login page to my app ─────────────────────────── 0 of 3 accepted ─{X}",
        f"   {SUP}supervisor{X}  Claude Code · opus 5.5     {DIM}waiting for task 1 to end{X}",
        f"   {YELLOW}◐{X} 1  finish the login form     {CX}Codex · gpt-6.2-sol{X}        {YELLOW}working 0m 40s{X}",
        f"   {DIM}·{X} 2  add check_password()      {CX}Codex · gpt-6.2-sol{X}        {DIM}waits its turn{X}",
        f"   {DIM}·{X} 3  write the tests           {CL}Claude Code · sonnet 5.5{X}   {DIM}locked until 1, 2 are accepted{X}",
    ]),
    ("A task ends: the supervisor reviews it first, from xframe's facts. You still decide", [
        f"{B}◆ task 2 waits for you · add check_password() in app/auth.py{X}",
        f"   {CX}Codex said{X}          Done. check_password() added, all tests pass.        {DIM}(a claim){X}",
        f"   xframe saw          python3 -m pytest tests/test_auth.py  →  {RED}1 failed{X}        {DIM}(xframe ran it){X}",
        f"   changed             app/auth.py, tests/test_auth.py",
        f"   {SUP}supervisor says{X}     {RED}reject{X}: the empty-password test fails (auth.py line 12 has no check",
        f"                       for an empty string). Note for Codex is ready.          {DIM}(advice){X}",
        f"   used                Codex 48k tokens · supervisor 21k tokens",
        "",
        f"   {DIM}a accept  ·  r reject with the supervisor's note  ·  n write your own note  ·  v view the work{X}",
    ]),
    ("The end: what is done, what is not, and who used how much", [
        f"{GREEN}{B}✓ team done · 3 of 3 accepted by you.{X}",
        "",
        f"{SUP}● Supervisor{X}  summary",
        "   • Done: the login form has a password field (task 1, check passed).",
        "   • Done: check_password() reads users.txt; empty passwords are refused (task 2, 2 tries).",
        "   • Done: 9 tests for the login page, all pass when xframe runs them (task 3).",
        "   • Not done: passwords are stored as plain text in users.txt. You said a simple file is fine.",
        "   • Open question: do you want the old Django app removed?",
        "",
        f"{B}usage{X}",
        f"   {SUP}supervisor{X}  Claude Code · opus 5.5      96k tokens   {DIM}briefing, plan, 4 reviews{X}",
        f"   {CX}Codex · gpt-6.2-sol{X}                    131k tokens   {DIM}tasks 1, 2 (3 tries){X}",
        f"   {CL}Claude Code · sonnet 5.5{X}                74k tokens   {DIM}task 3 (1 try){X}",
    ]),
    ("What this first step does not do yet", [
        "• Workers cannot ask the supervisor questions in the middle of a task.   (step B)",
        "• The supervisor cannot change the plan once it runs.                    (step C)",
        "• Only one worker works at a time.                                       (step D)",
        "",
        "And what stays true:",
        "• The supervisor only advises. Accept and reject are yours.",
        "• xframe's own check is the judge of facts, not the agents' opinions.",
        "• There is no usage limit. You see who used how much, per task and at the end.",
        "• Each supervisor review is one more agent turn. In your home folder that is a big turn.",
    ]),
]


def draw(index):
    cols, rows = shutil.get_terminal_size()
    title, body = FRAMES[index]
    lines = [f"{DIM} XFRAME · team mode, step A · sample only, nothing is real · q quits{X}", "",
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
