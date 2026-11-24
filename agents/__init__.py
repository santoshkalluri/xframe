"""The agent registry: id -> adapter. The rest of XFRAME asks here and never names an agent.

Adding an agent: write a module with an AgentAdapter subclass (see agents/base.py and
agents/codex.py) and register() an instance. Ids are stored in the database, so an
adapter's id never changes.
"""

from agents.base import AgentAdapter, Capabilities, Capability

__all__ = ["AgentAdapter", "Capabilities", "Capability", "register", "unregister", "get", "ids", "name", "known"]

REGISTRY = {}


def register(adapter):
    REGISTRY[adapter.id] = adapter
    return adapter


def unregister(agent_id):
    REGISTRY.pop(agent_id, None)


def get(agent_id):
    """The adapter for a stored id. Raises KeyError for an id no adapter claims."""
    return REGISTRY[agent_id]


def ids():
    return list(REGISTRY)


def name(agent_id):
    """Display name for an id, or the id itself when no adapter claims it (an old row)."""
    adapter = REGISTRY.get(agent_id)
    return adapter.name if adapter else str(agent_id)


def known(agent_id):
    return agent_id in REGISTRY


from agents import claude, codex  # noqa: E402

register(claude.Claude())
register(codex.Codex())
