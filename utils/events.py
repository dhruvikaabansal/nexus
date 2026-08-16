"""
Event bus — the spine of Nexus observability.

Every meaningful thing that happens (job enqueued, agent node entered, tool
called, review posted, risk alert fired) is published here as a structured
event. Two consumers read it:

  1. The live dashboard  — streams events over SSE so you can watch agents think.
  2. LangSmith           — separately traces the LLM calls themselves.

Events are stored in a capped Redis list so the dashboard can replay recent
history on page load, not just tail new events.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

MAX_EVENTS = 500

# Event kinds — kept as constants so the dashboard and tests agree on spelling.
JOB_ENQUEUED = "job.enqueued"
JOB_PICKED_UP = "job.picked_up"
JOB_COMPLETED = "job.completed"
JOB_FAILED = "job.failed"
JOB_RETRY = "job.retry"
JOB_DLQ = "job.dlq"
JOB_DUPLICATE = "job.duplicate"
WATCHDOG_REQUEUE = "watchdog.requeue"
NODE_START = "node.start"
NODE_END = "node.end"
TOOL_CALL = "tool.call"
TOOL_RESULT = "tool.result"
AGENT_OUTPUT = "agent.output"
OUTBOX_MESSAGE = "outbox.message"


async def publish(kind: str, **fields: Any) -> dict:
    """
    Publish an event to the Redis event list.

    Never raises — observability must not be able to take down the pipeline.
    """
    event = {
        "id": uuid.uuid4().hex[:12],
        "kind": kind,
        "ts": time.time(),
        **fields,
    }
    try:
        from memory.redis_store import get_redis

        client = await get_redis()
        await client.lpush(settings.EVENT_STREAM, json.dumps(event, default=str))
        await client.ltrim(settings.EVENT_STREAM, 0, MAX_EVENTS - 1)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("event_publish_failed", kind=kind, error=str(exc))
    return event


async def recent(limit: int = 200) -> list[dict]:
    """Most recent events, oldest first (chronological for the dashboard)."""
    from memory.redis_store import get_redis

    client = await get_redis()
    raw = await client.lrange(settings.EVENT_STREAM, 0, limit - 1)
    events = []
    for item in raw:
        try:
            events.append(json.loads(item))
        except json.JSONDecodeError:
            continue
    return list(reversed(events))


async def clear() -> None:
    """Wipe the event log — used by the dashboard 'reset demo' button."""
    from memory.redis_store import get_redis

    client = await get_redis()
    await client.delete(settings.EVENT_STREAM)
    await client.delete(settings.OUTBOX)


# ─── Outbox ───────────────────────────────────────────────────────────────────
# In demo mode, outbound side effects (Slack posts, GitHub comments) land here
# instead of going to a real API. The dashboard renders them as if they'd been
# delivered, which makes the whole system demonstrable with zero external setup.


async def record_outbound(
    channel: str,
    title: str,
    body: str,
    meta: dict | None = None,
) -> None:
    """Record a would-be (or actually-sent) outbound message."""
    from memory.redis_store import get_redis

    entry = {
        "id": uuid.uuid4().hex[:12],
        "channel": channel,  # "slack" | "github"
        "title": title,
        "body": body,
        "meta": meta or {},
        "ts": time.time(),
    }
    try:
        client = await get_redis()
        await client.lpush(settings.OUTBOX, json.dumps(entry, default=str))
        await client.ltrim(settings.OUTBOX, 0, 99)
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("outbox_write_failed", error=str(exc))
    await publish(OUTBOX_MESSAGE, channel=channel, title=title)


async def outbox(limit: int = 50) -> list[dict]:
    from memory.redis_store import get_redis

    client = await get_redis()
    raw = await client.lrange(settings.OUTBOX, 0, limit - 1)
    out = []
    for item in raw:
        try:
            out.append(json.loads(item))
        except json.JSONDecodeError:
            continue
    return out
