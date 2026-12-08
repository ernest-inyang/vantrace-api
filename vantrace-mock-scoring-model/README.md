# Mock scoring model (Vantrace take-home)

A deliberately unreliable stand-in for the fraud/AML scoring model your API must call.
Do not change this file; build your API around how it behaves.

## Run it

With Python 3.9+ (no dependencies):

    python mock_model.py

With Docker:

    docker build -t vantrace-mock-model .
    docker run -p 8001:8001 vantrace-mock-model

To include it in your own `docker compose up`, see `docker-compose.example.yml`.

## API

`POST /predict`

    {
      "amount": 250000,
      "currency": "NGN",
      "sender_account": "0123456789",
      "receiver_account": "9876543210"
    }

Success (200):

    {"risk_score": 0.4127, "decision": "approve", "model_version": "v1.3.0"}

`decision` is one of `approve`, `review`, `decline`.

Failure (500, about 10% of calls):

    {"error": "model_internal_error"}

`GET /health` returns `{"status": "ok", ...}`.

## How it behaves

- Most calls take 100–250 ms, some take 0.3–1.5 s, and about 1 in 10 take 2–4 s.
- About 10% of calls fail with HTTP 500.
- The same transaction details always get the same score when the call succeeds.

Optional environment variables for your own testing: `PORT`, `FAILURE_RATE`, `SLOW_RATE`, `SEED`.