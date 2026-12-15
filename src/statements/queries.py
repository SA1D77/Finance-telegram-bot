"""Lookups for statement import, scoped to the user."""
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import desc, func, or_, select

from sqlalchemy.dialects.postgresql import insert

from accounting.matching import lock_owner, payment_filter
from accounting.models import Accounting, Categories, OperationType
from middleware import service
from middleware.service import _execute_scalar


def _matches(user_id, amount, created_at, merchant, **identity):
    return select(func.count(Accounting.id)).where(payment_filter(user_id, amount, created_at, merchant, **identity))


async def already_imported(user_id: int, amount: Decimal, created_at: datetime, merchant: Optional[str],
                           *, occurrence: int = 1, **identity) -> bool:
    count = await _execute_scalar(_matches(user_id, amount, created_at, merchant, **identity))
    return count >= occurrence


async def save_payment(*, user_id: int, category_id: int, quantity: Decimal, operation_type: OperationType,
                       created_at: datetime, comment, original_amount, original_currency, rate,
                       card_last4, occurrence: int, base, operation_id) -> bool:
    """Recheck after the prompt. The same row of the same batch can only be inserted once."""
    async with service.async_sessioin_maker() as session, session.begin():
        owner = await lock_owner(session, user_id)
        if not owner or (owner.currency and owner.currency != base):
            return False
        category = (await session.execute(select(Categories).where(
            Categories.id == category_id, Categories.user_id == user_id, Categories.is_active.is_(True)))).scalar()
        kind = 'income' if operation_type == OperationType.income else 'expense'
        if category is None or category.kind not in (None, kind):
            return False
        query = _matches(user_id, original_amount or quantity, created_at, comment, operation_type=operation_type,
                         card=card_last4, currency=original_currency or base, base=base)
        if (await session.execute(query)).scalar_one() >= occurrence:
            return False
        statement = insert(Accounting).values(
            id=operation_id, user_id=user_id, category_id=category_id, quantity=quantity, operation_type=operation_type,
            comment=comment, created_at=created_at, original_amount=original_amount, original_currency=original_currency,
            rate=rate, card_last4=card_last4).on_conflict_do_nothing(index_elements=['id']).returning(Accounting.id)
        return (await session.execute(statement)).scalar() is not None


async def category_for_merchant(user_id: int, merchant: Optional[str], kind: str) -> Optional[int]:
    """The category the user last chose for this merchant, if it is still active and fits incomes/expenses."""
    if not merchant:
        return None
    statement = (select(Categories.id)
                 .join(Accounting, Accounting.category_id == Categories.id)
                 .where(Accounting.user_id == user_id,
                        func.lower(Accounting.comment) == merchant.lower(),
                        Categories.is_active.is_(True),
                        or_(Categories.kind == kind, Categories.kind.is_(None)))
                 .order_by(desc(Accounting.created_at))
                 .limit(1))
    return await _execute_scalar(statement)
