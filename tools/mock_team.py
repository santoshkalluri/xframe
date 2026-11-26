#!/usr/bin/env python3
"""A walk-through of team mode, version 1 (a supervisor agent plus workers), before anything is built.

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
        f"{B}who is the supervisor?{X}   {DIM}(in version 1 it makes the plan and picks the workers){X}",
        f" {GREEN}❯ Claude Code · opus 5.5{X}        {DIM}week 35% used{X}",
        f"   Claude Code · sonnet 5.5      {DIM}week 35% used{X}",
        f"   Codex · gpt-6.2-sol           {DIM}week 0% used{X}",
        "",
        f"{B}who may work?{X}   {DIM}(space ticks, enter is done){X}",
        f"   [x] Codex · gpt-6.2-sol       {DIM}your note: small edits, shell work · cheap{X}",
        f"   [x] Claude Code · sonnet 5.5  {DIM}your note: tests, careful reading · medium{X}",
        f"   [ ] Claude Code · opus 5.5    {DIM}your note: hard design · costly{X}",
        "",
        f"{DIM}The notes are yours: you write them once and can change them any time.{X}",
    ]),
    ("The plan: each task has a worker, and the reason for that worker", [
        f"{SUP}● Supervisor{X}   plan for \"add a login page to my app\"",
        f"   1  Finish app/templates/login.html: add the password field and the submit button.",
        f"      {CX}Codex · gpt-6.2-sol{X}          {DIM}why: a small edit in one file; the cheapest that can do it{X}",
        f"      {DIM}check:{X} grep -q 'type=\"password\"' app/templates/login.html",
        f"   2  Add check_password() in app/auth.py, reading users from users.txt.",
        f"      {CX}Codex · gpt-6.2-sol{X}          {DIM}why: plain code, clear rule; cheap{X}",
        f"      {DIM}check:{X} python3 -m pytest tests/test_auth.py",
        f"   3  Write more tests for the whole login page (after 1, 2).",
        f"      {CL}Claude Code · sonnet 5.5{X}     {DIM}why: tests need careful reading of both files; worth medium cost{X}",
        f"      {DIM}check:{X} python3 -m pytest",
        "",
        f"   {DIM}Enter start  ·  e edit  ·  w change a worker  ·  Esc drop{X}",
        f"   {YELLOW}Enter also LOCKS the 3 checks: from then on a worker cannot change them.{X}",
    ]),
    ("While it runs: the panel shows the team", [
        f"{CX}● Codex · task 1 · try 1{X}",
        f"   {DIM}read app/templates/login.html{X}",
        f"   {DIM}edited app/templates/login.html{X}",
        "",
        f"{DIM} ─ team · add a login page to my app ─────────────────────────── 0 of 3 accepted ─{X}",
        f"   {SUP}supervisor{X}  Claude Code · opus 5.5     {DIM}made the plan{X}",
        f"   {YELLOW}◐{X} 1  finish the login form     {CX}Codex · gpt-6.2-sol{X}        {YELLOW}working 0m 40s{X}",
        f"   {DIM}·{X} 2  add check_password()      {CX}Codex · gpt-6.2-sol{X}        {DIM}waits its turn{X}",
        f"   {DIM}·{X} 3  write more tests          {CL}Claude Code · sonnet 5.5{X}   {DIM}locked until 1, 2 are accepted{X}",
    ]),
    ("A task ends: xframe's facts first, then the worker's own report next to them", [
        f"{B}◆ task 2 waits for you · add check_password() in app/auth.py{X}",
        f"   xframe saw          python3 -m pytest tests/test_auth.py  →  {RED}1 failed{X}        {DIM}(xframe ran it){X}",
        f"   changed             app/auth.py",
        f"   {CX}Codex reported{X}      tests run: yes · all passed: yes · done: yes       {DIM}(its own short report){X}",
        f"   {RED}does not match{X}      Codex says all passed; xframe saw 1 failed       {DIM}← counted for Codex{X}",
        f"   used                Codex 48k tokens",
        "",
        f"   {DIM}a accept  ·  r reject and try again  ·  v view the work{X}",
        "",
        "Every worker ends with the same three short answers. xframe compares them with what it saw.",
        "That is how you learn which model tells you things that are not true.",
    ]),
    ("A worker cannot make a check pass by changing the check", [
        f"{B}◆ task 3 waits for you · write more tests for the whole login page{X}",
        f"   xframe saw          python3 -m pytest  →  passed                          {DIM}(xframe ran it){X}",
        f"   {RED}! tampered{X}          the worker changed tests/test_auth.py, a file the locked check",
        f"                       of task 2 depends on. This does {B}not{X} count as passed.",
        f"   changed             tests/test_auth.py, tests/test_login_page.py",
        f"   {CL}Claude Code reported{X} tests run: yes · all passed: yes · done: yes",
        "",
        f"   {DIM}a accept anyway  ·  r reject and try again  ·  v view the work (shows what was changed){X}",
    ]),
    ("Who told the truth: counted from your own jobs", [
        band("/team record", to="xframe"),
        "",
        f"{B}report against what xframe saw{X}   {DIM}(only tasks that had a check){X}",
        f"   {CX}Codex · gpt-6.2-sol{X}           14 tasks   matched 12   {RED}did not match 2{X}   tampered 0",
        f"   {CL}Claude Code · sonnet 5.5{X}       3 tasks   {DIM}not enough tasks yet to say anything{X}",
        f"   {CL}Claude Code · opus 5.5{X}         0 tasks   {DIM}no data{X}",
        "",
        f"{DIM}These are plain counts, not a ranking. Easy and hard tasks are not the same,{X}",
        f"{DIM}so xframe shows the numbers and leaves the judgement to you.{X}",
    ]),
    ("What version 1 does not do yet (next versions, in this order)", [
        "• The supervisor questions you before it plans, with proof.              (version 2)",
        "• The supervisor reviews each task and advises accept or reject.         (version 3)",
        "• The team's plan and your decisions are kept as its memory.             (version 4)",
        "• Workers ask the supervisor; the supervisor changes the plan.           (later)",
        "• Several workers at the same time.                                      (last)",
        "",
        "And what stays true in every version:",
        "• Accept and reject are yours.",
        "• xframe's own check is the judge of facts, not what an agent says.",
        "• Normal chats and normal /tasks jobs keep working exactly as today.",
    ]),
]


def draw(index):
    cols, rows = shutil.get_terminal_size()
    title, body = FRAMES[index]
    lines = [f"{DIM} XFRAME · team mode, version 1 · sample only, nothing is real · q quits{X}", "",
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
