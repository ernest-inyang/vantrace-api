"""Creating sandbox API keys and managing the partner's webhook URL."""
from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey
from app.ratelimit import PLAN_LIMITS
from app.rules import default_rules
from app.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    WebhookEndpointOut,
    WebhookEndpointUpdate,
)
from app.security import (
    generate_api_key,
    generate_webhook_secret,
    hash_api_key,
    require_api_key,
)

router = APIRouter(prefix="/v1", tags=["API keys"])


@router.post("/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED,
             summary="Create a sandbox API key (no authentication needed)")
async def create_api_key(body: ApiKeyCreate, session: AsyncSession = Depends(get_session)):
    raw_key = generate_api_key()
    api_key = ApiKey(
        partner_name=body.partner_name,
        plan=body.plan,
        key_prefix=raw_key[:12],
        key_hash=hash_api_key(raw_key),
        webhook_url=str(body.webhook_url) if body.webhook_url else None,
        webhook_secret=generate_webhook_secret(),
    )
    session.add(api_key)
    await session.flush()  # assigns api_key.id
    session.add_all(default_rules(api_key.id))
    await session.commit()
    return ApiKeyCreated(
        id=api_key.id,
        partner_name=api_key.partner_name,
        plan=api_key.plan,
        rate_limit_per_minute=PLAN_LIMITS[api_key.plan],
        api_key=raw_key,  # the only time the raw key is ever returned; we store its hash
        webhook_url=api_key.webhook_url,
        webhook_secret=api_key.webhook_secret,
    )


@router.put("/webhook-endpoint", response_model=WebhookEndpointOut, summary="Set or clear the webhook URL")
async def set_webhook_endpoint(body: WebhookEndpointUpdate, api_key: ApiKey = Depends(require_api_key),
                               session: AsyncSession = Depends(get_session)):
    api_key.webhook_url = str(body.url) if body.url else None
    await session.commit()
    return WebhookEndpointOut(url=api_key.webhook_url)