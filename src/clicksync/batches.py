"""Review up to ten signed Click purchases at once. Revalidate the exact preview under lock."""
import secrets
from collections import defaultdict
from datetime import timedelta

from sqlalchemy import delete, or_, select

from accounting.matching import card_suffix, lock_owner, payment_filter
from accounting.models import Accounting, Categories, OperationType
from config import BASE_CURRENCY
from telegram.validation import checked_amount
from timeutils import utc_now
from . import queries, settings
from .core import fingerprint
from .models import (BalanceExplanation, BalanceInterval, SourceTransaction as Tx,
                     SourceTransactionAudit as Audit)

LIMIT = 10


def _eligible(user_id, currency):
    return select(Tx).where(
        queries._pending(user_id), Tx.status == 'completed', Tx.direction == 'out', Tx.currency == currency,
        Tx.ambiguous.is_(False), Tx.own_transfer.is_(False), Tx.occurred_at.isnot(None),
        Tx.description.isnot(None), Tx.account.isnot(None), or_(Tx.fee.is_(None), Tx.fee == 0, Tx.fee_included.is_(True)))


def _groupable(tx):
    return bool(card_suffix(tx.account) and tx.description.strip() and checked_amount(tx.amount) == tx.amount)


async def groups(user_id, currency):
    """Group only the same exact merchant, masked card, currency and direction."""
    if not currency or not settings.TIMEZONE:
        return []
    statement = _eligible(user_id, currency).order_by(Tx.occurred_at, Tx.id)
    async with queries._session() as session:
        grouped = defaultdict(list)
        for tx in (await session.scalars(statement)).all():
            if _groupable(tx):
                grouped[tx.description, tx.account].append(tx)
        return sorted((v for v in grouped.values() if len(v) > 1), key=len, reverse=True)


async def _preview(session, user_id, currency, anchor, *, lock=False):
    ref = await session.scalar(_eligible(user_id, currency).where(Tx.id == anchor))
    if not ref or not currency or not settings.TIMEZONE:
        return []
    statement = (_eligible(user_id, currency).where(Tx.account == ref.account, Tx.description == ref.description)
                 .order_by(Tx.occurred_at, Tx.id).limit(LIMIT))
    if lock:
        statement = statement.with_for_update()
    payments = list((await session.scalars(statement)).all())
    if len(payments) < 2 or not all(_groupable(p) for p in payments):
        return []
    # Conservative exclusions. A possible receipt or explanation needs a one-by-one decision.
    matches = [payment_filter(user_id, tx.amount, settings.to_utc(tx.occurred_at), tx.description,
                              operation_type=OperationType.expenditure, card=tx.account, currency=currency, base=currency)
               for tx in payments]
    if await session.scalar(select(Accounting.id).where(or_(*matches)).limit(1)):
        return []
    margin = timedelta(minutes=settings.BALANCE_BOUNDARY_MINUTES)
    at = [settings.to_utc(tx.occurred_at) for tx in payments]
    windows = (select(BalanceInterval.start_at, BalanceInterval.end_at)
               .join(BalanceExplanation, BalanceInterval.id == BalanceExplanation.interval_id)
               .where(BalanceInterval.user_id == user_id, BalanceInterval.currency == currency,
                      BalanceInterval.last4 == card_suffix(ref.account), BalanceExplanation.direction == 'out',
                      BalanceInterval.end_at >= min(at) - margin, BalanceInterval.start_at <= max(at) + margin))
    if any(start - margin < instant <= end + margin for start, end in await session.execute(windows) for instant in at):
        return []
    return payments


async def preview(user_id, currency, anchor):
    async with queries._session() as session:
        return await _preview(session, user_id, currency, anchor)


def signature(rows, category_id):
    return fingerprint(category_id, [(r.id, r.amount, r.description, r.account, r.currency, r.occurred_at, r.updated_at)
                                     for r in rows])[:16]


async def confirm(user_id, currency, anchor, category_id, digest):
    """Insert all operations and their audit entries in a single PostgreSQL transaction."""
    async with queries._session() as session, session.begin():
        user = await lock_owner(session, user_id)
        if not user or not currency or currency != (user.currency or BASE_CURRENCY):
            return None
        category = await session.scalar(select(Categories).where(
            Categories.user_id == user_id, Categories.id == category_id, Categories.is_active.is_(True)).with_for_update())
        if category is None or category.kind not in (None, 'expense'):
            return None
        rows = await _preview(session, user_id, currency, anchor, lock=True)
        if not rows or signature(rows, category_id) != digest:
            return None
        ids = [queries.delivery_id(user_id, row.id) for row in rows]
        if await session.scalar(select(Accounting.id).where(Accounting.id.in_(ids))):
            return None
        token = secrets.token_hex(7)
        now = utc_now()
        await session.execute(Accounting.__table__.insert(), [
            dict(id=operation_id, user_id=user_id, category_id=category_id, quantity=tx.amount, comment=tx.description,
                 created_at=settings.to_utc(tx.occurred_at), operation_type=OperationType.expenditure,
                 card_last4=card_suffix(tx.account)) for tx, operation_id in zip(rows, ids)])
        for tx, operation_id in zip(rows, ids):
            tx.delivery, tx.accounting_id, tx.updated_at = 'delivered', operation_id, now
            session.add(Audit(transaction_id=tx.id, field='delivery', old_value='new', new_value='delivered',
                              reason=f'batch:{category_id}:{token}', changed_at=now))
        return len(rows), sum(tx.amount for tx in rows), token


async def undo(user_id, category_id, token):
    """Do not remove even a single operation if a row was edited, deleted or reclassified."""
    if len(token) != 14 or not settings.TIMEZONE:
        return False
    async with queries._session() as session, session.begin():
        if not await lock_owner(session, user_id):
            return False
        changes = (await session.execute(select(Audit.transaction_id, Audit.changed_at)
                   .join(Tx, Audit.transaction_id == Tx.id)
                   .where(Tx.user_id == user_id, Tx.source == queries.SOURCE, Audit.reason == f'batch:{category_id}:{token}'))).all()
        stamps = dict(changes)
        if not 2 <= len(stamps) <= LIMIT:
            return False
        pairs = (await session.execute(
            select(Tx, Accounting).join(Accounting, Accounting.id == Tx.accounting_id).where(
                Tx.id.in_(list(stamps)), Tx.user_id == user_id, Accounting.user_id == user_id)
            .order_by(Tx.id).with_for_update())).all()
        if len(pairs) != len(stamps):
            return False
        for tx, op in pairs:
            if (tx.updated_at != stamps[tx.id] or tx.delivery != 'delivered' or tx.missing_at or
                    op.id != queries.delivery_id(user_id, tx.id) or op.category_id != category_id or
                    op.quantity != tx.amount or op.comment != tx.description or op.original_amount is not None or
                    op.card_last4 != card_suffix(tx.account) or op.original_currency or op.rate is not None or
                    op.created_at != settings.to_utc(tx.occurred_at) or op.operation_type != OperationType.expenditure):
                return False
        ids = [op.id for _, op in pairs]
        if await session.scalar(select(Tx.id).where(Tx.accounting_id.in_(ids), Tx.id.notin_(list(stamps))).limit(1)):
            return False
        for tx, _op in pairs:
            tx.delivery, tx.accounting_id, tx.updated_at = 'new', None, utc_now()
            await session.execute(queries._audit(tx.id, 'delivery', 'delivered', 'new', 'batch_undo'))
        await session.flush()
        await session.execute(delete(Accounting).where(Accounting.user_id == user_id, Accounting.id.in_(ids)))
    return True
