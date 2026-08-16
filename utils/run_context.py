"""
Per-run bookkeeping for agents.

Some tools are *terminal*: posting a review, sending a Slack message. They
should happen exactly once per agent run. Language models do not reliably
honour "call this exactly once" in a prompt — a model that has already posted
a review will happily post it again if it doesn't recognise the conversation
as finished.

This gives tools a way to detect that. A `contextvars.ContextVar` is scoped to
the current async task, so concurrent agent runs each get their own record
without passing state through every function signature.

The guard is defence in depth, not the primary fix. The primary fix is
disabling parallel tool calls so the model sees each result before deciding
what to do next. This makes the duplicate *harmless* if the model misbehaves
anyway — the same reasoning as the queue's idempotency key.
"""

from __future__ import annotations

from contextvars import ContextVar, Token

from utils.logger import get_logger

logger = get_logger(__name__)

_completed: ContextVar[set[str] | None] = ContextVar("nexus_completed_actions", default=None)


def begin_run() -> Token:
    """Start a fresh run. Returns a token to pass back to `end_run`."""
    return _completed.set(set())


def end_run(token: Token) -> None:
    _completed.reset(token)


def already_done(action: str) -> bool:
    """
    Has `action` already completed in this run?

    Returns False when there is no active run — outside an agent (in tests, or
    when a tool is called directly) there is nothing to deduplicate against,
    and silently swallowing the call would be worse than repeating it.
    """
    done = _completed.get()
    if done is None:
        return False
    if action in done:
        logger.info("duplicate_tool_call_suppressed", action=action)
        return True
    return False


def mark_done(action: str) -> None:
    done = _completed.get()
    if done is not None:
        done.add(action)
