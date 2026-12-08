"""The partner's receiver blocklist, used by the receiver_blocklist rule."""
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey, BlocklistEntry
from app.schemas import BlocklistCreate, BlocklistOut
from app.security import require_api_key

router = APIRouter(prefix="/v1/blocklist", tags=["Blocklist"])


def _out(entry: BlocklistEntry) -> BlocklistOut:
    return BlocklistOut(account=entry.account, reason=entry.reason, created_at=entry.created_at)


async def _get(session: AsyncSession, api_key_id: str, account: str) -> BlocklistEntry | None:
    return await session.scalar(select(BlocklistEntry).where(
        BlocklistEntry.api_key_id == api_key_id, BlocklistEntry.account == account))


@router.get("", response_model=list[BlocklistOut], summary="List blocked receiver accounts")
async def list_blocklist(api_key: ApiKey = Depends(require_api_key), session: AsyncSession = Depends(get_session)):
    entries = (await session.scalars(
        select(BlocklistEntry).where(BlocklistEntry.api_key_id == api_key.id).order_by(BlocklistEntry.id))).all()
    return [_out(e) for e in entries]


@router.post("", response_model=BlocklistOut, status_code=status.HTTP_201_CREATED,
             summary="Block a receiver account (idempotent)")
async def add_to_blocklist(body: BlocklistCreate, response: Response, api_key: ApiKey = Depends(require_api_key),
                           session: AsyncSession = Depends(get_session)):
    entry = await _get(session, api_key.id, body.account)
    if entry:
        response.status_code = status.HTTP_200_OK
        return _out(entry)
    entry = BlocklistEntry(api_key_id=api_key.id, account=body.account, reason=body.reason)
    session.add(entry)
    await session.commit()
    return _out(entry)


@router.delete("/{account}", status_code=status.HTTP_204_NO_CONTENT, summary="Unblock a receiver account")
async def remove_from_blocklist(account: str, api_key: ApiKey = Depends(require_api_key),
                                session: AsyncSession = Depends(get_session)):
    entry = await _get(session, api_key.id, account)
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account is not on the blocklist")
    await session.delete(entry)
    await session.commit()