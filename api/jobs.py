"""
Look up one job, and scan a snippet. Used by the MCP server in mcp_server.py.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.auth import require_api_key
from config import get_settings
from memory.redis_store import AgentMemory
from tools import scanner
from utils import events

router = APIRouter(tags=["Jobs"], dependencies=[Depends(require_api_key)])

STATUS_BY_EVENT = {
    events.JOB_ENQUEUED: "queued",
    events.JOB_PICKED_UP: "running",
    events.WATCHDOG_REQUEUE: "queued",
    events.JOB_RETRY: "waiting to retry",
    events.JOB_COMPLETED: "completed",
    events.JOB_DUPLICATE: "completed",
    events.JOB_DLQ: "failed",
}


@router.get("/api/jobs/{job_id:path}")
async def job_status(job_id: str):
    """
    Where a job is, and its review once there is one.

    The review comes from the checkpoint the pipeline keeps for an hour, so
    there is one copy of it and not a second one made for this endpoint.
    """
    status, error = None, None
    for event in await events.recent(events.MAX_EVENTS):
        if event.get("job_id") == job_id and event["kind"] in STATUS_BY_EVENT:
            status = STATUS_BY_EVENT[event["kind"]]
            error = event.get("error") or event.get("reason")

    review = await AgentMemory(namespace="checkpoint:pr_review").recall(job_id)
    if status is None and review is None:
        raise HTTPException(status_code=404, detail="No such job, or it is too old")

    return {
        "job_id": job_id,
        "status": status or "completed",
        "error": error,
        "review": review["review_text"] if review else None,
        "risk_score": review["risk_score"] if review else None,
        "demo_data": get_settings().demo_mode,
    }


class Snippet(BaseModel):
    code: str = Field(max_length=100_000)
    filename: str = Field(default="snippet.py", max_length=200)


@router.post("/api/scan")
async def scan_snippet(snippet: Snippet):
    """Run the Semgrep rules on some Python code. No model, so it is instant and free."""
    if not snippet.filename.endswith(".py"):
        raise HTTPException(status_code=422, detail="Only Python files can be scanned")
    lines = range(1, len(snippet.code.splitlines()) + 1)
    findings = await scanner.scan(
        [scanner.ChangedFile(snippet.filename, snippet.code, frozenset(lines))]
    )
    if findings is None:
        raise HTTPException(status_code=503, detail="The scanner could not run")
    return {"findings": [vars(f) for f in findings]}
