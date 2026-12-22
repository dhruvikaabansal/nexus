"""
Who may use the API and the dashboard.

The GitHub webhook has its own HMAC signature. Everything else that shows data
or starts work goes through here: an open /trigger/review lets a stranger
spend our LLM quota and post comments with our GitHub token, and the event log
contains reviews of private code.

There are two ways in. Programs send the key in a header. The dashboard trades
the key for a cookie once, because a browser's EventSource cannot send headers
and a key kept in page storage could be read by any script on the page.
"""

from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status

from config import get_settings

router = APIRouter()

SESSION_COOKIE = "nexus_session"
SESSION_SECONDS = 12 * 3600


def _session_signature(expires: str, key: str) -> str:
    return hmac.new(key.encode(), f"session:{expires}".encode(), hashlib.sha256).hexdigest()


def new_session(key: str) -> str:
    """
    A cookie value that proves the key was given, without containing it.

    Signed rather than stored, so there is no session table to look after.
    Changing the key ends every session.
    """
    expires = str(int(time.time()) + SESSION_SECONDS)
    return f"{expires}.{_session_signature(expires, key)}"


def session_is_valid(cookie: str, key: str) -> bool:
    expires, _, signature = cookie.partition(".")
    if not expires.isascii() or not expires.isdigit() or int(expires) < time.time():
        return False
    return hmac.compare_digest(signature.encode(), _session_signature(expires, key).encode())


async def require_api_key(request: Request, x_api_key: str = Header(default="")) -> None:
    """
    Reject the request unless it carries the configured key or a session.

    With no key configured, demo mode on a laptop stays open so a fresh clone
    works. Anything else refuses instead of falling open: forgetting the
    setting must not publish the endpoint.
    """
    settings = get_settings()
    expected = settings.nexus_api_key

    if not expected:
        if settings.open_access:
            return
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="NEXUS_API_KEY is not set, so this endpoint is disabled",
        )

    if hmac.compare_digest(x_api_key.encode(), expected.encode()):
        return
    if session_is_valid(request.cookies.get(SESSION_COOKIE, ""), expected):
        return
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing or invalid X-API-Key",
    )


@router.post("/api/login", tags=["Dashboard"], dependencies=[Depends(require_api_key)])
async def login(request: Request, response: Response):
    """Trade the key, sent as X-API-Key, for a session cookie."""
    key = get_settings().nexus_api_key
    if key:
        response.set_cookie(
            SESSION_COOKIE,
            new_session(key),
            max_age=SESSION_SECONDS,
            httponly=True,
            # Not sent on requests that start on another site, which is what
            # stops such a site from pressing our buttons.
            samesite="strict",
            secure=request.url.scheme == "https",
        )
    return {"status": "ok"}


@router.post("/api/logout", tags=["Dashboard"])
async def logout(response: Response):
    response.delete_cookie(SESSION_COOKIE)
    return {"status": "ok"}
