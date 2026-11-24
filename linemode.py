"""Plain line mode for TERM=dumb or when Textual is not installed.

One input() loop. Commands take their argument on the same line, so there
are no menus: /agent ID, /resume 3f2a9c1e.
"""

import asyncio
import time

import agents
from agents import base as events
import sessions
from sessions import ProtocolError
from textsafe import clean, one_line
from version import VERSION
from workspace import SessionStarted, Workspace, relative_time, tilde

HELP = """  /new               start a new conversation
  /agent ID          one of the registered agents (/agent alone lists them)
  /sessions          list saved conversations
  /resume ID         resume by id prefix
  /native            open the agent's own terminal on this conversation
  /exit              leave"""


def show(event):
    if isinstance(event, events.TextDelta):
        print(event.text, end="", flush=True)
    elif isinstance(event, events.Text):
        print()
    elif isinstance(event, events.Tool):
        if event.state != "running" or event.summary:
            print(f"\n  [{event.state}] {event.name} {one_line(event.summary, 100)}".rstrip())
        if event.state == "error" and event.output.strip():
            for line in clean(event.output).splitlines()[:3]:
                print("      " + line)
    elif isinstance(event, events.Notice):
        print(f"\n  {'warning: ' if event.level == 'warn' else ''}{event.text}")
    elif isinstance(event, events.Error):
        print(f"\n  error: {event.text}")
        if event.detail:
            print("      " + event.detail.replace("\n", "\n      "))
    elif isinstance(event, events.Exit):
        print(f"\n  ({'interrupted, ' if event.interrupted else ''}{event.seconds:.1f}s)")


async def turn(ws, prompt):
    streamed = False
    async for event in ws.send(prompt):
        if isinstance(event, SessionStarted):
            continue
        if isinstance(event, events.TextDelta):
            streamed = True
        if isinstance(event, events.Text):
            if not streamed:
                print(event.text, end="")
            streamed = False
        show(event)


def run(db):
    ws = Workspace(db)
    print(f"XFRAME {VERSION}  {tilde(ws.path)}  agent: {ws.name}  (/help)")
    while True:
        try:
            entry = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        command, _, argument = entry.partition(" ")
        argument = argument.strip()
        try:
            if command in ("/exit", "/quit"):
                return
            if command == "/help":
                print(HELP)
            elif command == "/new":
                ws.new_conversation()
                print(f"  new conversation with {ws.name}")
            elif command in ("/agent", "/agents"):
                if not agents.known(argument):
                    print("  /agent " + "  or  /agent ".join(agents.ids()))
                else:
                    ws.set_agent(argument)
                    print(f"  agent: {ws.name}")
            elif command == "/sessions":
                for row in ws.all_sessions()[:20]:
                    print(f"  {row['native_id'][:8]}  {agents.name(row['agent']):<12} "
                          f"{one_line(row['title'], 50):<50}  {relative_time(row['updated'])}")
            elif command == "/resume":
                matches = [r for r in ws.all_sessions() if argument and r["native_id"].startswith(argument)]
                if len(matches) != 1:
                    print("  give a unique id prefix from /sessions")
                else:
                    row = ws.resume(matches[0]["native_id"])
                    print(f"  resumed {agents.name(row['agent'])}: {one_line(row['title'], 60)}")
            elif command == "/native":
                argv, cwd, lock = asyncio.run(ws.prepare_native())
                started = time.monotonic()
                code = sessions.run_native(argv, cwd, tuple(h.fileno() for h in lock.handles))
                ws.finish_native(lock, code, time.monotonic() - started)
                print(f"  returned from {ws.name}, exit {code}")
            elif command.startswith("/"):
                print("  unknown command, /help lists them")
            elif entry:
                try:
                    asyncio.run(turn(ws, entry))
                except KeyboardInterrupt:
                    ws.interrupt()
                    print("\n  interrupted")
        except ProtocolError as exc:
            print(f"  error: {exc}")
