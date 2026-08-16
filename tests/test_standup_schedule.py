"""
Scheduled standup tests.

The README advertises a daily standup. Before this, nothing fired one — the
feature existed only behind a manual endpoint. The watchdog now owns the
schedule, which means these two failure modes need pinning down:

  - waking every minute must not enqueue sixty standups an hour
  - restarting the process must not produce a second standup that day
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from config import Settings, get_settings
from workers import watchdog

settings = get_settings()


@pytest.fixture
def standup_on(monkeypatch):
    """Enable scheduling for one repo at 09:00."""
    configured = Settings(
        _env_file=None,
        groq_api_key="k",
        demo_mode=True,
        standup_enabled=True,
        standup_hour=9,
        standup_repos="acme/payments-api",
    )
    monkeypatch.setattr(watchdog, "settings", configured)
    import workers.producer as producer

    monkeypatch.setattr(producer, "settings", configured)
    return configured


@pytest.mark.asyncio
class TestStandupSchedule:
    async def test_disabled_by_default(self, redis_client):
        """Nobody wants a surprise Slack post after a fresh clone."""
        assert Settings(_env_file=None).standup_enabled is False
        assert await watchdog.maybe_enqueue_standup(redis_client) == 0

    async def test_does_not_fire_before_the_configured_hour(
        self, redis_client, standup_on
    ):
        at_8am = datetime(2026, 8, 17, 8, 59)
        assert await watchdog.maybe_enqueue_standup(redis_client, at_8am) == 0
        assert await redis_client.llen(settings.QUEUE_MAIN) == 0

    async def test_fires_once_the_hour_arrives(self, redis_client, standup_on):
        at_9am = datetime(2026, 8, 17, 9, 0)
        assert await watchdog.maybe_enqueue_standup(redis_client, at_9am) == 1

        job = json.loads(await redis_client.lindex(settings.QUEUE_MAIN, 0))
        assert job["event_type"] == "schedule_standup"
        assert job["payload"]["repo"] == "acme/payments-api"

    async def test_only_fires_once_per_day(self, redis_client, standup_on):
        """
        The watchdog wakes every minute. Without the date marker this would
        enqueue a standup on every cycle for the rest of the day.
        """
        for minute in range(0, 50, 10):
            await watchdog.maybe_enqueue_standup(
                redis_client, datetime(2026, 8, 17, 9, minute)
            )
        assert await redis_client.llen(settings.QUEUE_MAIN) == 1

    async def test_fires_again_the_next_day(self, redis_client, standup_on):
        await watchdog.maybe_enqueue_standup(redis_client, datetime(2026, 8, 17, 9, 0))
        await watchdog.maybe_enqueue_standup(redis_client, datetime(2026, 8, 18, 9, 0))
        assert await redis_client.llen(settings.QUEUE_MAIN) == 2

    async def test_a_late_start_still_gets_the_standup(self, redis_client, standup_on):
        """
        Laptop asleep at 09:00, opened at 14:00. A late standup beats a missed
        one, so the check is "past the hour", not "at the hour".
        """
        assert await watchdog.maybe_enqueue_standup(
            redis_client, datetime(2026, 8, 17, 14, 30)
        ) == 1

    async def test_restart_does_not_double_post(self, redis_client, standup_on):
        """The marker lives in Redis, so a process restart sees it."""
        await watchdog.maybe_enqueue_standup(redis_client, datetime(2026, 8, 17, 9, 0))
        # Simulate a restart: same Redis, fresh call.
        await watchdog.maybe_enqueue_standup(redis_client, datetime(2026, 8, 17, 9, 30))
        assert await redis_client.llen(settings.QUEUE_MAIN) == 1

    async def test_multiple_repos_each_get_one(self, redis_client, monkeypatch):
        configured = Settings(
            _env_file=None,
            groq_api_key="k",
            standup_enabled=True,
            standup_hour=9,
            standup_repos="acme/payments-api, acme/web , acme/mobile",
        )
        monkeypatch.setattr(watchdog, "settings", configured)
        import workers.producer as producer

        monkeypatch.setattr(producer, "settings", configured)

        assert configured.standup_repo_list == [
            "acme/payments-api",
            "acme/web",
            "acme/mobile",
        ]
        assert await watchdog.maybe_enqueue_standup(
            redis_client, datetime(2026, 8, 17, 9, 0)
        ) == 3

    async def test_enabled_with_no_repos_is_a_noop(self, redis_client, monkeypatch):
        configured = Settings(
            _env_file=None, groq_api_key="k", standup_enabled=True, standup_repos=""
        )
        monkeypatch.setattr(watchdog, "settings", configured)
        assert await watchdog.maybe_enqueue_standup(
            redis_client, datetime(2026, 8, 17, 9, 0)
        ) == 0

    async def test_watchdog_cycle_reports_standups(self, redis_client, standup_on):
        result = await watchdog.watchdog_cycle(redis_client)
        assert "standups" in result
