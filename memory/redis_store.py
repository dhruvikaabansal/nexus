import json
from collections.abc import Awaitable, Callable
from typing import Any

from redis import asyncio as aioredis
from redis.asyncio import Redis

from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

_redis_client: Redis | None = None


async def get_redis() -> Redis:
    """Singleton async Redis client."""
    global _redis_client
    if _redis_client is None:
        _redis_client = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
        )
    return _redis_client


async def close_redis():
    global _redis_client
    if _redis_client:
        await _redis_client.aclose()
        _redis_client = None


async def cached(key: str, ttl: int, load: Callable[[], Awaitable[str]]) -> str:
    """
    Cache-aside read: try Redis, otherwise call `load` and keep the answer.

    If Redis is unavailable the value is loaded as if there were no cache. If
    `load` raises, nothing is stored, so a failure is never served twice.
    """
    full_key = f"nexus:cache:{key}"
    try:
        client = await get_redis()
        hit = await client.get(full_key)
    except Exception as e:
        logger.warning("cache_unavailable", key=key, error=str(e))
        return await load()

    if hit is not None:
        logger.info("cache_hit", key=key)
        return hit

    value = await load()
    logger.info("cache_miss", key=key)
    try:
        await client.setex(full_key, ttl, value)
    except Exception as e:
        logger.warning("cache_write_failed", key=key, error=str(e))
    return value


async def claim_once(key: str, ttl: int = 86_400) -> bool:
    """True for the first caller only. SET NX makes check-and-set one step."""
    client = await get_redis()
    return bool(await client.set(f"nexus:sent:{key}", "1", nx=True, ex=ttl))


async def release_claim(key: str) -> None:
    client = await get_redis()
    await client.delete(f"nexus:sent:{key}")


class AgentMemory:
    """
    Long-term memory for agents — persists context across sessions.
    Agents can recall past PR reviews, developer patterns, sprint history.
    """

    def __init__(self, namespace: str):
        self.namespace = namespace

    async def save(self, key: str, value: Any, ttl: int = 86400 * 7):
        """Save a memory entry (default TTL: 7 days)."""
        client = await get_redis()
        full_key = f"nexus:memory:{self.namespace}:{key}"
        await client.setex(full_key, ttl, json.dumps(value))
        logger.debug("memory_saved", namespace=self.namespace, key=key)

    async def recall(self, key: str) -> Any | None:
        """Retrieve a memory entry."""
        client = await get_redis()
        full_key = f"nexus:memory:{self.namespace}:{key}"
        data = await client.get(full_key)
        return json.loads(data) if data else None

    async def append_to_history(self, key: str, entry: Any, max_entries: int = 20):
        """
        Keep a rolling history list (e.g. last 20 PR reviews for a developer).
        Useful for pattern detection across multiple PRs.
        """
        client = await get_redis()
        full_key = f"nexus:history:{self.namespace}:{key}"
        await client.lpush(full_key, json.dumps(entry))
        await client.ltrim(full_key, 0, max_entries - 1)   # keep latest N
        await client.expire(full_key, 86400 * 30)          # 30 day TTL

    async def get_history(self, key: str, limit: int = 10) -> list:
        client = await get_redis()
        full_key = f"nexus:history:{self.namespace}:{key}"
        items = await client.lrange(full_key, 0, limit - 1)
        return [json.loads(i) for i in items]
