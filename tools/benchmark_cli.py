#!/usr/bin/env python3
"""Compare an installed Claude Code or Codex CLI on XFRAME's bundled color fixture."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from functools import partial

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_trial
import redact
from textsafe import clean


def invoke(command, folder, prompt):
    with subprocess.Popen(command, cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as proc:
        try:
            stdout, stderr = proc.communicate(prompt.encode(), timeout=75)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        return proc.returncode, stdout, stderr


def claude_answer(raw):
    info = json.loads(raw)
    if not isinstance(info, dict):
        raise ValueError("Expected a Claude result object.")
    if info.get("is_error"):
        raise ValueError(clean(redact.text(str(info.get("result") or "Claude reported an error.")))[:480])
    usage = info.get("usage") or {}
    if not isinstance(usage, dict):
        raise ValueError("Invalid Claude usage record.")
    tools = usage.get("server_tool_use") or {}
    if not isinstance(tools, dict):
        raise ValueError("Invalid Claude tool usage record.")
    if any(tools.values()) or info.get("permission_denials") or tool_block(info):
        raise ValueError("Claude reported tool use or a tool permission request.")
    models = info.get("modelUsage") or {}
    if not isinstance(models, dict):
        raise ValueError("Invalid Claude model usage record.")
    model = ", ".join(models) or None
    content = info.get("structured_output")
    content = json.dumps(content) if content is not None else info.get("result")
    tokens_in = token_count(usage, "input_tokens")
    if tokens_in is not None:
        tokens_in += sum(token_count(usage, key) or 0 for key in ("cache_read_input_tokens", "cache_creation_input_tokens"))
    return content, model, tokens_in, token_count(usage, "output_tokens")


def tool_block(value):
    if isinstance(value, dict):
        if value.get("type") in ("tool_use", "server_tool_use", "tool_result"):
            return True
        return any(tool_block(item) for item in value.values())
    return isinstance(value, list) and any(tool_block(item) for item in value)


def token_count(usage, key):
    value = usage.get(key)
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("Invalid provider token count.")
    return value


def codex_answer(raw, answer_path):
    usage = None
    completed = False
    for line in raw.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Invalid Codex event.")
        item = event.get("item")
        # Codex can emit diagnostic items even before turn.started. The turn outcome is a separate event.
        if item is not None and (not isinstance(item, dict)
                                 or item.get("type") not in ("agent_message", "reasoning", "error")):
            raise ValueError("Codex emitted a tool or unsupported item in a source-only turn.")
        if event.get("type") in ("error", "turn.failed"):
            raise ValueError("Codex reported a failed turn.")
        if event.get("type") == "turn.completed":
            completed = True
            usage = event.get("usage") or {}
    if not completed or not isinstance(usage, dict) or not answer_path.is_file():
        raise ValueError("Missing completed Codex turn or final answer.")
    return answer_path.read_text(), None, token_count(usage, "input_tokens"), token_count(usage, "output_tokens")


def answer_turn(db, run_id, stage, *, agent, model, prompt, fields):
    schema = json.dumps({"type": "object", "properties": fields, "required": list(fields),
                         "additionalProperties": False})
    with tempfile.TemporaryDirectory(prefix="xframe-color-") as folder:
        answer_path = Path(folder) / "answer.json"
        if agent == "claude":
            command = ["claude", "-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--no-chrome",
                       "--no-session-persistence", "--output-format", "json", "--model", model, "--json-schema", schema]
        else:
            schema_path = Path(folder) / "schema.json"
            schema_path.write_text(schema)
            command = ["codex", "exec", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check",
                       "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "unified_exec",
                       "--disable", "multi_agent", "-c", 'web_search="disabled"', "--json",
                       "--output-schema", str(schema_path), "-m", model, "-o", str(answer_path), "-"]
        code, stdout, stderr = invoke(command, folder, prompt)
        with db:
            db.execute("UPDATE local_trial_turns SET response=?,response_sha256=? WHERE run_id=? AND stage=?",
                       (stdout.decode(errors="replace"), hashlib.sha256(stdout).hexdigest(), run_id, stage))
        if code:
            detail = clean(redact.text((stderr or stdout).decode(errors="replace"))).strip()[-480:]
            raise ValueError(f"{agent} exited {code}. {detail}")
        content, reported, tokens_in, tokens_out = (claude_answer(stdout) if agent == "claude"
                                                   else codex_answer(stdout, answer_path))
        if not isinstance(content, str):
            raise ValueError("Missing response content.")
        with db:
            db.execute("UPDATE local_trial_turns SET content=?,model=?,tokens_in=?,tokens_out=? WHERE run_id=? AND stage=?",
                       (content, reported, tokens_in, tokens_out, run_id, stage))
        return json.loads(content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--agent", required=True, choices=("claude", "codex"))
    parser.add_argument("--model", required=True)
    parser.add_argument("--case", required=True, choices=("a", "b"))
    args = parser.parse_args()
    if not args.model.strip():
        parser.error("choose a model")
    with ExitStack() as lifetime:
        db = sqlite3.connect(args.db)
        lifetime.callback(db.close)
        call = partial(answer_turn, agent=args.agent, model=args.model)
        result = local_trial.run_fixture(db, args.case, f"{args.agent}/{args.model}", "cli-json-v1", call, lifetime)
    print(json.dumps(result, indent=2))
    return {"scored": 0, "interrupted": 130}.get(result["stage"], 1)


if __name__ == "__main__":
    sys.exit(main())
