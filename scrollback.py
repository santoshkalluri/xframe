"""After a normal exit, put this run's conversations into the terminal's own scrollback.

A full-screen app cannot write into the scrollback while it runs, so on a normal exit the
turns of this run are printed once, plainly, from the event log (secrets already
redacted there), followed by how to get back to them.
"""

from itertools import groupby

import history
import aware
import skills
import agents
import catchup
import fresh
import reply_pack
import review
from textsafe import clean
from redact import terminal

LIMIT = 400          # lines printed at most; older ones are summarised


def render(db, native_ids, since, colour=True):
    out = []

    def say(text, code=""):
        for line in clean(terminal(text)).splitlines() or [""]:
            out.append(f"\x1b[{code}m{line}\x1b[0m" if colour and code else line)

    turns = []
    for native_id in native_ids:
        turns.extend(db.execute("SELECT id, native_id, agent, started, outcome FROM turns "
                                "WHERE native_id=? AND started>=? ORDER BY id DESC LIMIT 10000",
                                (native_id, since)))
    turns.sort(key=lambda row: (row["started"], row["id"]))
    for native_id, group in groupby(turns, key=lambda row: row["native_id"]):
        for index, row in enumerate(group):
            logged = history.turn_events(db, row["id"])
            name = agents.name(row["agent"])
            if index == 0:
                say(f"── {name} · {native_id[:8]} " + "─" * 20, "2")
            if row["outcome"] == "native":
                grew = next((d.get("grew") for k, d in logged if k == "native"), None)
                unsent = ", nothing was sent" if grew is False else ""
                say(f"  ({'continued' if grew else 'opened'} in {name}'s terminal{unsent})", "2")
                continue
            tools = {}
            evidence, refreshing = "", False
            for kind, data in logged:
                if kind == "user" and data.get("mid"):
                    say("  > " + data.get("text", "") + "  (sent while it worked; read here)", "2")
                    if row_text := aware.saved_row(data):
                        say("  " + row_text, "2")
                elif kind == "user":
                    if divider := data.get("fresh_divider"):
                        say(divider, "2")
                        refreshing = True
                    say("> " + catchup.saved_line(data, logged), "1")
                    if data.get("earlier_turn"):
                        say("  " + reply_pack.attachment_note(data), "2")
                    if row_text := aware.saved_row(data):
                        say("  " + row_text, "2")
                    if row_text := skills.saved_row(data):
                        say("  " + row_text, "2")
                elif kind == "text":
                    say(data.get("text", ""))
                elif kind == "tool_end":
                    tools[data.get("id")] = data
                    mark = {"ok": "+", "error": "x", "denied": "-"}.get(data.get("state"), "?")
                    caption = f"{data.get('name', '')}  {data.get('summary', '')}"
                    if data.get("hook_blocked") or history.legacy_hook_block(data):
                        say(f"  - {caption}  blocked by your hook", "33")
                    else:
                        say(f"  {mark} {caption}", "2")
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
