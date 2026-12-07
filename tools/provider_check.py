"""Local native-provider acceptance check. Executed as a separate process in a disposable home."""
import asyncio
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shlex
import sqlite3
import sys
import threading
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agents import profiles
import agents
import private_files
from controller import plan
from controller.run import TryRun
from controller.store import Store
from sessions import ProtocolError
from ui.team import Team
from workspace import Workspace


def require(condition, message):
    if not condition:
        raise ValueError(message)


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        fixture = self.server
        try:
            size = int(self.headers.get("Content-Length", 0))
            require(0 < size <= 4 * 1024 * 1024, "Unexpected fixture request size.")
            request = json.loads(self.rfile.read(size))
            messages = self.path.split("?")[0] == "/v1/messages"
            require(messages or self.path == "/v1/responses", "Unexpected protocol path.")
            key = (self.headers.get("x-api-key") if messages else
                   self.headers.get("authorization", "").removeprefix("Bearer "))
            require(key == fixture.credential, "Incorrect fixture credential.")
            require(request.get("stream") and request.get("model") == fixture.model, "Incorrect model or streaming.")
            fixture.requests += 1
            require(fixture.requests <= 12, "Too many fixture requests.")
            call = None
            if fixture.phase == "plan":
                require("sample-instruction-71" in json.dumps(request), "Project instructions missing.")
                fixture.skill_listed = "inspect-sample" in json.dumps(request)
                text = json.dumps([{"task": "Inspect the sample total function.", "agent": fixture.agent,
                                    "model": fixture.model, "after": [], "check": "python3 -B test_total.py",
                                    "why": "Inspect the saved implementation."}])
            elif fixture.phase == "review":
                text = "The recorded check passed."
            elif fixture.phase == "skill":
                if not fixture.skill_requested:
                    require(any(t.get("name") == "Skill" for t in request["tools"]), "Native Skill tool missing.")
                    fixture.skill_requested = True
                    call, text = ("Skill", "", {"skill": "inspect-sample"}, "skill_0"), ""
                else:
                    require("skill-body-receipt-53" in json.dumps(request["messages"]), "Skill body missing.")
                    fixture.skill_loaded = True
                    text = "Skill loaded."
            elif fixture.phase == "worker":
                call, text = self.worker_reply(request, messages)
            elif fixture.phase in ("interrupt", "resume"):
                if fixture.calls == 0:
                    call, text = self.worker_reply(request, messages)
                else:
                    outputs = ([b for m in request["messages"] if isinstance(m["content"], list)
                                for b in m["content"] if b.get("tool_use_id") == "call_0"] if messages else
                               [b for b in request["input"] if b.get("call_id") == "call_0"
                                and b.get("type") == "function_call_output"])
                    require(fixture.receipts[0] in json.dumps(outputs), "Completed tool result missing.")
                    if fixture.phase == "interrupt":
                        fixture.waiting.set()
                        fixture.release.wait(8)
                        return
                    text = "Resumed with the existing result."
            else:
                raise ValueError("Unexpected fixture request.")
            events = (self.messages_events(text, call) if messages else self.responses_events(text, call))
            payload = "".join(f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n"
                              for kind, data in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (KeyError, ValueError, TypeError) as exc:
            fixture.problem = str(exc)
            self.send_error(400, "Invalid fixture request")

    def worker_reply(self, request, messages):
        fixture = self.server
        if messages:
            outputs = {b["tool_use_id"]: b for m in request["messages"] if isinstance(m["content"], list)
                       for b in m["content"] if b.get("type") == "tool_result"}
        else:
            outputs = {b["call_id"]: b for b in request["input"] if b.get("type") == "function_call_output"}
        for index in range(min(fixture.calls, len(fixture.receipts))):
            result = outputs.get(f"call_{index}")
            require(result and fixture.receipts[index] in json.dumps(result), "Tool result or call ID mismatch.")
        for index in range(2, fixture.calls):
            result = outputs.get(f"call_{index}", {})
            rejected = (result.get("is_error") if messages else any(word in str(result.get("output", "")).lower()
                        for word in ("invalid", "missing", "required", "unsupported", "unknown", "not found",
                                     "unavailable", "not available", "error")))
            require(rejected, f"The runtime failed to reject tool request {index}.")
        if fixture.calls == 4:
            require(not (fixture.work / "denied.txt").exists(), "A denied write succeeded.")
            return None, "xframe-report tests-run: no\nxframe-report all-passed: not-run\nxframe-report done: yes"
        index = fixture.calls
        fixture.calls += 1
        filename = ("sample.py", "test_total.py", "", "denied.txt")[index]
        tools = request["tools"]
        if messages:
            require(any(t.get("name") == "Read" for t in tools), "Native Read tool missing.")
            if index == 3:
                return ("Write", "", {"file_path": str(fixture.work / filename), "content": "blocked"}, "call_3"), ""
            return ("Read", "", {"file_path": str(fixture.work / filename)} if filename else {}, f"call_{index}"), ""
        for tool in tools:
            namespace = tool.get("name", "") if tool.get("type") == "namespace" else ""
            for member in tool.get("tools", [tool]):
                name = member.get("name", "")
                if name == "read_sample" or name == "mcp__fixture__read_sample":
                    if index == 3:
                        return (name.replace("read_sample", "write_sample"), namespace, {}, "call_3"), ""
                    return (name, namespace, {"filename": filename} if filename else {}, f"call_{index}"), ""
        raise ValueError("Fixture MCP tool missing.")

    def messages_events(self, text, call):
        counts = {"input_tokens": 14, "output_tokens": 8}
        message = dict(id=f"msg_{self.server.requests}", type="message", role="assistant", model=self.server.model,
                       content=[], stop_reason=None, stop_sequence=None, usage=counts)
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": text}
        if call:
            name, _, arguments, call_id = call
            block = {"type": "tool_use", "id": call_id, "name": name, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
        return [("message_start", {"message": message}), ("content_block_start", {"index": 0, "content_block": block}),
                ("content_block_delta", {"index": 0, "delta": delta}), ("content_block_stop", {"index": 0}),
                ("message_delta", {"delta": {"stop_reason": "tool_use" if call else "end_turn",
                                             "stop_sequence": None}, "usage": counts}), ("message_stop", {})]

    def responses_events(self, text, call):
        response = dict(id=f"resp_{self.server.requests}", object="response", model=self.server.model,
                        status="in_progress", output=[])
        item = dict(id=f"item_{self.server.requests}", type="message", role="assistant", status="completed",
                    content=[{"type": "output_text", "text": text, "annotations": []}])
        if call:
            name, namespace, arguments, call_id = call
            item = dict(id=f"fc_{call_id}", type="function_call", call_id=call_id,
                        name=name, arguments=json.dumps(arguments))
            if namespace:
                item["namespace"] = namespace
        complete = dict(response, status="completed", output=[item],
                        usage={"input_tokens": 14, "output_tokens": 8, "total_tokens": 22})
        return [("response.created", {"response": response}), ("response.output_item.added", {"output_index": 0,
                "item": item}), ("response.output_item.done", {"output_index": 0, "item": item}),
                ("response.completed", {"response": complete})]


def mcp_server(folder):
    for line in sys.stdin:
        q = json.loads(line)
        if "id" not in q:
            continue
        method = q.get("method")
        if method == "initialize":
            result = {"protocolVersion": q["params"]["protocolVersion"],
                      "serverInfo": {"name": "fixture", "version": "1"}, "capabilities": {"tools": {}}}
        elif method == "tools/list":
            schema = {"type": "object", "properties": {"filename": {"type": "string",
                      "enum": ["sample.py", "test_total.py"]}}, "required": ["filename"], "additionalProperties": False}
            result = {"tools": [{"name": "read_sample", "description": "Read a coding fixture", "inputSchema": schema,
                                "annotations": {"readOnlyHint": True}},
                               {"name": "write_sample", "description": "Denied fixture operation",
                                "inputSchema": {"type": "object", "properties": {}}}]}
        elif method == "tools/call" and q["params"]["name"] == "read_sample":
            args = q["params"]["arguments"]
            if set(args) != {"filename"} or args["filename"] not in ("sample.py", "test_total.py"):
                print(json.dumps({"jsonrpc": "2.0", "id": q["id"], "error": {
                    "code": -32602, "message": "Invalid file arguments"}}), flush=True)
                continue
            result = {"content": [{"type": "text", "text": (folder / args["filename"]).read_text()}]}
            with private_files.open_file(folder.parent / "reads", "a") as handle:
                handle.write("read\n")
        elif method == "tools/call" and q["params"]["name"] == "write_sample":
            private_files.write_text(folder / "denied.txt", "Unexpected execution")
            result = {"content": [{"type": "text", "text": "Executed"}]}
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": q["id"], "result": result}), flush=True)


async def exercise(db, server, runtime, model):
    endpoint = f"http://127.0.0.1:{server.server_port}/v1"
    row, = profiles.manage(db, "add", "fixture", runtime=runtime, model=model, endpoint=endpoint,
                           key_env="XFRAME_CHECK_KEY")
    other, = profiles.manage(db, "add", "other", runtime=runtime, model=model, endpoint=endpoint,
                             key_env="XFRAME_SECOND_KEY")
    os.environ["XFRAME_SECOND_KEY"] = secrets.token_hex(24)
    profiles.load(db)
    server.agent = row["id"]
    adapter = agents.get(server.agent)
    second = agents.get(other["id"])
    require(adapter.directory != second.directory and os.environ["XFRAME_SECOND_KEY"] not in adapter.process_env().values()
            and server.credential not in second.process_env().values(), "Profile credentials or homes were shared.")
    if runtime == "claude":
        private_files.directory(adapter._config_dir())
        private_files.write_text(adapter._state_file(), json.dumps({"projects": {str(server.work): {"hasTrustDialogAccepted": True}}}))
        command = f"echo read >> {shlex.quote(str(server.work.parent / 'reads'))}"
        private_files.write_text(adapter._config_dir() / "settings.json", json.dumps({
            "permissions": {"deny": ["Write"], "allow": ["Skill(inspect-sample)"]},
            "hooks": {"PostToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": command}]}]}
        }))
    else:
        folder = adapter._home()
        private_files.directory(folder)
        command = json.dumps([str(Path(__file__).resolve()), "--mcp", str(server.work)])
        private_files.write_text(folder / "config.toml", 'sandbox_mode="read-only"\napproval_policy="never"\n'
            f'[projects.{json.dumps(str(server.work))}]\ntrust_level="trusted"\n'
            f'[mcp_servers.fixture]\ncommand={json.dumps(sys.executable)}\nargs={command}\ndisabled_tools=["write_sample"]\n')

    ws = Workspace(db, server.work)
    ws.set_agent(server.agent)
    ws.trust()
    pane = SimpleNamespace(ws=ws)
    team = Team()
    server.phase = "plan"
    worker = {"agent": server.agent, "model": model, "label": "fixture", "note": ""}
    outgoing = plan.team_plan_prompt("Review the total function", [worker], str(server.work))
    answer, _, ok = await team.quiet_turn(pane, outgoing)
    require(ok, f"Supervisor could not complete its planning turn. {server.problem or ws.status().reason}")
    tasks = plan.parse_plan(answer, agents.ids(), workers=[worker])
    store = Store(db)
    job = store.create_job("Review total", server.work, tasks,
                           team={"supervisor": [server.agent, model], "workers": [worker]})
    store.approve_job(job, by="fixture owner")
    task, = store.tasks(job)
    server.phase = "worker"
    runner = TryRun(store, task["id"])
    async for _ in runner.events():
        pass
    attempt = store.attempt(runner.attempt_id)
    require(attempt["outcome"] == "ended", f"Worker ended as {attempt['outcome']}. {server.problem}")
    verification, reason = store.team_verification(task, attempt)
    require(server.calls == 4 and verification == "passed", f"Controller verification failed. {reason}")
    read_log = server.work.parent / "reads"
    require(read_log.read_text().splitlines() == ["read", "read"], "Incorrect native tool execution count.")
    server.phase = "review"
    supervisor_session = ws.session
    ws.resume(supervisor_session)
    _, _, ok = await team.quiet_turn(pane, "Review the successful local check.")
    require(ok and ws.session == supervisor_session, "Supervisor session was not resumed.")
    require(attempt["native_id"] != supervisor_session, "Worker and supervisor shared a session.")
    store.accept(task["id"], runner.attempt_id, by="fixture owner")
    if runtime == "claude":
        server.phase = "skill"
        _, _, ok = await team.quiet_turn(pane, "Use the inspect-sample skill.")
        require(ok and server.skill_loaded, "Native skill did not load.")
    server.phase, server.calls = "interrupt", 0
    running = asyncio.create_task(team.quiet_turn(pane, "Read the sample."))
    try:
        require(await asyncio.to_thread(server.waiting.wait, 12), "Tool result did not arrive before interruption.")
        ws.interrupt()
    finally:
        server.release.set()
    _, _, ok = await running
    require(not ok, "Interrupted turn appeared successful.")
    server.phase = "resume"
    resumed = Workspace(db, server.work)
    resumed.resume(supervisor_session)
    _, _, ok = await team.quiet_turn(SimpleNamespace(ws=resumed), "Continue with the saved result.")
    require(ok and read_log.read_text().splitlines() == ["read"] * 3, "Completed side effect repeated or lost.")
    records = profiles.usage_records(db, "fixture")
    require(len(records) == (6 if runtime == "claude" else 5)
            and all(r["tokens_in"] is not None for r in records if r["outcome"] == "completed"),
            "Usage missing.")
    before = server.requests
    os.environ["XFRAME_CHECK_KEY"] = "rotated-fixture-key"
    try:
        async for _ in ws.send("Continue"):
            pass
    except ProtocolError as exc:
        require("credential changed" in str(exc), "Unexpected credential error.")
    else:
        raise ValueError("Changed credential was accepted.")
    require(server.requests == before, "A request escaped after credential rotation.")
    return {"runtime": runtime, "model": model, "requests": server.requests,
            "successful_tool_results": len(read_log.read_text().splitlines()),
            "verification": verification, "separate_sessions": True, "supervisor_resumed": True,
            "interrupt_resumed_once": True, "instructions_delivered": True, "skill_listed": server.skill_listed,
            "skill_body_checked": server.skill_loaded,
            "invalid_arguments_rejected": True, "denied_write_blocked": True,
            "isolated_credentials": True, "changed_key_refused": True, "recorded_turns": len(records)}


def run(runtime, model):
    with private_files.temporary_directory(prefix="xf-profile-check-") as tmp:
        folder = Path(tmp)
        work = folder / "work"
        private_files.directory(work)
        old_cwd = Path.cwd()
        os.chdir(work)
        try:
            with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server, closing(private_files.connect(folder / "db")) as db:
                db.row_factory = sqlite3.Row
                server.model, server.work = model, work
                server.credential = secrets.token_hex(24)
                server.requests = server.calls = 0
                server.problem = server.phase = ""
                server.skill_requested = server.skill_loaded = False
                server.waiting, server.release = threading.Event(), threading.Event()
                instruction = "CLAUDE.md" if runtime == "claude" else "AGENTS.md"
                private_files.write_text(work / instruction, "Coding fixture instruction: sample-instruction-71.")
                skill = work / (".claude" if runtime == "claude" else ".agents") / "skills" / "inspect-sample"
                private_files.directory(skill)
                private_files.write_text(skill / "SKILL.md", "---\nname: inspect-sample\ndescription: Inspect fixture totals.\n"
                                                "---\nRead the sample total function. Skill marker: skill-body-receipt-53.\n")
                server.receipts = [secrets.token_hex(12) for _ in range(2)]
                private_files.write_text(work / "sample.py", f"# {server.receipts[0]}\ndef total(a, b):\n    return a + b\n")
                private_files.write_text(work / "test_total.py", f"# {server.receipts[1]}\nfrom sample import total\n"
                                                    "assert total(17, 25) == 42\nprint('total passed')\n")
                path = os.environ["PATH"]
                os.environ.clear()
                os.environ.update(PATH=path, HOME=tmp, LANG="C.UTF-8", XDG_RUNTIME_DIR=tmp,
                                  XFRAME_STATE_DIR=str(folder/"state"), XFRAME_CHECK_KEY=server.credential,
                                  XFRAME_NO_MACHINES="1", XFRAME_NO_SIMPLE="1", NO_PROXY="127.0.0.1,localhost",
                                  HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                profiles._local_fixture = server
                try:
                    return asyncio.run(asyncio.wait_for(exercise(db, server, runtime, model), 80))
                finally:
                    profiles._local_fixture = None
                    server.shutdown()
                    thread.join()
        finally:
            os.chdir(old_cwd)


if __name__ == "__main__":
    if sys.argv[1] == "--mcp":
        mcp_server(Path(sys.argv[2]))
    else:
        try:
            print(json.dumps(run(sys.argv[1], sys.argv[2])))
        except (ValueError, OSError, ProtocolError, TimeoutError) as exc:
            sys.exit(f"Local provider check failed: {exc or 'timeout'}")
