"""
Queue reliability tests.

These cover the guarantees the README advertises: at-least-once delivery,
idempotency, exponential backoff, and the dead letter queue. Two of them are
regression tests for bugs that were live in the original implementation and
are called out as such.
"""

from __future__ import annotations

import json
import time

import pytest

from config import get_settings
from workers import consumer, watchdog
from workers.producer import (
    build_job_id,
    build_manual_job_id,
    enqueue_event,
    queue_depths,
)

settings = get_settings()


@pytest.mark.asyncio
class TestProducer:
    async def test_enqueue_puts_a_job_on_the_main_queue(self, redis_client):
        job_id = await enqueue_event("pr_opened", {"repo": "a/b", "pr_number": 1})
        assert await redis_client.llen(settings.QUEUE_MAIN) == 1

        job = json.loads(await redis_client.lindex(settings.QUEUE_MAIN, 0))
        assert job["job_id"] == job_id
        assert job["retries"] == 0
        assert job["picked_up_at"] is None

    async def test_job_id_is_stable_for_a_redelivered_webhook(self):
        """
        Regression: job IDs used to include int(time.time()), so GitHub's
        redelivery of the same event produced a *different* ID, defeating the
        idempotency check and duplicating reviews on the PR.
        """
        payload = {"repo": "a/b", "pr_number": 7, "delivery_id": "abc-123"}
        assert build_job_id("pr_opened", payload) == build_job_id("pr_opened", payload)

    async def test_different_prs_get_different_job_ids(self):
        a = build_job_id("pr_opened", {"repo": "a/b", "pr_number": 1})
        b = build_job_id("pr_opened", {"repo": "a/b", "pr_number": 2})
        assert a != b

    async def test_queue_depths_reports_every_queue(self, redis_client):
        await enqueue_event("pr_opened", {"repo": "a/b", "pr_number": 1})
        depths = await queue_depths()
        assert depths == {"main": 1, "processing": 0, "delayed": 0, "dead_letter": 0}


@pytest.mark.asyncio
class TestConsumer:
    async def _seed(self, redis_client, **overrides):
        job = {
            "job_id": "pr_opened:test-1",
            "event_type": "pr_opened",
            "payload": {"repo": "a/b", "pr_number": 1},
            "enqueued_at": time.time(),
            "picked_up_at": None,
            "retries": 0,
        }
        job.update(overrides)
        raw = json.dumps(job)
        await redis_client.lpush(settings.QUEUE_PROCESSING, raw)
        return raw, job

    async def test_successful_job_is_marked_done_and_cleared(
        self, redis_client, monkeypatch
    ):
        async def ok(_job):
            return None

        monkeypatch.setattr(consumer, "process_job", ok)
        raw, job = await self._seed(redis_client)

        await consumer.handle_one(redis_client, raw)

        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 0
        assert await redis_client.get(f"nexus:done:{job['job_id']}") == "1"

    async def test_duplicate_job_is_skipped(self, redis_client, monkeypatch):
        calls = []

        async def track(job):
            calls.append(job)

        monkeypatch.setattr(consumer, "process_job", track)
        raw, job = await self._seed(redis_client)
        await redis_client.setex(f"nexus:done:{job['job_id']}", 60, "1")

        await consumer.handle_one(redis_client, raw)

        assert calls == []
        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 0

    async def test_failure_schedules_a_delayed_retry(self, redis_client, monkeypatch):
        async def boom(_job):
            raise RuntimeError("GitHub API 503")

        monkeypatch.setattr(consumer, "process_job", boom)
        raw, _ = await self._seed(redis_client)

        await consumer.handle_one(redis_client, raw)

        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 0
        assert await redis_client.zcard(settings.QUEUE_DELAYED) == 1

        member = (await redis_client.zrange(settings.QUEUE_DELAYED, 0, -1))[0]
        retried = json.loads(member)
        assert retried["retries"] == 1
        assert "503" in retried["last_error"]

    async def test_retry_does_not_block_the_worker(self, redis_client, monkeypatch):
        """
        Regression: the retry path used to `await asyncio.sleep(60 * 2**n)`
        inline, parking the entire consumer for up to four minutes over one
        bad job. Handling a failure must return promptly.
        """

        async def boom(_job):
            raise RuntimeError("nope")

        monkeypatch.setattr(consumer, "process_job", boom)
        raw, _ = await self._seed(redis_client)

        started = time.monotonic()
        await consumer.handle_one(redis_client, raw)
        assert time.monotonic() - started < 1.0

    async def test_backoff_grows_exponentially(self, redis_client, monkeypatch):
        async def boom(_job):
            raise RuntimeError("nope")

        monkeypatch.setattr(consumer, "process_job", boom)

        delays = []
        for attempt in range(3):
            raw, _ = await self._seed(
                redis_client, retries=attempt, job_id=f"job-{attempt}"
            )
            before = time.time()
            await consumer.handle_one(redis_client, raw)
            member = (
                await redis_client.zrange(settings.QUEUE_DELAYED, 0, -1, withscores=True)
            )[-1]
            delays.append(round(member[1] - before))

        base = settings.retry_base_delay_seconds
        assert delays == [base, base * 2, base * 4]

    async def test_exhausted_retries_go_to_the_dead_letter_queue(
        self, redis_client, monkeypatch
    ):
        async def boom(_job):
            raise RuntimeError("permanent failure")

        monkeypatch.setattr(consumer, "process_job", boom)
        raw, _ = await self._seed(redis_client, retries=settings.max_retries)

        await consumer.handle_one(redis_client, raw)

        assert await redis_client.llen(settings.QUEUE_DEAD_LETTER) == 1
        parked = json.loads(await redis_client.lindex(settings.QUEUE_DEAD_LETTER, 0))
        assert "max_retries_exceeded" in parked["dlq_reason"]

    async def test_unparseable_job_is_dropped_not_retried_forever(self, redis_client):
        await redis_client.lpush(settings.QUEUE_PROCESSING, "{not json")
        await consumer.handle_one(redis_client, "{not json")
        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 0

    async def test_pickup_time_is_stamped_on_the_in_flight_job(
        self, redis_client, monkeypatch
    ):
        seen = {}

        async def capture(_job):
            raw = await redis_client.lindex(settings.QUEUE_PROCESSING, 0)
            seen["picked_up_at"] = json.loads(raw)["picked_up_at"]

        monkeypatch.setattr(consumer, "process_job", capture)
        raw, _ = await self._seed(redis_client)

        await consumer.handle_one(redis_client, raw)

        assert seen["picked_up_at"] is not None
        assert abs(seen["picked_up_at"] - time.time()) < 5

    async def test_stamping_does_not_overwrite_another_workers_job(
        self, redis_client, monkeypatch
    ):
        """
        Regression: the stamp was written to index 0 on the assumption that our
        job was still at the head. A second worker popping in between put its
        own job there, and the write destroyed it.
        """
        in_flight = []

        async def capture(_job):
            rows = await redis_client.lrange(settings.QUEUE_PROCESSING, 0, -1)
            in_flight.extend(json.loads(r)["job_id"] for r in rows)

        monkeypatch.setattr(consumer, "process_job", capture)
        ours = json.dumps({"job_id": "ours", "event_type": "pr_opened", "payload": {}})
        theirs = json.dumps({"job_id": "theirs", "event_type": "pr_opened", "payload": {}})
        await redis_client.lpush(settings.QUEUE_PROCESSING, ours)
        await redis_client.lpush(settings.QUEUE_PROCESSING, theirs)

        await consumer.handle_one(redis_client, ours)

        assert sorted(in_flight) == ["ours", "theirs"]
        left = await redis_client.lrange(settings.QUEUE_PROCESSING, 0, -1)
        assert [json.loads(r)["job_id"] for r in left] == ["theirs"]


@pytest.mark.asyncio
class TestWatchdog:
    async def test_stuck_job_is_requeued(self, redis_client):
        job = {
            "job_id": "stuck-1",
            "event_type": "pr_opened",
            "payload": {"repo": "a/b", "pr_number": 1},
            "enqueued_at": time.time() - 9999,
            "picked_up_at": time.time() - (settings.processing_timeout_seconds + 60),
            "retries": 0,
        }
        await redis_client.lpush(settings.QUEUE_PROCESSING, json.dumps(job))

        result = await watchdog.recover_stuck_jobs(redis_client)

        assert result["requeued"] == 1
        assert await redis_client.llen(settings.QUEUE_MAIN) == 1
        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 0

    async def test_job_that_only_waited_in_queue_is_not_declared_stuck(
        self, redis_client
    ):
        """
        Regression: the watchdog compared against `enqueued_at`, so a job that
        had merely *waited* behind a busy queue for longer than the processing
        timeout was requeued the instant a worker picked it up — duplicating
        work under exactly the load where duplication hurts most. It must
        measure from pickup time instead.
        """
        job = {
            "job_id": "slow-queue-1",
            "event_type": "pr_opened",
            "payload": {"repo": "a/b", "pr_number": 1},
            "enqueued_at": time.time() - (settings.processing_timeout_seconds * 3),
            "picked_up_at": time.time() - 2,  # picked up two seconds ago
            "retries": 0,
        }
        await redis_client.lpush(settings.QUEUE_PROCESSING, json.dumps(job))

        result = await watchdog.recover_stuck_jobs(redis_client)

        assert result["requeued"] == 0
        assert await redis_client.llen(settings.QUEUE_PROCESSING) == 1

    async def test_stuck_job_past_max_retries_goes_to_dlq(self, redis_client):
        job = {
            "job_id": "stuck-2",
            "event_type": "pr_opened",
            "payload": {"repo": "a/b", "pr_number": 1},
            "enqueued_at": time.time() - 9999,
            "picked_up_at": time.time() - 9999,
            "retries": settings.max_retries,
        }
        await redis_client.lpush(settings.QUEUE_PROCESSING, json.dumps(job))

        result = await watchdog.recover_stuck_jobs(redis_client)

        assert result["dead_lettered"] == 1
        assert await redis_client.llen(settings.QUEUE_DEAD_LETTER) == 1

    async def test_due_retries_are_promoted_to_the_main_queue(self, redis_client):
        job = json.dumps({"job_id": "delayed-1", "event_type": "pr_opened", "payload": {}})
        await redis_client.zadd(settings.QUEUE_DELAYED, {job: time.time() - 5})

        promoted = await watchdog.promote_due_retries(redis_client)

        assert promoted == 1
        assert await redis_client.llen(settings.QUEUE_MAIN) == 1
        assert await redis_client.zcard(settings.QUEUE_DELAYED) == 0

    async def test_retries_not_yet_due_stay_put(self, redis_client):
        job = json.dumps({"job_id": "delayed-2", "event_type": "pr_opened", "payload": {}})
        await redis_client.zadd(settings.QUEUE_DELAYED, {job: time.time() + 300})

        promoted = await watchdog.promote_due_retries(redis_client)

        assert promoted == 0
        assert await redis_client.zcard(settings.QUEUE_DELAYED) == 1

    async def test_a_full_cycle_does_both_jobs(self, redis_client):
        due = json.dumps({"job_id": "d", "event_type": "pr_opened", "payload": {}})
        await redis_client.zadd(settings.QUEUE_DELAYED, {due: time.time() - 1})
        stuck = {
            "job_id": "s",
            "event_type": "pr_opened",
            "payload": {},
            "picked_up_at": time.time() - 9999,
            "retries": 0,
        }
        await redis_client.lpush(settings.QUEUE_PROCESSING, json.dumps(stuck))

        result = await watchdog.watchdog_cycle(redis_client)

        assert result["promoted"] == 1
        assert result["requeued"] == 1


@pytest.mark.asyncio
async def test_crash_recovery_end_to_end(redis_client, monkeypatch):
    """
    Simulate the failure the whole reliability layer exists for: a worker dies
    holding a job. The job must survive in PROCESSING and come back via the
    watchdog rather than being silently lost.
    """
    await enqueue_event("pr_opened", {"repo": "a/b", "pr_number": 99})

    raw = await redis_client.brpoplpush(
        settings.QUEUE_MAIN, settings.QUEUE_PROCESSING, timeout=1
    )
    assert raw is not None
    assert await redis_client.llen(settings.QUEUE_MAIN) == 0

    # Worker crashes here — nothing removes the job from PROCESSING.
    job = json.loads(raw)
    job["picked_up_at"] = time.time() - (settings.processing_timeout_seconds + 1)
    await redis_client.lset(settings.QUEUE_PROCESSING, 0, json.dumps(job))

    await watchdog.recover_stuck_jobs(redis_client)

    assert await redis_client.llen(settings.QUEUE_MAIN) == 1
    recovered = json.loads(await redis_client.lindex(settings.QUEUE_MAIN, 0))
    assert recovered["payload"]["pr_number"] == 99
    assert recovered["retries"] == 1


def test_asking_twice_by_hand_is_two_jobs():
    payload = {"repo": "a/b", "pr_number": 7}
    first = build_manual_job_id("pr_opened", payload)
    assert first != build_manual_job_id("pr_opened", payload)
