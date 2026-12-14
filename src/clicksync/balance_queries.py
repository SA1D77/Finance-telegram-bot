"""Database side of the card balance checks: snapshots, intervals, their recalculation, the owner's
explanations and their matching to source payments. Every query is scoped to the user; every write that has
to stay consistent is one transaction, and the idempotent ones are protected by unique constraints.
"""
import json
from bisect import bisect_left, bisect_right
from collections import defaultdict
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from accounting.matching import lock_owner
from accounting.models import Accounting, OperationType
from config import BASE_CURRENCY
from middleware import service
from user.models import User
from timeutils import utc_now
from . import settings
from .balance import BalanceReply
from .balance_recon import (ZERO, IntervalFacts, Movement, Snap, card_problem, explanation_effect, match_candidates,
                            pair_snapshots, reconcile)
from .models import (BalanceExplanation, BalanceInterval, BalanceIntervalAudit, BalanceObservation, BalanceSnapshot,
                     CardOpening, ExplanationMatch, SourceTransaction, SyncPeriod, SyncState)
from .core import fingerprint
from .queries import SOURCE, _audit, _session, _set_state

_EXPLANATION_NAMESPACE = uuid.UUID('2b7d4e9a-61c3-4f85-9e0a-7c3d5b1f8e24')
ACTIVE = ('unexplained', 'uncertain', 'waiting')


def explanation_operation_id(user_id: int, token: str) -> uuid.UUID:
    """Id of the accounting operation created from one confirmed explanation: the same for a repeated click."""
    return uuid.uuid5(_EXPLANATION_NAMESPACE, f'{SOURCE}:{user_id}:{token}')


def _json(value: Dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _interval_audit(interval_id: int, event: str, status: Optional[str] = None, remaining: Optional[Decimal] = None,
                    **details):
    return insert(BalanceIntervalAudit).values(interval_id=interval_id, at=utc_now(), event=event, status=status,
                                               remaining=remaining, details=_json(details) if details else None)


# --- State and schedule ------------------------------------------------------------------------------------

async def request_balance(user_id: int) -> None:
    await _set_state(user_id, balance_requested=True)


async def mark_balance(user_id: int, error: Optional[str]) -> bool:
    now = utc_now()
    values: Dict[str, Any] = {'balance_requested': False, 'last_balance_at': now,
                              'last_balance_error': error[:255] if error else None}
    if not error:
        values['last_balance_ok_at'] = now
    # A manual request can arrive while the scheduled command is in flight.
    async with _session() as session, session.begin():
        where = and_(SyncState.user_id == user_id, SyncState.source == SOURCE)
        requested = await session.scalar(select(SyncState.balance_requested).where(where).with_for_update())
        await session.execute(update(SyncState).where(where).values(**values))
        return bool(requested)


async def claim_review(user_id: int, today: date) -> Optional[date]:
    """Marks today's review as taken, atomically: (previous date) when this caller should send it, else None.

    The previous date is returned so that a failed delivery can be given back (release_review)."""
    async with _session() as session, session.begin():
        previous = (await session.execute(
            select(SyncState.last_review_on).where(SyncState.user_id == user_id, SyncState.source == SOURCE)
            .with_for_update())).first()
        if previous is None or (previous[0] is not None and previous[0] >= today):
            return None
        await session.execute(update(SyncState).where(SyncState.user_id == user_id, SyncState.source == SOURCE)
                              .values(last_review_on=today))
    return previous[0] or date.min


async def release_review(user_id: int, today: date, previous: date) -> None:
    await service._execute_insert_update_delete_command(
        update(SyncState).where(SyncState.user_id == user_id, SyncState.source == SOURCE, SyncState.last_review_on == today)
        .values(last_review_on=None if previous == date.min else previous))


# --- Observations ------------------------------------------------------------------------------------------

async def save_observation(user_id: int, requested_at: datetime, observed_at: datetime, message_id: Optional[int],
                           reply: BalanceReply) -> int:
    """The accepted reply as snapshots: the aggregate per currency (kind 'total') and each card."""
    async with _session() as session, session.begin():
        await lock_owner(session, user_id)  # serialize new observations with confirmation of a starting point
        observation_id = (await session.execute(
            insert(BalanceObservation).values(user_id=user_id, source=SOURCE, requested_at=requested_at,
                                              observed_at=observed_at, message_id=message_id, status='ok')
            .returning(BalanceObservation.id))).scalar()
        for currency, amount in reply.total.items():
            await session.execute(insert(BalanceSnapshot).values(
                observation_id=observation_id, user_id=user_id, source=SOURCE, kind='total', card='', last4=None,
                ambiguous=False, currency=currency, amount=amount, observed_at=observed_at))
        for card in reply.cards:
            await session.execute(insert(BalanceSnapshot).values(
                observation_id=observation_id, user_id=user_id, source=SOURCE, kind='card', card=card.label,
                last4=card.last4, ambiguous=card.last4 in reply.ambiguous_last4, currency=card.currency,
                amount=card.amount, observed_at=observed_at))
    return observation_id


async def save_rejection(user_id: int, requested_at: datetime, observed_at: datetime, error: str) -> None:
    """A reply that could not be read: kept as a fact (no amount), the snapshots stay as they were."""
    await service._execute_insert_update_delete_command(insert(BalanceObservation).values(
        user_id=user_id, source=SOURCE, requested_at=requested_at, observed_at=observed_at, status='rejected',
        error=error[:255]))


async def latest_balances(user_id: int) -> Tuple[Optional[datetime], List[BalanceSnapshot]]:
    last = (await service._execute_select_command(
        select(BalanceObservation).where(BalanceObservation.user_id == user_id, BalanceObservation.source == SOURCE,
                                         BalanceObservation.status == 'ok')
        .order_by(BalanceObservation.observed_at.desc(), BalanceObservation.id.desc()).limit(1)))
    if not last:
        return None, []
    snapshots = await service._execute_select_command(
        select(BalanceSnapshot).where(BalanceSnapshot.observation_id == last[0].id, BalanceSnapshot.user_id == user_id)
        .order_by(BalanceSnapshot.kind.desc(), BalanceSnapshot.card))
    return last[0].observed_at, list(snapshots)


# --- Intervals ---------------------------------------------------------------------------------------------

async def build_intervals(user_id: int) -> int:
    """Creates the interval between every two consecutive snapshots of a card (idempotent)."""
    rows = list(await service._execute_select_command(
        select(BalanceSnapshot).where(BalanceSnapshot.user_id == user_id, BalanceSnapshot.source == SOURCE,
                                      BalanceSnapshot.kind == 'card')))
    by_id = {row.id: row for row in rows}
    pairs = pair_snapshots([Snap(id=r.id, observation_id=r.observation_id, card=r.card, last4=r.last4,
                                 currency=r.currency, observed_at=r.observed_at) for r in rows])
    existing = set(await service._execute_select_rows(
        select(BalanceInterval.start_snapshot_id, BalanceInterval.end_snapshot_id).where(
            BalanceInterval.user_id == user_id, BalanceInterval.source == SOURCE)))
    created = 0
    for previous, current in pairs:
        if (previous, current) in existing:
            continue
        start, end = by_id[previous], by_id[current]
        result = await service._execute_insert_update_delete_command(
            insert(BalanceInterval).values(
                user_id=user_id, source=SOURCE, card=end.card, last4=end.last4, currency=end.currency,
                start_snapshot_id=start.id, end_snapshot_id=end.id, start_at=start.observed_at, end_at=end.observed_at,
                opening=start.amount, closing=end.amount, status='waiting', created_at=utc_now())
            .on_conflict_do_nothing(constraint='uq_balance_intervals_pair'))
        created += result.rowcount or 0
    return created


async def _matched_sums(explanation_ids: List[int], *, active_only=False) -> Dict[int, Decimal]:
    if not explanation_ids:
        return {}
    statement = (select(ExplanationMatch.explanation_id, func.sum(ExplanationMatch.amount))
                 .where(ExplanationMatch.explanation_id.in_(explanation_ids)).group_by(ExplanationMatch.explanation_id))
    if active_only:
        statement = (statement.join(SourceTransaction, SourceTransaction.id == ExplanationMatch.transaction_id)
                     .where(SourceTransaction.missing_at.is_(None), SourceTransaction.status.in_(('completed', 'pending'))))
    rows = await service._execute_select_rows(statement)
    return {explanation_id: total for explanation_id, total in rows}


def _days(first: date, last: date) -> List[date]:
    return [first + timedelta(days=n) for n in range((last - first).days + 1)]


def _coverage(periods: List[SyncPeriod], start_date: Optional[date], first: date, last: date):
    """(when a complete report covering every day of the interval was last read, a problem or None)."""
    if start_date is None or first < start_date:
        return None, 'платежи раньше даты начала импорта не загружаются, сверить этот промежуток нельзя'
    read_at = None
    for day in _days(first, last):
        covering = [p for p in periods if p.period_start <= day <= p.period_end]
        bad = [p for p in covering if p.status in ('failed', 'incomplete')]
        if bad:
            p = bad[0]
            return None, f'отчёт Click за {p.period_start:%d.%m}–{p.period_end:%d.%m.%Y} прочитан не полностью'
        done = [p.finished_at for p in covering if p.status == 'completed' and p.finished_at]
        if not done:
            return None, None
        read_at = max(done) if read_at is None else min(read_at, max(done))
    return read_at, None


async def recompute(user_id: int, now: datetime, grace: timedelta, boundary: timedelta, recheck_days: int,
                    to_utc: Callable[[datetime], datetime], from_utc: Callable[[datetime], datetime]) -> Dict[str, int]:
    """Recalculates every recent interval from the current source payments and explanations.

    A change of the result is stored with an audit row (what was counted). An interval that was unexplained
    and is now fully explained by the source is closed automatically ('auto_explained').
    """
    intervals = list(await service._execute_select_command(
        select(BalanceInterval).where(BalanceInterval.user_id == user_id, BalanceInterval.source == SOURCE,
                                      BalanceInterval.end_at >= now - timedelta(days=recheck_days))))
    if not intervals:
        return {}
    periods = list(await service._execute_select_command(
        select(SyncPeriod).where(SyncPeriod.user_id == user_id, SyncPeriod.source == SOURCE)))
    state = (await service._execute_select_command(
        select(SyncState).where(SyncState.user_id == user_id, SyncState.source == SOURCE)))
    start_date = state[0].start_date if state else None
    snapshot_ids = {i.start_snapshot_id for i in intervals} | {i.end_snapshot_id for i in intervals}
    ambiguous = {s.id: s.ambiguous for s in await service._execute_select_command(
        select(BalanceSnapshot).where(BalanceSnapshot.id.in_(snapshot_ids), BalanceSnapshot.user_id == user_id))}
    explanations = list(await service._execute_select_command(
        select(BalanceExplanation).where(BalanceExplanation.user_id == user_id,
                                         BalanceExplanation.interval_id.in_([i.id for i in intervals]))))
    matched = await _matched_sums([e.id for e in explanations], active_only=True)
    # Fetch one bounded window, not one round trip per card per snapshot.
    rows = await service._execute_select_command(
        select(SourceTransaction).where(
            SourceTransaction.user_id == user_id, SourceTransaction.source == SOURCE,
            SourceTransaction.missing_at.is_(None),
            SourceTransaction.occurred_at >= from_utc(min(i.start_at for i in intervals) - boundary),
            SourceTransaction.occurred_at <= from_utc(max(i.end_at for i in intervals) + boundary))
        .order_by(SourceTransaction.occurred_at, SourceTransaction.id))
    times = [p.occurred_at for p in rows]
    by_interval = defaultdict(list)
    for e in explanations:
        by_interval[e.interval_id].append(e)
    counts: Dict[str, int] = {}
    for interval in intervals:
        local_from, local_to = from_utc(interval.start_at - boundary), from_utc(interval.end_at + boundary)
        payments = rows[bisect_left(times, local_from):bisect_right(times, local_to)]
        relevant = [p for p in payments if p.currency == interval.currency and (not p.account or p.account[-4:] == interval.last4)]
        reply_ambiguous = any(ambiguous.get(i, False) for i in (interval.start_snapshot_id, interval.end_snapshot_id))
        problem = card_problem(interval.last4, reply_ambiguous, [p.account for p in relevant])
        mine = [p for p in relevant if p.account]
        own = by_interval[interval.id]
        explained = sum((explanation_effect(e.direction, e.amount, matched.get(e.id, ZERO)) for e in own), ZERO)
        read_at, report_problem = _coverage(periods, start_date, from_utc(interval.start_at).date(),
                                            from_utc(interval.end_at).date())
        facts = IntervalFacts(
            start_at=interval.start_at, end_at=interval.end_at, opening=interval.opening, closing=interval.closing,
            movements=[Movement(id=p.id, amount=p.amount, direction=p.direction, status=p.status,
                                at=to_utc(p.occurred_at), fee=p.fee, fee_included=p.fee_included) for p in mine],
            explained=explained, report_read_at=read_at, report_problem=report_problem, card_problem=problem)
        result = reconcile(facts, now, grace, boundary)
        counts[result.status] = counts.get(result.status, 0) + 1
        digest = fingerprint(sorted(result.used))
        values = dict(incoming=result.incoming, outgoing=result.outgoing, fees=result.fees, expected=result.expected,
                      difference=result.difference, explained=explained, remaining=result.remaining, status=result.status,
                      reason=result.reason, gap_options=result.gap_options, payment_digest=digest)
        if all(getattr(interval, key) == value for key, value in values.items()):
            continue
        if (interval.status, interval.remaining, interval.gap_options, interval.reason) != (
                result.status, result.remaining, result.gap_options, result.reason):
            values['notified_at'] = None
        event = ('auto_explained' if interval.status in ('unexplained', 'uncertain') and result.status in ('ok', 'explained')
                 else 'computed')
        async with _session() as session, session.begin():
            # An owner confirmation may have committed while the worker was reading the reports.
            changed = await session.execute(update(BalanceInterval).where(
                BalanceInterval.id == interval.id, BalanceInterval.user_id == user_id,
                BalanceInterval.computed_at.is_not_distinct_from(interval.computed_at),
                BalanceInterval.explained.is_not_distinct_from(interval.explained),
                BalanceInterval.remaining.is_not_distinct_from(interval.remaining)).values(computed_at=now, **values))
            if changed.rowcount != 1:
                continue
            await session.execute(_interval_audit(
                interval.id, event, result.status, result.remaining, payments=result.used, reason=result.reason,
                explanations=[e.id for e in own], expected=result.expected, previous=interval.status,
                gap_bounds=gap_bounds(result)))
    return counts


# --- Explanations --------------------------------------------------------------------------------------------

def gap_bounds(interval):
    options = getattr(interval, 'gap_options', None)
    return (options[0], options[-1]) if options else None


def can_explain(interval, value):
    """Only a known direction. A partial amount may never exceed the smallest possible gap."""
    if not interval or interval.status != 'unexplained' or not interval.remaining or not value.is_finite() or value <= 0:
        return False
    choices = getattr(interval, 'gap_options', None) or [interval.remaining]
    low, high = choices[0], choices[-1]
    if low <= 0 <= high:
        return False
    return value <= min(abs(low), abs(high)) or (value if low > 0 else -value) in choices


def version(interval):
    return fingerprint(interval.id, interval.status, interval.remaining, getattr(interval, 'gap_options', None),
                       interval.explained, getattr(interval, 'computed_at', None))[:20]


async def _confirmed_reading(session, interval, explained):
    """Re-read under the owner lock so choosing a different fee hypothesis never leaves stale totals."""
    tx = SourceTransaction
    rows = (await session.scalars(select(tx).where(
        tx.user_id == interval.user_id, tx.source == SOURCE, tx.currency == interval.currency,
        tx.missing_at.is_(None), tx.occurred_at > settings.from_utc(interval.start_at),
        tx.occurred_at <= settings.from_utc(interval.end_at),
        or_(tx.account.is_(None), tx.account.endswith(interval.last4))).order_by(tx.occurred_at, tx.id))).all()
    if card_problem(interval.last4, False, [t.account for t in rows]):
        return None
    movements = [Movement(t.id, t.amount, t.direction, t.status, settings.to_utc(t.occurred_at), t.fee, t.fee_included)
                 for t in rows]
    facts = IntervalFacts(interval.start_at, interval.end_at, interval.opening, interval.closing, movements,
                          explained=explained)
    # Only an exact match may be committed. Non-matches, including accidental cancellation sums, stay open.
    check = reconcile(facts, utc_now(), timedelta(0), timedelta(0))
    return check if check.status == 'explained' and check.remaining == 0 else None


def _existing_entries(interval):
    """Exact amount and sign in the base currency. Never offer another card's or an already linked entry."""
    uid = interval.user_id
    operation_type = OperationType.income if interval.remaining > 0 else OperationType.expenditure
    linked = select(SourceTransaction.id).where(SourceTransaction.accounting_id == Accounting.id).exists()
    explained = select(BalanceExplanation.id).where(BalanceExplanation.accounting_id == Accounting.id).exists()
    return select(Accounting).where(
        Accounting.user_id == uid, Accounting.created_at > interval.start_at, Accounting.created_at <= interval.end_at,
        Accounting.operation_type == operation_type, Accounting.quantity.in_([abs(v) for v in (interval.gap_options or [interval.remaining])]),
        or_(Accounting.card_last4 == interval.last4, Accounting.card_last4.is_(None)), ~linked, ~explained,
        select(User.id).where(User.id == uid, func.coalesce(func.nullif(User.currency, ''), BASE_CURRENCY) == interval.currency).exists())


async def existing_entries(interval, operation_id=None):
    if not interval or not interval.last4 or interval.status != 'unexplained' or not interval.remaining:
        return []
    statement = _existing_entries(interval)
    if operation_id:
        statement = statement.where(Accounting.id == operation_id)
    return list(await service._execute_select_command(statement.order_by(Accounting.created_at.desc(), Accounting.id).limit(10)))


def entry_token(interval, entry):
    return fingerprint(interval.user_id, interval.id, interval.remaining, interval.computed_at, entry.id,
                       entry.created_at, entry.quantity, entry.category_id, entry.card_last4, entry.comment)[:14]


async def explain(user_id: int, interval_id: int, token: str, kind: str, direction: str, amount: Decimal,
                  category_id: Optional[int] = None, operation: Optional[Dict[str, Any]] = None, *,
                  existing_id: Optional[uuid.UUID] = None, expected_version: Optional[str] = None) -> str:
    """Stores the owner's explanation (and the accounting operation, when `operation` is given) atomically.

    'ok'; 'duplicate' when this token was confirmed before (nothing new is written); 'too_much' when the amount
    exceeds what is unexplained or goes the other way; 'stale' when the interval is gone or not open.
    """
    signed = amount if direction == 'in' else -amount
    if not amount.is_finite() or amount <= 0 or direction not in ('in', 'out'):
        return 'too_much'
    async with _session() as session, session.begin():
        if not await lock_owner(session, user_id):
            return 'stale'
        interval = (await session.execute(
            select(BalanceInterval).where(BalanceInterval.id == interval_id, BalanceInterval.user_id == user_id,
                                          BalanceInterval.source == SOURCE)
            .with_for_update())).scalar()
        if interval is None:
            return 'stale'
        done = (await session.execute(select(BalanceExplanation.id).where(
            BalanceExplanation.user_id == user_id, BalanceExplanation.token == token))).scalar()
        if done is not None:
            return 'duplicate'
        remaining = interval.remaining
        if interval.status != 'unexplained' or not remaining or (expected_version and version(interval) != expected_version):
            return 'stale'
        if (remaining > 0) != (signed > 0) or not can_explain(interval, amount):
            return 'too_much'
        options = interval.gap_options
        left = remaining - signed
        changes = {}
        if options and signed in options:
            matched = await _confirmed_reading(session, interval, (interval.explained or ZERO) + signed)
            if matched is None:
                return 'stale'
            changes.update(incoming=matched.incoming, outgoing=matched.outgoing, fees=matched.fees,
                           expected=matched.expected, difference=matched.difference, payment_digest=fingerprint(sorted(matched.used)),
                           reason=matched.reason, gap_options=None)
            left = ZERO
        elif options:
            changes['gap_options'] = [gap - signed for gap in options]
        operation_id = None
        if existing_id is not None:
            if (operation or not interval.last4 or signed not in (options or [remaining]) or
                    kind != ('income' if direction == 'in' else 'expense')):
                return 'stale'
            entry = await session.scalar(_existing_entries(interval).where(Accounting.id == existing_id).with_for_update())
            if entry is None or amount != entry.quantity or token != entry_token(interval, entry):
                return 'stale'
            operation_id, category_id = entry.id, entry.category_id
        elif operation is not None:
            operation_id = explanation_operation_id(user_id, token)
            await session.execute(insert(Accounting).values(id=operation_id, user_id=user_id, category_id=category_id,
                                                            **operation))
        explanation_id = (await session.execute(insert(BalanceExplanation).values(
            user_id=user_id, interval_id=interval_id, token=token, kind=kind, direction=direction, amount=amount,
            currency=interval.currency, category_id=category_id, accounting_id=operation_id, created_at=utc_now())
            .returning(BalanceExplanation.id))).scalar()
        await session.execute(update(BalanceInterval).where(BalanceInterval.id == interval_id).values(
            explained=(interval.explained or ZERO) + signed, remaining=left,
            status='explained' if left == 0 else interval.status, unresolved=False if left == 0 else interval.unresolved,
            notified_at=None, **changes))
        await session.execute(_interval_audit(interval_id, 'explained', 'explained' if left == 0 else interval.status, left,
                                              explanation=explanation_id, kind=kind, amount=amount, category=category_id,
                                              operation=operation_id, reading=changes.get('payment_digest')))
    return 'ok'


async def mark_unresolved(user_id: int, interval_id: int) -> bool:
    """"Не помню": stays open as it is, nothing is recorded, it is not asked again."""
    async with _session() as session, session.begin():
        row = (await session.execute(update(BalanceInterval).where(
            BalanceInterval.id == interval_id, BalanceInterval.user_id == user_id,
            BalanceInterval.status.in_(ACTIVE)).values(unresolved=True).returning(BalanceInterval.remaining))).first()
        if row is None:
            return False
        await session.execute(_interval_audit(interval_id, 'unresolved', remaining=row[0]))
    return True


async def snooze(user_id: int, interval_id: int, until: datetime) -> bool:
    async with _session() as session, session.begin():
        row = (await session.execute(update(BalanceInterval).where(
            BalanceInterval.id == interval_id, BalanceInterval.user_id == user_id,
            BalanceInterval.status.in_(ACTIVE)).values(snoozed_until=until, notified_at=None).returning(BalanceInterval.id))).first()
        if row is None:
            return False
        await session.execute(_interval_audit(interval_id, 'snoozed', until=until))
    return True


# --- Matching explanations to payments that appear later -------------------------------------------------

async def apply_match(user_id: int, explanation_id: int, transaction_id: int, reason: str,
                      boundary: timedelta = timedelta(0), to_utc: Optional[Callable] = None) -> bool:
    """Ties a source payment to (a part of) an explanation: the payment is not offered for recording again and
    is linked to the explanation's operation, so nothing is counted or recorded twice."""
    async with _session() as session, session.begin():
        explanation = (await session.execute(select(BalanceExplanation).where(
            BalanceExplanation.id == explanation_id, BalanceExplanation.user_id == user_id).with_for_update())).scalar()
        tx = (await session.execute(select(SourceTransaction).where(
            SourceTransaction.id == transaction_id, SourceTransaction.user_id == user_id,
            SourceTransaction.source == SOURCE, SourceTransaction.delivery == 'new',
            SourceTransaction.missing_at.is_(None)).with_for_update())).scalar()
        if explanation is None or tx is None:
            return False
        interval = (await session.execute(select(BalanceInterval).where(BalanceInterval.id == explanation.interval_id))).scalar()
        same_card = bool(tx.account) and tx.account[-4:] == interval.last4
        if not same_card or (tx.currency, tx.direction) != (explanation.currency, explanation.direction):
            return False
        if tx.status not in ('completed', 'pending'):
            return False
        if to_utc is not None and tx.occurred_at is not None:
            at = to_utc(tx.occurred_at)
            if not interval.start_at - boundary < at <= interval.end_at + boundary:
                return False
        # A vanished match still reserves its slot. It may reappear on the next read.
        # Only its *active* part reduces the owner's explanation in recompute().
        used = (await session.execute(select(func.coalesce(func.sum(ExplanationMatch.amount), 0)).where(
            ExplanationMatch.explanation_id == explanation_id))).scalar()
        if tx.amount > explanation.amount - used:
            return False
        inserted = (await session.execute(insert(ExplanationMatch).values(
            explanation_id=explanation_id, transaction_id=transaction_id, amount=tx.amount, reason=reason,
            created_at=utc_now()).on_conflict_do_nothing(constraint='uq_balance_explanation_matches_tx')
            .returning(ExplanationMatch.id))).scalar()
        if inserted is None:
            return False
        delivery = 'linked' if explanation.accounting_id else 'ignored'
        await session.execute(update(SourceTransaction).where(SourceTransaction.id == transaction_id).values(
            delivery=delivery, accounting_id=explanation.accounting_id, own_transfer=explanation.kind == 'own_transfer',
            updated_at=utc_now()))
        await session.execute(_audit(transaction_id, 'delivery', 'new', delivery, 'balance_explanation'))
        await session.execute(_interval_audit(interval.id, 'matched', explanation=explanation_id, payment=transaction_id,
                                              amount=tx.amount, by=reason))
    return True


async def auto_match(user_id: int, to_utc: Callable, from_utc: Callable) -> int:
    """Links payments to explanations only when the pair is strong and unique (see balance_recon.match_candidates)."""
    explanations = list(await service._execute_select_command(
        select(BalanceExplanation).where(BalanceExplanation.user_id == user_id)))
    if not explanations:
        return 0
    matched = await _matched_sums([e.id for e in explanations])
    open_ones = [e for e in explanations if e.amount - matched.get(e.id, ZERO) > 0]
    linked = 0
    for interval_id in sorted({e.interval_id for e in open_ones}):
        interval = (await service._execute_select_command(
            select(BalanceInterval).where(BalanceInterval.id == interval_id, BalanceInterval.user_id == user_id)))[0]
        taken = select(ExplanationMatch.transaction_id)
        payments = list(await service._execute_select_command(select(SourceTransaction).where(
            SourceTransaction.user_id == user_id, SourceTransaction.source == SOURCE,
            SourceTransaction.currency == interval.currency, SourceTransaction.delivery == 'new',
            SourceTransaction.status == 'completed', SourceTransaction.id.notin_(taken),
            SourceTransaction.missing_at.is_(None),
            SourceTransaction.occurred_at > from_utc(interval.start_at),
            SourceTransaction.occurred_at <= from_utc(interval.end_at))))
        payments = [p for p in payments if p.account and p.account[-4:] == interval.last4]
        pairs = match_candidates(
            [(e.id, e.direction, e.amount - matched.get(e.id, ZERO)) for e in open_ones if e.interval_id == interval_id],
            [(p.id, p.direction, p.amount) for p in payments])
        for explanation_id, payment_id in pairs:
            if await apply_match(user_id, explanation_id, payment_id, 'auto'):
                linked += 1
    return linked


async def explanation_candidates(user_id: int, transaction_id: int, boundary: timedelta,
                                 to_utc: Callable) -> List[Tuple[BalanceExplanation, BalanceInterval, Decimal]]:
    """Explanations this waiting payment may be (a part of): same card, currency and direction, the payment's
    time within the explained interval, and enough left unmatched. For the owner to choose; never automatic."""
    tx = (await service._execute_select_command(select(SourceTransaction).where(
        SourceTransaction.id == transaction_id, SourceTransaction.user_id == user_id, SourceTransaction.delivery == 'new',
        SourceTransaction.missing_at.is_(None))))
    if not tx or not tx[0].account or tx[0].occurred_at is None:
        return []
    tx = tx[0]
    at = to_utc(tx.occurred_at)
    rows = list(await service._execute_select_rows(select(BalanceExplanation, BalanceInterval).join(
        BalanceInterval, BalanceInterval.id == BalanceExplanation.interval_id).where(
        BalanceExplanation.user_id == user_id, BalanceExplanation.currency == tx.currency,
        BalanceExplanation.direction == tx.direction, BalanceInterval.last4 == tx.account[-4:],
        BalanceInterval.start_at - boundary < at, BalanceInterval.end_at + boundary >= at)))
    matched = await _matched_sums([e.id for e, _ in rows])
    result = []
    for explanation, interval in rows:
        left = explanation.amount - matched.get(explanation.id, ZERO)
        if left >= tx.amount:
            result.append((explanation, interval, left))
    return result


# --- What the bot shows --------------------------------------------------------------------------------------

def _askable(user_id: int, now: datetime):
    # Retain all history, but a new starting point settles older questions on this particular card.
    current = (select(CardOpening.snapshot_id).where(
        CardOpening.user_id == user_id, CardOpening.source == SOURCE, CardOpening.revoked_at.is_(None))
        .order_by(CardOpening.id.desc()).limit(1).scalar_subquery())
    before_start = select(BalanceSnapshot.id).where(
        BalanceSnapshot.id == current, BalanceSnapshot.user_id == user_id,
        BalanceSnapshot.source == SOURCE, BalanceSnapshot.card == BalanceInterval.card,
        BalanceSnapshot.currency == BalanceInterval.currency, BalanceSnapshot.observed_at >= BalanceInterval.end_at).exists()
    return and_(BalanceInterval.user_id == user_id, BalanceInterval.source == SOURCE, ~before_start,
                BalanceInterval.status.in_(('unexplained', 'uncertain')), BalanceInterval.unresolved.is_(False),
                or_(BalanceInterval.snoozed_until.is_(None), BalanceInterval.snoozed_until <= now))


async def open_intervals(user_id: int, now: datetime) -> List[BalanceInterval]:
    """Questions and uncertain items to check, except snoozed, dismissed or pre-opening intervals."""
    return list(await service._execute_select_command(
        select(BalanceInterval).where(_askable(user_id, now)).order_by(BalanceInterval.card, BalanceInterval.start_at)))


async def other_intervals(user_id: int, now: datetime) -> List[BalanceInterval]:
    """Waiting, dismissed, pre-opening or snoozed: visible in history, never pushed."""
    statement = select(BalanceInterval).where(
        BalanceInterval.user_id == user_id, BalanceInterval.source == SOURCE,
        BalanceInterval.status.in_(ACTIVE), ~_askable(user_id, now)).order_by(BalanceInterval.card, BalanceInterval.start_at)
    return list(await service._execute_select_command(statement))


async def unnotified_intervals(user_id: int, now: datetime) -> List[BalanceInterval]:
    return list(await service._execute_select_command(
        select(BalanceInterval).where(_askable(user_id, now), BalanceInterval.notified_at.is_(None))
        .order_by(BalanceInterval.card, BalanceInterval.start_at)))


async def mark_intervals_notified(user_id: int, ids: List[int]) -> None:
    if ids:
        await service._execute_insert_update_delete_command(
            update(BalanceInterval).where(BalanceInterval.user_id == user_id, BalanceInterval.id.in_(ids))
            .values(notified_at=utc_now()))


async def get_interval(user_id: int, interval_id: int) -> Optional[BalanceInterval]:
    rows = await service._execute_select_command(
        select(BalanceInterval).where(BalanceInterval.id == interval_id, BalanceInterval.user_id == user_id))
    return rows[0] if rows else None


async def interval_explanations(user_id: int, interval_id: int) -> List[BalanceExplanation]:
    return list(await service._execute_select_command(
        select(BalanceExplanation).where(BalanceExplanation.user_id == user_id, BalanceExplanation.interval_id == interval_id)
        .order_by(BalanceExplanation.id)))


def operation_values(quantity: Decimal, operation_type: OperationType, comment: str, created_at: datetime,
                     original_amount: Optional[Decimal], original_currency: Optional[str], rate: Optional[Decimal]) -> Dict[str, Any]:
    return dict(quantity=quantity, operation_type=operation_type, comment=comment[:255], created_at=created_at,
                original_amount=original_amount, original_currency=original_currency, rate=rate)
