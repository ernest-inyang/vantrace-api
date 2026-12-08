"""API key creation, authentication and rate limiting."""
import hashlib
import secrets

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey
from app.ratelimit import PLAN_LIMITS

KEY_PREFIX = "vt_test_"  # sandbox keys only, as the brief asks

api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def generate_api_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def generate_webhook_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def hash_api_key(raw_key: str) -> str:
    # The key is 256 random bits, so a plain SHA-256 is enough (no need for bcrypt),
    # and it lets us look the key up by its hash with an index.
    return hashlib.sha256(raw_key.encode()).hexdigest()


async def require_api_key(
    request: Request,
    response: Response,
    raw_key: str | None = Depends(api_key_header),
    session: AsyncSession = Depends(get_session),
) -> ApiKey:
    """Dependency for every protected endpoint: authenticate, then apply the plan's rate limit."""
    if not raw_key:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing X-API-Key header")

    api_key = await session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw_key)))
    if api_key is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API key")

    limiter = request.app.state.rate_limiter
    result = await limiter.hit(api_key.id, PLAN_LIMITS[api_key.plan])
    headers = {"X-RateLimit-Limit": str(result.limit), "X-RateLimit-Remaining": str(result.remaining)}
    if not result.allowed:
        headers["Retry-After"] = str(result.retry_after)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Rate limit of {result.limit} requests per minute exceeded for the {api_key.plan} plan",
            headers=headers,
        )
    response.headers.update(headers)
    return api_key