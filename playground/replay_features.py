"""Replay chat hand-overs, saved decisions and prompt additions through line mode."""

from contextlib import closing
from hashlib import sha256
import re
import sqlite3
from unittest.mock import patch

import history
import sessions


def lines(box, *commands):
    from playground.replay import lines as drive
    return drive(box, *commands)


def prompts(box):
    return [call["argv"][-1] for call in box.turn_calls()]


def turns(box):
    return box.db.execute("SELECT id, native_id, outcome FROM turns ORDER BY id").fetchall()


def owner(box, row):
    return next((data for kind, data in history.turn_events(box.db, row["id"])
                 if kind == "user"), {})


def matching(output, prefix):
    return [line.strip() for line in output.splitlines() if line.strip().startswith(prefix)]


def after_heading(output, heading):
    start = output.find(heading)
    return output[start:].strip() if start >= 0 else ""


def resume(row):
    return "/resume " + row["native_id"]


def catchup(box, case):
    lines(box, "/claude", case["first"], case["second"])
    first, second = turns(box)
    # Restore the pinned earlier history into the source entry, preserving event order
    # by timestamp. The two latest source replies still go through the agent adapter.
    prior = case["prior_history"]
    for number in range(1, prior["count"] + 1):
        with patch.object(history.time, "time", return_value=prior["timestamp"] + number):
            turn = history.TurnLog(box.db, first["native_id"], "claude")
            turn.event("user", text=prior["owner"].format(number=number))
            turn.event("text", text=prior["reply"].format(number=number))
            turn.finish(0, "completed", immediate=True)
    before = len(prompts(box))
    preview = lines(box, resume(second), "/codex", "/catchup show")
    calls_for_preview = len(prompts(box)) - before
    lines(box, resume(second), "/codex", "/catchup send " + case["followup"])
    failed = turns(box)[-1]
    still_pending = lines(box, resume(failed), "/catchup show")
    delivered = lines(box, resume(failed), "/catchup send " + case["followup"])
    receiver = turns(box)[-1]
    record = owner(box, receiver)
    after = lines(box, resume(receiver), "/catchup show")
    pack = after_heading(preview, "xframe catch-up:")
    sent = prompts(box)[-1]
    recipient = box.turn_calls()[-1]["agent"]
    lines(box, resume(second), case["late"])
    newer = lines(box, resume(receiver), "/catchup show")
    preview_context = pack.removesuffix("\n\nRead this catch-up and answer in two or three lines about "
                                        "what you understood. Change nothing.")
    return {
        "preview": pack.replace(str(box.workspace), "$WORK"),
        "preview_calls": calls_for_preview,
        "receiver": recipient,
        "failed_outcome": failed["outcome"],
        "still_pending_after_failure": pack == after_heading(still_pending, "xframe catch-up:"),
        "saved_summary": record.get("pack_summary"),
        "later_preview": after_heading(newer, "xframe catch-up:"),
        "sent_preview_and_followup": sent == preview_context + "\n\nWhat to do now\n" + case["followup"],
        "saved_exact_delivery": record.get("catchup_prompt") == sent,
        "carried": record.get("catchup_turns"),
        "omitted": record.get("catchup_left_out"),
        "source_turns": [first["id"], second["id"]],
        "delivery_line": matching(delivered, "catch-up sent"),
        "kept": matching(delivered, "kept:"),
        "reopened": matching(after, "Nothing to catch up"),
        "file_after": (box.workspace / "export.py").read_text(),
    }


def find(box, case):
    for words in case["chats"]:
        lines(box, "/new", "/claude", words)
    before = len(prompts(box))
    output = lines(box, "/new", "/codex", "/find bluejay-grace", "/find open 1",
                   "/find missing-policy-zebra")
    calls_for_search = len(prompts(box)) - before
    delivered = lines(box, "/new", "/codex", "/find bluejay-grace",
                      f"/find attach {case['selection']}", case["followup"])
    prompt = prompts(box)[-1]
    # Display dates follow the local calendar. Keep everything else in the quote.
    calendar_date = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
    saved_label = owner(box, turns(box)[-1]).get("earlier_turn", "")
    return {
        "ranked_snippets": re.findall(r"^\s*\d+\. [^\n]+\n +([^\n]+)", output, flags=re.M),
        "opened_match": matching(output, "Find match"),
        "no_match": matching(output, "No saved turns match"),
        "lookup_calls": calls_for_search,
        "attached": bool(matching(delivered, "Attached earlier turn")),
        "quoted_prompt": calendar_date.sub("$DATE", prompt),
        "recipient": box.turn_calls()[-1]["agent"],
        "saved_attachment": calendar_date.sub("$DATE", saved_label),
    }


def fresh(box, case):
    lines(box, "/claude", case["first"], case["second"])
    first, second = turns(box)
    old = first["native_id"]
    previous_context = sessions.context_of(box.db, old)
    preview = lines(box, resume(second), "/fresh show")
    before_send = len(prompts(box))
    rejected = lines(box, resume(second), "/fresh " + case["followup"])
    failed = turns(box)[-1]
    # Resume the rejected candidate through a fresh DB connection, like a restarted client.
    with closing(sqlite3.connect(box.db_path)) as reopened:
        reopened.row_factory = sqlite3.Row
        with patch.object(box, "db", reopened):
            lines(box, resume(failed), case["reopened"])
            resumed = turns(box)[-1]
            received = lines(box, resume(resumed), "/fresh " + case["followup"])
            successful = turns(box)[-1]
            lines(box, resume(second), case["next"])
            after = turns(box)[-1]
    first_pack = prompts(box)[before_send]
    successful_pack = prompts(box)[-2]
    failed_owner = owner(box, failed)
    good_owner = owner(box, successful)
    return {
        # Commands may contain the private working directory. All other prompt bytes are pinned.
        "first_prompt_sha256": sha256(first_pack.replace(str(box.workspace), "$WORK").encode()).hexdigest(),
        "retry_prompt_sha256": sha256(successful_pack.replace(str(box.workspace), "$WORK").encode()).hexdigest(),
        "previous_context": list(previous_context or ()),
        "preview_calls": before_send - 2,
        "preview_exactly_sent": first_pack == after_heading(preview, "This is a fresh session") +
                                "\n\nWhat to do now\n" + case["followup"],
        "first_owner_section": first_pack.partition("The owner's messages\n")[2].partition("\n\nSeen · What xframe saw")[0],
        "first_accounts_cut": re.findall(r"cut here: \d+ more (?:lines|characters)", first_pack),
        "first_omitted": failed_owner.get("fresh_left_out"),
        "unsuccessful_outcome": failed["outcome"],
        "rollback_line": matching(rejected, "Claude Code will continue"),
        "reopened_old": resumed["native_id"] == old,
        "retry_outcome": successful["outcome"],
        "distinct_attempt_ids": len({old, failed["native_id"], successful["native_id"]}),
        "new_session_after_reopen": after["native_id"] == successful["native_id"],
        "accepted_pack_saved": successful_pack == good_owner.get("fresh_prompt"),
        "retry_omitted": good_owner.get("fresh_left_out"),
        "retry_carries": good_owner.get("fresh_turns"),
        "divider": matching(rejected, "Claude Code started a fresh"),
        "retry_line": matching(received, "fresh session for Claude Code"),
    }


def knowledge(box, case):
    # A registered command must be discoverable. Any execution leaves a private witness.
    program = box.bin / "archive-lookup"
    marker = box.workspace / "unexpected-lookup"
    program.write_text('#!/bin/sh\ntouch unexpected-lookup\n')
    program.chmod(0o700)
    output = lines(box, "/claude", "/aware on", case["register"], case["switch"], case["task"],
                   "/knowledge")
    saved = owner(box, turns(box)[-1])
    return {
        "prompt": prompts(box)[-1],
        "visible_receipt": matching(output, "cue:"),
        "register": matching(output, "Added archive."),
        "entry_stats": matching(output, "archive ·"),
        "saved_receipt": saved.get("knowledge"),
        "lookup_executed": marker.exists(),
    }


def skill(box, case):
    if case["skill_available"]:
        path = box.claude_home / "skills" / "panel-ledger" / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(case["skill_file"])
    output = lines(box, "/claude", "/aware on", case["task"], "/skills why")
    saved = owner(box, turns(box)[-1])
    return {
        "prompt": prompts(box)[-1],
        "visible_receipt": matching(output, "hint:"),
        "saved_kind": saved.get("skill_hint", {}).get("kind"),
        "saved_name": saved.get("skill_hint", {}).get("name"),
        "saved_used": saved.get("skill_used"),
    }


CASES = {"catchup": catchup, "find": find, "fresh": fresh, "knowledge": knowledge, "skill": skill}
