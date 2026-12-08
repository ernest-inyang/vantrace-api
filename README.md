# Vantrace mini transaction-monitoring API

FastAPI + PostgreSQL service that scores transactions with partner rules and the provided mock model, answers in under 150 ms, signs webhooks and records usage for billing.

## Run it and try it

```bash
docker compose up --build          # API :8000, mock model :8001, Postgres, Redis, webhook receiver :9000
open http://localhost:8000/docs    # interactive docs; the spec is also in openapi.json
```

```bash
# 1. Create a sandbox key (webhooks go to the bundled receiver; watch: docker compose logs -f webhook-receiver)
curl -s -X POST localhost:8000/v1/api-keys -H 'Content-Type: application/json' \
  -d '{"partner_name":"Acme","plan":"starter","webhook_url":"http://webhook-receiver:9000/webhooks"}'
export KEY=vt_test_...              # "api_key" from the response

# 2. Score a transaction
curl -s -X POST localhost:8000/v1/transactions -H "X-API-Key: $KEY" -H 'Idempotency-Key: order-1' \
  -H 'Content-Type: application/json' \
  -d '{"amount":"250000.00","currency":"NGN","sender_account":"0123456789","receiver_account":"9876543210"}'

# 3. Change a rule, block an account, check usage
curl -s -X PATCH localhost:8000/v1/rules/amount_threshold -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{"params":{"threshold":1000000}}'
curl -s -X POST localhost:8000/v1/blocklist -H "X-API-Key: $KEY" -H 'Content-Type: application/json' -d '{"account":"9876543210"}'
curl -s localhost:8000/v1/usage -H "X-API-Key: $KEY"
```

Tests: `docker compose run --rm api pytest` (or locally: `pip install -r requirements-dev.txt && pytest`).

## Decisions and trade-offs

- **The 150 ms budget vs the model.** The model call starts first and the rules run while it is in flight. We wait for it until 120 ms after the request arrived. If it answers, the result is `final`: decision = strictest of rules and model (decline > review > approve). If it is slow or fails, we answer `provisional` with decision = strictest of rules and **review** (fail-safe: we never approve a payment the model has not seen; `MODEL_FALLBACK_DECISION` can change this). The same model call keeps running in the background; failures are retried (1 s, 2 s, 4 s …, 5 attempts). When it lands, the transaction becomes `final` and a webhook carries the final decision. If it never lands, it is finalised with model status `unavailable` and stays at review.
- **Honest consequence:** the mock model never answers faster than 100 ms, so most responses are provisional and the webhook is the real result channel. In a local run of 60 calls, p50 was 128 ms and p95 136 ms; all 60 were final within 20 s.
- **Idempotency.** Unique `(api_key, Idempotency-Key)` in the database. A repeat returns the stored transaction (200, `Idempotent-Replayed: true`); the same key with a different body is rejected (422). Concurrent duplicates: one wins on the unique constraint, the rest return its result. Usage is recorded once.
- **Rules** are rows per partner (enabled, action, params) changed with `PATCH /v1/rules/{name}`, validated per rule type. Each transaction stores the rules that fired **with the params in force at the time**, so decisions stay explainable after rules change.
- **Webhooks** use an outbox table written in the same DB transaction as the result, so none are lost or sent for rolled-back work. Signature: `X-Vantrace-Signature: t=<unix>,v1=HMAC_SHA256(secret, "<t>.<body>")`; the timestamp lets partners reject replays. Retries: exponential backoff with jitter (30 s → 6 h cap, 8 attempts), same event id each time so receivers can de-duplicate.
- **Rate limits**: exact sliding window per key in Redis (60 or 600 per minute; 429 + `Retry-After`), checked by one atomic Lua script using Redis's clock, so several API copies share one count. If Redis is down we **fail open** (allow and log) rather than block all scoring. Without `REDIS_URL` an in-memory limiter is used (one process only).
- **Usage**: an append-only `usage_records` ledger, one row per transaction scored; `GET /v1/usage` counts the current UTC month.
- **Simplicity**: the worker runs inside the API process; its state is in Postgres and rows are claimed with `SKIP LOCKED` plus a lease, so it can move to its own container. Tables are created on startup (no migrations yet).

**Assumptions:** amounts are in major units (naira) as decimal strings; the ₦5,000,000 rule only applies to NGN (no FX); "more than 5 in 10 minutes" means the 6th transaction onward, counting all of that sender's transactions with the same partner; rules and blocklists are per partner; creating a sandbox key needs no auth; one `transaction.scored` webhook per transaction, sent when it is final; billing months are UTC.



## With more time

A score cache in Redis (the model is deterministic); Alembic migrations; the worker as a separate service; key rotation/revocation and encrypted webhook secrets at rest; replay endpoint and alerting for failed webhooks; FX-aware amount rules; metrics and tracing on the latency budget; load tests.




## How I used AI tools

I used Claude (Anthropic) as a pair programmer. It drafted most of the code, tests and this README from the brief and the mock model's behaviour; I built the repo file by file, ran it with Docker, tested it with pytest and Postman, and reviewed each part until I could explain it.

Where I didn't accept the first answer:
- **Model timeout fallback.** Defaulting to "approve" when the model is late keeps payments moving, but for a compliance product an unscored payment should not be approved automatically. I chose "review", configurable via `MODEL_FALLBACK_DECISION`.
- **Hiding the latency problem.** The mock model never answers in under 100 ms, so most responses are provisional. I chose to say that plainly and make the webhook the main result channel, rather than claim the model fits in 150 ms.
- **A concurrency bug the tests first missed.** Sending the same Idempotency-Key several times at once against Postgres crashed with a 500 (an expired ORM object read after rollback). The SQLite tests hadn't caught it. Fixed, and a concurrency test added.
- **Inconsistent rule config.** Default thresholds were stored as numbers but updated ones as strings. All params now go through the same validation.
- **README wording.** A draft said webhook secrets should be "hashed" at rest; that can't work, because we need the original secret to sign each webhook. Corrected to "encrypted".
- **Setup issues I debugged myself:** folder layout for `docker compose` (the mock model must sit in its own subfolder), a pytest config that wasn't picked up, and a test file that hadn't saved.