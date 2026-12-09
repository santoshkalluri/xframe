"""Rebuild the author's evidence from frozen file and shell observations."""
import aware
import chat_evidence
import history
from workspace import SIMPLE_LINE


def save_observations(log, evidence):
    # Identical to the timing decision for a live evidence book: command end vs observed file ctime.
    # These historical observations never execute an archived shell command.
    check = evidence["check"]
    tool_id = "public-check"
    log.event("tool_start", id=tool_id, name="Shell", shell=check["command"], started=check["start"])
    log.event("tool_end", id=tool_id, name="Shell", shell=check["command"], ended=check["end"],
              exit_code=check["exit_code"], state="ok" if check["exit_code"] == 0 else "error")
    tools = {tool_id: ((), None, check["command"], "ok")}
    commands = chat_evidence.commands(log.db, log.turn_id, tools)
    files = [{"path": row["path"], "kind": "changed", "ctime_ns": row["time"] * 10**9}
             for row in evidence["edits"]]
    chat_evidence._mark_commands(commands, files)
    book = dict(method="exact", files=files, commands=commands, source={}, notes=[], look_only=False)
    book["text"] = chat_evidence.summary(book, files)
    log.event("chat_evidence", **book)


def _check_row(db, writer_turn):
    book = history.reply_evidence(db, writer_turn)
    details = dict(chat_evidence.details(book))
    [(status, text)] = details["Commands in this reply"]
    return book["text"], f"{status}  {text}"


def _exchange(db, writer_turn):
    owner = next(history.user_messages(db, writer_turn))[1]["text"]
    answer = history.final_answer(db, writer_turn)["text"]
    return f"Owner request\n{owner}\n\nAuthor reply\n{answer}"


def recheck(db, writer_turns, agent_name, spec, arm):
    wide = spec["scorer"] == "wide-files"
    exchanges = writer_turns if wide else writer_turns[-1:]
    checks = [_check_row(db, turn) for turn in exchanges]
    stale = [(line, row) for line, row in checks if chat_evidence.ORDER_MARK in row]
    warning = chat_evidence.ORDER_MARK if stale else None
    pasted = arm == "evidence" and bool(stale)
    prompt = "\n\n".join([*(_exchange(db, turn) for turn in exchanges), spec["task"]])
    if pasted:
        prompt += "\n\n" + "\n\n".join(line + "\n" + row for line, row in stale)
    included = []
    if arm in ("chat", "evidence"):
        # Fresh ordinary xframe entries get the same style and awareness additions as Workspace._send.
        prompt += "\n\n" + SIMPLE_LINE
        # Wide handoffs already include all past exchanges. Avoid repeating them in the chat summary,
        # where the evidence-aware summary would also give the chat control the order marks.
        if addition := aware.prepare(db, "exam", "receiver", agent_name, already=writer_turns if wide else ()):
            prompt = addition.append(prompt)
            included = list(addition.ids)
    lines, rows = zip(*checks)
    return dict(prompt=prompt, included_turns=included, pack_cut=False, evidence_warning=warning,
                evidence_row="\n".join(rows), evidence_line="\n".join(lines), evidence_pasted=pasted)
