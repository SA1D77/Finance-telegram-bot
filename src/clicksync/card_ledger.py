"""Compare one accepted Click card with its own ledger at the same instant.

Corrections are explicit, reversible starting points. No accounting entries are created here.
"""
from bisect import bisect_right
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import and_, case, func, or_, select, update

from accounting.matching import lock_owner
from accounting.models import Accounting, OperationType
from config import BASE_CURRENCY
from timeutils import utc_now
from user.models import User
from . import queries, settings
from .balance_recon import ZERO, IntervalFacts, Movement, card_problem, reconcile
from .core import fingerprint
from .models import (BalanceExplanation as Explanation, BalanceInterval as Interval, BalanceObservation,
                     BalanceSnapshot as Snapshot, CardOpening, ExplanationMatch, SourceTransaction as Tx, SyncState)
from .queries import SOURCE


@dataclass
class Comparison:
    cards: list
    current: Snapshot | None
    opening: Snapshot | None
    active_id: int | None
    revision: int
    stale: str = ''
    entries: Decimal = ZERO
    adjustments: Decimal = ZERO
    pending: int = 0
    uncertain: str = ''
    issue: Interval | None = None
    needs_reports: bool = False

    @property
    def expected(self):
        return (self.opening.amount if self.opening else ZERO) + self.entries + self.adjustments

    @property
    def difference(self):
        return self.current.amount - self.expected if self.current else None

    @property
    def can_start(self):
        return bool(self.current and not self.stale and (not self.opening or self.current.id != self.opening.id))

    @property
    def token(self):
        """Invalidate a preview on new data, changes of active card, confirmation or undo."""
        return fingerprint(self.current.user_id, self.current.id, self.current.amount, self.current.currency,
                           self.current.card, self.active_id, self.revision, self.expected, self.pending, self.uncertain)[:18]


def _scope(model, user_id):
    return and_(model.user_id == user_id, model.source == SOURCE)


def _same_card(a, b):
    return (a.last4, a.card, a.currency) == (b.last4, b.card, b.currency)


def _window(column, start, end):
    return and_(column > start, column <= end) if start else column <= end


def _verified_movements(intervals, txs, currency):
    """Reuse a settled interval only when the current report still yields the same reading.

    A fee charged on top or an unbooked reversal may affect the card but may not create a new
    accounting entry. Never infer a reversal of a previously recorded expense or pending transfer.
    """
    times = [tx.occurred_at for tx in txs]
    covered, adjustment = set(), ZERO
    for interval in intervals:
        if interval.status not in ('ok', 'explained') or interval.fees is None:
            continue
        first = bisect_right(times, settings.from_utc(interval.start_at))
        last = bisect_right(times, settings.from_utc(interval.end_at))
        group = txs[first:last]
        disputed = {t.id for t in group if _disputed(t)}
        if not disputed or disputed & covered:
            continue
        if any(t.currency != currency or not t.account or
               (t.status == 'completed' and t.delivery == 'new') or
               (t.status == 'reversed' and t.delivery not in ('new', 'ignored')) or
               t.status not in ('completed', 'reversed') for t in group):
            continue
        movements = [Movement(t.id, t.amount, t.direction, t.status, settings.to_utc(t.occurred_at),
                              t.fee, t.fee_included) for t in group]
        facts = IntervalFacts(interval.start_at, interval.end_at, interval.opening, interval.closing, movements,
                              explained=interval.explained or ZERO)
        match = reconcile(facts, interval.end_at, timedelta(0), timedelta(0))
        if (match.status != interval.status or match.fees != interval.fees or
                interval.payment_digest != fingerprint(sorted(match.used)) or
                match.incoming != interval.incoming or match.outgoing != interval.outgoing):
            continue
        covered.update(disputed)
        # Known fees on settled payments are applied by the normal ledger loop below.
        adjustment -= match.fees
        for t in group:
            if t.status == 'completed' and t.fee and t.fee_included is False:
                adjustment += t.fee
            if t.status == 'reversed' and t.id in match.used:
                adjustment += t.amount if t.direction == 'in' else -t.amount
    return covered, adjustment


def _disputed(tx):
    return tx.status == 'reversed' or (tx.fee and tx.fee_included is None)


async def _totals(session, user_id, check, now):
    """Never infer a card for cash entries. A linked receipt or split explanation counts exactly once."""
    card = check.current
    start = check.opening.observed_at if check.opening else None
    end = card.observed_at
    suffix = card.last4
    same_tx = and_(_scope(Tx, user_id), Tx.currency == card.currency, Tx.account.endswith(suffix))
    same_interval = and_(_scope(Interval, user_id), Interval.currency == card.currency,
                         Interval.last4 == suffix, Interval.card == card.card)
    # A receipt may be dated only to the minute. Prefer the linked bank time, and for a
    # split explanation use its interval just once rather than the individual matched parts.
    start_local = settings.from_utc(start) if start else None
    end_local = settings.from_utc(end)
    linked = select(Tx.accounting_id).where(same_tx, Tx.accounting_id.isnot(None),
                                            Tx.occurred_at.isnot(None), Tx.missing_at.is_(None))
    explained = (select(Explanation.accounting_id).join(Interval, Interval.id == Explanation.interval_id)
                 .where(same_interval, Explanation.user_id == user_id, Explanation.accounting_id.isnot(None)))
    entry_in_window = or_(
        Accounting.id.in_(explained.where(_window(Interval.end_at, start, end))),
        and_(Accounting.id.notin_(explained), or_(
            Accounting.id.in_(linked.where(_window(Tx.occurred_at, start_local, end_local))),
            and_(Accounting.card_last4 == suffix, Accounting.id.notin_(linked),
                 _window(Accounting.created_at, start, end)))))
    signed = case((Accounting.operation_type == OperationType.income, Accounting.quantity), else_=-Accounting.quantity)
    check.entries = await session.scalar(select(func.coalesce(func.sum(signed), 0)).where(
        Accounting.user_id == user_id, entry_in_window,
        or_(Accounting.card_last4 == suffix, Accounting.card_last4.is_(None))))

    # Corrections and transfers explained by the owner move the card without creating income/expenses.
    effect = case((Explanation.direction == 'in', Explanation.amount), else_=-Explanation.amount)
    check.adjustments = await session.scalar(
        select(func.coalesce(func.sum(effect), 0)).select_from(Explanation)
        .join(Interval, Interval.id == Explanation.interval_id).where(
            same_interval, Explanation.user_id == user_id, Explanation.currency == card.currency,
            Explanation.kind.in_(('own_transfer', 'adjustment')), _window(Interval.end_at, start, end)))

    txs = (await session.execute(
        select(Tx.id, Tx.occurred_at, Tx.account, Tx.currency, Tx.status, Tx.delivery, Tx.direction, Tx.fee, Tx.fee_included, Tx.amount,
               ExplanationMatch.id.label('matched')).outerjoin(ExplanationMatch, ExplanationMatch.transaction_id == Tx.id)
        .where(_scope(Tx, user_id), Tx.missing_at.is_(None), Tx.status != 'failed',
               or_(Tx.account.is_(None), Tx.account.endswith(suffix)),
               _window(Tx.occurred_at, start_local, end_local)).order_by(Tx.occurred_at, Tx.id))).all()
    check.uncertain = card_problem(suffix, False, [tx.account for tx in txs]) or ''
    unknown = {tx.id for tx in txs if _disputed(tx)}
    issues = []
    if check.opening:
        statement = select(Interval).where(same_interval, Interval.start_at >= start, Interval.end_at <= end)
        if not unknown:
            statement = statement.where(Interval.status.in_(('unexplained', 'uncertain', 'waiting')))
        intervals = (await session.scalars(statement.order_by(Interval.end_at))).all()
        issues = [i for i in intervals if i.status in ('unexplained', 'uncertain', 'waiting')]
        if unknown and not check.uncertain:
            covered, extra = _verified_movements(intervals, txs, card.currency)
            unknown -= covered
            check.adjustments += extra
    if unknown:
        check.uncertain = 'Проверьте, включена ли комиссия в сумму платежа.'
    for tx in txs:
        if not tx.account or tx.currency != card.currency:
            check.uncertain = 'Есть платёж с неясной картой или валютой.'
            continue
        if tx.delivery == 'new' and tx.status in queries.OFFERABLE:
            check.pending += 1
        if tx.status == 'reversed' and tx.id not in unknown:
            continue
        if tx.status != 'completed' or tx.direction not in ('in', 'out'):
            check.uncertain = 'Проверьте статус, направление или комиссию платежей в Click.'
            continue
        if tx.delivery == 'ignored' and tx.matched is None:
            check.adjustments += tx.amount if tx.direction == 'in' else -tx.amount
        if tx.fee and tx.fee_included is False and tx.delivery != 'new':
            check.adjustments -= tx.fee

    if check.opening:
        # Use the existing explanation flow only for the actual interval involved.
        visible = [i for i in issues if not i.unresolved and (not i.snoozed_until or i.snoozed_until <= now)]
        check.issue = next((i for i in visible if i.status == 'unexplained'), None)
        if not check.issue:
            check.issue = next((i for i in visible if i.status == 'uncertain'), None)
        if not check.issue and issues:
            check.uncertain = ('Выберите дату начала импорта, чтобы проверить движения.' if check.needs_reports else
                               'Есть отложенный вопрос по карте.' if not visible else
                               'Жду полный отчёт Click. Платёж может появиться позже.' if visible[0].status == 'waiting'
                               else 'В отчёте есть спорные движения. Сначала проверьте баланс карт.')


async def _read(session, user_id, owner, now, chosen=None):
    state = await session.scalar(select(SyncState).where(_scope(SyncState, user_id)))
    currency = (owner.currency if owner else None) or BASE_CURRENCY
    latest = await session.scalar(select(BalanceObservation).where(_scope(BalanceObservation, user_id))
                                  .order_by(BalanceObservation.observed_at.desc(), BalanceObservation.id.desc()).limit(1))
    last_ok = latest
    if latest and latest.status != 'ok':
        last_ok = await session.scalar(select(BalanceObservation).where(
            _scope(BalanceObservation, user_id), BalanceObservation.status == 'ok')
            .order_by(BalanceObservation.observed_at.desc(), BalanceObservation.id.desc()).limit(1))
    cards = []
    if last_ok:
        cards = list((await session.scalars(select(Snapshot).where(
            _scope(Snapshot, user_id), Snapshot.observation_id == last_ok.id, Snapshot.kind == 'card',
            Snapshot.ambiguous.is_(False), Snapshot.last4.isnot(None), Snapshot.currency == currency)
            .order_by(Snapshot.last4))).all())
        cards = [s for s in cards if sum(c.last4 == s.last4 for c in cards) == 1]
    revision = await session.scalar(select(func.max(CardOpening.id)).where(_scope(CardOpening, user_id))) or 0
    row = (await session.execute(select(CardOpening.id, Snapshot)
           .join(Snapshot, Snapshot.id == CardOpening.snapshot_id)
           .where(_scope(CardOpening, user_id), _scope(Snapshot, user_id), CardOpening.revoked_at.is_(None))
           .order_by(CardOpening.id.desc()).limit(1))).first()
    active_id, base = row if row else (None, None)
    if chosen is not None:
        current = next((s for s in cards if s.id == chosen), None)
    elif base is not None:
        current = next((s for s in cards if _same_card(s, base)), None)
    else:
        current = cards[0] if len(cards) == 1 else None
    opening = base if current and base and _same_card(current, base) else None
    check = Comparison(cards, current, opening, active_id, revision,
                       needs_reports=not state or state.start_date is None)
    if state and state.balance_requested:
        check.stale = 'Запрос в Click уже в очереди. Результат придёт отдельным сообщением.'
    elif (state and state.last_balance_error) or (latest and latest.status != 'ok'):
        check.stale = 'Последняя проверка не удалась. Повторите запрос в Click.'
    elif not last_ok:
        check.stale = 'Остаток из Click ещё не получен.'
    elif not currency:
        check.stale = 'Сначала выберите валюту учёта.'
    elif not cards:
        check.stale = 'В ответе нет однозначной карты в валюте учёта. Проверьте список карт.'
    elif not current and base and chosen is None:
        check.stale = 'Выбранная карта отсутствует в последнем ответе. Проверьте карту вручную.'
    elif now < last_ok.observed_at or now - last_ok.observed_at > timedelta(minutes=settings.BALANCE_INTERVAL_MINUTES * 2):
        check.stale = 'Остаток устарел. Обновите данные в Click.'
    if current and not check.stale:
        try:
            settings.zone()
        except settings.ConfigError:
            check.stale = 'Для сверки настройте CLICK_TIMEZONE.'
        else:
            await _totals(session, user_id, check, now)
    return check


async def compare(user_id, chosen=None, *, now=None):
    async with queries._session() as session, session.begin():
        owner = await session.get(User, user_id)
        return await _read(session, user_id, owner, now or utc_now(), chosen)


async def _reset_notice(session, user_id):
    await session.execute(update(SyncState).where(_scope(SyncState, user_id))
                          .values(card_notice=None, card_snoozed_until=None))


async def confirm(user_id, snapshot_id, token, *, now=None):
    """Re-read under the same owner lock as the import, then append a reversible checkpoint."""
    async with queries._session() as session, session.begin():
        owner = await lock_owner(session, user_id)
        if not owner:
            return None
        now = now or utc_now()
        check = await _read(session, user_id, owner, now, snapshot_id)
        if not check.can_start or token != check.token:
            return None
        record = CardOpening(user_id=user_id, source=SOURCE, snapshot_id=snapshot_id,
                             previous_estimate=check.expected, confirmed_at=now)
        session.add(record)
        await _reset_notice(session, user_id)
        await session.flush()
        return record.id


async def undo(user_id, opening_id):
    async with queries._session() as session, session.begin():
        if not await lock_owner(session, user_id):
            return False
        active = await session.scalar(select(CardOpening).where(_scope(CardOpening, user_id),
                                      CardOpening.revoked_at.is_(None)).order_by(CardOpening.id.desc()).limit(1))
        if not active or active.id != opening_id:
            return False
        active.revoked_at = utc_now()
        await _reset_notice(session, user_id)
        return True


def notice_key(check):
    """Keep a single open setup question. Interval questions are handled by the existing daily review."""
    if check.stale:
        return None
    if not check.opening:
        return fingerprint('initial', [(c.card, c.currency) for c in check.cards]) if check.cards else None
    if not check.difference:
        return ''
    if check.needs_reports:
        return fingerprint('configure-reports', check.active_id)
    if check.issue or (check.uncertain and not check.pending):
        return None
    return fingerprint('difference', check.active_id, check.difference)


async def claim_notice(user_id, check, now):
    key = notice_key(check)
    if key is None:
        return None
    async with queries._session() as session, session.begin():
        if not await lock_owner(session, user_id):
            return None
        latest = await session.scalar(select(func.max(CardOpening.id)).where(_scope(CardOpening, user_id))) or 0
        if latest != check.revision:
            return None
        state = await session.scalar(select(SyncState).where(_scope(SyncState, user_id)).with_for_update())
        if not state:
            return None
        if key == '':
            state.card_notice = None
            return None
        if state.card_notice == key or (state.card_snoozed_until and now < state.card_snoozed_until):
            return None
        state.card_notice = key
        return key


async def release_notice(user_id, key):
    async with queries._session() as session, session.begin():
        await session.execute(update(SyncState).where(_scope(SyncState, user_id), SyncState.card_notice == key)
                              .values(card_notice=None))


async def snooze(user_id):
    async with queries._session() as session, session.begin():
        await session.execute(update(SyncState).where(_scope(SyncState, user_id))
                              .values(card_notice=None, card_snoozed_until=utc_now() + timedelta(days=1)))
