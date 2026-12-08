"""First-start instructions shared by the terminal, plain mode and shell."""

import shlex

import agents
import redact
from agents.discovery import short_path
from textsafe import one_line


# Display name, install command and public documentation.
INSTALL = {
    "claude": ("Claude Code", "npm install -g @anthropic-ai/claude-code", "https://code.claude.com/docs/en/setup"),
    "codex": ("Codex", "npm install -g @openai/codex", "https://developers.openai.com/codex/cli/"),
}

WATCH = "Full-screen xframe keeps looking and continues as soon as an agent is ready."
API = "No subscription? F2 sets up an API provider (it still needs one of the two programs installed)."
# Plain mode and the shell have no F2.
API_SHELL = "No subscription? `xframe provider add` sets up an API provider (it still needs one of the two programs installed)."


def fact(status):
    state = status.state
    path = status.path
    name, install, docs = INSTALL.get(status.id, (status.name, "", ""))
    reason = ""
    if state == "not installed":
        state, step = "not found", install
    elif state in ("cannot start", "did not answer"):
        reason = redact.text(status.reason.removeprefix("cannot start: "))    # its own words may hold a key
        state, step = "cannot start", install
    elif state in ("not logged in", "login failed") and status.id in INSTALL:
        binary = status.id
        if status.outside_path:
            shown = short_path(path)
            binary = "~/" + shlex.quote(shown[2:]) if shown.startswith("~/") else shlex.quote(path)
        args = agents.get(status.id).login_args
        state, step = "not signed in", f"{binary} {args}"
    elif state == "ready":
        step = "Send a message."
    elif state == "checking":
        step = "Wait for the check to finish."
    elif state == "native only":
        state, step = "found, native terminal only", install
    elif state == "login unknown":
        state, step = "found, could not check sign-in", "Check your sign-in and run /setup again."
    elif state == "limit reached":
        step = status.reason
    else:
        step = status.reason or "Check again with /setup."
    return dict(id=status.id, name=name, state=state, reason=one_line(reason), path=path, next_step=step, docs=docs)


def lines(facts, width=80, screen=True):
    """Pairs of text and style role. Commands have their own complete line. screen=False: plain
    mode and the shell, where F2 does nothing."""
    has_command = any(row["state"] in ("not found", "cannot start", "not signed in", "found, native terminal only")
                      for row in facts)
    yield ("Agent setup · run commands in another terminal" if has_command else "Agent setup"), "heading"
    for row in facts:
        state, step = row["state"], row["next_step"]
        if state == "ready":
            location = short_path(row["path"]) if row["path"] else ""
            yield f"{row['name']} · ready  {location}".rstrip(), "ready"
        else:
            role = {"not found": "missing", "cannot start": "error"}.get(state, "waiting")
            if state == "not signed in":
                state = "found, not signed in"
                if row["path"]:
                    state += "  " + short_path(row["path"])
            elif state == "cannot start":
                state = f"found but cannot start: {row['reason']}"
            yield one_line(f"{row['name']} · {state}", width), role
        if step:
            yield "  " + step, "plain"
    yield WATCH, "plain"
    yield (API if screen else API_SHELL), "plain"


def text(facts):
    return "\n".join(line for line, _ in lines(facts, screen=False))


def inspect(ws):
    for key in agents.ids():
        adapter = agents.get(key)
        if key in INSTALL:
            adapter.refresh_installation(ws.run_folder(), ws.status(key).state, manual=True)
        else:
            adapter.check_once(ws.run_folder())
    return [fact(ws.status(key)) for key in agents.ids()]
