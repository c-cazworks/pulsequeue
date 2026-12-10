"""Operator sign-in for the console's scenario controls.

One shared operator password, CONSOLE_PASSWORD. Signing in creates a random session token: the
browser keeps it in an HttpOnly, SameSite=Strict cookie, and Postgres keeps only its SHA-256, so
reading the table hands out no sessions and signing out revokes the session on every replica.
Without a password of at least 12 characters, sign-in is off and scenario switching fails closed.
"""

import hashlib
import hmac
import logging
import os
import secrets
import time
from collections import deque

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["session"])

COOKIE = "pq_session"
SESSION_SECONDS = 8 * 3600
MIN_PASSWORD_LENGTH = 12
# Per API process. A guess limit, not an account lockout: it can delay the operator too.
MAX_FAILURES = 10
FAILURE_WINDOW_SECONDS = 60.0


def configured_password() -> str | None:
    password = os.environ.get("CONSOLE_PASSWORD", "")
    return password if len(password) >= MIN_PASSWORD_LENGTH else None


def warn_if_misconfigured() -> None:
    if os.environ.get("CONSOLE_PASSWORD") and configured_password() is None:
        logger.warning(
            "CONSOLE_PASSWORD is shorter than %d characters; scenario switching is off",
            MIN_PASSWORD_LENGTH,
        )


class FailureLimiter:
    """Sliding window of failed sign-ins."""

    def __init__(self) -> None:
        self.failures: deque[float] = deque()

    def blocked(self, now: float) -> bool:
        while self.failures and self.failures[0] <= now - FAILURE_WINDOW_SECONDS:
            self.failures.popleft()
        return len(self.failures) >= MAX_FAILURES

    def record(self, now: float) -> None:
        self.failures.append(now)


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def password_matches(given: str, expected: str) -> bool:
    # Compare digests: equal lengths, so the comparison leaks nothing about the password.
    return hmac.compare_digest(
        hashlib.sha256(given.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


async def signed_in(request: Request) -> bool:
    token = request.cookies.get(COOKIE)
    if not token or configured_password() is None:
        return False
    found = await request.app.state.pool.fetchval(
        "SELECT true FROM sessions WHERE token_hash = $1 AND expires_at > now()",
        token_hash(token),
    )
    return bool(found)


async def require_operator(request: Request) -> None:
    if not await signed_in(request):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "sign in to change the scenario")


class SessionOut(BaseModel):
    configured: bool  # false: sign-in is off on this deployment
    signed_in: bool


class SignIn(BaseModel):
    password: str = Field(max_length=256)


def set_cookie(response: Response, request: Request, token: str, max_age: int) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=max_age,
        path="/api",
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",  # both deployments are plain HTTP today
    )


@router.get("/session")
async def get_session(request: Request) -> SessionOut:
    configured = configured_password() is not None
    return SessionOut(configured=configured, signed_in=await signed_in(request))


@router.post("/session")
async def sign_in(body: SignIn, request: Request, response: Response) -> SessionOut:
    password = configured_password()
    if password is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "sign-in is not configured")
    limiter: FailureLimiter = request.app.state.login_failures
    now = time.monotonic()
    if limiter.blocked(now):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many attempts; wait a minute")
    if not password_matches(body.password, password):
        limiter.record(now)
        logger.warning("console sign-in failed")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "wrong password")
    token = secrets.token_urlsafe(32)
    await request.app.state.pool.execute(
        "INSERT INTO sessions (token_hash, expires_at) "
        "VALUES ($1, now() + make_interval(secs => $2::float8))",
        token_hash(token),
        SESSION_SECONDS,
    )
    set_cookie(response, request, token, SESSION_SECONDS)
    logger.info("console sign-in")
    return SessionOut(configured=True, signed_in=True)


@router.delete("/session")
async def sign_out(request: Request, response: Response) -> SessionOut:
    token = request.cookies.get(COOKIE)
    if token:
        await request.app.state.pool.execute(
            "DELETE FROM sessions WHERE token_hash = $1", token_hash(token)
        )
    set_cookie(response, request, "", 0)
    return SessionOut(configured=configured_password() is not None, signed_in=False)
