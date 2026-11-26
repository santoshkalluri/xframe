"""The tip shown under the welcome facts, a different one each launch. Every tip names a real
command or key (tests/test_step11.py checks it)."""

import random


TIPS = (
    "tab+left or tab+right opens an agent in its own window",
    "/sessions brings back any saved chat with its history",
    "/new starts a clean chat; the old one stays in /sessions",
    "/claude and /codex switch agents in one step",
    "/tasks <what to do>: an agent makes a task list, you approve it, each task waits for your yes",
    "/usage shows each plan's week and 5-hour use with reset times",
    "/trust shows everything a folder would make the agent load",
    "/model and /effort change what the next message uses",
    "esc stops a reply; a message stopped before it reached the agent comes back",
    "//text sends a message that starts with a slash",
    "ctrl+j adds a new line without sending",
    "/help lists every key and command",
    "a large paste stays one piece in the input; backspace removes it whole",
)


def tip(rng=random):
    return rng.choice(TIPS)
