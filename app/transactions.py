"""Scoring a transaction: rules + model, within a fixed latency budget.

What happens when the model can't answer in time
------------------------------------------------
* We start the model call first, run the rules while it is in flight, and wait for the
  model only until `model_sync_timeout_ms` after the request started.
* If it answers in time: decision = strictest of (rules, model), status "final".
* If not (slow or failed): we respond with status "provisional" and
  decision = strictest of (rules, fallback), where the fallback is "review" by default.
  The model call keeps running in the background (and is retried with backoff if it fails).
  When it lands, the transaction becomes "final" and a webhook carries the final decision.
* If the model still fails after `model_max_attempts`, the transaction is finalised with
  model status "unavailable" and the provisional decision, and the webhook says so.
"""
import asyncio
import hashlib
import json
import logging
import time
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import webhooks
from app.config import Settings
from app.models import ApiKey, Transaction, UsageRecord, utcnow
from app.rules import evaluate_rules, most_severe
from app.schemas import ModelResult, TransactionCreate, TransactionOut
from app.scoring import ModelScore, ModelUnavailable, ScoringClient

log = logging.getLogger(__name__)


def request_hash(body: TransactionCreate) -> str:
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def to_out(txn: Transaction) -> TransactionOut:
    return TransactionOut(
        id=txn.id,
        status=txn.status,
        decision=txn.decision,
        risk_score=txn.risk_score,
        rules_decision=txn.rules_decision,
        rules_fired=txn.rules_fired,
        model=ModelResult(status=txn.model_status, risk_score=txn.risk_score, decision=txn.model_decision,
                          version=txn.model_version, attempts=txn.model_attempts),
        amount=txn.amount,
        currency=txn.currency,
        sender_account=txn.sender_account,
        receiver_account=txn.receiver_account,
        created_at=txn.created_at,
        finalized_at=txn.finalized_at,
    )


def model_retry_delay(attempts: int) -> timedelta:
    """1s, 2s, 4s, 8s ... between background model attempts."""
    return timedelta(seconds=2 ** (attempts - 1))


def _finalize(session: AsyncSession, txn: Transaction, api_key: ApiKey) -> None:
    txn.status = "final"
    txn.finalized_at = utcnow()
    txn.next_model_attempt_at = None
    webhooks.enqueue(session, api_key, txn.id, to_out(txn).model_dump(mode="json"))


def apply_model_success(session: AsyncSession, txn: Transaction, api_key: ApiKey, score: ModelScore) -> None:
    txn.model_status = "ok"
    txn.risk_score = score.risk_score
    txn.model_decision = score.decision
    txn.model_version = score.model_version
    txn.decision = most_severe(txn.rules_decision, score.decision)
    _finalize(session, txn, api_key)


def apply_model_failure(session: AsyncSession, txn: Transaction, api_key: ApiKey, settings: Settings) -> None:
    if txn.model_attempts >= settings.model_max_attempts:
        txn.model_status = "unavailable"
        _finalize(session, txn, api_key)  # keeps the fallback decision
    else:
        txn.next_model_attempt_at = utcnow() + model_retry_delay(txn.model_attempts)


class TransactionService:
    def __init__(self, settings: Settings, session_factory: async_sessionmaker, scoring: ScoringClient):
        self.settings = settings
        self.session_factory = session_factory
        self.scoring = scoring
        self._background: set[asyncio.Task] = set()  # keep references so tasks aren't garbage-collected

    def _start_model_call(self, txn) -> asyncio.Task:
        return asyncio.create_task(self.scoring.predict(
            amount=txn.amount, currency=txn.currency, sender_account=txn.sender_account,
            receiver_account=txn.receiver_account, timeout=self.settings.model_background_timeout_s,
        ))

    async def create(self, session: AsyncSession, api_key: ApiKey, body: TransactionCreate,
                     idempotency_key: str, started: float) -> Transaction:
        """Score a new transaction. `started` is time.monotonic() at the start of the request.

        The caller has already checked that the idempotency key is unused. If a concurrent request
        with the same key commits first, this raises sqlalchemy.exc.IntegrityError.
        """
        # 1. Start the model call straight away so it runs while we evaluate the rules.
        model_task = self._start_model_call(body)
        try:
            rules_fired = await evaluate_rules(session, api_key.id, body)
            rules_decision = most_severe(*(hit["action"] for hit in rules_fired))

            # 2. Wait for the model, but only for what is left of the latency budget.
            remaining = self.settings.model_sync_timeout_ms / 1000 - (time.monotonic() - started)
            done, _ = await asyncio.wait({model_task}, timeout=max(remaining, 0))

            # 3. Store the transaction, its usage record and (if final) its webhook in one commit.
            txn = Transaction(
                api_key_id=api_key.id,
                idempotency_key=idempotency_key,
                request_hash=request_hash(body),
                amount=body.amount,
                currency=body.currency,
                sender_account=body.sender_account,
                receiver_account=body.receiver_account,
                rules_fired=rules_fired,
                rules_decision=rules_decision,
                decision=most_severe(rules_decision, self.settings.model_fallback_decision),
                status="provisional",
                model_status="pending",
                model_attempts=1,
                created_at=utcnow(),
            )
            session.add(txn)
            await session.flush()  # assigns txn.id; raises IntegrityError on a duplicate Idempotency-Key
            session.add(UsageRecord(api_key_id=api_key.id, transaction_id=txn.id,
                                    period=txn.created_at.strftime("%Y-%m")))

            continue_in_background = False
            if done:
                try:
                    apply_model_success(session, txn, api_key, model_task.result())
                except ModelUnavailable as exc:
                    log.info("model failed for %s within budget: %s", txn.id, exc)
                    apply_model_failure(session, txn, api_key, self.settings)
            else:
                # Lease: the retry worker leaves this transaction alone while our own call is in flight.
                txn.next_model_attempt_at = utcnow() + timedelta(seconds=self.settings.model_background_timeout_s + 5)
                continue_in_background = True

            await session.commit()
        except BaseException:
            model_task.cancel()
            raise

        if continue_in_background:
            # Only after the commit, so the background task can find the row.
            self._spawn(self._finish_in_background(txn.id, model_task))
        return txn

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _finish_in_background(self, txn_id: str, model_task: asyncio.Task) -> None:
        try:
            score, error = await model_task, None
        except ModelUnavailable as exc:
            score, error = None, exc
        await self._record_model_outcome(txn_id, score, error)

    async def _record_model_outcome(self, txn_id: str, score: ModelScore | None, error: Exception | None) -> None:
        async with self.session_factory() as session:
            txn = await session.get(Transaction, txn_id, with_for_update=True)
            if txn is None or txn.model_status != "pending":
                return
            api_key = await session.get(ApiKey, txn.api_key_id)
            if score is not None:
                apply_model_success(session, txn, api_key, score)
            else:
                log.info("model failed for %s (attempt %s): %s", txn_id, txn.model_attempts, error)
                apply_model_failure(session, txn, api_key, self.settings)
            await session.commit()

    async def retry_pending_models(self, batch_size: int = 50) -> int:
        """Worker step: retry model calls that failed earlier (or were lost in a restart)."""
        async with self.session_factory() as session:
            txns = (await session.scalars(
                select(Transaction)
                .where(Transaction.model_status == "pending", Transaction.next_model_attempt_at <= utcnow())
                .order_by(Transaction.next_model_attempt_at)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )).all()
            for txn in txns:
                txn.model_attempts += 1
                txn.next_model_attempt_at = utcnow() + timedelta(seconds=self.settings.model_background_timeout_s + 5)
            await session.commit()

        async def one(txn: Transaction) -> None:
            try:
                score = await self._start_model_call(txn)
                await self._record_model_outcome(txn.id, score, None)
            except ModelUnavailable as exc:
                await self._record_model_outcome(txn.id, None, exc)

        await asyncio.gather(*(one(t) for t in txns))
        return len(txns)

    async def shutdown(self) -> None:
        for task in list(self._background):
            task.cancel()  # rows stay "pending"; the retry worker picks them up after the lease