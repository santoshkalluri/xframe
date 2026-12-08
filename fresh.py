"""Build a hand-over from the chat's own records."""
from dataclasses import dataclass
from functools import partial
import re

import catchup
import reply_pack
import review
from textsafe import one_line
from usage import tokens_short

INTRO = "This is a fresh session continuing this chat, built by xframe from its own records."
ENDING = "Read this hand-over, answer in two or three lines what you understood and what is unfinished, and change nothing."
CHAT_ONLY = "/fresh is only available in chat."
TEAM_ONLY = "/fresh is for chat replies."


def busy(name):
    return f"{name} is replying or has messages waiting."


def no_session(name):
    return f"{name} has no session in this chat yet."


def previous(name):
    return f"{name} will continue on its previous session."


def rolled_back_divider(divider):
    name, _, _ = divider.partition(" started a fresh session here")
    return f"{name}'s fresh session was not kept"


class Send(str):
    """A fresh turn takes a new snapshot before starting the agent."""
    def __new__(cls, words, name, context=None, *, typed=None):
        request = super().__new__(cls, typed if typed is not None else f"/fresh {words}".rstrip())
        request.typed = str(request)
        request.words, request.name, request.context = words, name, context
        request.shown = catchup._short(f"fresh session for {name}", words)
        return request


class Request(str):
    def __new__(cls, pack, words, reading):
        words = reply_pack.safe(words)
        original_words = words
        ending = "\n\n" + ENDING
        if words:
            words = catchup.words_to_send(pack, words)
            ending = catchup.OWNER_ENDING + words
        request = super().__new__(cls, pack.text + ending)
        request.words = words
        request.included, request.left_out = pack.included, pack.left_out
        request.summary = catchup.summary_fields(pack)
        request.original_words = original_words
        if words != original_words:
            request.summary["cut"] = True
        request.shown = catchup.request_line(request, None, refreshing=True)
        request.divider = f"{pack.focus} started a fresh session here"
        if reading is not None:
            used, size = map(tokens_short, reading)
            request.divider += f" · previous context {used} / {size} tokens"
        return request


@dataclass(frozen=True)
class Finished:
    active: bool


def waiting_lines(queue, name):
    for key, message in queue:
        words = getattr(message, "words", getattr(message, "shown", message))
        yield f"Waiting for {name(key)}" + (f"\n{words}" if words else ".")


def _account(answer):
    text = reply_pack.answer_text(answer)
    if answer.get("truncated"):
        # The history recorder keeps the amount left out on its own line.
        _, _, tail = answer["text"].rpartition("\n")
        if re.fullmatch(r"cut here: \d+ more characters were not saved", tail):
            text = text.rpartition("\n")[0].rstrip() + "\n" + tail
            return text.lstrip("\n")
    return text


def _accounts(preview, on_cut):
    accounts = list(preview.accounts.values())
    if not accounts:
        return "No answers were saved."
    blocks = []
    room = 3 * catchup.ANSWER_LIMIT
    # Leave enough room for a heading and an excerpt when old, closed entries add up.
    room_per_entry = 256
    kept = min(len(accounts), (2 * catchup.ANSWER_LIMIT - 80) // room_per_entry + 1)
    for index, (name, answer) in enumerate(accounts[:kept]):
        label = one_line(name, 120)
        overhead = len(label) + 3
        share = catchup.ANSWER_LIMIT if index == 0 else (room - 80) // (kept - index) - overhead
        if answer.get("truncated"):
            on_cut()
        body = reply_pack.bounded(_account(answer), min(catchup.ANSWER_LIMIT, share), tail=True, on_cut=on_cut)
        blocks.append(f"{label}\n{body}")
        room -= len(body) + overhead
    if kept < len(accounts):
        on_cut()
        blocks.append(f"cut here: {len(accounts) - kept} more accounts")
    return "\n\n".join(blocks)


def _build(preview, waiting):
    cut = False

    def mark_cut():
        nonlocal cut
        cut = True

    owner = catchup._owner_messages(preview.messages, mark_cut)
    commands, command_count = catchup._commands(preview, mark_cut)
    verdicts = sorted(preview.reviews.values(), key=lambda result: result.get("time", 0))
    reviews = reply_pack.bounded("\n".join(map(review.line, verdicts)), catchup.REVIEWS_LIMIT, on_cut=mark_cut)
    open_work = [*preview.unfinished, *preview.unfinished_reviews, *waiting]
    unfinished = reply_pack.bounded_owner("\n".join(open_work), catchup.RUNNING_LIMIT, on_cut=mark_cut)
    after_files = [
        "Seen · Commands xframe saw\n" + commands,
        "Interpretation · Review verdicts xframe recorded\n" + (reviews or "No review verdicts recorded."),
        "Claim · The agents' accounts (not checked)\n" + _accounts(preview, mark_cut),
        "Open · What is unfinished\n" + (unfinished or "No unfinished work was recorded."),
    ]
    introduction = "\n".join(filter(None, (INTRO, preview.memory.text)))
    if preview.left_out:
        introduction += f"\n{catchup.left_out_line(len(preview.left_out))}. A completed hand-over closes those turns."
    turns = sorted(preview.turns, key=lambda turn: turn[:2])
    turns_text = reply_pack.bounded("\n".join(line for _, _, line in turns), catchup.TURNS_LIMIT, on_cut=mark_cut)
    before_files = [
        introduction,
        "Seen · Turns in this hand-over\n" + (turns_text or "No finished turns were saved."),
        "Owner · The owner's messages\n" + owner,
        "Seen · What xframe saw",
    ]
    # Leave room for headings and an ending even when every section reaches its limit.
    used = len("\n\n".join(before_files + ["Seen · Files xframe saw change\n", *after_files]))
    limit = min(catchup.FILES_LIMIT, catchup.PACK_LIMIT - used - 1000)
    files, file_count = catchup._files(preview, mark_cut, limit, whole=True)
    parts = [*before_files, "Seen · Files xframe saw change\n" + (files or "No saved file evidence."), *after_files]
    return catchup.Pack("\n\n".join(parts), preview.focus, tuple(preview.included), tuple(preview.left_out),
                        tuple(preview.running), (len(preview.included), file_count, command_count), cut, preview.memory)


async def read(db, conversation, session, name, *, names=None, pending=(), waiting=()):
    return await catchup.read(db, conversation, session, name, names=names, pending=pending, whole=True,
                              build=partial(_build, waiting=tuple(waiting)))
