"""Run from tests/ with the project interpreter. Each trial owns its tmux socket and home."""
import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
import random
import signal
import sys
import time

from helpers import ROOT, Sandbox
from test_route1 import terminal, received


SCREENS = ROOT / "screens/wait2"
SCREENS.mkdir(parents=True, exist_ok=True)


def trial(index):
    rng = random.Random(21082 + index)
    mid = index % 2 == 0
    words = [f"w{index:03d}-follow-{i}" for i in range(3)]
    with Sandbox(FAKE_DELAY="0.02", FAKE_NO_STEER="" if mid else "1") as box:
        gate = box.dir / "release"
        os.environ["FAKE_GATE"] = str(gate)
        with terminal(box) as app:
            app.send("route one opening [fake:gate]")
            received(app, "route one opening")
            for word in words:
                app.send(word)
            # Enter has reached the app. Do not count unread kernel typeahead as a saved message.
            app.wait(lambda: box.db.execute("SELECT count(*) FROM waiting_messages").fetchone()[0] == 3,
                     "three accepted messages")
            if index % 5:
                gate.touch()
                if not mid and index % 3:
                    app.wait(lambda: box.db.execute("SELECT 1 FROM waiting_messages WHERE receipt IS NOT NULL"
                                                    " AND json_extract(receipt, '$.user.mid') IS NULL").fetchone() or
                             any(c["argv"][-1] in words for c in box.turn_calls()),
                             "handoff")
                time.sleep(rng.uniform(0, .35))
            if index == 0:
                (SCREENS / "before.txt").write_text(app.screen())
            app.stop(signal.SIGKILL)
            app.start()
            # Wait for the chat to open, even if all messages were already read.
            if not box.db.execute("SELECT 1 FROM waiting_messages").fetchone():
                app.open_chat()
            else:
                app.wait(lambda: "when xframe closed" in app.screen() or
                         not box.db.execute("SELECT 1 FROM waiting_messages").fetchone(), "recovery")
            screen = app.screen()
            if index == 0:
                (SCREENS / "recovered.txt").write_text(screen)
            pending = [line for line in screen.splitlines() if " → " in line and "Claude Code " in line
                       and line.lstrip().startswith(("waiting ", "Claude Code "))]
            receipts = [c["argv"][-1] for c in box.turn_calls()]
            receipts += [c["argv"][-1] for c in box.calls() if c["argv"][:1] == ["stream:read"]]
            counts = {word: receipts.count(word) + sum(word in line for line in pending) for word in words}
            return {"run": index, "mid": mid, "counts": list(counts.values()),
                    "received": sum(w in receipts for w in words),
                    "received_twice": any(receipts.count(w) > 1 for w in words), "screen": screen if any(
                        n != 1 for n in counts.values()) else None}


def checked(i):
    try:
        return trial(i)
    except Exception as exc:
        return {"run": i, "error": repr(exc)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--runs", type=int, default=200)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    lost = doubled = received_twice = incomplete = 0
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        for result in pool.map(checked, range(args.start, args.start + args.runs)):
            print(json.dumps(result), flush=True)
            counts = result.get("counts", [])
            lost += any(n == 0 for n in counts)
            doubled += any(n > 1 for n in counts)
            received_twice += result.get("received_twice", False)
            incomplete += "error" in result
    print(f"{args.runs} runs. Lost {lost}. Doubled or also waiting {doubled}. Received twice {received_twice}. Incomplete {incomplete}.",
          file=sys.stderr)
    raise SystemExit(bool(lost or doubled or incomplete))
