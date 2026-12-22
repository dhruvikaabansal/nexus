"""
GitHub webhook receiver.

Every delivery is HMAC-SHA256 signed. We verify the signature before parsing
the body, let alone acting on it — an unsigned request is an attacker asking
us to run agents against a repository of their choosing.
"""

from __future__ import annotations

import hashlib
import hmac
import json

from fastapi import APIRouter, Depends, HTTPException, Request, status

from api.auth import require_api_key
from config import get_settings
from utils.logger import get_logger
from workers.producer import build_manual_job_id, enqueue_event

router = APIRouter()
settings = get_settings()
logger = get_logger(__name__)


def verify_github_signature(payload_body: bytes, signature_header: str) -> bool:
    """
    Verify the X-Hub-Signature-256 header.

    Uses compare_digest so the comparison is constant-time — a naive `==`
    leaks the correct prefix through timing and lets an attacker forge a
    signature byte by byte.
    """
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    if not settings.github_webhook_secret:
        logger.error("webhook_secret_not_configured")
        return False

    expected = hmac.new(
        settings.github_webhook_secret.encode(),
        payload_body,
        hashlib.sha256,
    ).hexdigest()

    received = signature_header.removeprefix("sha256=")
    return hmac.compare_digest(expected, received)


@router.post("/webhook/github")
async def github_webhook(request: Request):
    """
    Receive GitHub webhooks.

    Handled: pull_request opened / reopened / ready_for_review / merged.
    Everything else is acknowledged with 200 and ignored — returning an error
    for events we don't care about makes GitHub mark the endpoint unhealthy.
    """
    body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")

    # On a laptop in demo mode the signature check is skipped, so the demo
    # script can post events without a shared secret. A deployment always checks.
    if not settings.open_access and not verify_github_signature(body, signature):
        client_host = request.client.host if request.client else "unknown"
        logger.warning("webhook_signature_invalid", ip=client_host)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Body is not valid JSON"
        ) from e

    gh_event = request.headers.get("X-GitHub-Event", "")
    delivery_id = request.headers.get("X-GitHub-Delivery", "unknown")
    logger.info("webhook_received", gh_event=gh_event, delivery=delivery_id)

    if gh_event != "pull_request":
        return {"status": "ignored", "event": gh_event}

    action = payload.get("action", "")
    pr = payload.get("pull_request") or {}
    repo = (payload.get("repository") or {}).get("full_name", "")

    if not repo or pr.get("number") is None:
        return {"status": "ignored", "reason": "missing repository or PR number"}

    base = {
        "repo": repo,
        "pr_number": pr.get("number"),
        "author": (pr.get("user") or {}).get("login"),
        "title": pr.get("title"),
        "delivery_id": delivery_id,
    }

    if action in ("opened", "reopened", "ready_for_review", "synchronize"):
        if pr.get("draft") and action != "ready_for_review":
            return {"status": "ignored", "reason": "draft PR"}
        job_id = await enqueue_event("pr_opened", base)
        return {"status": "queued", "event": "pr_opened", "job_id": job_id}

    if action == "closed" and pr.get("merged"):
        job_id = await enqueue_event(
            "pr_merged",
            {**base, "merged_by": (pr.get("merged_by") or {}).get("login")},
        )
        return {"status": "queued", "event": "pr_merged", "job_id": job_id}

    return {"status": "ignored", "event": gh_event, "action": action}


@router.post("/trigger/standup", dependencies=[Depends(require_api_key)])
async def trigger_standup(repo: str):
    """Trigger a standup on demand. Point a cron job or scheduler at this."""
    job_id = await enqueue_event("schedule_standup", {"repo": repo})
    logger.info("standup_triggered", repo=repo, job_id=job_id)
    return {"status": "queued", "event": "schedule_standup", "job_id": job_id}


@router.post("/trigger/review", dependencies=[Depends(require_api_key)])
async def trigger_review(repo: str, pr_number: int, author: str = "unknown"):
    """
    Review a specific PR on demand.

    Useful for backfilling reviews on PRs opened before Nexus was installed,
    and for driving the demo without a live webhook tunnel.
    """
    payload = {"repo": repo, "pr_number": pr_number, "author": author}
    job_id = await enqueue_event(
        "pr_opened", payload, job_id=build_manual_job_id("pr_opened", payload)
    )
    return {"status": "queued", "event": "pr_opened", "job_id": job_id}
