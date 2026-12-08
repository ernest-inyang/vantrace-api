"""Client for the (unreliable) scoring model."""
from dataclasses import dataclass

import httpx


@dataclass
class ModelScore:
    risk_score: float
    decision: str
    model_version: str


class ModelUnavailable(Exception):
    """The model failed, timed out or returned something we can't use."""


class ScoringClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self.http = http or httpx.AsyncClient(
            # Enough connections for many slow calls in flight at once.
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )

    async def predict(self, *, amount, currency: str, sender_account: str, receiver_account: str,
                      timeout: float) -> ModelScore:
        payload = {
            "amount": float(amount),
            "currency": currency,
            "sender_account": sender_account,
            "receiver_account": receiver_account,
        }
        try:
            resp = await self.http.post(f"{self.base_url}/predict", json=payload, timeout=timeout)
        except httpx.HTTPError as exc:  # includes timeouts and connection errors
            raise ModelUnavailable(f"{type(exc).__name__}") from exc

        if resp.status_code != 200:
            raise ModelUnavailable(f"HTTP {resp.status_code}")
        try:
            data = resp.json()
            score = ModelScore(float(data["risk_score"]), str(data["decision"]), str(data["model_version"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise ModelUnavailable("malformed response") from exc
        if score.decision not in ("approve", "review", "decline"):
            raise ModelUnavailable(f"unknown decision {score.decision!r}")
        return score

    async def aclose(self) -> None:
        await self.http.aclose()