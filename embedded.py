"""Display a manually submitted turn using the installed CLI's JSON event stream."""

import json
import os
import re
import shutil
import signal
import subprocess
import sys

from terminal_ui import fit, styled


def plain(value):
    return "".join(ch for ch in str(value) if ch.isprintable() or ch in "\n\t")


class TurnOutput:
    def __init__(self, session_id):
        self.session_id = session_id
        self.partial = False
        self.answered = False
        self.finished = False
        self.failed = False
        self.word = ""
        self.spacing = ""
        self.column = 0

    def reply(self, text, *, complete=True):
        # Deltas may split a word. Keep it until its width is known.
        tokens = re.findall(r"\n|[^\S\n]+|\S+", self.word + plain(text))
        self.word = ""
        if tokens and not complete and not tokens[-1].isspace():
            self.word = tokens.pop()
        width = max(8, min(100, shutil.get_terminal_size().columns - 4))
        for token in tokens:
            if token == "\n":
                sys.stdout.write("\n")
                self.column, self.spacing = 0, ""
            elif token.isspace():
                self.spacing += token.expandtabs(4)
            else:
                cells = fit(token, len(token) * 2)[1]
                if self.column and self.column + len(self.spacing) + cells > width:
                    sys.stdout.write("\n")
                    self.column, self.spacing = 0, ""
                if not self.column:
                    sys.stdout.write("  ")
                sys.stdout.write(self.spacing + token)
                self.column += len(self.spacing) + cells
                self.spacing = ""
        if complete and self.column:
            sys.stdout.write("\n")
            self.column = 0
        if complete:
            self.spacing = ""
        sys.stdout.flush()

    def claude(self, event):
        if event.get("session_id") not in (None, self.session_id):
            raise ValueError("Claude returned a different session ID.")
        kind = event.get("type")
        if kind == "stream_event":
            stream = event["event"]
            delta = stream.get("delta", {})
            if delta.get("type") == "text_delta":
                self.reply(delta["text"], complete=False)
                self.partial = self.answered = True
            elif stream.get("type") == "content_block_stop" and self.partial:
                self.reply("")
        elif kind == "assistant":
            self.reply("")
            for block in event["message"]["content"]:
                if block["type"] == "text" and not self.partial:
                    self.reply(block["text"])
                    self.answered = True
                elif block["type"] == "tool_use":
                    print("  " + styled("Tool", "36") + "  " + plain(block["name"]), flush=True)
            self.partial = False
        elif kind == "user":
            message = event.get("message", {}).get("content", [])
            for block in message if isinstance(message, list) else []:
                if block.get("type") == "tool_result" and block.get("is_error"):
                    print("  Tool error  " + plain(block.get("content", "")), flush=True)
        elif kind == "result":
            self.reply("")
            self.finished = True
            self.failed = bool(event.get("is_error"))
            if self.failed or not self.answered:
                print(plain(event.get("result") or event.get("errors", "")), flush=True)
            if event.get("permission_denials"):
                print("  Tool permission denied. Use /native for interactive approvals.", flush=True)

    def codex(self, event):
        kind = event.get("type")
        if kind == "thread.started" and event.get("thread_id") != self.session_id:
            raise ValueError("Codex returned a different thread ID.")
        if kind in ("error", "turn.failed"):
            print("  Codex  " + plain(event.get("message") or event.get("error")), flush=True)
            if kind == "turn.failed":
                self.finished = self.failed = True
        elif kind == "turn.completed":
            self.finished = True
        elif kind in ("item.started", "item.completed"):
            item = event["item"]
            item_type = item.get("type")
            if item_type == "agent_message" and kind == "item.completed":
                self.reply(item["text"])
            elif item_type in ("command_execution", "mcp_tool_call", "file_change", "web_search"):
                label = item.get("command") or item.get("tool") or item_type
                status = item.get("status") or kind.split(".")[1]
                print("  " + styled("Tool", "36") + f"  {plain(label)}  [{plain(status)}]", flush=True)
                if item.get("exit_code") not in (None, 0):
                    print(plain(item.get("aggregated_output", "")), flush=True)


def run(agent, session_id, fresh, prompt, workspace, lock_fds):
    if agent == "claude":
        argv = ["claude", "-p", "--verbose", "--output-format", "stream-json",
                "--include-partial-messages", "--session-id" if fresh else "--resume", session_id]
    else:
        argv = ["codex", "exec", "resume", "--json", session_id]
    argv.extend(["--", prompt])
    output = TurnOutput(session_id)
    render = output.claude if agent == "claude" else output.codex
    with subprocess.Popen(argv, cwd=workspace, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace", start_new_session=True,
                          pass_fds=lock_fds) as process:
        try:
            for line in process.stdout:
                if line.strip():
                    render(json.loads(line))
            code = process.wait()
        except (KeyboardInterrupt, ValueError, KeyError, TypeError) as exc:
            if process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if isinstance(exc, KeyboardInterrupt):
                print("\n  Turn interrupted.", flush=True)
                return 130
            print(f"  Could not read {agent}'s event stream: {exc}", flush=True)
            return 1
    if not code and not output.finished:
        print("  Agent exited before reporting a completed turn.")
        return 1
    return code or int(output.failed)
