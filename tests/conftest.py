"""
Shared test fixtures.

Every test runs against fakeredis rather than a real server, so the suite is
hermetic and runs in CI without a service container.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Set before any project import so cached settings pick these up.
os.environ.update(
    {
        "DEMO_MODE": "true",
        "GROQ_API_KEY": "test-key",
        "GITHUB_TOKEN": "test-token",
        "GITHUB_WEBHOOK_SECRET": "test-secret",
        # Deliberately empty. Delivery is gated on the token alone, so a token
        # here would make the suite attempt real Slack calls. Tests assert on
        # the outbox, which is written either way.
        "SLACK_BOT_TOKEN": "",
        "SLACK_CHANNEL_ID": "C000TEST",
        "APP_ENV": "test",
        "LOG_LEVEL": "WARNING",
        "MAX_RETRIES": "3",
        "PROCESSING_TIMEOUT_SECONDS": "300",
        "RETRY_BASE_DELAY_SECONDS": "60",
    }
)


@pytest.fixture(scope="session")
def settings():
    from config import get_settings

    return get_settings()


@pytest_asyncio.fixture
async def redis_client(monkeypatch):
    """A clean fakeredis instance, injected wherever get_redis() is used."""
    import fakeredis.aioredis

    import memory.redis_store as store

    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    await client.flushall()

    async def _get_redis():
        return client

    monkeypatch.setattr(store, "get_redis", _get_redis)
    monkeypatch.setattr(store, "_redis_client", client)

    # Modules that imported get_redis by value need patching too.
    for module_path in (
        "workers.producer",
        "workers.consumer",
        "workers.watchdog",
        "utils.events",
    ):
        try:
            module = __import__(module_path, fromlist=["get_redis"])
        except ImportError:
            continue
        if hasattr(module, "get_redis"):
            monkeypatch.setattr(module, "get_redis", _get_redis)

    yield client
    await client.flushall()
    await client.aclose()


@pytest.fixture
def pr_opened_payload():
    return {
        "action": "opened",
        "pull_request": {
            "number": 482,
            "title": "Speed up invoice lookup",
            "draft": False,
            "merged": False,
            "user": {"login": "jordan-dev"},
        },
        "repository": {"full_name": "acme/payments-api"},
    }


@pytest.fixture
def pr_merged_payload():
    return {
        "action": "closed",
        "pull_request": {
            "number": 482,
            "title": "Speed up invoice lookup",
            "draft": False,
            "merged": True,
            "user": {"login": "jordan-dev"},
            "merged_by": {"login": "sam-lead"},
        },
        "repository": {"full_name": "acme/payments-api"},
    }
