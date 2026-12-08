"""Scoring, the latency budget, model failure handling, idempotency and usage."""
import time

from sqlalchemy import select

from app.models import Transaction, WebhookDelivery
from tests.conftest import idem, make_key, session, txn_body, wait_background


async def test_fast_model_gives_final_decision(client, headers, model):
    model.risk_score, model.decision = 0.7, "review"
    resp = await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})
    assert resp.status_code == 201
    data = resp.json()
    assert data["status"] == "final"
    assert data["decision"] == "review"
    assert data["risk_score"] == 0.7
    assert data["model"] == {"status": "ok", "risk_score": 0.7, "decision": "review", "version": "v-test", "attempts": 1}
    assert data["rules_fired"] == []


async def test_slow_model_answers_within_budget_then_finalises(app, client, headers, model):
    model.delay = 0.5  # far beyond the 150 ms budget
    t0 = time.monotonic()
    resp = await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})
    elapsed = time.monotonic() - t0

    assert resp.status_code == 201
    assert elapsed < 0.15
    data = resp.json()
    assert data["status"] == "provisional"
    assert data["decision"] == "review"  # fail-safe fallback
    assert data["model"]["status"] == "pending"

    # The same model call finishes in the background and finalises the transaction.
    await wait_background(app)
    resp = await client.get(f"/v1/transactions/{data['id']}", headers=headers)
    final = resp.json()
    assert final["status"] == "final"
    assert final["decision"] == "approve"
    assert final["model"]["status"] == "ok"
    assert model.calls == 1

    async with session() as s:
        deliveries = (await s.scalars(select(WebhookDelivery))).all()
    assert len(deliveries) == 1  # exactly one webhook, with the final result
    assert '"status":"final"' in deliveries[0].body


async def test_model_failure_is_retried_by_worker(app, client, headers, model):
    model.fail = True
    resp = await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})
    data = resp.json()
    assert data["status"] == "provisional"

    model.fail = False
    async with session() as s:  # make the retry due now instead of in 1 s
        txn = await s.get(Transaction, data["id"])
        txn.next_model_attempt_at = txn.created_at
        await s.commit()
    assert await app.state.transaction_service.retry_pending_models() == 1

    final = (await client.get(f"/v1/transactions/{data['id']}", headers=headers)).json()
    assert final["status"] == "final"
    assert final["model"]["attempts"] == 2


async def test_model_gives_up_after_max_attempts(app, client, headers, model):
    model.fail = True
    data = (await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})).json()
    service = app.state.transaction_service
    for _ in range(5):
        async with session() as s:
            txn = await s.get(Transaction, data["id"])
            if txn.next_model_attempt_at:
                txn.next_model_attempt_at = txn.created_at
            await s.commit()
        await service.retry_pending_models()

    final = (await client.get(f"/v1/transactions/{data['id']}", headers=headers)).json()
    assert final["status"] == "final"
    assert final["model"]["status"] == "unavailable"
    assert final["model"]["attempts"] == 3  # model_max_attempts in the test settings
    assert final["decision"] == "review"


async def test_idempotent_replay_returns_same_transaction_and_bills_once(client, headers):
    key = idem()
    first = await client.post("/v1/transactions", json=txn_body(), headers={**headers, **key})
    second = await client.post("/v1/transactions", json=txn_body(), headers={**headers, **key})
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.headers["Idempotent-Replayed"] == "true"
    assert second.json()["id"] == first.json()["id"]

    usage = (await client.get("/v1/usage", headers=headers)).json()
    assert usage["transactions_scored"] == 1


async def test_idempotency_key_reused_with_different_body_is_rejected(client, headers):
    key = idem()
    await client.post("/v1/transactions", json=txn_body(), headers={**headers, **key})
    resp = await client.post("/v1/transactions", json=txn_body(amount="1.00"), headers={**headers, **key})
    assert resp.status_code == 422


async def test_idempotency_key_is_required(client, headers):
    resp = await client.post("/v1/transactions", json=txn_body(), headers=headers)
    assert resp.status_code == 422


async def test_invalid_body_is_rejected(client, headers):
    resp = await client.post("/v1/transactions", json=txn_body(amount="-5"), headers={**headers, **idem()})
    assert resp.status_code == 422


async def test_usage_counts_each_transaction_for_its_own_key(client, headers):
    other = await make_key(client)
    for _ in range(3):
        await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})
    await client.post("/v1/transactions", json=txn_body(), headers={"X-API-Key": other["api_key"], **idem()})

    usage = (await client.get("/v1/usage", headers=headers)).json()
    assert usage["transactions_scored"] == 3


async def test_partners_cannot_read_each_others_transactions(client, headers):
    other = await make_key(client)
    txn = (await client.post("/v1/transactions", json=txn_body(), headers={**headers, **idem()})).json()
    resp = await client.get(f"/v1/transactions/{txn['id']}", headers={"X-API-Key": other["api_key"]})
    assert resp.status_code == 404


async def test_concurrent_requests_with_same_idempotency_key_score_once(client, headers, model):
    import asyncio

    model.delay = 0.05  # keep all requests in flight together
    key = idem()
    responses = await asyncio.gather(
        *(client.post("/v1/transactions", json=txn_body(), headers={**headers, **key}) for _ in range(5)))
    assert sorted(r.status_code for r in responses) == [200, 200, 200, 200, 201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert (await client.get("/v1/usage", headers=headers)).json()["transactions_scored"] == 1