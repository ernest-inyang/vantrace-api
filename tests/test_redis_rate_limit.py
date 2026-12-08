"""The Redis rate limiter. Needs a real Redis: runs under `docker compose run --rm api pytest`
(REDIS_URL is set there) and is skipped otherwise."""
import asyncio
import os
import uuid

import pytest

from app.ratelimit import RedisRateLimiter

REDIS_URL = os.environ.get("REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL not set")


@pytest.fixture
async def make_limiter():
    limiters = []

    def make(**kwargs):
        limiter = RedisRateLimiter.from_url(REDIS_URL, key_prefix=f"test:{uuid.uuid4().hex}:", **kwargs)
        limiters.append(limiter)
        return limiter

    yield make
    for limiter in limiters:
        await limiter.aclose()


async def test_limit_is_enforced(make_limiter):
    limiter = make_limiter()
    results = [await limiter.hit("key_a", 5) for _ in range(6)]
    assert [r.allowed for r in results] == [True] * 5 + [False]
    assert results[4].remaining == 0
    assert 1 <= results[5].retry_after <= 60


async def test_two_api_copies_share_one_count(make_limiter):
    # Two limiters = two API processes with their own Redis connections, same key prefix.
    first = make_limiter()
    second = RedisRateLimiter.from_url(REDIS_URL, key_prefix=first.key_prefix)
    try:
        for _ in range(3):
            assert (await first.hit("key_b", 5)).allowed
        assert (await second.hit("key_b", 5)).allowed
        assert (await second.hit("key_b", 5)).allowed
        assert not (await first.hit("key_b", 5)).allowed  # 5 used in total across both
    finally:
        await second.aclose()


async def test_concurrent_requests_never_exceed_limit(make_limiter):
    limiter = make_limiter()
    results = await asyncio.gather(*(limiter.hit("key_c", 10) for _ in range(50)))
    assert sum(r.allowed for r in results) == 10


async def test_window_slides(make_limiter):
    limiter = make_limiter(window_seconds=1)
    assert (await limiter.hit("key_d", 2)).allowed
    assert (await limiter.hit("key_d", 2)).allowed
    assert not (await limiter.hit("key_d", 2)).allowed
    await asyncio.sleep(1.1)
    assert (await limiter.hit("key_d", 2)).allowed


async def test_keys_are_independent(make_limiter):
    limiter = make_limiter()
    assert (await limiter.hit("key_e", 1)).allowed
    assert not (await limiter.hit("key_e", 1)).allowed
    assert (await limiter.hit("key_f", 1)).allowed


async def test_fails_open_when_redis_is_down():
    limiter = RedisRateLimiter.from_url("redis://127.0.0.1:1/0")  # nothing listens on port 1
    try:
        result = await limiter.hit("key_g", 1)
        assert result.allowed
    finally:
        await limiter.aclose()