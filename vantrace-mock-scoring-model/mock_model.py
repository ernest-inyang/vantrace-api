"""
Vantrace take-home: mock fraud/AML scoring model.

A deliberately unreliable stand-in for a real ML scoring service.
Standard library only: run it with `python mock_model.py` (Python 3.9+)
or with Docker (see README.md).

Endpoints
  GET  /health    -> 200 {"status": "ok"}
  POST /predict   -> 200 {"risk_score": float, "decision": str, "model_version": str}
                     or 500 {"error": "model_internal_error"} (about 10% of calls)

Behaviour you must design around
  * Latency varies: most calls take 100-250 ms, some take 0.3-1.5 s,
    and about 1 in 10 take 2-4 s.
  * About 10% of calls fail with HTTP 500.
  * The same input always gets the same score (when the call succeeds).

Environment variables (optional, for your own testing)
  PORT            default 8001
  FAILURE_RATE    default 0.10   (0 to 1)
  SLOW_RATE       default 0.10   share of calls that take 2-4 s
  SEED            if set, makes latency/failures reproducible
"""
import hashlib
import json
import os
import random
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8001"))
FAILURE_RATE = float(os.environ.get("FAILURE_RATE", "0.10"))
SLOW_RATE = float(os.environ.get("SLOW_RATE", "0.10"))
MODEL_VERSION = "v1.3.0"
rng = random.Random(os.environ.get("SEED"))

REQUIRED = ("amount", "currency", "sender_account", "receiver_account")


def latency_seconds() -> float:
    r = rng.random()
    if r < SLOW_RATE:
        return rng.uniform(2.0, 4.0)
    if r < SLOW_RATE + 0.20:
        return rng.uniform(0.3, 1.5)
    return rng.uniform(0.1, 0.25)


def score(payload: dict) -> float:
    key = "|".join(str(payload.get(k, "")) for k in REQUIRED)
    h = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    amount = float(payload.get("amount", 0) or 0)
    bump = 0.25 if amount >= 5_000_000 else (0.1 if amount >= 1_000_000 else 0.0)
    return round(min(1.0, h * 0.8 + bump), 4)


def decision(s: float) -> str:
    if s >= 0.85:
        return "decline"
    if s >= 0.6:
        return "review"
    return "approve"


class Handler(BaseHTTPRequestHandler):
    server_version = "VantraceMockModel/1.0"

    def _send(self, code: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"status": "ok", "model_version": MODEL_VERSION})
        self._send(404, {"error": "not_found"})

    def do_POST(self):
        if self.path != "/predict":
            return self._send(404, {"error": "not_found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._send(400, {"error": "invalid_json"})
        missing = [k for k in REQUIRED if k not in payload]
        if missing:
            return self._send(422, {"error": "missing_fields", "fields": missing})

        time.sleep(latency_seconds())
        if rng.random() < FAILURE_RATE:
            return self._send(500, {"error": "model_internal_error"})

        s = score(payload)
        self._send(200, {"risk_score": s, "decision": decision(s), "model_version": MODEL_VERSION})

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)


if __name__ == "__main__":
    print(f"Mock scoring model {MODEL_VERSION} listening on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
