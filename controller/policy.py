"""The one place that answers "does this need the user?". Phase 2: always yes (ask)."""

ASKS = ("approve list", "run check", "accept", "again", "restart")


def needs_user(what):
    """True when the user must say yes to `what` (one of ASKS). Phase 2 never decides alone."""
    if what not in ASKS:
        raise ValueError(f"unknown decision: {what!r}")
    return True
