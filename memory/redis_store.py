import json
from redis import asyncio as aioredis
from redis.asyncio import Redis
from typing import Optional, Any
from config import get_settings
from utils.logger import get_logger

settings = get_settings()
logger = get_logger(__name__)

_redis_client: Optional[Redis] = None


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

    async def recall(self, key: str) -> Optional[Any]:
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
