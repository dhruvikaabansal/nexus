"""
FastAPI Webhook Receiver

Handles incoming GitHub webhooks and pushes events to the Redis queue.
GitHub signs every webhook with HMAC-SHA256 — we verify that signature
before processing anything (security first).
"""

import hashlib
import hmac
import json

from fastapi import APIRouter, HTTPException, Request, status
from config import get_settings
from workers.producer import enqueue_event
from utils.logger import get_logger

router = APIRouter()
settings = get_settings()
logger = get_logger(__name__)


def verify_github_signature(payload_body: bytes, signature_header: str) -> bool:
    """
    GitHub sends X-Hub-Signature-256: sha256=<hash>
    We verify it matches our webhook secret to prevent spoofed events.
    """
    if not signature_header:
        return False

    expected = hmac.new(
        settings.github_webhook_secret.encode(),
        payload_body,
        hashlib.sha256,
    ).hexdigest()

    received = signature_header.replace("sha256=", "")
    return hmac.compare_digest(expected, received)


@router.post("/webhook/github")
async def github_webhook(request: Request):
    """
    Receives all GitHub webhook events.
    Currently handles:
      - pull_request (opened, closed/merged)

    Extend by adding more event_type checks below.
    """
    body = await request.body()

    # ── Security: verify webhook signature ───────────────────────────────
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not verify_github_signature(body, signature):
        logger.warning("webhook_signature_invalid", ip=request.client.host)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    payload = json.loads(body)
    gh_event = request.headers.get("X-GitHub-Event", "")
    delivery_id = request.headers.get("X-GitHub-Delivery", "unknown")

    logger.info("webhook_received", gh_event=gh_event, delivery=delivery_id)

    # ── Route by event type ───────────────────────────────────────────────
    if gh_event == "pull_request":
        action = payload.get("action", "")
        pr = payload.get("pull_request", {})
        repo = payload.get("repository", {}).get("full_name", "")

        if action == "opened":
            job_id = await enqueue_event(
                event_type="pr_opened",
                payload={
                    "repo": repo,
                    "pr_number": pr.get("number"),
                    "author": pr.get("user", {}).get("login"),
                    "title": pr.get("title"),
                    "delivery_id": delivery_id,
                },
            )
            return {"status": "queued", "event": "pr_opened", "job_id": job_id}

        elif action == "closed" and pr.get("merged"):
            job_id = await enqueue_event(
                event_type="pr_merged",
                payload={
                    "repo": repo,
                    "pr_number": pr.get("number"),
                    "author": pr.get("user", {}).get("login"),
                    "merged_by": pr.get("merged_by", {}).get("login"),
                    "delivery_id": delivery_id,
                },
            )
            return {"status": "queued", "event": "pr_merged", "job_id": job_id}

    # Unhandled event — acknowledge but don't process
    return {"status": "ignored", "event": gh_event}


@router.post("/trigger/standup")
async def trigger_standup(repo: str):
    """
    Manual or scheduled standup trigger.
    Call this from a cron job or scheduling service every morning.
    """
    job_id = await enqueue_event(
        event_type="schedule_standup",
        payload={"repo": repo},
    )
    logger.info("standup_triggered", repo=repo, job_id=job_id)
    return {"status": "queued", "event": "schedule_standup", "job_id": job_id}
