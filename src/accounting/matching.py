"""A shared payment identity for bank notices and imports. All accounting times are UTC."""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, func, or_, select

from user.models import User
from .models import Accounting, OperationType


def card_suffix(card: Optional[str]) -> Optional[str]:
    value = (card or '').strip()[-4:]
    return value if len(value) == 4 and value.isascii() and value.isdigit() else None


def merchant_key(value: Optional[str]) -> str:
    return ' '.join((value or '').lower().split())


def same_amount(amount: Decimal, currency: Optional[str], base: Optional[str]):
    foreign = and_(Accounting.original_amount == amount, Accounting.original_currency == currency)
    if currency and base and currency != base:
        return foreign
    return or_(and_(Accounting.quantity == amount, Accounting.original_amount.is_(None)), foreign)


def payment_filter(user_id: int, amount: Decimal, created_at: datetime, merchant: Optional[str], *,
                   operation_type: Optional[OperationType] = None, card: Optional[str] = None,
                   currency: Optional[str] = None, base: Optional[str] = None):
    minute = created_at.replace(second=0, microsecond=0)
    name = func.lower(func.trim(func.regexp_replace(func.coalesce(Accounting.comment, ''), r'\s+', ' ', 'g')))
    parts = [Accounting.user_id == user_id, same_amount(amount, currency, base),
             Accounting.created_at >= minute, Accounting.created_at < minute + timedelta(minutes=1),
             name == merchant_key(merchant)]
    if operation_type is not None:
        parts.append(Accounting.operation_type == operation_type)
    suffix = card_suffix(card)
    if suffix:
        parts.append(or_(Accounting.card_last4.is_(None), Accounting.card_last4 == suffix))
    return and_(*parts)


async def lock_owner(session, user_id: int):
    """Serialize imports per user. Re-read candidates *after* locking, including on a double tap."""
    return (await session.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one_or_none()
