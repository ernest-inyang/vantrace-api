"""Scoring transactions."""
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey, Transaction
from app.schemas import ErrorOut, TransactionCreate, TransactionOut
from app.security import require_api_key
from app.transactions import request_hash, to_out

router = APIRouter(prefix="/v1/transactions", tags=["Transactions"])


async def _find(session: AsyncSession, api_key_id: str, idempotency_key: str) -> Transaction | None:
    return await session.scalar(select(Transaction).where(
        Transaction.api_key_id == api_key_id, Transaction.idempotency_key == idempotency_key))


def _replay(existing: Transaction, body: TransactionCreate, response: Response) -> TransactionOut:
    if existing.request_hash != request_hash(body):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "This Idempotency-Key was already used with a different request body")
    response.status_code = status.HTTP_200_OK
    response.headers["Idempotent-Replayed"] = "true"
    return to_out(existing)  # the current state, which may have become final since the first call


@router.post(
    "",
    response_model=TransactionOut,
    status_code=status.HTTP_201_CREATED,
    summary="Score a transaction",
    description=(
        "Runs the partner's rules and the scoring model and answers within ~150 ms. "
        "If the model has not answered in time, the response is `provisional`; the final result is "
        "sent by webhook and is available on GET /v1/transactions/{id}. "
        "Repeating a request with the same Idempotency-Key returns the original transaction (200)."
    ),
    responses={200: {"model": TransactionOut, "description": "Idempotent replay"},
               422: {"model": ErrorOut}, 429: {"model": ErrorOut}},
)
async def create_transaction(
    body: TransactionCreate,
    request: Request,
    response: Response,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    api_key: ApiKey = Depends(require_api_key),
    session: AsyncSession = Depends(get_session),
):
    started = request.state.started  # set by middleware in app.main, before auth and body parsing
    api_key_id = api_key.id  # read now: after a rollback the ORM object is expired

    existing = await _find(session, api_key_id, idempotency_key)
    if existing:
        return _replay(existing, body, response)

    service = request.app.state.transaction_service
    try:
        txn = await service.create(session, api_key, body, idempotency_key, started)
    except IntegrityError:
        # A concurrent request with the same Idempotency-Key committed first: return its result.
        await session.rollback()
        existing = await _find(session, api_key_id, idempotency_key)
        if existing is None:
            raise
        return _replay(existing, body, response)

    response.headers["X-Processing-Time-Ms"] = f"{(time.monotonic() - started) * 1000:.0f}"
    return to_out(txn)


@router.get("/{transaction_id}", response_model=TransactionOut, summary="Get a transaction and why it was decided")
async def get_transaction(transaction_id: str, api_key: ApiKey = Depends(require_api_key),
                          session: AsyncSession = Depends(get_session)):
    txn = await session.get(Transaction, transaction_id)
    if txn is None or txn.api_key_id != api_key.id:  # never reveal other partners' transactions
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Transaction not found")
    return to_out(txn)