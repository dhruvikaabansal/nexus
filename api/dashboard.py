"""
Live dashboard API.

Serves a single self-contained HTML page plus the endpoints it polls. The page
shows the event stream, queue depths, graph path taken, and every message
Nexus sent — so you can watch a run in real time instead of
reading log lines.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse, StreamingResponse

from api.auth import require_api_key
from config import get_settings
from utils import events
from utils.logger import get_logger
from workers.producer import build_manual_job_id, enqueue_event, queue_depths

router = APIRouter()
settings = get_settings()
logger = get_logger(__name__)

DASHBOARD_HTML = Path(__file__).parent / "static" / "dashboard.html"


@router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
async def dashboard() -> HTMLResponse:
    if not DASHBOARD_HTML.exists():
        return HTMLResponse("<h1>Dashboard asset missing</h1>", status_code=500)
    return HTMLResponse(DASHBOARD_HTML.read_text(encoding="utf-8"))


@router.get("/api/state", tags=["Dashboard"], dependencies=[Depends(require_api_key)])
async def api_state(limit: int = 200):
    """Everything the dashboard needs in one round trip."""
    return {
        "demo_mode": settings.demo_mode,
        "slack_enabled": settings.slack_enabled,
        "mode": settings.mode_description(),
        "model": settings.groq_model,
        "queues": await queue_depths(),
        "events": await events.recent(limit),
        "outbox": await events.outbox(30),
    }


@router.get("/api/stream", include_in_schema=False, dependencies=[Depends(require_api_key)])
async def api_stream():
    """
    Server-sent events.

    Polls Redis and pushes only what is new, so the page updates without the
    flicker of a full refresh.
    """
    import asyncio

    async def generate():
        seen: set[str] = set()
        # Prime with existing history so a late-joining viewer sees context.
        for event in await events.recent(100):
            seen.add(event["id"])
            yield f"data: {json.dumps(event)}\n\n"

        while True:
            try:
                for event in await events.recent(60):
                    if event["id"] not in seen:
                        seen.add(event["id"])
                        yield f"data: {json.dumps(event)}\n\n"
                if len(seen) > 2000:
                    seen = set(list(seen)[-500:])
                await asyncio.sleep(0.6)
            except asyncio.CancelledError:
                break
            except Exception as e:  # pragma: no cover - stream resilience
                logger.debug("sse_error", error=str(e))
                await asyncio.sleep(2)

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/api/graph", tags=["Dashboard"])
async def api_graph():
    """Mermaid source for the compiled LangGraph — rendered on the dashboard."""
    from graph.nexus_graph import render_graph_mermaid

    return {"mermaid": render_graph_mermaid()}


@router.post(
    "/api/demo/reset", tags=["Dashboard"], dependencies=[Depends(require_api_key)]
)
async def api_reset():
    """Clear the event log and outbox. The dashboard's reset button."""
    await events.clear()
    return {"status": "cleared"}


@router.post(
    "/api/demo/trigger", tags=["Dashboard"], dependencies=[Depends(require_api_key)]
)
async def api_trigger(event_type: str = "pr_opened", repo: str = "", pr_number: int = 482):
    """
    Fire a pipeline run from the dashboard.

    Lets the demo be driven from the browser — no terminal, no ngrok, no
    second window in the recording.
    """
    from tools.fixtures import DEMO_REPO

    target = repo or (DEMO_REPO if settings.demo_mode else "")
    if not target:
        return {"status": "error", "detail": "repo is required outside demo mode"}

    payload = {"repo": target}
    if event_type in ("pr_opened", "pr_merged"):
        payload.update({"pr_number": pr_number, "author": "jordan-dev"})

    job_id = await enqueue_event(
        event_type, payload, job_id=build_manual_job_id(event_type, payload)
    )
    return {"status": "queued", "job_id": job_id, "event_type": event_type}
