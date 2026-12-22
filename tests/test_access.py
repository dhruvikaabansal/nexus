"""Login, sessions, and the job endpoint the MCP server uses."""

from __future__ import annotations

import time

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from api.auth import SESSION_COOKIE, new_session, session_is_valid
from config import Settings, get_settings
from memory.redis_store import AgentMemory
from utils import events

settings = get_settings()


@pytest_asyncio.fixture
async def client(redis_client, monkeypatch):
    from main import app

    monkeypatch.setattr(settings, "nexus_api_key", "right-key")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c:
        yield c


class TestSessions:
    def test_round_trip(self):
        assert session_is_valid(new_session("k"), "k")

    def test_changing_the_key_ends_sessions(self):
        assert not session_is_valid(new_session("old"), "new")

    def test_expiry_cannot_be_extended(self):
        expires, signature = new_session("k").split(".")
        assert not session_is_valid(f"{int(expires) + 999}.{signature}", "k")

    def test_expired(self, monkeypatch):
        cookie = new_session("k")
        later = time.time() + 13 * 3600
        monkeypatch.setattr("api.auth.time.time", lambda: later)
        assert not session_is_valid(cookie, "k")

    @pytest.mark.parametrize("junk", ["", ".", "abc", "²³.x", "9999999999.", "9999999999.é"])
    def test_junk(self, junk):
        assert not session_is_valid(junk, "k")


@pytest.mark.asyncio
class TestDashboardLogin:
    async def test_activity_is_private_until_login(self, client):
        assert (await client.get("/api/state")).status_code == 401
        assert (await client.get("/api/stream")).status_code == 401
        assert (await client.post("/api/login", headers={"X-API-Key": "no"})).status_code == 401

        answer = await client.post("/api/login", headers={"X-API-Key": "right-key"})
        cookie = answer.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie and "secure" in cookie
        assert "right-key" not in cookie
        assert client.cookies.get(SESSION_COOKIE)
        assert (await client.get("/api/state")).status_code == 200

        await client.post("/api/logout")
        assert (await client.get("/api/state")).status_code == 401


class TestOpenAccess:
    @pytest.mark.parametrize(
        "demo,key,env,expected",
        [
            (True, "", "development", True),
            (True, "", "production", False),
            (True, "k", "development", False),
            (False, "", "development", False),
        ],
    )
    def test_only_a_laptop_demo_is_open(self, demo, key, env, expected):
        s = Settings(_env_file=None, demo_mode=demo, nexus_api_key=key, app_env=env)
        assert s.open_access is expected


@pytest.mark.asyncio
class TestJobs:
    KEY = {"X-API-Key": "right-key"}
    ID = "pr_opened:o/r:2:manual:ab12"

    async def _get(self, client):
        return await client.get("/api/jobs/pr_opened:o%2Fr:2:manual:ab12", headers=self.KEY)

    async def test_needs_the_key(self, client):
        assert (await client.get("/api/jobs/x")).status_code == 401

    async def test_unknown_job(self, client):
        assert (await self._get(client)).status_code == 404

    async def test_follows_a_job_to_its_review(self, client):
        await events.publish(events.JOB_PICKED_UP, job_id=self.ID)
        assert (await self._get(client)).json()["status"] == "running"

        await AgentMemory("checkpoint:pr_review").save(
            self.ID, {"review_text": "Fine.", "risk_score": 2}
        )
        await events.publish(events.JOB_COMPLETED, job_id=self.ID)
        job = (await self._get(client)).json()
        assert (job["status"], job["review"], job["risk_score"]) == ("completed", "Fine.", 2)

    async def test_a_failure_says_why(self, client):
        await events.publish(events.JOB_DLQ, job_id=self.ID, reason="max_retries_exceeded")
        job = (await self._get(client)).json()
        assert (job["status"], job["error"]) == ("failed", "max_retries_exceeded")


@pytest.mark.asyncio
async def test_a_deployment_always_checks_the_webhook_signature(redis_client, monkeypatch):
    from main import app

    monkeypatch.setattr(settings, "app_env", "production")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.post("/webhook/github", content=b"{}")).status_code == 401
