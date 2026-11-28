"""Alt+R passes ONE ball: at most one pass waits or runs; only the answer to a pass goes on (never
the answer to his own message, a Ctrl+R message or a job turn); nobody is given a reply twice (by
Ctrl+R, an earlier pass, or after a restart). His run, replayed with the stand-ins."""

import json
import os
import sqlite3
import unittest
from collections import Counter

from helpers import Sandbox

from test_app import plain_screen, until
from test_part3 import say
from test_step16 import run, send, to

AUTO = "(xframe auto:"


def turns(box):
    """[(turn id, session, user payload)] in order."""
    db = sqlite3.connect(box.db_path)
    return [(t, n, json.loads(p)) for t, n, p in db.execute(
        "SELECT t.id, t.native_id, e.payload FROM turns t JOIN turn_events e ON e.turn_id = t.id "
        "WHERE e.kind='user' ORDER BY t.id")]


def given_twice(box):
    """(session, relayed turn) pairs that reached one session more than once."""
    seen = Counter((n, p["relay_turn"]) for _, n, p in turns(box) if p.get("relay_turn"))
    return [pair for pair, count in seen.items() if count > 1]


class OneBall(unittest.TestCase):
    def test_his_run(self):
        with Sandbox(FAKE_DELAY="0.03", FAKE_AUTO_CLAUDE="object", FAKE_AUTO_CODEX="object") as box:
            gate = box.workspace.parent / "gate"
            os.environ["FAKE_GATE"] = str(gate)                     # the Sandbox puts the environment back

            async def scenario(pilot, app):
                balls = []

                def count():
                    ball = app.auto.get("ball") if app.auto else None
                    waiting = sum(AUTO in str(text) for _, text in app.queue)
                    answering = sum(p.replying and AUTO in str(p.turn_prompt or "") for p in app.panes.values())
                    balls.append(waiting + answering)
                    return ball
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")                         # Claude's reply
                await to(pilot, app, "codex")
                await pilot.press("ctrl+r")                            # given to Codex by hand
                await say(pilot, app, "look at this")
                await send(pilot, app, "[fake:gate] slow work")       # his slow message to Codex
                await until(pilot, lambda: app.panes["codex"].replying, timeout=20)
                await pilot.press("alt+r")                             # Codex selected and busy
                await until(pilot, lambda: app.auto is not None, timeout=10)
                await to(pilot, app, "claude")
                await send(pilot, app, "can anyone explain what is happening")   # his message, mid-way
                for _ in range(40):
                    count()
                    await pilot.pause(0.1)
                gate.write_text("go\n")
                while app.auto is not None or app.running:
                    count()
                    await pilot.pause(0.1)
                await pilot.pause(0.5)
                said = " ".join(str(w.text) for w in app.query("Line"))    # (the notes may have scrolled up)
                return balls, said, app.thread.id
            balls, screen, conversation = run(box, scenario, size=(146, 50))
            self.assertLessEqual(max(balls), 1)                         # never two passes waiting or running
            self.assertEqual(given_twice(box), [])                      # no reply reaches an agent twice
            rows = turns(box)
            mine = {t for t, _, p in rows if p.get("text", "").startswith(("can anyone explain", "[fake:gate]"))}
            relayed = {p.get("relay_turn") for _, _, p in rows if p.get("relay_turn")}
            self.assertFalse(mine & relayed, "the answer to his own message was passed")
            sessions_in_order = [n for _, n, p in rows if AUTO in p.get("text", "")]
            self.assertTrue(all(a != b for a, b in zip(sessions_in_order, sessions_in_order[1:])), sessions_in_order)
            self.assertIn("Auto stopped after 6 passes: the safety limit of 6 passes was hit", " ".join(screen.split()))

            async def again(pilot, app):                                 # xframe restarted, the chat reopened
                await app.resume_conversation(conversation)
                await pilot.pause(0.6)
                await to(pilot, app, "codex")
                await pilot.press("alt+r")
                await pilot.pause(0.5)
                await until(pilot, lambda: not app.running, timeout=30)
                if app.auto is not None:
                    await pilot.press("escape")
                    await until(pilot, lambda: app.auto is None and not app.running, timeout=30)
                return plain_screen(app)
            run(box, again, size=(146, 50))
            self.assertEqual(given_twice(box), [])                      # nothing already given is sent again

    def test_a_running_reply_is_the_first_pass_when_nothing_is_unseen(self):
        with Sandbox(FAKE_DELAY="0.03", FAKE_AUTO_CLAUDE="propose", FAKE_AUTO_CODEX="agree") as box:
            gate = box.workspace.parent / "gate"
            os.environ["FAKE_GATE"] = str(gate)

            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "[fake:gate] the first thing")   # nothing finished yet: it runs
                await until(pilot, lambda: app.panes["codex"].replying, timeout=20)
                await to(pilot, app, "claude")
                await pilot.press("alt+r")
                await until(pilot, lambda: app.auto is not None, timeout=10)
                on = plain_screen(app)
                gate.write_text("go\n")
                await until(pilot, lambda: app.auto is None and not app.running, timeout=60)
                await pilot.pause(0.5)
                return on, plain_screen(app)
            on, after = run(box, scenario, size=(146, 50))
            self.assertIn("The first pass is Codex's reply that is running now, when it ends.", " ".join(on.split()))
            rows = turns(box)
            first = rows[0][0]                                            # Codex's answer to his message
            self.assertIn(first, [p.get("relay_turn") for _, _, p in rows])
            self.assertIn("both agree they are done", " ".join(after.split()))

    def test_a_reply_given_by_hand_is_not_given_again(self):
        with Sandbox(FAKE_DELAY="0.03", FAKE_AUTO_CLAUDE="propose", FAKE_AUTO_CODEX="agree") as box:
            async def scenario(pilot, app):
                await to(pilot, app, "claude")
                await say(pilot, app, "hello")
                await to(pilot, app, "codex")
                await pilot.press("ctrl+r")                              # Claude's reply, to Codex by hand
                await say(pilot, app, "look at this")
                await pilot.press("alt+r")                               # Codex selected, both idle
                await until(pilot, lambda: app.auto is None and not app.running, timeout=60)
                await pilot.pause(0.5)
                return plain_screen(app)
            screen = run(box, scenario, size=(146, 50))
            rows = turns(box)
            hello, look = rows[0][0], rows[1][0]
            first_pass = next(p for _, _, p in rows if AUTO in p.get("text", ""))
            self.assertEqual(first_pass["relay_turn"], look)                # Codex's answer goes to Claude,
            self.assertEqual([p.get("relay_turn") for _, _, p in rows].count(hello), 1)   # not hello again
            self.assertEqual(given_twice(box), [])
            self.assertIn("both agree they are done", " ".join(screen.split()))


if __name__ == "__main__":
    unittest.main()
