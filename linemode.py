"""Plain line mode for TERM=dumb or when Textual is not installed.

One input() loop. Commands take their argument on the same line, so there
are no menus: /claude or /codex (one command per agent), /resume 3f2a9c1e.
"""

import asyncio
import time

import agents
from agents import base as events
import sessions
from sessions import ProtocolError
from textsafe import clean, one_line, out
from version import VERSION
from workspace import SessionStarted, Workspace, relative_time, tilde

HELP = """  /new               start a new chat
  /AGENT             switch agent: {agents}
  /sessions          list saved chats
  /resume ID         resume by id prefix
  /native            open the agent's own terminal on this conversation
  /trust             show what this folder would load, then trust it or not
  /exit              leave"""


LINE_COMMANDS = {"/new", "/help", "/sessions", "/resume", "/native", "/trust", "/exit", "/quit", "/agent",
                 "/agents"}


def show(event):
    if isinstance(event, events.TextDelta):
        out(event.text, end="", flush=True)
    elif isinstance(event, events.Text):
        out()
    elif isinstance(event, events.Tool):
        if event.state != "running" or event.summary:
            out(f"\n  [{event.state}] {event.name} {one_line(event.summary, 100)}".rstrip())
        if event.state == "error" and event.output.strip():
            for line in clean(event.output).splitlines()[:3]:
                out("      " + line)
    elif isinstance(event, events.Notice):
        out(f"\n  {'warning: ' if event.level == 'warn' else ''}{event.text}")
    elif isinstance(event, events.Error):
        out(f"\n  error: {event.text}")
        if event.detail:
            out("      " + event.detail.replace("\n", "\n      "))
    elif isinstance(event, events.Exit):
        out(f"\n  ({'interrupted, ' if event.interrupted else ''}{event.seconds:.1f}s)")


async def turn(ws, prompt):
    streamed = False
    async for event in ws.send(prompt):
        if isinstance(event, SessionStarted):
            continue
        if isinstance(event, events.TextDelta):
            streamed = True
        if isinstance(event, events.Text):
            if not streamed:
                out(event.text, end="")
            streamed = False
        show(event)


def trust(ws, folder=None):
    import trust as trust_mod
    folder = trust_mod.real(folder or ws.run_folder())
    while True:
        report = ws.trust_report(folder)
        why = []
        fingerprint = ws.screen_fingerprint(report, why)  # the yes is bound to what is shown now
        identity = trust_mod.identity(folder)
        for kind, line in trust_mod.report_lines(folder, report, state=ws.trust_state(folder),
                                                 unbindable=(why[0] if why else True) if fingerprint is None else False):
            out({"detail": "      ", "danger": "      ", "more": "      ", "agent": "  ",
                 "title": "  "}.get(kind, "    ") + line)
        answer = input("  trust it? type yes to record it, anything else keeps asking: ").strip().lower()
        if answer != "yes":
            out("  not trusted")
            return
        if ws.as_shown(folder, fingerprint, identity):
            break
        out("  not recorded: it changed while you were reading. This is what it is now.")
    ws.trust(folder, fingerprint, identity=identity)
    out("  trusted; recorded in XFRAME's database for this folder")


def check_agents(ws):
    """Login and model facts for each agent (line mode has no background: it waits once)."""
    out("  checking agents...", end="", flush=True)
    for key in agents.ids():
        try:
            agents.get(key).check(ws.path)
        except Exception:                      # one broken agent must not stop the others
            pass
    out("\r" + " " * 22 + "\r", end="")
    for key in agents.ids():
        status = ws.status(key)
        out(f"  {status.name} {status.version}  {status.state}"
              + (f": {status.reason}" if status.reason and status.state != "ready" else ""))


def run(db):
    ws = Workspace(db)
    out(f"XFRAME {VERSION}  {tilde(ws.path)}  agent: {ws.name}  (/help)")
    check_agents(ws)
    while True:
        try:
            entry = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            out()
            return
        command, _, argument = entry.partition(" ")
        argument = argument.strip()
        try:
            if command in ("/exit", "/quit"):
                return
            if command == "/help":
                out(HELP.replace("{agents}", "  ".join(agents.commands(LINE_COMMANDS))))
            elif command == "/new":
                ws.new_conversation()
                out(f"  new chat with {ws.name}")
            elif command in ("/agent", "/agents"):
                out(f"  {command} is gone: switch agents with " + " or ".join(agents.commands(LINE_COMMANDS)))
            elif command in agents.commands(LINE_COMMANDS):
                key = agents.commands(LINE_COMMANDS)[command]
                status = ws.status(key)
                if status.state in ("not installed", "not logged in", "cannot start"):
                    out(f"  not switched: {agents.name(key)} is {status.state}"
                        + (f" ({status.reason})" if status.reason else ""))
                else:
                    ws.set_agent(key)
                    out(f"  agent: {ws.name}")
            elif command == "/sessions":
                for row in ws.all_sessions()[:20]:
                    out(f"  {row['native_id'][:8]}  {agents.name(row['agent']):<12} "
                          f"{one_line(row['title'], 50):<50}  {relative_time(row['updated'])}")
            elif command == "/resume":
                matches = [r for r in ws.all_sessions() if argument and r["native_id"].startswith(argument)]
                if len(matches) != 1:
                    out("  give a unique id prefix from /sessions")
                else:
                    row = ws.resume(matches[0]["native_id"])
                    out(f"  resumed {agents.name(row['agent'])}: {one_line(row['title'], 60)}")
            elif command == "/trust":
                trust(ws)
            elif command == "/native":
                argv, cwd, lock = asyncio.run(ws.prepare_native())
                started = time.monotonic()
                code, tail = sessions.run_native(argv, cwd, tuple(h.fileno() for h in lock.handles))
                seconds = time.monotonic() - started
                grew, _ = ws.finish_native(lock, code, seconds)
                what = "continued in" if grew else "opened"
                out(f"  {what} {agents.name(ws.agent)}'s terminal, exit {code}, {seconds:.0f}s"
                      + (", nothing was sent" if grew is False else ""))
            elif command.startswith("/") and not ("/" in command[1:] or "." in command or "~" in command):
                out(f"  {command} is not a command (/help lists them); start with // to send it as a message")
            elif entry:
                if entry.startswith("//"):
                    entry = entry[1:]
                try:
                    asyncio.run(turn(ws, entry))
                except KeyboardInterrupt:
                    ws.interrupt()
                    out("\n  interrupted")
        except ProtocolError as exc:
            out(f"  {str(exc).replace('ctrl+t', '/native').replace(' Answer below.', '')}")
            from workspace import NeedsTrust
            if isinstance(exc, NeedsTrust) and entry and not entry.startswith("/"):
                trust(ws, exc.folder)                       # the question the refusal points to
                if ws.trusted(exc.folder) and input("  send the message now? type yes: ").strip().lower() == "yes":
                    try:
                        asyncio.run(turn(ws, entry))
                    except ProtocolError as again:
                        out(f"  {again}")
