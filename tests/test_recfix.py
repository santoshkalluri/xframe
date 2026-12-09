"""Reply evidence and interrupted receipts, through keys in a private terminal."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import signal
import time
import unittest

from helpers import Sandbox
import history
import knowledge
import metrics
from test_inject1 import TASK
from test_inject3 import finished
from test_route1 import TMUX, received, terminal, turns


def capture(app, name, text):
    screen = app.wait(lambda: screen if text in (screen := app.screen()) else "", repr(text), timeout=8)
    if folder := os.getenv("RECFIX_CAPTURES"):
        Path(folder, name + ".txt").write_text(screen)
    return screen


def click(app, words):
    screen = app.wait_screen(words)
    y, line = next((n, line) for n, line in reversed(list(enumerate(screen.splitlines(), 1))) if words in line)
    x = line.index(words) + 2
    app.keys("-l", "--", f"\x1b[<0;{x};{y}M\x1b[<0;{x};{y}m")


@unittest.skipUnless(TMUX, "tmux is required")
class ReplyRecords(unittest.TestCase):
    def test_fresh_groups(self):
        with Sandbox(FAKE_CLAUDE_HOOK_EVENTS="1") as box, terminal(box) as app:
            app.send("/claude")
            finished(app, "First reply [fake:rec1]")
            app.send("/evidence")
            app.wait_screen("MCP: 2 calls")
            finished(app, "Second reply [fake:hookblock]")
            app.send("/evidence mcp")
            capture(app, "fresh-mcp", "MCP: 0 calls · 0 failed")
            app.send("/evidence hooks")
            capture(app, "fresh-hooks", "hooks: 1 ran")
            app.keys("Tab")
            app.wait_screen("Message Codex")
            finished(app, "Other entry [fake:rec1]")
            app.send("/evidence hooks")
            capture(app, "switched-hooks", "tool not reported")

    def test_unpaired_result_privacy(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox() as box, terminal(box, plain=plain) as app:
                app.send("/claude")
                mode = "recfixorphanerror" if plain else "recfixorphan"
                turn = finished(app, f"Unpaired receipts [fake:{mode}]")
                self.assertNotIn("unpaired-private", app.screen())
                events = history.turn_events(box.db, turn["id"])
                self.assertNotIn("unpaired-private", json.dumps(events))
                for path in (box.db_path, box.db_path.with_suffix(".db-wal")):
                    if not path.exists():
                        continue
                    self.assertNotIn(b"unpaired-private", path.read_bytes())
                app.send("/evidence mcp")
                capture(app, "orphan-" + ("plain" if plain else "full"),
                        "MCP: 2 calls · 0 failed · 1 result without a start")
                self.assertEqual([row["status"] for row in history.reply_evidence(box.db, turn["id"])["mcp_calls"]],
                                 ["ok", "result without a start"])

    def test_blocked_shell_row(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox(FAKE_HOOK_COMMAND="pytest -q") as box, terminal(box, plain=plain) as app:
                app.send("/claude")
                finished(app, "Check the blocked command [fake:hookblock]")
                screen = capture(app, "blocked-" + ("plain" if plain else "full"),
                                 "[blocked by your hook] Bash" if plain else "blocked by your hook")
                self.assertNotRegex(screen, r"(?:✗ |\[error\] )Bash")
                if not plain:
                    app.send("/exit")
                    app.wait(lambda: app.tmux("display-message", "-p", "-t", "chat:0.0",
                                             "#{pane_dead}").stdout.strip() == "1", "normal exit")
                    capture(app, "blocked-scrollback", "- Bash  pytest -q  blocked by your hook")
                    app.start()
                    app.send("/sessions")
                    app.wait_screen("saved chats")
                    app.keys("Enter")
                    capture(app, "blocked-reopened", "blocked by your hook")

    def test_failed_and_stopped_evidence(self):
        with Sandbox() as box, terminal(box) as app:
            app.send("/claude")
            app.send("Failed reply [fake:recfixfail]")
            app.wait(lambda: turns(box) and turns(box)[-1]["outcome"] == "failed", "failed reply")
            app.wait(lambda: "xframe saw: 1 MCP call" in (view := app.screen()) and "esc interrupt" not in view,
                     "failed reply footer")
            app.send("/evidence")
            capture(app, "failed-overview", "Reply failed")
            click(app, "MCP: 1 call")
            capture(app, "failed-click", "catalog.recorded")
            app.send("Stopped reply [fake:recfixpending]")
            app.wait_screen("mcp__catalog__waiting")
            app.keys("Escape")
            app.wait(lambda: turns(box)[-1]["outcome"] == "interrupted", "stopped reply")
            app.send("/evidence mcp")
            screen = capture(app, "stopped-mcp", "unfinished")
            self.assertIn("Reply stopped", screen)
            app.send("/evidence earlier")
            screen = capture(app, "earlier", "Choose a reply")
            self.assertIn("failed", screen.lower())
            app.keys("Enter")
            app.wait(lambda: (view := app.screen()).rfind("Reply failed") > view.rfind("Reply stopped")
                     and "/evidence mcp" in view.rpartition("Reply failed")[2], "earlier reply selected")
            click(app, "MCP: 1 call · 0 failed   /evidence mcp")
            app.wait(lambda: "catalog.recorded ·" in app.screen().rpartition("Reply failed")[2],
                     "clicked earlier reply details")
            capture(app, "earlier-click", "catalog.recorded ·")
            native = turns(box)[-1]["native_id"]
            app.stop(signal.SIGTERM)
            app.plain = True
            app.start()
            app.send("/resume " + native)
            app.wait_screen("resumed")
            app.send("/evidence earlier")
            capture(app, "plain-earlier", "2  Failed reply")
            for n, label in ((2, "failed"), (1, "stopped")):
                app.send(f"/evidence {n}")
                capture(app, "plain-" + label, "Reply " + label)

    def test_recovered_duration_and_day(self):
        with Sandbox() as box, terminal(box) as app:
            app.send("/claude")
            app.send("Missing finish time [fake:recfixpending]")
            app.wait_screen("mcp__catalog__waiting")
            app.stop(signal.SIGKILL)
            # Place the saved start before midnight and the last observed call after it.
            midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            turn = turns(box)[-1]["id"]
            with box.db:
                box.db.execute("UPDATE turns SET started=? WHERE id=?", ((midnight - timedelta(seconds=10)).timestamp(), turn))
                box.db.execute("UPDATE turn_events SET stamp=? WHERE turn_id=?", (midnight.timestamp(), turn))
            app.start()
            app.send("/metrics")
            screen = capture(app, "recovered-metrics", "Time median / longest")
            self.assertRegex(screen, r"Replies\s+0\s+1\*")
            self.assertRegex(screen, r"Time median / longest\s+—/—\s+—/—")
            data = metrics.report(box.db, box.workspace)
            self.assertIsNone(data["folder"]["period"]["longest_seconds"])
            self.assertEqual(data["folder"]["period"]["not_recorded"]["duration"], 1)
            self.assertEqual(metrics.report(box.db, box.workspace, days=1)["folder"]["period"]["replies"], 0)
            app.send("/sessions")
            app.wait_screen("saved chats")
            app.keys("Enter")
            app.wait_screen("Missing finish time")
            app.send("/evidence mcp")
            capture(app, "recovered-calls", "unfinished")
            known = finished(app, "Measured reply [fake:bookquiet]")
            with box.db:
                box.db.execute("UPDATE turns SET started=finished-20 WHERE id=?", (known["id"],))
            period = metrics.report(box.db, box.workspace)["folder"]["period"]
            self.assertEqual((period["median_seconds"], period["longest_seconds"]), (20, 20))

    def test_owner_stop_keys(self):
        for plain in (True, False):
            with self.subTest(plain=plain), Sandbox() as box, terminal(box, plain=plain) as app:
                app.send("/claude")
                words = "Wait for an owner stop [fake:stubborn]"
                app.send(words)
                received(app, words)
                app.wait(lambda: any(c["agent"] == "grandchild" for c in box.calls()), "stand-in waiting")
                app.keys("C-c" if plain else "Escape")
                if not plain:
                    capture(app, "stop-key", "stopping")
                    app.stop(signal.SIGKILL)
                    app.start()
                app.wait(lambda: turns(box)[-1]["outcome"] == "interrupted", "interrupted")
                app.send("/metrics")
                screen = capture(app, "owner-" + ("plain" if plain else "recovered"), "Failed / owner stopped")
                self.assertRegex(screen, r"Failed / owner stopped\s+0/1\b")

    def test_live_knowledge_receipts(self):
        for agent, lookup in (("claude", False), ("codex", False), ("claude", True), ("codex", True)):
            with self.subTest(agent=agent, lookup=lookup), Sandbox() as box:
                os.environ["FAKE_GATE"] = str(box.dir / "gate")
                program = box.bin / "rec-lookup"
                program.write_text('#!/bin/sh\ntouch "$FAKE_GATE.started"\nsleep 50\n')
                program.chmod(0o755)
                os.environ["FAKE_BOOK_LITERAL"] = json.dumps([["rec-lookup colors", str(box.workspace)]])
                with terminal(box) as app:
                    app.send("/" + agent)
                    app.send("/knowledge add notes | rec-lookup QUERY | For checks | technical")
                    app.wait_screen("Added notes.")
                    words = TASK + (" [fake:bookliteral]" if lookup else " [fake:gate]")
                    app.send(words)
                    received(app, words)
                    if lookup:
                        app.wait(lambda: (box.dir / "gate.started").exists(), "lookup start")
                    app.stop(signal.SIGTERM if agent == "codex" and not lookup else signal.SIGKILL)
                    app.start()
                    app.send("/knowledge")
                    capture(app, f"saved-{agent}-" + ("lookup" if lookup else "offer"),
                            f"notes · offered 1 · run {int(lookup)}")
                    if lookup:
                        app.send("/knowledge queries notes")
                        capture(app, f"saved-{agent}-query", "colors · end unknown")

    def test_none_category(self):
        with Sandbox() as box, terminal(box, plain=True) as app:
            app.send("/knowledge add blank | echo QUERY | For checks | none")
            capture(app, "category-none", "Added blank.")
            self.assertEqual(knowledge.entries(box.db)[0].category, "")

    def test_empty_lookup_time(self):
        with Sandbox() as box:
            program = box.bin / "empty-lookup"
            program.write_text("#!/bin/sh\nexit 0\n")
            program.chmod(0o755)
            os.environ["FAKE_BOOK_LITERAL"] = json.dumps([["empty-lookup blue", str(box.workspace)]])
            with terminal(box, plain=True) as app:
                app.send("/claude")
                app.send("/knowledge add blank | empty-lookup QUERY | For checks")
                app.wait_screen("Added blank.")
                turn = finished(app, TASK + " [fake:bookliteral]")
                row, = history.reply_evidence(box.db, turn["id"])["knowledge_sources"]
                stamp = time.strftime("%H:%M:%S", time.localtime(row["observed_at"]))
                app.send("/evidence")
                capture(app, "empty-time", "blue · empty · 0 lines · " + stamp)

    def test_fallback_hook_reason(self):
        with Sandbox(FAKE_CODEX_APPSERVER="off") as box, terminal(box) as app:
            app.send("/codex")
            turn = finished(app, "Fallback receipts [fake:rec1]")
            for plain in (False, True):
                if plain:
                    app.stop(signal.SIGTERM)
                    app.plain = True
                    app.start()
                    app.send("/resume " + turn["native_id"])
                    app.wait_screen("resumed")
                app.send("/evidence hooks")
                capture(app, "fallback-" + ("plain" if plain else "full"),
                        "Codex ran in its fallback mode: hooks not reported")
