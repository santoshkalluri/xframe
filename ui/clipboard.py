"""Copy text to the system clipboard. The first that exists of: wl-copy (Wayland), xclip (X11:
the clipboard and the primary selection), xsel, pbcopy; and always OSC 52 as well (some
terminals take it; Tilix/VTE ignores it, so it is never the only way)."""

import os
import re
import shutil
import subprocess


def commands(env=None):
    """The clipboard programs to run for this environment: [argv, ...] (empty: none found)."""
    env = os.environ if env is None else env
    path = env.get("PATH")
    if env.get("WAYLAND_DISPLAY") and shutil.which("wl-copy", path=path):
        return [["wl-copy"]]
    if env.get("DISPLAY"):
        if shutil.which("xclip", path=path):
            return [["xclip", "-selection", "clipboard"], ["xclip", "-selection", "primary"]]
        if shutil.which("xsel", path=path):
            return [["xsel", "--clipboard", "--input"], ["xsel", "--primary", "--input"]]
    if shutil.which("pbcopy", path=path):
        return [["pbcopy"]]
    return []


def copy(text, env=None):
    """Give text to the clipboard programs (blocking: call it off the screen's loop). Returns the
    programs that took it."""
    done = []
    for argv in commands(env):
        try:
            process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True, env=env)
            process.communicate(text.encode("utf-8"), timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            continue
        done.append(argv[0])
    return done


_PROMPT = re.compile(r"^(❯|\$|>) ")
_TAG = re.compile(r"\s{2,}(→|->) \S.*$|\s{2,}terminal\s*$")


def plain_selection(text, band=False):
    """What a selection copies: no padding at line ends; for a user's band also no "❯ " / "$ "
    marker, no continuation indent and no "→ Codex" / "terminal" tag. Line breaks are kept."""
    out = []
    for index, line in enumerate(text.split("\n")):
        line = line.rstrip()
        if band:
            line = _TAG.sub("", line).rstrip()
            if _PROMPT.match(line):
                line = _PROMPT.sub("", line, count=1)
            elif line.startswith("  "):
                line = line[2:]
        out.append(line)
    return "\n".join(out).strip("\n")
