"""
Nexus — Autonomous Engineering Intelligence Platform.

FastAPI application: webhook receiver, manual triggers, and the live dashboard.
Agents run in a separate worker process (see workers/consumer.py) so a slow
review can never delay a webhook acknowledgement — GitHub times out at 10s.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

from config import get_settings
from memory.redis_store import close_redis, get_redis
from utils.logger import get_logger, setup_logging

setup_logging()
logger = get_logger(__name__)
settings = get_settings()

# LangSmith reads these from the environment, so mirror our settings into it.
if settings.langchain_api_key:
    os.environ.setdefault("LANGCHAIN_TRACING_V2", settings.langchain_tracing_v2)
    os.environ.setdefault("LANGCHAIN_API_KEY", settings.langchain_api_key)
    os.environ.setdefault("LANGCHAIN_PROJECT", settings.langchain_project)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("nexus_starting", env=settings.app_env, mode=settings.mode_description())

    missing = settings.missing_credentials()
    if missing:
        logger.warning("credentials_missing", missing=missing)

    try:
        client = await get_redis()
        await client.ping()
        logger.info("redis_connected", url=settings.redis_url)
    except Exception as e:
        logger.error("redis_connection_failed", error=str(e))
        raise

    # Compile the graph up front so the first webhook doesn't pay for it.
    try:
        from graph.nexus_graph import get_nexus_graph

        get_nexus_graph()
    except Exception as e:
        # A missing API key shouldn't stop the API from serving /health.
        logger.warning("graph_precompile_skipped", error=str(e))

    background: list[asyncio.Task] = []
    if settings.run_embedded_worker:
        # Single-service deployment: run the worker and watchdog as tasks in
        # this process. Acceptable for low volume; the three-process layout in
        # docker-compose.yml is the real shape.
        from workers.consumer import run_consumer
        from workers.watchdog import run_watchdog

        background.append(asyncio.create_task(run_consumer(), name="consumer"))
        background.append(asyncio.create_task(run_watchdog(), name="watchdog"))
        logger.info("embedded_worker_started", tasks=len(background))

    logger.info("nexus_ready", dashboard="/dashboard", docs="/docs")
    yield

    logger.info("nexus_shutting_down")
    for task in background:
        task.cancel()
    if background:
        await asyncio.gather(*background, return_exceptions=True)
    await close_redis()


app = FastAPI(
    title="Nexus",
    description=(
        "Autonomous Engineering Intelligence Platform — a multi-agent system "
        "that reviews pull requests, scores sprint risk, writes standups, and "
        "keeps documentation current."
    ),
    version="1.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

from api.dashboard import router as dashboard_router  # noqa: E402
from api.webhooks import router as webhook_router  # noqa: E402

app.include_router(webhook_router, tags=["Webhooks"])
app.include_router(dashboard_router)


@app.get("/health", tags=["Health"])
async def health_check():
    """
    Liveness + readiness.

    Reports Redis reachability and queue depths, not just "the HTTP server is
    up" — a worker that cannot reach Redis is not healthy in any useful sense.
    """
    from workers.producer import queue_depths

    try:
        client = await get_redis()
        await client.ping()
        redis_status = "ok"
        queues = await queue_depths()
    except Exception as e:
        logger.error("health_redis_failed", error=str(e))
        redis_status = "error"
        queues = {}

    return {
        "status": "ok" if redis_status == "ok" else "degraded",
        "redis": redis_status,
        "queues": queues,
        "demo_mode": settings.demo_mode,
        "version": "1.1.0",
    }


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/dashboard")


@app.get("/info", tags=["Info"])
async def info():
    return {
        "name": "Nexus",
        "tagline": "Autonomous Engineering Intelligence Platform",
        "model": settings.groq_model,
        "demo_mode": settings.demo_mode,
        "dashboard": "/dashboard",
        "docs": "/docs",
        "health": "/health",
    }
