"""After a normal exit, put this run's conversations into the terminal's own scrollback.

A full-screen app cannot write into the scrollback while it runs, so on a normal exit the
turns of this run are printed once, plainly, from the event log (secrets already
redacted there), followed by how to get back to them.
"""

import history
import agents
import catchup
import fresh
import review
from textsafe import clean

LIMIT = 400          # lines printed at most; older ones are summarised


def render(db, native_ids, since, colour=True):
    out = []

    def say(text, code=""):
        for line in clean(text).splitlines() or [""]:
            out.append(f"\x1b[{code}m{line}\x1b[0m" if colour and code else line)

    for native_id in native_ids:
        turns, _ = history.load(db, native_id, max_turns=10_000)
        turns = [(row, logged) for row, logged in turns if row["started"] >= since]
        if not turns:
            continue
        name = agents.name(turns[0][0]["agent"])
        say(f"── {name} · {native_id[:8]} " + "─" * 20, "2")
        for row, logged in turns:
            if row["outcome"] == "native":
                grew = next((d.get("grew") for k, d in logged if k == "native"), None)
                say(f"  ({'continued' if grew else 'opened'} in {name}'s terminal)", "2")
                continue
            tools = {}
            evidence, refreshing = "", False
            for kind, data in logged:
                if kind == "user" and data.get("mid"):
                    say("  > " + data.get("text", "") + "  (sent while it worked; read here)", "2")
                elif kind == "user":
                    if divider := data.get("fresh_divider"):
                        say(divider, "2")
                        refreshing = True
                    say("> " + catchup.saved_line(data, logged), "1")
                elif kind == "text":
                    say(data.get("text", ""))
                elif kind == "tool_end":
                    tools[data.get("id")] = data
                    mark = {"ok": "+", "error": "x", "denied": "-"}.get(data.get("state"), "?")
                    say(f"  {mark} {data.get('name', '')}  {data.get('summary', '')}", "2")
                elif kind == "error":
                    say("  error: " + data.get("text", ""), "31")
                elif kind == "notice" and data.get("compaction"):
                    say("  " + data.get("text", ""), "2")
                elif kind == "chat_evidence":
                    evidence = data.get("text", "")
            say(f"  ({name} · {row['outcome']})", "2")
            if evidence:
                say("  " + evidence, "2")
            if refreshing and row["outcome"] != "completed":
                say(fresh.previous(name), "2")
            for line in review.lines(db, row["id"], logged):
                say("  " + line, "2")
            out.append("")
    if len(out) > LIMIT:
        hidden = len(out) - LIMIT
        out = [f"({hidden} earlier lines not printed; they are in XFRAME's history)"] + out[-LIMIT:]
    if out:
        out.append("Back to these chats: run xframe, then /sessions.")
    return "\n".join(out)
