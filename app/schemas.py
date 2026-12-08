"""Request and response bodies (these also drive the OpenAPI spec)."""
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl

Plan = Literal["starter", "growth"]
Decision = Literal["approve", "review", "decline"]
RuleAction = Literal["review", "decline"]

ACCOUNT_PATTERN = r"^[A-Za-z0-9]{6,34}$"


# ---------- API keys ----------
class ApiKeyCreate(BaseModel):
    partner_name: str = Field(min_length=1, max_length=200, examples=["Acme Pay"])
    plan: Plan = "starter"
    webhook_url: HttpUrl | None = Field(default=None, examples=["http://webhook-receiver:9000/webhooks"])


class ApiKeyCreated(BaseModel):
    id: str
    partner_name: str
    plan: Plan
    rate_limit_per_minute: int
    api_key: str = Field(description="Shown once. Send it in the X-API-Key header.")
    webhook_url: str | None
    webhook_secret: str = Field(description="Shown once. Used to verify webhook signatures.")


class WebhookEndpointUpdate(BaseModel):
    url: HttpUrl | None = Field(description="Set to null to stop webhooks.")


class WebhookEndpointOut(BaseModel):
    url: str | None


# ---------- Transactions ----------
class TransactionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2, examples=["250000.00"])
    currency: str = Field(pattern=r"^[A-Z]{3}$", examples=["NGN"])
    sender_account: str = Field(pattern=ACCOUNT_PATTERN, examples=["0123456789"])
    receiver_account: str = Field(pattern=ACCOUNT_PATTERN, examples=["9876543210"])


class RuleHit(BaseModel):
    rule: str
    action: RuleAction
    reason: str
    params: dict


class ModelResult(BaseModel):
    status: Literal["ok", "pending", "unavailable"]
    risk_score: float | None
    decision: Decision | None
    version: str | None
    attempts: int


class TransactionOut(BaseModel):
    id: str
    status: Literal["provisional", "final"] = Field(
        description="provisional: the model had not answered within the latency budget; "
        "the final result follows by webhook and on GET /v1/transactions/{id}."
    )
    decision: Decision
    risk_score: float | None
    rules_decision: Decision
    rules_fired: list[RuleHit]
    model: ModelResult
    amount: Decimal
    currency: str
    sender_account: str
    receiver_account: str
    created_at: datetime
    finalized_at: datetime | None


# ---------- Rules ----------
class RuleOut(BaseModel):
    name: str
    enabled: bool
    action: RuleAction
    params: dict
    updated_at: datetime


class RuleUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    action: RuleAction | None = None
    params: dict | None = Field(
        default=None,
        description="Merged into the current params and validated for the rule's type.",
        examples=[{"threshold": 10000000}],
    )


# Allowed params for each rule, validated on update.
class AmountThresholdParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    threshold: Decimal = Field(gt=0)
    currency: str = Field(pattern=r"^[A-Z]{3}$")


class SenderVelocityParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_transactions: int = Field(ge=1, le=10_000)
    window_minutes: int = Field(ge=1, le=24 * 60)


class ReceiverBlocklistParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------- Blocklist ----------
class BlocklistCreate(BaseModel):
    account: str = Field(pattern=ACCOUNT_PATTERN, examples=["1111111111"])
    reason: str | None = Field(default=None, max_length=500)


class BlocklistOut(BaseModel):
    account: str
    reason: str | None
    created_at: datetime


# ---------- Usage ----------
class UsageOut(BaseModel):
    api_key_id: str
    period: str = Field(description="Calendar month in UTC, YYYY-MM.")
    transactions_scored: int


class ErrorOut(BaseModel):
    detail: str