"""Rules engine.

Rules live in the database, one row per partner per rule, so they can be switched off or
re-tuned at runtime through PATCH /v1/rules/{name} without a code change or a restart.
Adding a new *kind* of rule is a code change: write an evaluator and register it below.
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BlocklistEntry, Rule, Transaction, utcnow
from app.schemas import (
    AmountThresholdParams,
    ReceiverBlocklistParams,
    SenderVelocityParams,
    TransactionCreate,
)

SEVERITY = {"approve": 0, "review": 1, "decline": 2}


def most_severe(*decisions: str) -> str:
    """Combine decisions: the strictest one wins (decline > review > approve)."""
    return max(decisions, key=SEVERITY.__getitem__, default="approve")


@dataclass
class RuleContext:
    session: AsyncSession
    api_key_id: str
    txn: TransactionCreate


# An evaluator returns a human-readable reason if the rule fires, otherwise None.
Evaluator = Callable[[RuleContext, dict], Awaitable[str | None]]


async def amount_threshold(ctx: RuleContext, params: dict) -> str | None:
    # Only compare amounts in the rule's currency: we have no FX rates (assumption in README).
    if ctx.txn.currency != params["currency"]:
        return None
    threshold = Decimal(str(params["threshold"]))
    if ctx.txn.amount > threshold:
        return f"amount {ctx.txn.amount} {ctx.txn.currency} is above {threshold} {params['currency']}"
    return None


async def sender_velocity(ctx: RuleContext, params: dict) -> str | None:
    # The current transaction is not stored yet, so "more than N including this one"
    # means "N or more already in the window".
    since = utcnow() - timedelta(minutes=params["window_minutes"])
    count = await ctx.session.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.api_key_id == ctx.api_key_id,
            Transaction.sender_account == ctx.txn.sender_account,
            Transaction.created_at >= since,
        )
    )
    if count >= params["max_transactions"]:
        return (
            f"sender made {count + 1} transactions in {params['window_minutes']} minutes "
            f"(limit {params['max_transactions']})"
        )
    return None


async def receiver_blocklist(ctx: RuleContext, params: dict) -> str | None:
    hit = await ctx.session.scalar(
        select(BlocklistEntry.id).where(
            BlocklistEntry.api_key_id == ctx.api_key_id,
            BlocklistEntry.account == ctx.txn.receiver_account,
        )
    )
    if hit is not None:
        return f"receiver account {ctx.txn.receiver_account} is on the blocklist"
    return None


@dataclass(frozen=True)
class RuleType:
    evaluator: Evaluator
    params_schema: type[BaseModel]
    default_action: str
    default_params: dict


RULE_TYPES: dict[str, RuleType] = {
    "amount_threshold": RuleType(
        amount_threshold, AmountThresholdParams, "review", {"threshold": 5_000_000, "currency": "NGN"}
    ),
    "sender_velocity": RuleType(
        sender_velocity, SenderVelocityParams, "review", {"max_transactions": 5, "window_minutes": 10}
    ),
    "receiver_blocklist": RuleType(receiver_blocklist, ReceiverBlocklistParams, "decline", {}),
}


def default_rules(api_key_id: str) -> list[Rule]:
    """The three starting rules, created for every new API key."""
    return [
        Rule(api_key_id=api_key_id, name=name, enabled=True, action=t.default_action,
             params=validate_params(name, t.default_params))
        for name, t in RULE_TYPES.items()
    ]


def validate_params(rule_name: str, params: dict) -> dict:
    """Raises pydantic.ValidationError if params don't fit the rule type. Returns JSON-safe params."""
    model = RULE_TYPES[rule_name].params_schema.model_validate(params)
    return model.model_dump(mode="json")


async def evaluate_rules(session: AsyncSession, api_key_id: str, txn: TransactionCreate) -> list[dict]:
    """Run every enabled rule and return the ones that fired, with the params used."""
    rules = (
        await session.scalars(select(Rule).where(Rule.api_key_id == api_key_id, Rule.enabled.is_(True)).order_by(Rule.id))
    ).all()
    ctx = RuleContext(session, api_key_id, txn)
    fired = []
    for rule in rules:
        rule_type = RULE_TYPES.get(rule.name)
        if rule_type is None:
            continue
        reason = await rule_type.evaluator(ctx, rule.params)
        if reason:
            fired.append({"rule": rule.name, "action": rule.action, "reason": reason, "params": rule.params})
    return fired