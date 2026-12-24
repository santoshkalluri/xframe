"""A scripted story for the README pictures: the stand-in agents of tests/fakes fix a small real bug.

The words are written here. The edits and the commands are real: they run in the demo folder, so what
xframe reports in the pictures (files, commands, exit codes) is what it really saw.
"""
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/fakes"))
import fakeagent  # noqa: E402

TESTS = "python3 -m unittest -q"
FIRST = ("The discount was taken off **every item** instead of once per order.\n\n"
         "I moved it out of the loop in `cart.py`. All 3 tests pass now.")
SECOND = ("Good catch, Codex was right. A total can no longer go below zero, and I added a test for it.\n\n"
          "All 4 tests pass.")
VERDICT = ("verdict: needs revision\n\n"
           "The fix is right, but one case is missing. A discount bigger than the order gives a "
           "negative total: a 5.00 order with 8.00 off comes to -3.\n\n"
           "Stop the total at zero and add a test for it.")


def run(command):
    return subprocess.run(command, shell=True, capture_output=True, text=True)


def edit(name, old, new):
    path = Path.cwd() / name
    text = path.read_text()
    assert old in text, (name, old)
    path.write_text(text.replace(old, new))


def fix_one():
    edit("cart.py", "    result = 0\n    for price in prices:\n        result += price - discount\n    return result\n",
         "    return sum(prices) - discount\n")


def fix_two():
    edit("cart.py", "return sum(prices) - discount", "return max(0, sum(prices) - discount)")
    edit("test_cart.py", "\n\nif __name__", "\n    def test_discount_bigger_than_order(self):\n"
         "        self.assertEqual(total([5], discount=8), 0)\n\n\nif __name__")


def claude_turn(native_id, mode, prompt="", *, hook_events=False):
    emit = fakeagent.emit
    revise = "verdict: needs revision" in prompt or "negative total" in prompt
    emit(fakeagent.fixture_lines("claude_turn.jsonl", {
        fakeagent.CLAUDE_RECORDED_ID: native_id, fakeagent.RECORDED_WORKSPACE: os.getcwd(),
        "claude-haiku-5-5": os.environ.get("FAKE_REPORTED_MODEL", "claude-haiku-5-5")})[0])

    def tool(key, name, data, work):
        emit({"type": "assistant", "session_id": native_id, "message": {"id": "msg_" + key, "role": "assistant",
              "content": [{"type": "tool_use", "id": key, "name": name, "input": data}]}}, 0.3)
        time.sleep(float(os.environ.get("DEMO_STEP", "0.3")))
        done = work()
        block = {"type": "tool_result", "tool_use_id": key, "content": (done.stdout + done.stderr) if done else ""}
        if done and done.returncode:
            block["is_error"] = True
        emit({"type": "user", "session_id": native_id, "message": {"role": "user", "content": [block]}})

    cart = str(Path.cwd() / "cart.py")
    time.sleep(0.3)                       # xframe looks at the folder first
    if not revise:
        tool("r1", "Read", {"file_path": cart}, lambda: run("cat cart.py"))
    tool("e1", "Edit", {"file_path": cart}, fix_two if revise else fix_one)
    tool("b1", "Bash", {"command": TESTS}, lambda: run(TESTS))
    text = SECOND if revise else FIRST
    emit({"type": "stream_event", "session_id": native_id,
          "event": {"type": "message_start", "message": {"id": "msg_text"}}})
    emit({"type": "stream_event", "session_id": native_id,
          "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}})
    for start in range(0, len(text), 9):
        emit({"type": "stream_event", "session_id": native_id, "event": {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": text[start:start + 9]}}})
    emit({"type": "assistant", "session_id": native_id, "message": {"id": "msg_text", "role": "assistant",
          "content": [{"type": "text", "text": text}]}})
    emit({"type": "result", "subtype": "success", "is_error": False, "duration_ms": 9000, "num_turns": 1,
          "result": text, "session_id": native_id, "total_cost_usd": 0.0042,
          "usage": {"input_tokens": 12, "cache_creation_input_tokens": 1800, "cache_read_input_tokens": 20000,
                    "output_tokens": 240}, "permission_denials": []}, 0)


def appserver_turn(out, stop, thread, turn, mode):
    def note(method, params):
        out({"method": method, "params": {"threadId": thread, "turnId": turn, **params}})
        time.sleep(fakeagent.delay())

    def item(kind, data, started=False):
        note("item/started" if started else "item/completed", {"item": {"type": kind, **data}})

    time.sleep(0.3)
    probe = "python3 -c 'from cart import total; print(total([5], discount=8))'"
    for key, command in (("c1", TESTS), ("c2", probe)):
        item("commandExecution", {"id": key, "command": command, "status": "inProgress"}, started=True)
        time.sleep(float(os.environ.get("DEMO_STEP", "0.3")))
        done = run(command)
        item("commandExecution", {"id": key, "command": command, "exitCode": done.returncode,
                                  "status": "failed" if done.returncode else "completed",
                                  "aggregatedOutput": done.stdout + done.stderr})
    item("agentMessage", {"id": "m1", "text": ""}, started=True)
    for start in range(0, len(VERDICT), 9):
        note("item/agentMessage/delta", {"itemId": "m1", "delta": VERDICT[start:start + 9]})
    item("agentMessage", {"id": "m1", "text": VERDICT})
    counts = {"inputTokens": 23000, "outputTokens": 180}
    note("thread/tokenUsage/updated", {"tokenUsage": {"last": counts, "total": counts}})
    out({"method": "turn/completed", "params": {"threadId": thread, "turn": {
        "id": turn, "status": "completed", "error": None, "durationMs": 6000}}})


fakeagent.claude_turn = claude_turn
fakeagent.appserver_turn = appserver_turn
