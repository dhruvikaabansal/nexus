"""
Webhook receiver tests — signature verification and event routing.

The signature tests matter most: this endpoint is the one part of Nexus
exposed to the public internet.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from api.webhooks import verify_github_signature
from config import get_settings

settings = get_settings()


def sign(body: bytes, secret: str = "test-secret") -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


class TestSignatureVerification:
    def test_accepts_a_correct_signature(self):
        body = b'{"action":"opened"}'
        assert verify_github_signature(body, sign(body)) is True

    def test_rejects_a_signature_from_the_wrong_secret(self):
        body = b'{"action":"opened"}'
        assert verify_github_signature(body, sign(body, "wrong-secret")) is False

    def test_rejects_a_missing_signature(self):
        assert verify_github_signature(b"{}", "") is False

    def test_rejects_a_signature_without_the_sha256_prefix(self):
        body = b"{}"
        bare = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
        assert verify_github_signature(body, bare) is False

    def test_rejects_a_tampered_body(self):
        original = b'{"action":"opened"}'
        signature = sign(original)
        tampered = b'{"action":"closed"}'
        assert verify_github_signature(tampered, signature) is False

    def test_signature_is_bound_to_the_exact_bytes(self):
        """Whitespace differences must invalidate — GitHub signs raw bytes."""
        body = b'{"a": 1}'
        assert verify_github_signature(b'{"a":1}', sign(body)) is False


@pytest.mark.asyncio
class TestWebhookRouting:
    async def _post(self, payload, event="pull_request", delivery="d-1"):
        from httpx import ASGITransport, AsyncClient

        from main import app

        body = json.dumps(payload).encode()
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(
                "/webhook/github",
                content=body,
                headers={
                    "X-GitHub-Event": event,
                    "X-GitHub-Delivery": delivery,
                    "X-Hub-Signature-256": sign(body),
                    "Content-Type": "application/json",
                },
            )

    async def test_opened_pr_is_queued(self, redis_client, pr_opened_payload):
        response = await self._post(pr_opened_payload)
        assert response.status_code == 200
        assert response.json()["event"] == "pr_opened"
        assert await redis_client.llen(settings.QUEUE_MAIN) == 1

    async def test_merged_pr_is_queued(self, redis_client, pr_merged_payload):
        response = await self._post(pr_merged_payload)
        assert response.json()["event"] == "pr_merged"

    async def test_closed_without_merge_is_ignored(self, redis_client, pr_merged_payload):
        pr_merged_payload["pull_request"]["merged"] = False
        response = await self._post(pr_merged_payload)
        assert response.json()["status"] == "ignored"
        assert await redis_client.llen(settings.QUEUE_MAIN) == 0

    async def test_draft_pr_is_ignored(self, redis_client, pr_opened_payload):
        pr_opened_payload["pull_request"]["draft"] = True
        response = await self._post(pr_opened_payload)
        assert response.json()["status"] == "ignored"

    async def test_ready_for_review_queues_a_previously_draft_pr(
        self, redis_client, pr_opened_payload
    ):
        pr_opened_payload["action"] = "ready_for_review"
        pr_opened_payload["pull_request"]["draft"] = True
        response = await self._post(pr_opened_payload)
        assert response.json()["event"] == "pr_opened"

    async def test_unrelated_event_is_acknowledged_not_errored(self, redis_client):
        """A 4xx here would make GitHub mark the webhook endpoint unhealthy."""
        response = await self._post({"zen": "hello"}, event="ping")
        assert response.status_code == 200
        assert response.json()["status"] == "ignored"

    async def test_malformed_payload_is_ignored_gracefully(self, redis_client):
        response = await self._post({"action": "opened"})
        assert response.status_code == 200
        assert response.json()["status"] == "ignored"


@pytest.mark.asyncio
async def test_new_commits_queue_another_review(redis_client, monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    response = await TestWebhookRouting()._post(
        {
            "action": "synchronize",
            "repository": {"full_name": "a/b"},
            "pull_request": {"number": 7, "user": {"login": "dev"}},
        },
        delivery="d-sync",
    )
    assert response.json()["event"] == "pr_opened"


@pytest.mark.asyncio
class TestApiKey:
    """Everything that starts work or clears state needs the key."""

    PATHS = (
        "/trigger/review?repo=a/b&pr_number=1",
        "/trigger/standup?repo=a/b",
        "/api/demo/trigger",
        "/api/demo/reset",
    )

    async def _post(self, path, key=None):
        from httpx import ASGITransport, AsyncClient

        from main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post(path, headers={"X-API-Key": key} if key else {})

    @pytest.mark.parametrize("path", PATHS)
    async def test_wrong_or_missing_key_is_refused(self, redis_client, monkeypatch, path):
        monkeypatch.setattr(settings, "nexus_api_key", "right-key")
        assert (await self._post(path)).status_code == 401
        assert (await self._post(path, "wrong-key")).status_code == 401
        assert (await self._post(path, "right-key")).status_code == 200

    @pytest.mark.parametrize("path", PATHS)
    async def test_live_mode_without_a_key_fails_closed(
        self, redis_client, monkeypatch, path
    ):
        monkeypatch.setattr(settings, "nexus_api_key", "")
        monkeypatch.setattr(settings, "demo_mode", False)
        assert (await self._post(path)).status_code == 503

    async def test_demo_mode_works_without_a_key(self, redis_client, monkeypatch):
        monkeypatch.setattr(settings, "nexus_api_key", "")
        monkeypatch.setattr(settings, "demo_mode", True)
        assert (await self._post("/api/demo/trigger")).status_code == 200
