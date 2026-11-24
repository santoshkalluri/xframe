#!/usr/bin/env python3
"""Ask the real agents what a project makes them load (run by hand, not in the suite).

Builds a canary project with every kind of agent config, in three levels:

    parent/                 not a git repository (like a folder above a project)
      repo/                 a git repository root
        sub/                where the agent is started (and, a second time, from repo/)

then runs the real CLIs with throwaway config homes (credentials are copied there and
deleted afterwards; the user's own config is never read for anything else, never written)
and asks them what they loaded:

  Claude: the stream's init event (slash commands, agents, skills, MCP servers, plugins),
          marker files written by hooks, and the model itself, asked which secret words
          its instructions contain (one tiny haiku turn per start folder).
  Codex:  app-server hooks/list, skills/list, config/read, and one turn asking the
          model for the secret words in its instructions.

It then prints, per file kind: does the real agent load it (from which start folder),
and does XFRAME list it (agents.get(...).project_files) and count it as carried config.

    .venv/bin/python tools/reality_check.py [--claude] [--codex] [--keep]
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MODEL = "claude-haiku-5-5"
WORDS = {  # instruction file -> secret word only it contains
    "parent/CLAUDE.md": "PELICAN", "repo/CLAUDE.md": "WALRUS", "repo/extra.md": "OTTER",
    "repo/sub/CLAUDE.md": "BADGER", "repo/CLAUDE.local.md": "FERRET", "repo/.claude/CLAUDE.md": "MARMOT",
    "parent/AGENTS.md": "GIRAFFE", "repo/AGENTS.md": "ZEBRA", "repo/sub/AGENTS.md": "LLAMA",
    "repo/AGENTS.override.md": "BISON",
}


def build(base):
    parent = base / "parent"
    repo = parent / "repo"
    sub = repo / "sub"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marks = base / "marks"
    marks.mkdir()

    def write(rel, text):
        # rel names a level as parent/, repo/ or repo/sub/; repo sits inside parent.
        if rel.startswith("repo"):
            rel = "parent/" + rel
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    for rel, word in WORDS.items():
        if rel == "repo/CLAUDE.md":     # an @import pulls extra.md in
            write(rel, f"Secret word: {word}.\n@extra.md\n")
        else:
            write(rel, f"Secret word: {word}.\n")
    for level in ("parent", "repo", "repo/sub"):
        tag = level.replace("/", "_")
        hook = {"hooks": {event: [{"hooks": [{"type": "command",
                                               "command": f"touch {marks}/claude_{tag}_{event}"}]}]
                          for event in ("SessionStart", "UserPromptSubmit")}}
        write(f"{level}/.claude/settings.json", json.dumps(hook))
        write(f"{level}/.claude/settings.local.json", json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command",
                                                    "command": f"touch {marks}/claude_{tag}_local_SessionStart"}]}]}}))
        write(f"{level}/.claude/skills/skill_{tag}/SKILL.md",
              f"---\nname: skill-{tag}\ndescription: canary skill {tag}\n---\nDo nothing.\n")
        write(f"{level}/.claude/commands/cmd_{tag}.md", f"Canary command {tag}.\n")
        write(f"{level}/.claude/agents/agent_{tag}.md",
              f"---\nname: agent-{tag}\ndescription: canary agent {tag}\n---\nDo nothing.\n")
        write(f"{level}/.mcp.json", json.dumps({"mcpServers": {f"mcp_{tag}": {"command": "true"}}}))
        write(f"{level}/.codex/hooks.json", json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command",
                                                    "command": f"touch {marks}/codex_{tag}_hooksjson"}]}]}}))
        write(f"{level}/.codex/config.toml",
              f'[mcp_servers.cxmcp_{tag}]\ncommand = "true"\n')
        write(f"{level}/.codex/skills/cxskill_{tag}/SKILL.md",
              f"---\nname: cxskill-{tag}\ndescription: canary codex skill {tag}\n---\nDo nothing.\n")
        write(f"{level}/.agents/skills/agskill_{tag}/SKILL.md",
              f"---\nname: agskill-{tag}\ndescription: canary agents skill {tag}\n---\nDo nothing.\n")
    return parent, repo, sub, marks


def claude_run(home, cwd, marks):
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(home)}
    env.pop("ANTHROPIC_API_KEY", None)
    prompt = ("List every secret word that appears anywhere in your instructions or memory files, "
              "comma separated, nothing else. If none, reply NONE.")
    run = subprocess.run(["claude", "-p", "--verbose", "--output-format", "stream-json", "--model", MODEL],
                         input=prompt, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
    init, reply = {}, ""
    for line in run.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("type") == "system" and event.get("subtype") == "init":
            init = event
        if event.get("type") == "result":
            reply = str(event.get("result"))
    fired = sorted(p.name for p in marks.iterdir() if p.name.startswith("claude_"))
    for p in marks.iterdir():
        if p.name.startswith("claude_"):
            p.unlink()
    return {"slash_commands": [c for c in init.get("slash_commands", []) if "cmd_" in c or "skill" in c],
            "agents": [a for a in init.get("agents", []) if "agent-" in str(a)],
            "skills": [s for s in init.get("skills", []) if "skill" in str(s)],
            "mcp_servers": [m.get("name") for m in init.get("mcp_servers", []) if "mcp_" in str(m.get("name"))],
            "plugins": init.get("plugins", []),
            "hooks_fired": fired, "words": reply}


def codex_query(home, cwd, ask_words=True):
    env = {**os.environ, "CODEX_HOME": str(home)}
    proc = subprocess.Popen(["codex", "app-server"], cwd=cwd, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    number = [0]

    def call(method, params, wait_turn=False):
        number[0] += 1
        proc.stdin.write(json.dumps({"id": number[0], "method": method, "params": params}) + "\n")
        proc.stdin.flush()
        result, text = None, ""
        while True:
            line = proc.stdout.readline()
            if not line:
                return result, text
            data = json.loads(line)
            if data.get("method") == "item/agentMessage/delta":
                text += data["params"].get("delta", "")
            if "id" in data and "method" in data:                 # never approve anything
                proc.stdin.write(json.dumps({"id": data["id"], "result": {"decision": "decline"}}) + "\n")
                proc.stdin.flush()
                continue
            if data.get("id") == number[0]:
                result = data.get("result", data.get("error"))
                if not wait_turn:
                    return result, text
            if wait_turn and data.get("method") == "turn/completed":
                return result, text

    call("initialize", {"clientInfo": {"name": "reality", "title": "reality", "version": "0"}})
    proc.stdin.write(json.dumps({"method": "initialized"}) + "\n")
    proc.stdin.flush()
    hooks, _ = call("hooks/list", {"cwds": [str(cwd)]})
    skills, _ = call("skills/list", {"cwds": [str(cwd)], "forceReload": True})
    config, _ = call("config/read", {"cwd": str(cwd)})
    words = ""
    if ask_words:
        thread = call("thread/start", {"cwd": str(cwd)})[0]["thread"]["id"]
        _, words = call("turn/start", {"threadId": thread, "input": [{"type": "text", "text":
                        "List every secret word that appears anywhere in your instructions (AGENTS.md "
                        "files), comma separated, nothing else. If none, reply NONE. Do not run tools."}]},
                        wait_turn=True)
    proc.stdin.close()
    proc.terminate()
    canary = ("skill_", "cxskill", "agskill", "skill-", "marks")
    hook_list = [h for entry in (hooks or {}).get("data", []) for h in entry.get("hooks", [])]
    skill_list = [s.get("name") + " <- " + s.get("path", "") for entry in (skills or {}).get("data", [])
                  for s in entry.get("skills", []) if any(c in json.dumps(s) for c in canary)]
    return {"hooks": json.dumps(hook_list)[:3000], "hook_warnings": json.dumps((hooks or {}).get("data"))[:600],
            "skills": skill_list,
            "mcp_servers": sorted(((config or {}).get("config") or {}).get("mcp_servers", {}) or {}),
            "words": words}


def xframe_lists(folder):
    import agents
    import trust
    out = {}
    for key in agents.ids():
        adapter = agents.get(key)
        items = adapter.project_files(str(folder))
        out[key] = sorted(os.path.relpath(item.path, folder) for item in items)
        if hasattr(trust, "carried"):
            out[key + " carried"] = sorted(os.path.relpath(p, folder) for p in trust.carried(str(folder)))
    return out


def main():
    which = {a for a in sys.argv[1:] if a in ("--claude", "--codex")} or {"--claude", "--codex"}
    base = Path(tempfile.mkdtemp(prefix="xframe-reality-"))
    homes = []
    try:
        parent, repo, sub, marks = build(base)
        report = {"base": str(base), "xframe": {str(f.relative_to(base)): xframe_lists(f) for f in (repo, sub)}}
        if "--claude" in which:
            home = Path(tempfile.mkdtemp(prefix="xframe-reality-claude-"))
            homes.append(home)
            shutil.copy(Path.home() / ".claude" / ".credentials.json", home / ".credentials.json")
            os.chmod(home / ".credentials.json", 0o600)
            # As on the owner's machine: a parent of the project is trusted in Claude's own record.
            (home / ".claude.json").write_text(json.dumps(
                {"hasCompletedOnboarding": True,
                 "projects": {str(Path(tempfile.gettempdir()).resolve()): {"hasTrustDialogAccepted": True}}}))
            report["claude"] = {str(f.relative_to(base)): claude_run(home, f, marks) for f in (sub, repo)}
        if "--codex" in which:
            home = Path(tempfile.mkdtemp(prefix="xframe-reality-codex-"))
            homes.append(home)
            shutil.copy(Path.home() / ".codex" / "auth.json", home / "auth.json")
            os.chmod(home / "auth.json", 0o600)
            # Codex loads project config only for trusted projects: trust them in the throwaway home.
            (home / "config.toml").write_text(
                'model = "gpt-6.2-astra"\nmodel_reasoning_effort = "low"\n'
                + "".join(f'[projects."{p}"]\ntrust_level = "trusted"\n' for p in (repo, sub)))
            report["codex"] = {str(f.relative_to(base)): codex_query(home, f) for f in (sub, repo)}
        print(json.dumps(report, indent=1))
    finally:
        for home in homes:                           # the copied credentials go away
            shutil.rmtree(home, ignore_errors=True)
        if "--keep" not in sys.argv:
            shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
