"""Owner's spending plan. Never writes income and never adds card and ledger balances together."""
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import or_, select, update

from accounting.matching import lock_owner
from accounting.models import Accounting, OperationType
from analytics.metrics import daily_allowance
from analytics.service import totals
from clicksync import balance_queries, queries, settings
from clicksync.models import SourceTransaction
from config import BASE_CURRENCY, FEATURE_CLICK_SYNC, FEATURE_RECURRING
from middleware import service
from money import fmt
from recurring.schedule import advance
from recurring.service import list_for
from timeutils import format_local, shift_month, to_local, to_utc_naive
from user.models import User

ZERO = Decimal('0')


def cycle(today: date, day: int) -> tuple[date, date]:
    """Last payday and next payday. Use the last calendar day in short months."""
    if not 1 <= day <= 31:
        raise ValueError('invalid payday')

    def on(offset):
        year, month = shift_month(today.year, today.month, offset)
        return date(year, month, min(day, monthrange(year, month)[1]))

    current = on(0)
    return (current, on(1)) if current <= today else (on(-1), current)


def reserve(templates, today: date, until: date) -> tuple[Decimal, int, bool]:
    """Only unpaid scheduled debits before the next payday. A posted template has already advanced."""
    amount, count, overdue = ZERO, 0, False
    for template in templates:
        if template.operation_type != OperationType.expenditure:
            continue
        due = template.next_date
        if due < today:
            overdue = True
            continue
        while due < until:
            amount += template.amount
            count += 1
            due = advance(due, template.frequency, template.anchor_day)
    return amount, count, overdue


async def profile(user_id):
    rows = await service._execute_select_command(select(User).where(User.id == user_id))
    return rows[0] if rows else None


async def configure(user_id, *, day=None, card=None, digest=None):
    changes = {}
    if day is not None:
        if not 1 <= day <= 31:
            raise ValueError('invalid payday')
        changes['payday'] = day
    if card is not None:
        if card and not (len(card) == 4 and card.isascii() and card.isdigit()):
            raise ValueError('invalid suffix')
        changes['payday_card'] = card or None
    if digest is not None:
        changes['payday_digest'] = digest
    if changes:
        await service._execute_insert_update_delete_command(update(User).where(User.id == user_id).values(**changes))


def _income_query(owner, now, start):
    # Employers may pay a few days early. Only the owner can associate an income with a payday.
    earliest = to_utc_naive(datetime.combine(start - timedelta(days=7), time.min))
    return select(Accounting).where(
        Accounting.user_id == owner.id, Accounting.operation_type == OperationType.income,
        Accounting.created_at.between(earliest, to_utc_naive(now)),
        or_(Accounting.payday_for.is_(None), Accounting.payday_for == start))


async def incomes(owner, now, page=0, size=8):
    start, _ = cycle(now.date(), owner.payday)
    query = (_income_query(owner, now, start).order_by(Accounting.created_at.desc(), Accounting.id)
             .offset(page * size).limit(size + 1))
    return await service._execute_select_command(query)


async def mark_salary(user_id, now, scheduled, operation_id):
    """Tag an income without inserting, moving or converting it. A stale menu cannot change a new cycle."""
    async with service.async_sessioin_maker() as session, session.begin():
        owner = await lock_owner(session, user_id)
        if not owner or not owner.payday or cycle(now.date(), owner.payday)[0] != scheduled:
            return False
        op = None
        if operation_id:
            op = await session.scalar(_income_query(owner, now, scheduled).where(
                Accounting.id == operation_id).with_for_update())
            if op is None:
                return False
            if op.payday_for == scheduled:
                return True
        await session.execute(update(Accounting).where(
            Accounting.user_id == user_id, Accounting.payday_for == scheduled).values(payday_for=None))
        if op is not None:
            op.payday_for = scheduled
        return True


async def cards(user_id, currency):
    """Only unique cards in the user's currency from the most recent accepted snapshot."""
    if not FEATURE_CLICK_SYNC or not currency:
        return {}
    _, rows = await balance_queries.latest_balances(user_id)
    available = [r for r in rows if r.kind == 'card' and r.currency == currency and r.last4 and not r.ambiguous]
    return {r.last4: r for r in available if sum(s.last4 == r.last4 for s in available) == 1}


async def card_funds(user_id: int, snapshot, now_utc: datetime) -> tuple[Optional[Decimal], str]:
    """Only add signed confirmed movements strictly after the card observation."""
    stamp = f'💳 ••••{snapshot.last4} на {format_local(snapshot.observed_at)} · {fmt(snapshot.amount, snapshot.currency)}'
    age = now_utc - snapshot.observed_at
    if age < timedelta(0) or age > timedelta(minutes=settings.BALANCE_INTERVAL_MINUTES * 2):
        return None, stamp + '\n⚠️ Баланс устарел. Обновите его через /click.'
    if not settings.TIMEZONE:
        return None, stamp + '\n⚠️ Укажите CLICK_TIMEZONE для проверки движений.'
    rows = await service._execute_select_command(select(SourceTransaction).where(
        SourceTransaction.user_id == user_id, SourceTransaction.source == queries.SOURCE,
        SourceTransaction.missing_at.is_(None),
        SourceTransaction.occurred_at > settings.from_utc(snapshot.observed_at),
        SourceTransaction.occurred_at <= settings.from_utc(now_utc), SourceTransaction.status != 'failed'))
    relevant = [p for p in rows if not p.account or p.account.endswith(snapshot.last4)]
    if (len({p.account for p in relevant}) > 1 or
            any(not p.account or p.currency != snapshot.currency or p.status != 'completed' or p.direction not in ('in', 'out') or
                p.ambiguous or (p.fee and p.fee_included is None) for p in relevant)):
        return None, stamp + '\n⚠️ Есть спорные движения. Проверьте карту в /click перед расчётом.'
    delta = ZERO
    for payment in relevant:
        delta += payment.amount if payment.direction == 'in' else -payment.amount
        if payment.fee and payment.fee_included is False:
            delta -= payment.fee
    if relevant:
        stamp += f'\nДвижения после проверки · {fmt(delta, snapshot.currency, signed=True)}'
    return snapshot.amount + delta, stamp


def plan_lines(balance, bills, days, currency):
    available = balance - bills
    allowance = daily_allowance(available, days)
    if available < 0:
        return [f'⚠️ До покрытия платежей не хватает {fmt(-available, currency)}',
                f'Лимит на день · {fmt(ZERO, currency)}']
    return [f'Свободно · {fmt(available, currency)}',
            f'🟢 <b>На день · {fmt(allowance, currency)}</b>']


async def render(owner, now):
    """Return personal summary as HTML using the local calendar, with explicit fund source."""
    if not owner.payday:
        return '💰 <b>До зарплаты</b>\n\nВыберите день выплаты. Бот рассчитает лимит и не создаст доход автоматически.'
    currency = owner.currency or BASE_CURRENCY or None
    today = now.date()
    start, end = cycle(today, owner.payday)
    days = (end - today).days
    lines = [f'💰 <b>До зарплаты · {end:%d.%m.%Y}</b>', f'Дней с учётом сегодняшнего · {days}', '']
    if start == today:
        lines.append('Сегодня день выплаты. В прогноз входит только фактический остаток.')
    templates = await list_for(owner.id) if FEATURE_RECURRING else []
    bills, count, overdue = reserve(templates, today, end)
    salaries = await service._execute_select_command(_income_query(owner, now, start).where(Accounting.payday_for == start))
    since = to_utc_naive(datetime.combine(start, time.min))
    if salaries:
        salary = salaries[0]
        since = salary.created_at
        lines.append(f'Выплата {format_local(since, with_year=False)} · {fmt(salary.quantity, currency)}')
        if any(t.operation_type == OperationType.income and t.amount == salary.quantity for t in templates):
            lines.append('⚠️ Есть регулярный доход на ту же сумму. Проверьте /recurring и /history на дубли.')
    if FEATURE_CLICK_SYNC:
        pending = await queries.pending_count(owner.id)
        if pending:
            lines.append(f'⚠️ В /click ждут разбора {pending} платежей. Лимит предварительный.')
    if owner.payday_card:
        card = (await cards(owner.id, currency)).get(owner.payday_card)
        if card is None:
            return '\n'.join(lines + ['⚠️ Выбранная карта отсутствует или неоднозначна. Выберите источник заново.'])
        balance, note = await card_funds(owner.id, card, to_utc_naive(now))
        lines.append(note)
        if balance is None:
            return '\n'.join(lines)
        lines.append(f'По данным Click · {fmt(balance, currency)}')
    else:
        # Do not make a future-dated salary available today. The scheduler posts today's entries at local noon.
        cutoff = to_utc_naive(datetime.combine(today + timedelta(days=1), time.min))
        income, expense = await totals(owner.id, since, cutoff)
        all_income, all_expense = await totals(owner.id, datetime.min, cutoff)
        balance = all_income - all_expense
        lines += [f'В учёте с {to_local(since):%d.%m %H:%M} · +{fmt(income, currency)} / −{fmt(expense, currency)}',
                  f'Общий остаток в учёте на сегодня · {fmt(balance, currency)}']
    if overdue:
        return '\n'.join(lines + ['⚠️ Есть просроченные шаблоны. Проверьте /recurring перед расчётом.'])
    lines += [f'Резерв на регулярные расходы ({count}) · {fmt(bills, currency)}', '']
    lines += plan_lines(balance, bills, days, currency)
    if owner.payday_card:
        lines.append('Оценка по карте. Учтены все запланированные расходы, даже если они оплачиваются с другой карты.')
    return '\n'.join(lines)
