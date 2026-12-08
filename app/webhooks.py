"""Webhook signing, queueing (outbox) and delivery with retries."""
import asyncio
import hashlib
import hmac
import json
import logging
import random
import time
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ApiKey, WebhookDelivery, new_id, utcnow

log = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Vantrace-Signature"
EVENT_TRANSACTION_SCORED = "transaction.scored"

RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 6 * 60 * 60


def sign(secret: str, body: str, timestamp: int) -> str:
    """Signature header value: t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<body>">.

    Signing the timestamp with the body lets receivers reject old, replayed deliveries.
    """
    mac = hmac.new(secret.encode(), f"{timestamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={mac}"


def verify(secret: str, body: str, header: str, tolerance_s: int = 300, now: int | None = None) -> bool:
    """What a partner runs on their side. Used by tools/webhook_receiver.py and the tests."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        timestamp = int(parts["t"])
    except (ValueError, KeyError):
        return False
    now = int(time.time()) if now is None else now
    if abs(now - timestamp) > tolerance_s:
        return False
    expected = sign(secret, body, timestamp).split("v1=", 1)[1]
    return hmac.compare_digest(expected, parts.get("v1", ""))


def retry_delay(failed_attempts: int) -> timedelta:
    """Exponential backoff with jitter: ~30s, 1m, 2m, 4m ... capped at 6h."""
    base = min(RETRY_BASE_SECONDS * 2 ** (failed_attempts - 1), RETRY_MAX_SECONDS)
    return timedelta(seconds=base * random.uniform(0.8, 1.2))


def enqueue(session: AsyncSession, api_key: ApiKey, transaction_id: str, data: dict) -> WebhookDelivery | None:
    """Add a delivery to the outbox. The caller commits it together with the change it reports,
    so we never lose a webhook for a committed transaction, or send one for a rolled-back one."""
    if not api_key.webhook_url:
        return None
    event_id = new_id("evt")
    body = json.dumps(
        {"id": event_id, "type": EVENT_TRANSACTION_SCORED, "created_at": utcnow().isoformat() + "Z", "data": data},
        separators=(",", ":"),
        default=str,
    )
    delivery = WebhookDelivery(id=event_id, api_key_id=api_key.id, transaction_id=transaction_id,
                               event_type=EVENT_TRANSACTION_SCORED, body=body)
    session.add(delivery)
    return delivery


async def deliver_due(session_factory: async_sessionmaker, http: httpx.AsyncClient,
                      max_attempts: int, timeout_s: float, batch_size: int = 50) -> int:
    """Send every delivery that is due. Returns how many were attempted."""
    # 1. Claim due deliveries by pushing their next_attempt_at forward (a lease), so another
    #    worker, or this one on its next tick, doesn't send them twice while we are sending.
    async with session_factory() as session:
        rows = (await session.execute(
            select(WebhookDelivery, ApiKey)
            .join(ApiKey, ApiKey.id == WebhookDelivery.api_key_id)
            .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= utcnow())
            .order_by(WebhookDelivery.next_attempt_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True, of=WebhookDelivery)
        )).all()
        jobs = [(d.id, d.body, k.webhook_url, k.webhook_secret) for d, k in rows]
        for delivery, _ in rows:
            delivery.next_attempt_at = utcnow() + timedelta(seconds=timeout_s + 30)
        await session.commit()

    # 2. Send them concurrently, outside any DB transaction.
    async def send(url: str | None, secret: str, body: str, delivery_id: str) -> tuple[int | None, str | None]:
        if not url:
            return None, "no webhook URL configured"
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign(secret, body, int(time.time())),
            "X-Vantrace-Event-Id": delivery_id,
            "X-Vantrace-Event-Type": EVENT_TRANSACTION_SCORED,
        }
        try:
            resp = await http.post(url, content=body, headers=headers, timeout=timeout_s)
        except httpx.HTTPError as exc:
            return None, type(exc).__name__
        return resp.status_code, None if resp.is_success else f"HTTP {resp.status_code}"

    results = await asyncio.gather(*(send(url, secret, body, did) for did, body, url, secret in jobs))

    # 3. Record the outcome of each attempt.
    async with session_factory() as session:
        for (delivery_id, *_), (status_code, error) in zip(jobs, results):
            delivery = await session.get(WebhookDelivery, delivery_id)
            delivery.attempts += 1
            delivery.last_status_code = status_code
            delivery.last_error = error
            if error is None:
                delivery.status = "delivered"
                delivery.delivered_at = utcnow()
            elif delivery.attempts >= max_attempts:
                log.warning("webhook %s failed for good after %s attempts: %s", delivery_id, delivery.attempts, error)
                delivery.status = "failed"  # visible in the DB; a real system would alert / allow replay
            else:
                log.info("webhook %s attempt %s failed: %s", delivery_id, delivery.attempts, error)
                delivery.next_attempt_at = utcnow() + retry_delay(delivery.attempts)
        await session.commit()
    return len(jobs)