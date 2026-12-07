"""Open a command in a new terminal window, of the kind XFRAME itself runs in.

Each terminal has a template: a list of arguments in which "{command}" is the whole command
as ONE shell-quoted string (for terminals that take a string), "{argv}" is the command as
separate arguments, and "{cwd}" is the folder. Placeholders are filled in AFTER the template
is split into arguments, so a folder or a session name can never add an argument or a
command: it is one argument, or it is quoted inside {command}.

XFRAME_TERMINAL overrides the choice with a template of your own, for example
    XFRAME_TERMINAL='tilix -w {cwd} -e {command}'
    XFRAME_TERMINAL='gnome-terminal --window -- {argv}'

The flags were read from each program's --help on the build machine where it was installed
(Tilix 1.9, GNOME Terminal 3.x, kitty); the others follow their documentation.
"""

import private_files
import os
import shlex
import shutil
import subprocess
import time


class NoTerminal(RuntimeError):
    """No terminal window can be opened here; the text says why."""


# (name, how XFRAME knows it runs in it, template). Order matters: the first that matches.
KNOWN = [
    ("tmux", lambda env: bool(env.get("TMUX")), ["tmux", "new-window", "-c", "{cwd}", "{command}"]),
    ("Tilix", lambda env: bool(env.get("TILIX_ID")), ["tilix", "--working-directory={cwd}", "-e", "{command}"]),
    ("kitty", lambda env: bool(env.get("KITTY_WINDOW_ID")), ["kitty", "--directory", "{cwd}", "{argv}"]),
    ("WezTerm", lambda env: bool(env.get("WEZTERM_PANE")) or env.get("TERM_PROGRAM") == "WezTerm",
     ["wezterm", "start", "--cwd", "{cwd}", "--", "{argv}"]),
    ("Alacritty", lambda env: bool(env.get("ALACRITTY_WINDOW_ID") or env.get("ALACRITTY_SOCKET")),
     ["alacritty", "--working-directory", "{cwd}", "-e", "{argv}"]),
    ("Konsole", lambda env: bool(env.get("KONSOLE_VERSION")), ["konsole", "--workdir", "{cwd}", "-e", "{argv}"]),
    ("GNOME Terminal", lambda env: bool(env.get("GNOME_TERMINAL_SERVICE") or env.get("GNOME_TERMINAL_SCREEN")),
     ["gnome-terminal", "--window", "--working-directory={cwd}", "--", "{argv}"]),
    ("xterm", lambda env: bool(env.get("XTERM_VERSION")), ["xterm", "-e", "{argv}"]),
]
LAST_RESORT = ("x-terminal-emulator", ["x-terminal-emulator", "-e", "{argv}"])
HOW_TO = "set XFRAME_TERMINAL, for example XFRAME_TERMINAL='tilix -e {command}'"


def detect(env=None):
    """(name, template) of the terminal to open a window in. Raises NoTerminal with the reason."""
    env = os.environ if env is None else env
    own = env.get("XFRAME_TERMINAL", "").strip()
    if own:
        try:
            template = shlex.split(own)
        except ValueError as exc:
            raise NoTerminal(f"XFRAME_TERMINAL cannot be read ({exc})") from None
        if not any("{command}" in t or t == "{argv}" for t in template):
            raise NoTerminal("XFRAME_TERMINAL has no {command} or {argv} in it")
        return "XFRAME_TERMINAL", template
    for name, here, template in KNOWN:
        if here(env):
            if name != "tmux" and not graphical(env):
                continue
            if shutil.which(template[0], path=env.get("PATH")) is None:
                raise NoTerminal(f"XFRAME runs in {name}, but `{template[0]}` is not on PATH; {HOW_TO}")
            return name, template
    if not graphical(env):
        raise NoTerminal(f"there is no graphical display here (DISPLAY and WAYLAND_DISPLAY are not set); {HOW_TO}")
    if shutil.which(LAST_RESORT[0], path=env.get("PATH")):
        return LAST_RESORT
    raise NoTerminal(f"the terminal XFRAME runs in is not one it knows; {HOW_TO}")


def graphical(env):
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def fill(template, argv, cwd):
    """The terminal's argument list with the placeholders filled in (see the module text)."""
    out = []
    for token in template:
        if token == "{argv}":
            out.extend(argv)
            continue
        out.append(token.replace("{cwd}", cwd).replace("{command}", shlex.join(argv)))
    return out


def launch(template, argv, cwd, env=None):
    """Start the terminal with the command; do not wait for the window (many terminals hand it
    to a running instance and return at once). A terminal that fails within a moment raises
    NoTerminal with its own first line of error."""
    command = fill(template, argv, cwd)
    with private_files.temporary_file() as errors:
        try:
            process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=errors, start_new_session=True)
        except OSError as exc:
            raise NoTerminal(f"`{command[0]}` could not start ({exc.strerror or exc}); {HOW_TO}") from None
        deadline = time.monotonic() + 1.5
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.returncode:
            errors.seek(0)
            said = next((line.strip() for line in errors.read().decode("utf-8", "replace").splitlines()
                         if line.strip()), "")
            raise NoTerminal(f"`{command[0]}` failed (exit {process.returncode})"
                             + (f": {said[:160]}" if said else "") + f"; {HOW_TO}")
    return command
