"""
Nexus — Autonomous Engineering Intelligence Platform
Main application entry point.
"""

import os
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.webhooks import router as webhook_router
from memory.redis_store import get_redis, close_redis
from utils.logger import setup_logging, get_logger
from config import get_settings

setup_logging()
logger = get_logger(__name__)
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup and shutdown lifecycle."""
    # ── Startup ──────────────────────────────────────────────────────────
    logger.info("nexus_starting", env=settings.app_env)

    # Verify Redis connection on startup
    try:
        client = await get_redis()
        await client.ping()
        logger.info("redis_connected", url=settings.redis_url)
    except Exception as e:
        logger.error("redis_connection_failed", error=str(e))
        raise

    # Pre-compile LangGraph (avoids cold start on first webhook)
    from graph.nexus_graph import get_nexus_graph
    get_nexus_graph()
    logger.info("langgraph_compiled")

    logger.info("nexus_ready", port=8000)
    yield

    # ── Shutdown ─────────────────────────────────────────────────────────
    logger.info("nexus_shutting_down")
    await close_redis()


app = FastAPI(
    title="Nexus",
    description="Autonomous Engineering Intelligence Platform",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routes ────────────────────────────────────────────────────────────────────
app.include_router(webhook_router, tags=["Webhooks"])


@app.get("/health", tags=["Health"])
async def health_check():
    """
    Health endpoint — used by Docker healthcheck and load balancers.
    Checks Redis connectivity too, not just HTTP server status.
    """
    try:
        client = await get_redis()
        await client.ping()
        redis_status = "ok"
    except Exception:
        redis_status = "error"

    return {
        "status": "ok" if redis_status == "ok" else "degraded",
        "redis": redis_status,
        "version": "1.0.0",
    }


@app.get("/", tags=["Info"])
async def root():
    return {
        "name": "Nexus",
        "tagline": "Autonomous Engineering Intelligence Platform",
        "docs": "/docs",
        "health": "/health",
    }
