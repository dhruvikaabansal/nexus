"""
API key check for endpoints that start work or clear state.

The GitHub webhook has its own HMAC signature. Everything else that mutates
something goes through here: an open /trigger/review lets a stranger spend our
LLM quota and post comments with our GitHub token.
"""

from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, status

from config import get_settings


async def require_api_key(x_api_key: str = Header(default="")) -> None:
    """
    Reject the request unless it carries the configured key.

    With no key configured, demo mode stays open so a fresh clone works, because
    it reads fixtures and never writes to GitHub. Live mode refuses instead of
    falling open: forgetting the setting must not publish the endpoint.
    """
    settings = get_settings()
    expected = settings.nexus_api_key

    if not expected:
        if settings.demo_mode:
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="NEXUS_API_KEY is not set, so this endpoint is disabled",
        )

    if not hmac.compare_digest(x_api_key.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid X-API-Key",
        )
