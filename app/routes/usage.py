"""Usage for billing: transactions scored per calendar month."""
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey, UsageRecord, utcnow
from app.schemas import UsageOut
from app.security import require_api_key

router = APIRouter(prefix="/v1/usage", tags=["Usage"])


@router.get("", response_model=UsageOut, summary="Transactions scored this month (UTC) for this API key")
async def current_usage(api_key: ApiKey = Depends(require_api_key), session: AsyncSession = Depends(get_session)):
    period = utcnow().strftime("%Y-%m")
    count = await session.scalar(select(func.count()).select_from(UsageRecord).where(
        UsageRecord.api_key_id == api_key.id, UsageRecord.period == period))
    return UsageOut(api_key_id=api_key.id, period=period, transactions_scored=count)