"""Webhook signing and delivery with retries."""
import json
from datetime import timedelta

import httpx
from sqlalchemy import select

from app import db, webhooks
from app.models import WebhookDelivery
from tests.conftest import idem, session, txn_body


def test_signature_round_trip():
    header = webhooks.sign("whsec_x", '{"a":1}', 1_700_000_000)
    assert webhooks.verify("whsec_x", '{"a":1}', header, now=1_700_000_010)
    assert not webhooks.verify("whsec_other", '{"a":1}', header, now=1_700_000_010)
    assert not webhooks.verify("whsec_x", '{"a":2}', header, now=1_700_000_010)  # tampered body
    assert not webhooks.verify("whsec_x", '{"a":1}', header, now=1_700_001_000)  # too old (replay)


def test_retry_delay_grows_and_is_capped():
    assert timedelta(seconds=24) <= webhooks.retry_delay(1) <= timedelta(seconds=36)
    assert webhooks.retry_delay(4) > webhooks.retry_delay(2)
    assert webhooks.retry_delay(50) <= timedelta(hours=6, minutes=72)


async def _deliver(handler, max_attempts=3):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return await webhooks.deliver_due(db.SessionLocal, http, max_attempts=max_attempts, timeout_s=1)


async def _make_due():
    async with session() as s:
        for d in (await s.scalars(select(WebhookDelivery))).all():
            if d.status == "pending":
                d.next_attempt_at = d.created_at
        await s.commit()


async def test_webhook_is_signed_and_delivered(client, partner, headers):
    txn = (await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})).json()
    received = []

    def handler(request: httpx.Request):
        received.append(request)
        return httpx.Response(200)

    assert await _deliver(handler) == 1
    req = received[0]
    assert str(req.url) == "http://partner.example/hook"
    body = req.content.decode()
    assert webhooks.verify(partner["webhook_secret"], body, req.headers["X-Vantrace-Signature"])
    event = json.loads(body)
    assert event["type"] == "transaction.scored"
    assert event["data"]["id"] == txn["id"]

    async with session() as s:
        delivery = (await s.scalars(select(WebhookDelivery))).one()
    assert delivery.status == "delivered"
    assert await _deliver(handler) == 0  # not sent twice


async def test_failed_webhook_is_retried_then_marked_failed(client, headers):
    await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})
    attempts = []

    def failing(request):
        attempts.append(request.headers["X-Vantrace-Event-Id"])
        return httpx.Response(503)

    await _deliver(failing)
    async with session() as s:
        delivery = (await s.scalars(select(WebhookDelivery))).one()
    assert delivery.status == "pending" and delivery.attempts == 1
    assert delivery.next_attempt_at > delivery.created_at  # backed off, not retried immediately
    assert await _deliver(failing) == 0

    for _ in range(2):
        await _make_due()
        await _deliver(failing)
    async with session() as s:
        delivery = (await s.scalars(select(WebhookDelivery))).one()
    assert delivery.status == "failed" and delivery.attempts == 3
    assert len(set(attempts)) == 1  # same event id on every retry, so receivers can de-duplicate


async def test_network_errors_are_retried(client, headers):
    await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})

    def broken(request):
        raise httpx.ConnectError("refused")

    await _deliver(broken)
    async with session() as s:
        delivery = (await s.scalars(select(WebhookDelivery))).one()
    assert delivery.status == "pending" and delivery.last_error == "ConnectError"


async def test_no_webhook_without_url(client):
    from tests.conftest import make_key
    key = await make_key(client, webhook_url=None)
    await client.post("/v1/transactions", json=txn_body(), headers={"X-API-Key": key["api_key"], **idem()})
    async with session() as s:
        assert (await s.scalars(select(WebhookDelivery))).all() == []