"""Measure a real Enter key to the first tmux frame showing the waiting row."""
import os
import statistics
import time

from helpers import Sandbox
from test_route1 import received, terminal


def measure():
    with Sandbox() as box:
        os.environ["FAKE_GATE"] = str(box.dir / "benchgate")
        with terminal(box) as app:
            app.send("timing gate [fake:gate]")
            received(app, "timing gate")
            with box.db:
                box.db.executemany("INSERT INTO turns(native_id,agent,started,finished,outcome,conversation) "
                                   "SELECT native_id,'claude',?,?,'completed',conversation FROM agent_sessions LIMIT 1",
                                   ((i, i + .5) for i in range(4999)))
                for seq, kind, body in ((1, "user", '{"text":"Generated question"}'),
                                        (2, "text", '{"text":"Generated answer"}')):
                    box.db.execute("INSERT INTO turn_events(turn_id,seq,stamp,kind,payload) "
                                   "SELECT id,?,started,?,? FROM turns WHERE outcome='completed'",
                                   (seq, kind, body))
            assert box.db.execute("SELECT count(*) FROM turns").fetchone()[0] == 5000
            timings = []
            for i in range(24):
                word = f"latency-{i:02d}"
                app.type(word)
                app.wait_screen(word)
                start = time.monotonic()
                app.keys("Enter")
                while True:
                    screen = app.screen()
                    if any("waiting " in line and word in line for line in screen.splitlines()):
                        break
                    if time.monotonic() - start > 5:
                        raise AssertionError(screen)
                timings.append(1000 * (time.monotonic() - start))
                app.keys("Escape")
                app.wait(lambda: not any("waiting " in line and word in line for line in app.screen().splitlines()),
                         "taken back")
                app.keys("Escape", "Escape")
                app.wait_screen("Message ")
            return timings


if __name__ == "__main__":
    samples = measure()
    print(f"Median {statistics.median(samples):.2f} ms. P95 {sorted(samples)[-2]:.2f} ms.")
