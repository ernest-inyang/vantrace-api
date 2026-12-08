"""Database tables.

All timestamps are naive UTC (see utcnow) so they behave the same on Postgres and SQLite.
"""
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("key"))
    partner_name: Mapped[str] = mapped_column(String(200))
    plan: Mapped[str] = mapped_column(String(20))  # starter | growth
    key_prefix: Mapped[str] = mapped_column(String(20))  # shown to humans, e.g. "vt_test_ab12"
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)  # sha256 of the full key
    webhook_url: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    webhook_secret: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Rule(Base):
    """One rule configuration per partner. Changed at runtime through /v1/rules."""

    __tablename__ = "rules"
    __table_args__ = (UniqueConstraint("api_key_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"), index=True)
    name: Mapped[str] = mapped_column(String(50))  # also the rule type
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    action: Mapped[str] = mapped_column(String(20))  # review | decline
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class BlocklistEntry(Base):
    __tablename__ = "blocklist_entries"
    __table_args__ = (UniqueConstraint("api_key_id", "account"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"), index=True)
    account: Mapped[str] = mapped_column(String(34))
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        # One transaction per (partner, Idempotency-Key). The database enforces it,
        # so two identical requests arriving at the same time cannot both be scored.
        UniqueConstraint("api_key_id", "idempotency_key"),
        # Used by the velocity rule: "transactions from this sender in the last N minutes".
        Index("ix_txn_sender_window", "api_key_id", "sender_account", "created_at"),
        # Used by the background worker to find transactions still waiting for the model.
        Index("ix_txn_model_pending", "model_status", "next_model_attempt_at"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("txn"))
    api_key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"))
    idempotency_key: Mapped[str] = mapped_column(String(255))
    request_hash: Mapped[str] = mapped_column(String(64))

    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    sender_account: Mapped[str] = mapped_column(String(34))
    receiver_account: Mapped[str] = mapped_column(String(34))

    # provisional: we answered before the model did; final: nothing will change any more.
    status: Mapped[str] = mapped_column(String(20))
    decision: Mapped[str] = mapped_column(String(20))
    rules_decision: Mapped[str] = mapped_column(String(20))
    # Snapshot of every rule that fired, with the parameters in force at the time.
    rules_fired: Mapped[list] = mapped_column(JSON, default=list)

    # ok | pending | unavailable
    model_status: Mapped[str] = mapped_column(String(20))
    risk_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    model_decision: Mapped[str | None] = mapped_column(String(20), nullable=True)
    model_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model_attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_model_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UsageRecord(Base):
    """Billing ledger: one row per transaction scored. Never updated, never deleted."""

    __tablename__ = "usage_records"
    __table_args__ = (Index("ix_usage_key_period", "api_key_id", "period"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    api_key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"))
    transaction_id: Mapped[str] = mapped_column(ForeignKey("transactions.id"), unique=True)
    period: Mapped[str] = mapped_column(String(7))  # "YYYY-MM", UTC
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WebhookDelivery(Base):
    """Outbox for webhooks. Written in the same DB transaction as the event it reports."""

    __tablename__ = "webhook_deliveries"
    __table_args__ = (Index("ix_webhook_due", "status", "next_attempt_at"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=lambda: new_id("evt"))
    api_key_id: Mapped[str] = mapped_column(ForeignKey("api_keys.id"), index=True)
    transaction_id: Mapped[str] = mapped_column(ForeignKey("transactions.id"))
    event_type: Mapped[str] = mapped_column(String(50))
    body: Mapped[str] = mapped_column(Text)  # exact JSON bytes we sign and send
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | delivered | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)