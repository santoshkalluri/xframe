"""Route 2 regressions through real terminal keys and the fake agent log."""

from contextlib import contextmanager
from itertools import product
import json
import os
from pathlib import Path
import re
import signal
import tempfile
import time
import unittest

from helpers import Sandbox
from test_p7_find import NEW, entry, turn
from test_route1 import TMUX, Terminal, draft_text, received
import sessions
from workspace import Workspace


NAMES = {"claude": "Claude Code", "codex": "Codex"}
SIZES = ((146, 32), (90, 24))
SIGNALS = (signal.SIGKILL, signal.SIGTERM)
HIT = "R2-FIND-TURN"
OTHER = "R2-OTHER-CHAT"
PAGES = "R2-PAGE-MARKER"
OPENING = "Route two opening"


@unittest.skipUnless(TMUX, "tmux is required")
class RouteTwo(unittest.TestCase):
    @contextmanager
    def terminal(self, box, size, *, plain=False):
        with tempfile.TemporaryDirectory(prefix="route2-tmux-", dir="/tmp") as scratch:
            app = Terminal(box, Path(scratch) / "socket", plain)
            self.proof = []
            try:
                app.start()
                app.tmux("resize-window", "-t", "chat:0", "-x", str(size[0]), "-y", str(size[1]))
                dimensions = app.tmux("display-message", "-p", "-t", "chat:0.0",
                                      "#{pane_width}x#{pane_height}").stdout.strip()
                self.assertEqual(dimensions, f"{size[0]}x{size[1]}")
                yield app
            finally:
                app.close()

    def capture(self, app, label):
        screen = app.screen()
        self.proof.append(f"--- {label} ---\n{screen.rstrip()}\n")
        return screen

    def keep(self, fault, size):
        if folder := os.environ.get("XFRAME_ROUTE2_CAPTURES"):
            path = Path(folder) / f"{fault}-{size[0]}x{size[1]}.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as output:
                output.write("\n".join(self.proof) + "\n")

    def delivery(self, app, words):
        call = received(app, words)
        self.proof.append("Stand-in log: " + json.dumps(
            {"agent": call["agent"], "prompt": call["argv"][-1]}, ensure_ascii=False) + "\n")
        return call

    def seed(self, box, owner="claude", *, pages=False):
        Workspace(box.db, box.workspace)
        other = next(agent for agent in NAMES if agent != owner)
        ids = {agent: entry(box.db, box.workspace, "route-two", agent, OPENING)
               for agent in (other, owner)}
        turn(box.db, ids[other], other, NEW, OPENING, "The first saved reply.")
        turn(box.db, ids[owner], owner, NEW + 1, HIT, "This is the R2 found reply.")
        second = entry(box.db, box.workspace, "other-route-two", other, "Other route two")
        turn(box.db, second, other, NEW + 2, OTHER, "A turn in the other chat.")
        sessions.set_setting(box.db, "chat.target:route-two", ids[owner])
        if pages:
            for index in range(30):
                turn(box.db, ids[owner], owner, NEW + 3 + index,
                     f"{PAGES} row {index:02d}", "A paging fixture.")
        return ids

    def open_saved(self, app):
        app.send("/sessions")
        app.wait_screen("saved chats")
        app.type(OPENING)
        app.keys("Enter")
        app.wait_screen(OPENING + " · ready")

    def find(self, app, words, *, held=False):
        if held:
            app.keys("Home")
            app.type("/find " + words)
            app.keys("C-j", "Enter")
        else:
            app.send("/find " + words)
        app.wait_screen("saved turns matched" if words == PAGES else "saved turn matched")

    def open_hit(self, app, words):
        self.find(app, words)
        app.keys("Enter")
        app.wait_screen("Find match")

    def select(self, app, agent):
        if "Message " + NAMES[agent] in app.screen():
            return
        app.send("/" + agent)
        app.wait_screen("Message " + NAMES[agent])

    def wait_sent(self, app, words, agent):
        app.wait(lambda: any(words in line and "→ " + NAMES[agent] in line
                             for line in app.screen().splitlines()), "sent message on screen")

    def saved_routing(self, box):
        # Startup also probes both agents and saves their capabilities and usage.
        return dict(box.db.execute("SELECT key, value FROM settings WHERE key='last_agent' "
                                   "OR key LIKE 'chat.%' OR key LIKE 'draft:%'"))

    def test_find_restores_saved_draft_and_recipient(self):
        for size, owner, attached, how in product(SIZES, NAMES, (False, True), SIGNALS):
            with self.subTest(size=size, hit_owner=owner, attached=attached, signal=how.name), Sandbox() as box:
                self.seed(box, owner)
                recipient = next(agent for agent in NAMES if agent != owner)
                words = f"R2 find draft for {NAMES[recipient]}"
                with self.terminal(box, size) as app:
                    self.open_saved(app)
                    self.select(app, recipient)
                    if attached:
                        app.keys("C-r")
                        app.wait_screen("is attached → " + NAMES[recipient])
                    app.type(words)
                    app.wait(lambda: draft_text(box, words), "saved draft")
                    self.capture(app, f"Saved for {recipient}, attachment={attached}, before {how.name}")
                    app.stop(how)
                    app.start()
                    if how == signal.SIGTERM:
                        self.open_hit(app, OTHER)
                    before = self.saved_routing(box)
                    self.open_hit(app, HIT)
                    app.wait_screen(words)
                    preview = self.capture(app, "Find opens the turn by " + owner)
                    after = self.saved_routing(box)
                    app.keys("Enter")
                    call = self.delivery(app, words)
                    self.wait_sent(app, words, call["agent"])
                    self.capture(app, "After Enter")
                    self.keep("1-find-draft", size)
                    self.assertEqual(call["agent"], recipient)
                    self.assertEqual(after, before, "Find changed a saved draft or selection")
                    if attached:
                        self.assertIn("is attached → " + NAMES[recipient], preview)
                        self.assertIn("This is the R2 found reply.", call["argv"][-1])

    def test_find_empty_input_uses_saved_selection_in_full_and_plain_modes(self):
        for plain in (False, True):
            with self.subTest(plain=plain), Sandbox() as box:
                ids = self.seed(box, "codex")
                sessions.set_setting(box.db, "chat.target:route-two", ids["claude"])
                sessions.set_setting(box.db, "last_agent", "codex")
                with self.terminal(box, SIZES[0], plain=plain) as app:
                    if plain:
                        app.send("/find " + HIT)
                        app.wait_screen("1 saved turn matched")
                        app.send("/find open 1")
                        app.wait_screen("Find match")
                    else:
                        self.open_hit(app, HIT)
                    preview = self.capture(app, "Find opens a Codex turn with an empty input")
                    words = "R2 message after opening a found turn"
                    app.send(words)
                    call = self.delivery(app, words)
                    self.keep("1-find-empty-plain" if plain else "1-find-empty-full", SIZES[0])
                    self.assertEqual(call["agent"], "claude")
                    shown = preview.split("/find open 1", 1)[-1] if plain else preview
                    self.assertIn("agent: Claude Code" if plain else "Message Claude Code", shown)

    def test_plain_find_shows_the_model_from_the_saved_draft(self):
        with Sandbox() as box:
            ids = self.seed(box, "claude")
            sessions.set_entry(box.db, ids["codex"], model="gpt-6.2-sol")
            sessions.write_draft(box.db, "draft:chat:route-two", json.dumps({
                "text": "R2 saved draft for the Codex model", "parked": [], "attachment": None,
                "recipient": [ids["codex"], None, "codex", "gpt-6.2-sol", ""],
            }))
            with self.terminal(box, SIZES[0], plain=True) as app:
                app.send("/find " + HIT)
                app.wait_screen("1 saved turn matched")
                app.send("/find open 1")
                preview = app.wait_screen("Find match")
                words = "R2 plain message for the saved model"
                app.send(words)
                call = received(app, words)
                self.assertEqual(call["agent"], "codex")
                self.assertIn("gpt-6.2-sol", call["argv"])
                self.assertIn("agent: Codex gpt-6.2-sol", preview)

    def test_tab_saves_the_new_recipient_before_a_hard_end(self):
        for size, initial, attached, how in product(SIZES, NAMES, (False, True), SIGNALS):
            with self.subTest(size=size, initial=initial, attached=attached, signal=how.name), Sandbox() as box:
                self.seed(box, initial)
                recipient = next(agent for agent in NAMES if agent != initial)
                words = f"R2 Tab draft now for {NAMES[recipient]}"
                with self.terminal(box, size) as app:
                    self.open_saved(app)
                    self.select(app, initial)
                    if attached:
                        self.find(app, HIT)
                        app.keys("C-r")
                        app.wait_screen("earlier turn ·")
                    app.type(words)
                    app.wait(lambda: draft_text(box, words), "draft saved before Tab")
                    self.capture(app, f"Draft starts on {initial}, attachment={attached}")
                    app.keys("Tab")
                    app.wait_screen(NAMES[initial] + " model")
                    if how == signal.SIGTERM:
                        app.wait_screen("tab agent")
                    self.capture(app, f"After Tab, before {how.name}")
                    app.stop(how)
                    app.start()
                    self.open_saved(app)
                    app.wait_screen(words)
                    self.capture(app, "Reopened through /sessions")
                    app.keys("Enter")
                    call = self.delivery(app, words)
                    self.wait_sent(app, words, call["agent"])
                    self.capture(app, "After Enter")
                    self.keep("2-tab-recovery", size)
                    self.assertEqual(call["agent"], recipient)
                    if attached:
                        self.assertIn("This is the R2 found reply.", call["argv"][-1])

    def test_model_step_saves_a_draft_typed_before_tab(self):
        with Sandbox() as box:
            self.seed(box, "codex")
            with self.terminal(box, SIZES[0]) as app:
                self.open_saved(app)
                words = "R2 draft typed before the model step"
                app.type(words)
                app.wait(lambda: draft_text(box, words), "saved draft")
                app.keys("Tab", "Down")
                app.wait_screen("Codex gpt-6.2-sol")
                app.stop(signal.SIGKILL)
                app.start()
                self.open_saved(app)
                app.wait_screen(words)
                app.keys("Enter")
                call = received(app, words)
                self.assertEqual((call["agent"], call["argv"][2]), ("codex", "gpt-6.2-sol"))

    def test_alt_x_immediately_after_tab_leaves_the_old_reply_and_queue_alone(self):
        for size in SIZES:
            with self.subTest(size=size), Sandbox() as box:
                running = "R2 running [fake:gate]"
                waiting = "R2 waiting [fake:bookquiet]"
                os.environ["FAKE_GATE"] = str(box.dir / "never-open")
                with self.terminal(box, size) as app:
                    self.select(app, "claude")
                    app.send(running)
                    received(app, running)
                    app.send(waiting)
                    app.wait_screen("waiting  Claude Code")
                    app.keys("Tab")
                    app.wait_screen("Message Codex")
                    self.capture(app, "Tap shows Codex while Claude Code has a reply and a waiting message")
                    app.keys("M-x")
                    def stopped_or_idle():
                        screen = app.screen()
                        if "Codex has no running reply." in screen or "interrupted" in screen:
                            return screen
                    result = app.wait(stopped_or_idle, "Alt+X result")
                    delivered = any(waiting in arg for call in box.turn_calls() for arg in call["argv"])
                    if "Codex has no running reply." not in result:
                        self.delivery(app, waiting)
                    elif not delivered:
                        self.proof.append(f"Stand-in log: no delivery of {waiting}\n")
                    after = self.capture(app, "After Alt+X")
                    self.keep("3-alt-x", size)
                    self.assertIn("Codex has no running reply.", after)
                    self.assertIn("waiting  Claude Code", after)
                    self.assertFalse(delivered)

    def test_find_page_keys_move_the_selection(self):
        for size in SIZES:
            with self.subTest(size=size), Sandbox() as box:
                self.seed(box, pages=True)
                with self.terminal(box, size) as app:
                    self.find(app, PAGES)
                    app.keys("Down")
                    app.wait_screen("2/30")
                    first = self.capture(app, "After Down")
                    app.keys("PageDown")
                    time.sleep(0.2)
                    down = self.capture(app, "After PgDn")
                    app.keys("PageUp")
                    time.sleep(0.2)
                    up = self.capture(app, "After PgUp")
                    self.keep("4-find-pages", size)
                    rows = [int(re.search(r"(\d+)/30", screen)[1]) for screen in (first, down, up)]
                    self.assertGreater(rows[1], rows[0])
                    self.assertEqual(rows[2], rows[0])

    def test_slash_opens_commands_and_escape_restores_find_draft(self):
        for size in SIZES:
            with self.subTest(size=size), Sandbox() as box:
                self.seed(box)
                with self.terminal(box, size) as app:
                    self.open_saved(app)
                    app.type("R2 draft under the Find list")
                    self.find(app, HIT, held=True)
                    self.capture(app, "Find with an empty filter")
                    app.type("/")
                    time.sleep(0.2)
                    during = self.capture(app, "After slash")
                    app.keys("Escape")
                    app.wait_screen("R2 draft under the Find list")
                    self.capture(app, "After Esc")
                    self.keep("5-find-slash", size)
                    self.assertRegex(during, r"\bcommands\s+\d+/\d+")
                    self.assertIn("/sessions", during)

    def test_agent_commands_from_find_retarget_the_held_draft(self):
        for initial, recipient in (("claude", "codex"), ("codex", "claude")):
            with self.subTest(initial=initial), Sandbox() as box:
                self.seed(box, initial)
                with self.terminal(box, SIZES[0]) as app:
                    self.open_saved(app)
                    app.keys("C-r")
                    app.wait_screen("is attached → " + NAMES[initial])
                    words = "R2 draft under the agent command"
                    app.type(words)
                    self.find(app, HIT, held=True)
                    app.send("/" + recipient)
                    app.wait_screen(words)
                    app.wait(lambda: json.loads(sessions.setting(box.db, "draft:chat:route-two"))[
                        "recipient"][2] == recipient, "draft saved for " + recipient)
                    app.stop(signal.SIGTERM)
                    app.start()
                    self.open_saved(app)
                    app.wait_screen(words)
                    app.keys("Enter")
                    self.assertEqual(received(app, words)["agent"], recipient)

    def test_shortcuts_explains_all_three_alt_x_cases(self):
        with Sandbox() as box, self.terminal(box, SIZES[0]) as app:
            app.send("/shortcuts")
            app.wait_screen("stop the selected entry's reply")
            screen = self.capture(app, "After /shortcuts")
            self.keep("6-shortcuts", SIZES[0])
            words = " ".join(" ".join(line.rstrip(" │").split()) for line in screen.splitlines())
            self.assertIn("stop the selected entry's reply and send its waiting message", words)
            self.assertIn("If the selected entry is idle and another entry is replying, nothing stops", words)
            self.assertIn("If no reply is running anywhere, stop the running team task", words)
