"""The event-yielding core: sessions, locks, turns, against the fake agents."""

import asyncio
import os
import json
from pathlib import Path
import time
import unittest

from helpers import ROOT, Sandbox, alive

from agents import base as ev
from agents import claude, codex
import agents
import sessions
from textsafe import clean
from workspace import SessionStarted, Workspace

FIXTURES = ROOT / "tests" / "fixtures"


async def collect(ws, prompt):
    return [event async for event in ws.send(prompt)]


def kinds(events, kind):
    return [event for event in events if isinstance(event, kind)]


class ParserTest(unittest.TestCase):
    """The parsers read the streams recorded from the real CLIs."""

    def test_usage_distinguishes_zero_from_missing(self):
        counts = {"input_tokens": 0, "output_tokens": 0}
        for parser, kind in ((claude.Parser("s", "/tmp"), "result"),
                             (codex.Parser("s", "/tmp"), "turn.completed")):
            with self.subTest(kind=kind):
                done, = parser.feed({"type": kind, "usage": counts, "total_cost_usd": 0})
                self.assertEqual((done.tokens_in, done.tokens_out), (0, 0))
                if kind == "result":
                    self.assertEqual(done.cost, 0)
                missing, = parser.feed({"type": kind})
                self.assertEqual((missing.tokens_in, missing.tokens_out, missing.cost), (None, None, None))

    def test_real_claude_stream(self):
        lines = FIXTURES.joinpath("claude_turn.jsonl").read_text().splitlines()
        session = json.loads(lines[0])["session_id"]
        parser = claude.Parser(session, "/tmp/tmp.aapID4vNJk")
        events = [e for line in lines for e in parser.feed(json.loads(line))]
        tools = {}
        for event in kinds(events, ev.Tool):
            tools.setdefault(event.id, []).append(event)
        self.assertEqual(len(tools), 2)
        final = [calls[-1].state for calls in tools.values()]
        self.assertEqual(sorted(final), ["error", "ok"])
        summaries = {e.summary for e in kinds(events, ev.Tool) if e.summary}
        self.assertEqual(summaries, {"note.txt", "missing.txt"})
        streamed = "".join(e.text for e in kinds(events, ev.TextDelta))
        complete = kinds(events, ev.Text)[-1].text
        self.assertEqual(streamed, complete)   # nothing lost, the last line included
        done = kinds(events, ev.Done)[0]
        self.assertTrue(done.ok)
        self.assertAlmostEqual(done.cost, 0.00526133)
        self.assertEqual(done.tokens_out, 314)

    def test_real_codex_stream(self):
        lines = FIXTURES.joinpath("codex_turn.jsonl").read_text().splitlines()
        thread = json.loads(lines[0])["thread_id"]
        parser = codex.Parser(thread, "/tmp")
        events = [e for line in lines for e in parser.feed(json.loads(line))]
        finished = {e.id: e for e in kinds(events, ev.Tool)}
        self.assertEqual(finished["item_4"].summary, "frostkeep run -- cat note.txt")
        self.assertEqual(finished["item_4"].state, "ok")
        self.assertEqual(finished["item_5"].state, "error")
        self.assertIn("No such file", finished["item_5"].output)
        self.assertEqual(len(kinds(events, ev.Text)), 2)
        self.assertTrue(kinds(events, ev.Done)[0].ok)

    def test_streamed_deltas_are_cleaned_before_they_reach_the_ui(self):
        # The parser passes deltas raw; Turn.events cleans them as one stream, so a
        # sequence split between two deltas is removed whole (see test_step5).
        from textsafe import StreamCleaner
        parser = claude.Parser("s", "/tmp")
        stream = StreamCleaner()
        shown = ""
        for part in ("a\x1b[2Jb\x1b]0;t", "\x07c\x9b1", "m"):
            events = parser.feed({"type": "stream_event", "event": {
                "type": "content_block_delta", "delta": {"type": "text_delta", "text": part}}})
            shown += stream.feed(events[0].text)
        self.assertEqual(shown + stream.end(), "abc")

    def test_wrong_session_id_is_refused(self):
        parser = claude.Parser("11111111-1111-1111-1111-111111111111", "/tmp")
        with self.assertRaises(ev.ProtocolMismatch):
            parser.feed({"type": "system", "session_id": "22222222-2222-2222-2222-222222222222"})


class TurnTest(unittest.TestCase):
    def test_first_turn_uses_session_id_then_resume(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox() as box:
                ws = Workspace(box.db, box.workspace)
                ws.set_agent(agent)
                first = asyncio.run(collect(ws, "hello"))
                self.assertIsInstance(first[0], SessionStarted)
                second = asyncio.run(collect(ws, "again"))
                self.assertFalse(kinds(second, SessionStarted))
                calls = box.turn_calls()
                self.assertEqual(len(calls), 2)
                native = first[0].native_id
                if agent == "claude":
                    self.assertEqual(calls[0]["argv"][5:7], ["--session-id", native])
                    self.assertEqual(calls[1]["argv"][5:7], ["--resume", native])
                else:
                    self.assertEqual(calls[0]["argv"], ["app-server:turn/start", native, "", "", "policy:{}", "--", "hello"])
                    # the thread was reserved through the app server first
                    self.assertIn(["app-server"], [c["argv"] for c in box.calls()])
                self.assertEqual({c["cwd"] for c in calls}, {str(box.workspace)})
                row = sessions.get_session(box.db, native)
                self.assertEqual(row["last_exit"], 0)
                self.assertEqual(row["title"], "hello")

    def test_claude_session_flag_follows_its_own_record(self):
        """Claude writes a session file only once a message is sent: that file decides."""
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            native = sessions.create_session(box.db, "claude", str(box.workspace), "x",
                                             native_id=str(__import__("uuid").uuid4()))
            ws.resume(native)                 # saved, but Claude has never seen it
            events = asyncio.run(collect(ws, "hi"))
            self.assertFalse(kinds(events, ev.Error), events)
            ws.fresh = True                   # told it is new, but Claude now has it
            events = asyncio.run(collect(ws, "hi again"))
            self.assertFalse(kinds(events, ev.Error), events)
            self.assertEqual([c["argv"][5] for c in box.turn_calls()], ["--session-id", "--resume"])

    def test_claude_retry_still_covers_an_unreadable_record(self):
        """With no record folder to read, the old flag stands and the retry fixes it once."""
        with Sandbox() as box:
            config = box.dir / "claude-config-not-created-yet"
            os.environ["CLAUDE_CONFIG_DIR"] = str(config)
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            # Step 27: sending follows Claude's own trust record, which cannot be read here either;
            # this test is about the session retry, so Claude is taken to trust the folder.
            adapter = agents.get("claude")
            adapter.will_ask = lambda path: False
            try:
                native = sessions.create_session(box.db, "claude", str(box.workspace), "x",
                                                 native_id=str(__import__("uuid").uuid4()))
                ws.resume(native)
                events = asyncio.run(collect(ws, "hi"))
            finally:
                del adapter.will_ask
            self.assertFalse(kinds(events, ev.Error), events)
            self.assertEqual([c["argv"][5] for c in box.turn_calls()], ["--resume", "--session-id"])

    def test_failures_become_error_events(self):
        cases = {
            "exit": "exited with status 2",
            "crash": "was stopped by SIGKILL",
            "limit": "usage limit is reached; it resets",
        }
        for mode, text in cases.items():
            with self.subTest(mode=mode), Sandbox() as box:
                ws = Workspace(box.db, box.workspace)
                ws.set_agent("claude")
                events = asyncio.run(collect(ws, f"go [fake:{mode}]"))
                errors = kinds(events, ev.Error)
                self.assertEqual(len(errors), 1, events)
                self.assertIn(text, errors[0].text)
                if mode == "limit":
                    self.assertIn("weekly limit", errors[0].detail)     # the CLI's own words stay
                self.assertIsInstance(events[-1], ev.Exit)
                self.assertFalse(ws.busy)

    def test_garbage_lines_are_skipped_not_fatal(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent), Sandbox() as box:
                ws = Workspace(box.db, box.workspace)
                ws.set_agent(agent)
                events = asyncio.run(collect(ws, "go [fake:garbage]"))
                self.assertFalse(kinds(events, ev.Error))
                self.assertTrue(any("unreadable" in n.text for n in kinds(events, ev.Notice)))
                self.assertTrue(kinds(events, ev.Done))

    def test_permission_denial_marks_the_tool(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            events = asyncio.run(collect(ws, "go [fake:denied]"))
            states = [e.state for e in kinds(events, ev.Tool) if e.id == "toolu_fake_denied"]
            self.assertEqual(states[-1], "denied")
            self.assertTrue(any("permission" in n.text for n in kinds(events, ev.Notice)))

    def test_agent_text_is_cleaned(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("codex")
            events = asyncio.run(collect(ws, "go [fake:inject]"))
            text = kinds(events, ev.Text)[0].text
            for bad in ("\x1b", "\x07", "\x08", "\x9b"):
                self.assertNotIn(bad, text)
            self.assertIn("[red]not red[/]", text)   # markup stays literal text


class InterruptTest(unittest.TestCase):
    def run_interrupt(self, mode, agent="claude"):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent(agent)

            async def scenario():
                events = []

                async def consume():
                    async for event in ws.send(f"wait [fake:{mode}]"):
                        events.append(event)
                task = asyncio.create_task(consume())
                while not [c for c in box.calls() if c["agent"] == "grandchild"]:
                    await asyncio.sleep(0.05)
                started = time.monotonic()
                self.assertTrue(ws.interrupt())
                await asyncio.wait_for(task, 10)
                return events, time.monotonic() - started

            events, seconds = asyncio.run(scenario())
            self.assertTrue(events[-1].interrupted)
            pid = box.turn_calls()[0]["pid"]
            self.assertFalse(alive(pid), "agent process still running after interrupt")
            grandchild = [c["pid"] for c in box.calls() if c["agent"] == "grandchild"][0]
            deadline = time.monotonic() + 3
            while alive(grandchild) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(alive(grandchild), "the agent's own child survived the interrupt")
            # the lock is free again and the next message works
            lock = sessions.SessionLock(box.db, ws.session)
            lock.acquire()
            lock.release()
            after = asyncio.run(collect(ws, "next"))
            self.assertTrue(kinds(after, ev.Done))
            return seconds

    def test_interrupt_kills_group_and_frees_session(self):
        self.assertLess(self.run_interrupt("hang"), 1.5)
        self.run_interrupt("hang", agent="codex")

    def test_interrupt_escalates_when_sigterm_is_ignored(self):
        seconds = self.run_interrupt("stubborn")
        self.assertGreater(seconds, 1.0)
        self.assertLess(seconds, 5)

    def test_abandoned_turn_does_not_leave_the_agent_running(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")

            async def scenario():
                async def consume():
                    async for _ in ws.send("wait [fake:hang]"):
                        pass
                task = asyncio.create_task(consume())
                while not box.turn_calls():
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.2)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            asyncio.run(scenario())
            pid = box.turn_calls()[0]["pid"]
            deadline = time.monotonic() + 4
            while alive(pid) and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(alive(pid))


class LockTest(unittest.TestCase):
    def test_second_writer_is_refused(self):
        with Sandbox() as box:
            ws = Workspace(box.db, box.workspace)
            ws.set_agent("claude")
            asyncio.run(collect(ws, "hello"))
            holder = sessions.SessionLock(box.db, ws.session)
            holder.acquire()
            try:
                with self.assertRaises(sessions.ProtocolError):
                    asyncio.run(collect(ws, "blocked"))
            finally:
                holder.release()
            self.assertTrue(kinds(asyncio.run(collect(ws, "free")), ev.Done))

    def test_lock_dir_follows_state_override(self):
        with Sandbox() as box:
            self.assertEqual(sessions.state_dir(), box.dir / "state")
            sessions.initialize(box.db)
            native = sessions.create_session(box.db, "claude", str(box.workspace), "t")
            lock = sessions.SessionLock(box.db, native)
            lock.acquire()
            try:
                self.assertTrue((box.dir / "state" / "session-locks" / native).exists())
            finally:
                lock.release()
            self.assertFalse(Path.home().joinpath(".local/state/xframe/session-locks", native).exists())


class SanitizeTest(unittest.TestCase):
    def test_escape_sequences_and_controls_are_removed(self):
        samples = {
            "a\x1b[2Jb": "ab",
            "a\x1b]0;title\x07b": "ab",
            "a\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\b": "alinkb",
            "a\x9b31mb": "ab",
            "a\x1bPqpayload\x1b\\b": "ab",
            "x‮evil‬y": "xevily",
            "1\r\n2\r3": "1\n2\n3",
            "tab\there": "tab    here",
            "keep [red]markup[/] literal": "keep [red]markup[/] literal",
            "bell\x07 bs\x08 nul\x00 del\x7f": "bell bs nul del",
        }
        for raw, expected in samples.items():
            with self.subTest(raw=raw):
                self.assertEqual(clean(raw), expected)

    def test_unterminated_sequences_do_not_leak(self):
        self.assertNotIn("\x1b", clean("start \x1b[31"))
        self.assertNotIn("\x1b", clean("start \x1b]0;never ends"))


if __name__ == "__main__":
    unittest.main()
