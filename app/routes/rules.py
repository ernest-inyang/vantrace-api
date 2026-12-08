"""Viewing and changing the partner's rules at runtime."""
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.models import ApiKey, Rule
from app.rules import validate_params
from app.schemas import RuleOut, RuleUpdate
from app.security import require_api_key

router = APIRouter(prefix="/v1/rules", tags=["Rules"])


def _out(rule: Rule) -> RuleOut:
    return RuleOut(name=rule.name, enabled=rule.enabled, action=rule.action, params=rule.params,
                   updated_at=rule.updated_at)


@router.get("", response_model=list[RuleOut], summary="List rules")
async def list_rules(api_key: ApiKey = Depends(require_api_key), session: AsyncSession = Depends(get_session)):
    rules = (await session.scalars(select(Rule).where(Rule.api_key_id == api_key.id).order_by(Rule.id))).all()
    return [_out(r) for r in rules]


@router.patch("/{name}", response_model=RuleOut, summary="Switch a rule on/off, change its action or params")
async def update_rule(name: str, body: RuleUpdate, api_key: ApiKey = Depends(require_api_key),
                      session: AsyncSession = Depends(get_session)):
    rule = await session.scalar(select(Rule).where(Rule.api_key_id == api_key.id, Rule.name == name))
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown rule {name!r}")

    if body.params is not None:
        try:
            # Assign a new dict (not mutate in place) so SQLAlchemy sees the JSON change.
            rule.params = validate_params(rule.name, {**rule.params, **body.params})
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
    if body.enabled is not None:
        rule.enabled = body.enabled
    if body.action is not None:
        rule.action = body.action
    await session.commit()
    await session.refresh(rule)
    return _out(rule)