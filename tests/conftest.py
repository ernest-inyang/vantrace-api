import asyncio

import httpx
import pytest

from app import db
from app.config import Settings
from app.main import create_app
from app.scoring import ModelScore, ModelUnavailable


class FakeScoringClient:
    """Stands in for the mock model so tests are fast and deterministic.

    delay: seconds before answering. fail: raise ModelUnavailable (like an HTTP 500).
    """

    def __init__(self):
        self.delay = 0.0
        self.fail = False
        self.risk_score = 0.2
        self.decision = "approve"
        self.calls = 0

    async def predict(self, *, amount, currency, sender_account, receiver_account, timeout):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.fail:
            raise ModelUnavailable("HTTP 500")
        return ModelScore(self.risk_score, self.decision, "v-test")

    async def aclose(self):
        pass


@pytest.fixture
def model():
    return FakeScoringClient()


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        run_worker=False,  # tests drive the worker steps themselves
        redis_url=None,  # in-memory limiter; tests/test_redis_rate_limit.py covers Redis
        model_max_attempts=3,
    )


@pytest.fixture
async def app(settings, model):
    application = create_app(settings, scoring_client=model)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def make_key(client, plan="starter", webhook_url="http://partner.example/hook"):
    resp = await client.post("/v1/api-keys", json={"partner_name": "Acme", "plan": plan, "webhook_url": webhook_url})
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.fixture
async def partner(client):
    return await make_key(client)


@pytest.fixture
def headers(partner):
    return {"X-API-Key": partner["api_key"]}


def txn_body(**overrides):
    body = {"amount": "250000.00", "currency": "NGN", "sender_account": "0123456789", "receiver_account": "9876543210"}
    body.update(overrides)
    return body


_counter = 0


def idem():
    global _counter
    _counter += 1
    return {"Idempotency-Key": f"test-{_counter}"}


async def wait_background(app):
    """Let in-flight background model calls finish."""
    tasks = list(app.state.transaction_service._background)
    if tasks:
        await asyncio.gather(*tasks)


def session():
    return db.SessionLocal()