"""Plain line mode for TERM=dumb or when Textual is not installed.

One input() loop. Commands take their argument on the same line, so there
are no menus: /agent codex, /resume 3f2a9c1e.
"""

import asyncio
import time

import embedded
import sessions
from sessions import NAMES, ProtocolError
from textsafe import clean, one_line
from version import VERSION
from workspace import SessionStarted, Workspace, relative_time, tilde

HELP = """  /new               start a new conversation
  /agent NAME        claude or codex
  /sessions          list saved conversations
  /resume ID         resume by id prefix
  /native            open the agent's own terminal on this conversation
  /exit              leave"""


def show(event):
    if isinstance(event, embedded.TextDelta):
        print(event.text, end="", flush=True)
    elif isinstance(event, embedded.Text):
        print()
    elif isinstance(event, embedded.Tool):
        if event.state != "running" or event.summary:
            print(f"\n  [{event.state}] {event.name} {one_line(event.summary, 100)}".rstrip())
        if event.state == "error" and event.output.strip():
            for line in clean(event.output).splitlines()[:3]:
                print("      " + line)
    elif isinstance(event, embedded.Notice):
        print(f"\n  {'warning: ' if event.level == 'warn' else ''}{event.text}")
    elif isinstance(event, embedded.Error):
        print(f"\n  error: {event.text}")
        if event.detail:
            print("      " + event.detail.replace("\n", "\n      "))
    elif isinstance(event, embedded.Exit):
        print(f"\n  ({'interrupted, ' if event.interrupted else ''}{event.seconds:.1f}s)")


async def turn(ws, prompt):
    streamed = False
    async for event in ws.send(prompt):
        if isinstance(event, SessionStarted):
            continue
        if isinstance(event, embedded.TextDelta):
            streamed = True
        if isinstance(event, embedded.Text):
            if not streamed:
                print(event.text, end="")
            streamed = False
        show(event)


def run(db):
    ws = Workspace(db)
    print(f"XFRAME {VERSION}  {tilde(ws.path)}  agent: {NAMES[ws.agent]}  (/help)")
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
                print(f"  new conversation with {NAMES[ws.agent]}")
            elif command in ("/agent", "/agents"):
                if argument not in NAMES:
                    print("  /agent claude  or  /agent codex")
                else:
                    ws.set_agent(argument)
                    print(f"  agent: {NAMES[argument]}")
            elif command == "/sessions":
                for row in ws.all_sessions()[:20]:
                    print(f"  {row['native_id'][:8]}  {NAMES.get(row['agent'], row['agent']):<12} "
                          f"{one_line(row['title'], 50):<50}  {relative_time(row['updated'])}")
            elif command == "/resume":
                matches = [r for r in ws.all_sessions() if argument and r["native_id"].startswith(argument)]
                if len(matches) != 1:
                    print("  give a unique id prefix from /sessions")
                else:
                    row = ws.resume(matches[0]["native_id"])
                    print(f"  resumed {NAMES[row['agent']]}: {one_line(row['title'], 60)}")
            elif command == "/native":
                argv, cwd, lock = asyncio.run(ws.prepare_native())
                started = time.monotonic()
                code = sessions.run_native(argv, cwd, tuple(h.fileno() for h in lock.handles))
                ws.finish_native(lock, code, time.monotonic() - started)
                print(f"  returned from {NAMES[ws.agent]}, exit {code}")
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
