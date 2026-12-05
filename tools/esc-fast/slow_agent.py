#!/usr/bin/env python3
"""Run the repo's stand-ins with a visible pause after a stop request."""
import os
from pathlib import Path
import signal
import sys
import time

sys.path.insert(0, os.environ["ESC_FAKE_DIR"])
import fakeagent

DELAY = float(os.environ.get("ESC_FAKE_DELAY", ".6"))


def mark(name):
    path = Path(os.environ["ESC_MARKS"]) / name
    path.write_text(str(time.monotonic_ns()))


def hang(stubborn=False):
    def stop(_signal, _frame):
        mark("stop-claude")
        time.sleep(DELAY)
        sys.exit(0)

    signal.signal(signal.SIGTERM, stop)
    mark("ready-claude")
    while True:
        signal.pause()


original_turn = fakeagent.appserver_turn


def codex_turn(out, stop, thread, turn, mode):
    def emit(method, **params):
        out({"method": method, "params": {"threadId": thread, "turnId": turn, **params}})

    if mode == "working":
        mark("ready-advice")
    if mode != "hang":
        def slow_completion(message):
            if (message.get("method") == "turn/completed"
                    and message["params"]["turn"]["status"] == "interrupted"):
                time.sleep(DELAY)
            out(message)
        return original_turn(slow_completion, stop, thread, turn, mode)

    emit("turn/started", turn={"id": turn, "status": "inProgress"})
    mark("ready-codex")
    stop.wait()
    mark("stop-codex")
    emit("item/completed", item={"id": "kept", "type": "agentMessage", "text": "Output after interrupt."})
    if os.environ.get("ESC_FAKE_NOISY"):
        # Keep the stream live past 1.5 s, then finish so the baseline test can cleanly exit.
        end = time.monotonic() + 2.6
        while time.monotonic() < end:
            emit("thread/status/changed", status={"type": "active"})
            time.sleep(.01)
    else:
        time.sleep(DELAY)
    emit("turn/completed", turn={"id": turn, "status": "interrupted"})


fakeagent.hang = hang
fakeagent.appserver_turn = codex_turn
agent = Path(sys.argv[0]).name
getattr(fakeagent, agent)(sys.argv[1:])
