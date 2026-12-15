import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat
from sqlalchemy import select

from accounting.models import Accounting, OperationType
from conftest import make_callback, make_message
from middleware import service as storage, user
from payday import service, tasks
from test_db_layer import OWNER, TEST_PG_URL, db  # noqa: F401
from timeutils import LOCAL_TZ
from test_clicksync_balance_db import T1, _payment, _setup, _two_checks

D = Decimal
pg = pytest.mark.skipif(not TEST_PG_URL, reason='TEST_PG_URL is not set')


@pytest.mark.parametrize('today,day,left,right', [
    ('2026-02-27', 31, '2026-01-31', '2026-02-28'),
    ('2028-02-29', 31, '2028-02-29', '2028-03-31'),
    ('2026-12-31', 1, '2026-12-01', '2027-01-01'),
    ('2026-01-01', 15, '2025-12-15', '2026-01-15'),
])
def test_calendar_boundaries(today, day, left, right):
    assert service.cycle(date.fromisoformat(today), day) == (date.fromisoformat(left), date.fromisoformat(right))


def test_reserve_skips_future_salary_and_stops_before_payday():
    today = date(2026, 12, 12)
    debit = SimpleNamespace(operation_type=OperationType.expenditure, next_date=today, frequency='weekly', anchor_day=0, amount=D(100))
    credit = SimpleNamespace(operation_type=OperationType.income, next_date=today)
    assert service.reserve([debit, credit], today, date(2026, 12, 26)) == (D(200), 2, False)
    debit.next_date -= timedelta(days=1)
    assert service.reserve([debit], today, date(2026, 12, 26)) == (D(0), 0, True)


def test_plan_never_rounds_up_or_spends_money_twice():
    assert '200 000' in service.plan_lines(D('4650000'), D('850000'), 19, 'UZS')[-1]
    assert '3.33' in service.plan_lines(D('10'), D('0'), 3, 'UZS')[-1]
    assert 'не хватает' in service.plan_lines(D('10'), D('50'), 3, 'UZS')[0]


async def test_group_callback_is_silent(harness):
    update = make_callback('pay:day:15')
    group = Chat(id=-555, type='supergroup', title='Test')
    message = update.callback_query.message.model_copy(update={'chat': group})
    cb = update.callback_query.model_copy(update={'message': message})
    await harness.feed(update.model_copy(update={'callback_query': cb}))
    assert harness.session.requests == []


@pg
async def test_configure_payday_and_switch_source_without_creating_income(db, harness):
    await _setup()
    await user.set_currency(OWNER, 'UZS')
    await _two_checks()
    await harness.feed(make_message('/payday'))
    assert 'Выберите день' in harness.session.texts()[-1]
    await harness.feed(make_callback('pay:day:31'))
    assert 'Общий остаток' in harness.session.texts()[-1]
    await harness.feed(make_callback('pay:card:6104'))
    assert (await service.profile(OWNER)).payday_card == '6104'
    await harness.feed(make_callback('pay:ledger'))
    await harness.feed(make_callback('pay:on'))
    owner = await service.profile(OWNER)
    assert (owner.payday, owner.payday_card, owner.payday_digest) == (31, None, True)
    assert not await storage._execute_select_command(select(Accounting))
    await harness.feed(make_callback('pay:day:99'))
    assert (await service.profile(OWNER)).payday == 31


@pg
async def test_card_does_not_double_count_and_refuses_uncertain_estimates(db):
    await _setup()
    await _two_checks()
    snap = (await service.cards(OWNER, 'UZS'))['6104']
    await _payment('50000', datetime(2026, 11, 17, 8, 30))
    await _payment('10000', datetime(2026, 11, 17, 9, 30))
    now = T1 + timedelta(hours=1)
    assert (await service.card_funds(OWNER, snap, now))[0] == D('940000')
    assert (await service.card_funds(OWNER, snap, now + timedelta(days=2)))[0] is None
    await _payment('9000', datetime(2026, 11, 17, 9, 45), direction='unknown')
    assert (await service.card_funds(OWNER, snap, now))[0] is None
    assert await service.cards(OWNER, 'USD') == {}


@pg
async def test_digest_is_opt_in_owner_only_and_restart_safe(db):
    await user.ensure_user(OWNER, None)
    await service.configure(OWNER, day=15)
    now = datetime(2026, 12, 10, 9, 0, tzinfo=LOCAL_TZ)
    bot = SimpleNamespace(send_message=AsyncMock())
    assert not await tasks.send_digest(bot, now)
    await service.configure(OWNER, digest=True)
    assert not await tasks.send_digest(bot, now - timedelta(hours=1))
    assert sorted(await asyncio.gather(tasks.send_digest(bot, now), tasks.send_digest(bot, now))) == [False, True]
    assert not await tasks.send_digest(bot, now + timedelta(minutes=15))
    assert bot.send_message.await_count == 1 and bot.send_message.call_args.kwargs['chat_id'] == OWNER
    tomorrow = now + timedelta(days=1)
    bot.send_message.side_effect = OSError()
    assert not await tasks.send_digest(bot, tomorrow)
    bot.send_message.side_effect = None
    assert await tasks.send_digest(bot, tomorrow)


async def test_worker_heartbeat_retries_while_report_is_loading(monkeypatch):
    from clicksync import worker

    ready = asyncio.Event()
    calls = []

    async def pulse(user):
        calls.append(user)
        if len(calls) == 1:
            raise RuntimeError('database restarting')
        ready.set()

    monkeypatch.setattr(worker, 'TICK', 0.005)
    monkeypatch.setattr(worker.queries, 'heartbeat', pulse)
    task = asyncio.create_task(worker._heartbeat(OWNER))
    try:
        await asyncio.wait_for(ready.wait(), timeout=2)
        assert calls[:2] == [OWNER, OWNER]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pg
async def test_salary_picker_uses_real_income_and_warns_about_recurring(db, harness, monkeypatch):
    from middleware import accounting
    from payday import handlers
    from recurring.service import create
    from test_db_layer import OTHER
    from timeutils import to_utc_naive

    await _setup()
    await user.set_currency(OWNER, 'UZS')
    await service.configure(OWNER, day=15)
    now = datetime(2026, 12, 18, 11, 0, tzinfo=LOCAL_TZ)
    monkeypatch.setattr(handlers, 'local_now', lambda: now)
    await accounting._add_new_category('зарплата', OWNER, 'income')
    category = (await accounting._show_all_categories(OWNER, 'income'))[0].id
    income = await accounting._add_operation(OWNER, category, D(3000000), OperationType.income,
                                             'Тест', to_utc_naive(now - timedelta(days=4)))
    await create(OWNER, category, OperationType.income, D(3000000), None, 'monthly', 15, date(2027, 1, 15), 0)
    await harness.feed(make_callback('pay:income:0'))
    rows = harness.session.requests[-1].reply_markup.inline_keyboard
    choice = rows[0][0].callback_data
    assert choice.endswith(income.hex) and len(choice.encode()) <= 64
    await harness.feed(make_callback(choice))
    summary = harness.session.texts()[-1]
    assert 'Выплата 14.12 11:00' in summary and 'регулярный доход' in summary
    assert 'В учёте с 14.12 11:00' in summary
    scheduled = date(2026, 12, 15)
    assert await service.mark_salary(OWNER, now, scheduled, income)
    assert not await service.mark_salary(OWNER, now + timedelta(days=32), scheduled, income)
    await user.ensure_user(OTHER, None)
    await service.configure(OTHER, day=15)
    assert not await service.mark_salary(OTHER, now, scheduled, income)
    await harness.feed(make_callback('pay:salary:20261215:clear'))
    assert 'Выплата 14.12' not in harness.session.texts()[-1]
    assert await accounting._get_balance(OWNER) == D(3000000)
    [op] = await storage._execute_select_command(select(Accounting))
    assert op.payday_for is None


@pg
async def test_click_status_reports_the_month_until_finish(db, tmp_path):
    from clicksync import handlers, queries
    from test_clicksync import ScriptedClick, NOVEMBER, OCTOBER, adapter

    await _setup()
    await queries.heartbeat(OWNER)
    await queries.mark_started(OWNER)
    click = adapter(ScriptedClick(tmp_path, {'2026.11': NOVEMBER, '2026.10': OCTOBER}))
    click.on_month = lambda day: queries.mark_month(OWNER, day)
    await click.open()
    assert 'импорт за 11.2026' in (await handlers._status())[0]
    await click.older()
    assert 'импорт за 10.2026' in (await handlers._status())[0]
    await queries.mark_finished(OWNER, None)
    assert 'Идёт импорт' not in (await handlers._status())[0]


@pg
async def test_future_salary_is_not_available_before_it_arrives(db):
    from middleware import accounting
    from timeutils import to_utc_naive

    await _setup()
    await user.set_currency(OWNER, 'UZS')
    await service.configure(OWNER, day=15)
    now = datetime(2026, 12, 14, 8, 0, tzinfo=LOCAL_TZ)
    await accounting._add_new_category('доход', OWNER, 'income')
    category = (await accounting._show_all_categories(OWNER, 'income'))[0].id
    await accounting._add_operation(OWNER, category, D(400000), OperationType.income, None, to_utc_naive(now))
    await accounting._add_operation(OWNER, category, D(8000000), OperationType.income, None,
                                    to_utc_naive(now + timedelta(days=1)))
    owner = await service.profile(OWNER)
    assert len(await service.incomes(owner, now)) == 1
    text = await service.render(owner, now)
    assert 'На день · 400 000' in text and '8 400 000' not in text
