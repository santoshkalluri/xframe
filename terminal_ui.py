"""Terminal menus for the xframe launcher."""

import os
import select
import shutil
import sys
import termios
import tty
import unicodedata
from pathlib import Path


def styled(text, code):
    if os.environ.get("TERM", "dumb") == "dumb" or "NO_COLOR" in os.environ:
        return text
    return f"\033[{code}m{text}\033[0m"


WORDMARK = (
    "██╗  ██╗███████╗██████╗  █████╗ ███╗   ███╗███████╗",
    " ╚██╗██╔╝██╔════╝██╔══██╗██╔══██╗████╗ ████║██╔════╝",
    "  ╚███╔╝ █████╗  ██████╔╝███████║██╔████╔██║█████╗",
    "  ██╔██╗ ██╔══╝  ██╔══██╗██╔══██║██║╚██╔╝██║██╔══╝",
    " ██╔╝ ██╗██║     ██║  ██║██║  ██║██║ ╚═╝ ██║███████╗",
    " ╚═╝  ╚═╝╚═╝     ╚═╝  ╚═╝╚═╝  ╚═╝╚═╝     ╚═╝╚══════╝",
)
SUBTITLE = "AGENT ORCHESTRATION FRAMEWORK"


COMMANDS = {
    "/new": "Start a conversation",
    "/sessions": "Open a saved conversation",
    "/agents": "Choose Claude Code or Codex",
    "/embedded": "Chat inside XFRAME",
    "/native": "Open the agent terminal",
    "/tasks": "Browse tracked tasks",
    "/task": "Create a tracked task",
    "/resume": "Resume a saved conversation",
    "/benchmark": "Browse benchmark trials",
    "/help": "Show workspace commands",
    "/exit": "Leave XFRAME",
}


def symbol(unicode_text, ascii_text):
    encoding = (sys.stdout.encoding or "").lower().replace("-", "")
    return unicode_text if encoding == "utf8" and os.environ.get("TERM") != "dumb" else ascii_text


def fit(text, cells):
    """Keep terminal controls out of labels and truncate at a display-cell boundary."""
    result = []
    used = 0
    for char in str(text):
        if not char.isprintable():
            char = " "
        size = 0 if unicodedata.combining(char) else 1 + (unicodedata.east_asian_width(char) in ("W", "F"))
        if used + size > cells:
            break
        result.append(char)
        used += size
    return "".join(result), used


def workspace_header(version, counts, recent, conversations):
    size = shutil.get_terminal_size()
    width = max(1, size.columns - 4)
    folder = Path.cwd()
    if folder.is_relative_to(Path.home()):
        folder = Path("~") / folder.relative_to(Path.home())
    installed = "   ".join(name for exe, name in (("claude", "Claude Code"), ("codex", "Codex"))
                           if shutil.which(exe)) or "None found on PATH"
    logo_width = max(map(len, WORDMARK))
    full_logo = symbol("█", "") and width >= logo_width and size.lines >= 19
    wide = full_logo and width >= 98
    offset = logo_width + 6
    info = (("Workspace", folder), ("Installed CLIs", installed))
    side = {}
    if wide:
        for row, (label, value) in zip((1, 4), info):
            side[row] = styled(label, "2")
            side[row + 1] = styled(fit(value, width - offset)[0], "1")

    print()
    for i, line in enumerate(WORDMARK if full_logo else ("XFRAME",)):
        right = " " * (offset - len(line)) + side[i] if i in side else ""
        print("  " + styled(line, "1;32") + right)
    if width >= len(SUBTITLE) + len(version) + 3:
        print("  " + styled(SUBTITLE, "32") + "   " + styled(version, "2"))
    else:
        print("  " + version)
    if not wide:
        for label, value in info:
            prefix = f"{label:<16}" if width >= 40 else ""
            print("  " + styled(prefix, "2") + fit(value, width - len(prefix))[0])

    if conversations:
        print("\n  " + styled("Recent conversations", "1") + styled("   /sessions", "36"))
        for item in conversations:
            name = "Claude Code" if item["agent"] == "claude" else "Codex"
            print("  " + styled(f"{name:<13}", "2") + fit(item["title"], width-13)[0])
    elif width >= 70:
        print("\n  " + styled("/embedded", "1;36") + "  Chat in XFRAME      "
              + styled("/native", "1;36") + "  Open the agent terminal")
    if recent:
        summary = f"{counts.get('open', 0)} open  /  {counts.get('closed', 0)} completed"
        print("\n  " + styled("Tasks", "1") + "   " + styled(summary, "2"))
        for task in recent:
            state = "Completed" if task["state"] == "closed" else "Open"
            print("  " + styled(f"{state:<13}", "2") + fit(task["objective"], width-13)[0])
    print()


def workspace_input(mode, agent, active):
    if os.environ.get("TERM", "dumb") == "dumb":
        print(f"  {mode.capitalize()}  {agent or ''}  {(active or '')[:8]}   / commands")
        return input("  > ").strip()
    try:
        from workspace_prompt import read_task
    except ModuleNotFoundError as exc:
        if exc.name != "prompt_toolkit":
            raise
        print("  Install requirements.txt for the docked editor. Enter / for commands.")
        return input("  > ").strip()
    return read_task(mode, agent, active)


def choose(title, labels):
    """Return the selected index, or None when the user goes back."""
    print(f"\n  {styled(title, '1')}")
    if os.environ.get("TERM", "dumb") == "dumb" or not sys.stdin.isatty():
        for i, label in enumerate(labels, 1):
            print(f"  {i}. {label}")
        while True:
            value = input("Number (q to leave): ").strip()
            if value.lower() == "q":
                return None
            if value.isascii() and value.isdecimal() and 1 <= int(value) <= len(labels):
                return int(value) - 1

    index = 0
    # Scroll long lists within the same small menu.
    size = min(8, len(labels), max(1, shutil.get_terminal_size().lines - 5))
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        while True:
            first = min(max(0, index - size + 1), len(labels) - size)
            width = max(1, shutil.get_terminal_size().columns - 1)
            for offset, label in enumerate(labels[first:first + size], first):
                selected = offset == index
                number = f" {offset + 1} "
                prefix = ("  > " if selected else "    ") + number + "  "
                text = fit(label, max(0, width - len(prefix)))[0]
                keycap = styled(number, "1;36" if selected else "2")
                item = prefix[:4] + keycap + "  " + (styled(text, "1") if selected else text)
                print("\033[2K" + item)
            hint = "  Arrows move   Enter selects   q back" if width >= 38 else "  Arrows / Enter / q"
            print("\033[2K" + styled(hint[:width], "2"))
            sys.stdout.flush()
            key = os.read(fd, 1)
            if key in (b"q", b"Q", b"\x04", b""):
                return None
            if key in (b"\r", b"\n"):
                return index
            if key in b"123456789" and int(key) <= len(labels):
                return int(key) - 1
            if key == b"\x1b" and select.select([fd], [], [], 0.1)[0]:
                prefix = os.read(fd, 1)
                if prefix in (b"[", b"O") and select.select([fd], [], [], 0.1)[0]:
                    key = os.read(fd, 1)
                    if key == b"A":
                        index = (index - 1) % len(labels)
                    elif key == b"B":
                        index = (index + 1) % len(labels)
            print(f"\033[{size + 1}A", end="")
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        print(f"\033[{size + 2}A\r\033[J", end="", flush=True)
