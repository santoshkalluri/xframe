"""Stopped drafts, saved-chat typeahead, and a shared selection in a real terminal."""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from helpers import Sandbox
import history
import sessions
from test_route1 import TMUX, Terminal, received, turns
from test_step16 import run, send, settle, to
from ui.paste import SafePasteParser


@contextmanager
def terminal(box, *, plain=False):
    with tempfile.TemporaryDirectory(prefix="stop3-tmux-", dir="/tmp") as scratch:
        app = Terminal(box, Path(scratch) / "socket", plain)
        try:
            app.start()
            width, _, height = os.environ.get("STOP3_SIZE", "146x32").partition("x")
            app.tmux("resize-window", "-t", "chat:0", "-x", width, "-y", height)
            yield app
        finally:
            app.close()


def capture(app, name, screen=None):
    if folder := os.environ.get("STOP3_CAPTURES"):
        Path(folder, name + ".txt").write_text(app.screen() if screen is None else screen)


def capture_calls(box, name):
    if folder := os.environ.get("STOP3_CAPTURES"):
        calls = [{"agent": call["agent"], "argv": call["argv"]} for call in box.turn_calls()]
        Path(folder, name + ".json").write_text(json.dumps(calls, indent=2) + "\n")


def send_and_finish(app, words):
    before = max((row["id"] for row in turns(app.box)), default=0)
    app.send(words)
    call = received(app, words)
    app.wait(lambda: any(row["id"] > before and row["outcome"] == "completed"
                         for row in turns(app.box)), "completed turn")
    return call


def exit_app(app):
    app.send("/exit")
    app.wait(lambda: app.tmux("display-message", "-p", "-t", "chat:0.0",
                              "#{pane_dead}").stdout.strip() == "1", "clean exit")


def input_line(app):
    return next((line.strip() for line in reversed(app.screen().splitlines())
                 if line.lstrip().startswith("❯")), "")


def saved_selection(box, conversation):
    return json.loads(sessions.setting(box.db, f"chat.target:{conversation}", "null"))


def switch_plain(app, key, name):
    app.send("/" + key)
    app.wait(lambda: any(line.strip().removeprefix("> ").strip() == f"agent: {name}"
                         for line in app.screen().rstrip().splitlines()[-2:]), f"selected {name}")


class SavedChatTypeahead(unittest.TestCase):
    def test_a_message_waits_for_replay_and_the_agent_command(self):
        with Sandbox() as box:
            async def scenario(pilot, app):
                await to(pilot, app, "codex")
                await send(pilot, app, "the saved chat")
                await settle(pilot, app, 1)
                await app.command("/sessions", "")

                entered, release = asyncio.Event(), asyncio.Event()
                replay, route = app.replay, app.route
                too_early = []

                async def held_replay(*args, **kwargs):
                    entered.set()
                    await release.wait()
                    await replay(*args, **kwargs)

                async def record_route(*args, **kwargs):
                    if not release.is_set():
                        too_early.append(args[0])
                    await route(*args, **kwargs)

                with patch.object(app, "replay", held_replay), patch.object(app, "route", record_route):
                    await pilot.press("enter")
                    await asyncio.wait_for(entered.wait(), 5)
                    try:
                        for event in SafePasteParser().feed("/claude\rmessage typed during replay\r"):
                            app.post_message(event)
                        await asyncio.sleep(0.4)  # replay is still held while the queued keys reach the editor
                    finally:
                        release.set()
                    await settle(pilot, app, 2)
                self.assertEqual(too_early, [])
                self.assertEqual([(call["agent"], call["argv"][-1]) for call in box.turn_calls()[1:]],
                                 [("claude", "message typed during replay")])

            run(box, scenario)


@unittest.skipUnless(TMUX, "tmux is required")
class Stop3(unittest.TestCase):
    def test_early_stop_with_a_draft_has_one_notice_and_up_recalls_newest(self):
        with Sandbox(FAKE_STDIN_DELAY="4") as box, terminal(box) as app:
            app.send("/claude")
            app.wait_screen("Message Claude Code")
            notices = []
            for number, (prompt, key) in enumerate(
                    (("older stopped message", "M-x"), ("newest stopped message", "Escape")), 1):
                app.send(prompt)
                app.wait_screen("esc interrupt")
                app.wait(lambda: any(row["outcome"] == "running" for row in turns(box)),
                         "turn started before the stand-in reads")
                app.type("keep this draft")
                app.wait_screen("keep this draft")
                app.keys(key)
                app.wait(lambda: app.screen().count("press Up on an empty input") >= number,
                         "stopped message can be recalled")
                app.wait(lambda: "esc interrupt" not in app.screen(), "reply stopped")
                notices.append(capture_stop := app.screen())
                capture(app, "stop-" + key, capture_stop)
                self.assertEqual(input_line(app), "❯ keep this draft")
                app.keys("Home", "C-k")
                app.wait(lambda: "keep this draft" not in input_line(app), "cleared draft")

            recalled = []
            for label in ("first", "second"):
                app.keys("Up")
                app.wait(lambda: "stopped message" in input_line(app)
                         and (not recalled or input_line(app) != recalled[-1]), "restored message")
                recalled.append(input_line(app))
                capture(app, "stop-up-" + label)
            app.keys("Down")
            app.wait(lambda: input_line(app) == recalled[0], "newer message on Down")
            capture(app, "stop-down")
            self.assertFalse(box.turn_calls())
            self.assertEqual(
                [(screen.count("press Up on an empty input"),
                  "back in the input" in " ".join(screen.replace("│", " ").split())) for screen in notices],
                [(1, False), (2, False)],
            )
            self.assertEqual(recalled, ["❯ newest stopped message", "❯ older stopped message"])

    def test_early_stop_with_empty_input_says_it_is_back(self):
        with Sandbox(FAKE_STDIN_DELAY="4") as box, terminal(box) as app:
            app.send("/claude")
            app.wait_screen("Message Claude Code")
            app.send("return to empty input")
            app.wait_screen("esc interrupt")
            app.keys("M-x")
            app.wait(lambda: input_line(app) == "❯ return to empty input", "restored input")
            screen = app.wait_screen("nothing was sent")
            capture(app, "stop-empty", screen)
            self.assertIn("back in the input", " ".join(screen.replace("│", " ").split()))
            self.assertNotIn("press Up", screen)
            self.assertFalse(box.turn_calls())

    def test_saved_chat_open_keeps_command_and_messages_in_typed_order(self):
        with Sandbox() as box, terminal(box) as app:
            app.send("/codex")
            app.wait_screen("Message Codex")
            original = send_and_finish(app, "long saved chat")
            exit_app(app)
            log = history.TurnLog(box.db, original["argv"][1], "codex")
            log.event("user", text="generated saved events")
            chunk = "saved tool output\n" * 1024
            for number in range(256):
                log.event("tool_end", id=f"tool-{number}", name="read", state="ok", output=chunk)
            log.event("text", text="END OF LONG SAVED CHAT")
            log.finish(0, "completed")
            self.assertGreater(sum(len(data["output"]) for kind, data in history.turn_events(box.db, log.turn_id)
                                   if kind == "tool_end"), 4 * 1024 * 1024)
            app.start()
            app.send("/sessions")
            app.wait_screen("saved chats")
            target = ("send-keys", "-t", "chat:0.0")
            # One tmux request puts all these real keys in the terminal while it is opening.
            started = time.monotonic()
            app.tmux(*target, "Enter", ";", *target, "-l", "/claude", ";", *target, "Enter",
                     ";", *target, "-l", "first typed during open", ";", *target, "Enter",
                     ";", *target, "-l", "second typed during open", ";", *target, "Enter")
            app.wait_screen("END OF LONG SAVED CHAT")
            elapsed = time.monotonic() - started
            app.wait(lambda: len(box.turn_calls()) >= 3, "both messages received")
            app.wait(lambda: sum(row["outcome"] == "completed" for row in turns(box)) >= 4,
                     "both messages finished")
            capture(app, "open")
            capture_calls(box, "open-calls")
            if folder := os.environ.get("STOP3_CAPTURES"):
                Path(folder, "open-time.txt").write_text(f"{elapsed:.3f} s to see the saved reply\n")
            self.assertEqual([(call["agent"], call["argv"][-1]) for call in box.turn_calls()[1:]],
                             [("claude", "first typed during open"), ("claude", "second typed during open")])

    def test_plain_resume_and_switch_share_full_screen_model_selection(self):
        with Sandbox() as box, terminal(box) as app:
            app.send("/codex")
            app.wait_screen("Message Codex")
            first = send_and_finish(app, "plain model opening")
            app.keys("Tab", "Down", "Escape")
            app.wait_screen("Message Codex gpt-6.2-sol")
            second = send_and_finish(app, "second model entry")
            first_id, second_id = first["argv"][1], second["argv"][1]
            conversation = sessions.conversation_of(box.db, first_id)
            app.keys("Tab", "Up", "Escape")
            app.wait_screen("Message Codex gpt-6.2-astra")
            app.wait(lambda: saved_selection(box, conversation)[0] == first_id, "saved first model")
            capture(app, "plain-selected-model")
            exit_app(app)

            app.plain = True
            app.start()
            app.send(f"/resume {second_id[:8]}")
            app.wait_screen("resumed Codex")
            # The id names the Sol entry, as its /sessions row shows: it opens and is saved.
            probe = send_and_finish(app, "plain selection probe")
            resumed = saved_selection(box, conversation)
            capture(app, "plain-resume")
            switch_plain(app, "claude", "Claude Code")
            saved = saved_selection(box, conversation)
            capture(app, "plain-switch")
            switch_plain(app, "codex", "Codex")
            switched_back = saved_selection(box, conversation)
            switch_plain(app, "claude", "Claude Code")
            exit_app(app)

            app.start()
            app.send(f"/resume {second_id[:8]}")
            app.wait_screen("resumed Codex")
            agent_probe = send_and_finish(app, "plain saved agent probe")
            capture(app, "plain-resume-agent")
            switch_plain(app, "claude", "Claude Code")
            exit_app(app)

            app.plain = False
            app.start()
            app.send("/sessions")
            app.wait_screen("saved chats")
            app.keys("Enter")
            app.wait_screen("plain saved agent probe")
            capture(app, "plain-reopened-full")
            final = send_and_finish(app, "full screen after plain switch")
            capture_calls(box, "plain-calls")
            self.assertEqual((probe["argv"][1:3], resumed[0], saved[2], switched_back[0],
                              agent_probe["argv"][1], final["agent"]),
                             ([second_id, "gpt-6.2-sol"], second_id, "claude", second_id, second_id, "claude"))
