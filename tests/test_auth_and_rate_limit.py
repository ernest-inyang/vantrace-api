from app.ratelimit import InMemoryRateLimiter
from tests.conftest import make_key


async def test_endpoints_require_a_valid_key(client):
    assert (await client.get("/v1/usage")).status_code == 401
    assert (await client.get("/v1/usage", headers={"X-API-Key": "vt_test_wrong"})).status_code == 401


async def test_starter_plan_is_limited_to_60_per_minute(client, partner):
    headers = {"X-API-Key": partner["api_key"]}
    for _ in range(60):
        assert (await client.get("/v1/usage", headers=headers)).status_code == 200
    resp = await client.get("/v1/usage", headers=headers)
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) >= 1

    # Limits are per key: another partner is unaffected.
    other = await make_key(client)
    assert (await client.get("/v1/usage", headers={"X-API-Key": other["api_key"]})).status_code == 200


async def test_growth_plan_has_a_higher_limit(client):
    growth = await make_key(client, plan="growth")
    assert growth["rate_limit_per_minute"] == 600
    headers = {"X-API-Key": growth["api_key"]}
    for _ in range(61):
        resp = await client.get("/v1/usage", headers=headers)
    assert resp.status_code == 200
    assert resp.headers["X-RateLimit-Remaining"] == "539"


async def test_sliding_window_frees_capacity_as_time_passes():
    now = [0.0]
    limiter = InMemoryRateLimiter(window_seconds=60, clock=lambda: now[0])
    for _ in range(3):
        assert (await limiter.hit("k", 3)).allowed
    assert not (await limiter.hit("k", 3)).allowed
    now[0] = 59.9
    assert not (await limiter.hit("k", 3)).allowed
    now[0] = 60.0  # the first three requests leave the window
    assert (await limiter.hit("k", 3)).allowed