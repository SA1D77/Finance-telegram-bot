"""Проверки для SA1D77/Finance-telegram-bot, main 8a617dc и PR №7 2d7e714.

Скопируйте файл в tests/ чистой копии проекта. Запуск из корня проекта
    python -m pytest -q -rs tests/test_finance_review.py

Используются tests/conftest.py и тестовые функции самого проекта. Для проверок с БД
задайте TEST_PG_URL отдельного тестового PostgreSQL с правом создавать базы, как в CI.
Для времени используйте TIMEZONE=Asia/Tashkent и CLICK_TIMEZONE=Asia/Tashkent.
Все примеры вымышленные. Сетевых запросов к Telegram, банку или Click нет.
Проверки задают ожидаемое поведение. Ошибки до исправления кода намеренно видны.
"""
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from aiogram.types import Chat

import money
import test_clicksync_balance_db as balances
from accounting.models import OperationType
from backup import tasks as backup_tasks
from clicksync import balance_queries as bq
from clicksync import engine, queries, settings
from clicksync.core import ParsedTx, PeriodReport
from clicksync.models import SourceTransaction
from conftest import USER_ID, make_callback, make_message
from middleware import accounting, user
from statements import handlers as statements
from test_clicksync_db import OneReport
from test_db_layer import OWNER, TEST_PG_URL, db  # noqa: F401

pg = pytest.mark.skipif(not TEST_PG_URL, reason='Для этого теста нужна TEST_PG_URL')
D = Decimal
DAY = date(2026, 11, 16)
LOCAL = datetime(2026, 11, 16, 12, 34, 41)
SHOP = 'TEST SHOP'
CARD = 'TEST***6104'
PAYMENT = ParsedTx(amount=D('50000'), direction='out', status='completed',
                   occurred_at=LOCAL, currency='UZS', description=SHOP, account=CARD)


def notice(sign):
    return f"{sign} 50'000 UZS\n🔹 {SHOP}\n💳 {CARD}\n🕘 12:34 16.11.2026\n✅ Успешно"


async def sync(*transactions):
    report = PeriodReport(date(2026, 11, 1), date(2026, 11, 30), list(transactions))
    result = await engine.run_sync(OneReport(report), queries.DbStore(OWNER), DAY, 7)
    assert result.periods_ok == 1 and not result.periods_failed


async def record_notice(category_id):
    money.set_currency('UZS')
    batch = await statements._prepare(OWNER, notice('➖'))
    assert len(batch['items']) == 1
    await statements._save(OWNER, batch['items'][0], category_id)


async def test_backup_destination_is_private(harness, monkeypatch):
    """Владелец получает копию только в личном чате. Допустимо отклонить запрос из группы."""
    queued = []

    async def record_destination(chat_id=None):
        queued.append(chat_id)
        return True

    monkeypatch.setattr(backup_tasks, 'queue_backup', record_destination)
    update = make_message('/backup')
    group = Chat(id=-123456789, type='group', title='Тест')
    message = update.message.model_copy(update={'chat': group})
    await harness.feed(update.model_copy(update={'message': message}))
    assert all(target in (None, USER_ID) for target in queued), f'Адресат в очереди резервных копий {queued}'


@pg
async def test_notice_then_click_is_one_expense(db):
    """Контрольный сценарий. Сначала уведомление, затем отчёт с точностью до секунды."""
    category = await balances._setup()
    await record_notice(category)
    await sync(PAYMENT)
    assert await queries.auto_link_exact(OWNER, 'UZS', settings.to_utc) == 1
    assert await queries.pending_count(OWNER) == 0
    assert await accounting._get_balance(OWNER) == D('-50000')


@pg
async def test_click_then_notice_is_one_expense(db):
    """В обратном порядке та же оплата не должна попасть в обычную очередь повторно."""
    category = await balances._setup()
    money.set_currency('UZS')
    await sync(PAYMENT)
    tx = await queries.next_pending(OWNER)
    result = await queries.deliver(OWNER, tx.id, category, tx.amount, OperationType.expenditure,
                                   tx.description, settings.to_utc(tx.occurred_at))
    assert result == 'ok'
    batch = await statements._prepare(OWNER, notice('➖'))
    if batch['items']:
        # Обычный выбор категории для предложенной оплаты.
        await statements._save(OWNER, batch['items'][0], category)
    assert await accounting._get_balance(OWNER) == D('-50000')


@pg
async def test_refund_same_minute_is_not_a_duplicate(db):
    """Отдельно пересланный возврат отличается от покупки направлением."""
    category = await balances._setup()
    await record_notice(category)
    refund = await statements._prepare(OWNER, notice('➕'))
    assert [item['type'] for item in refund['items']] == ['income'], refund


@pg
async def test_late_income_sign_must_not_silently_match_expense(db):
    """Если знак уточнился позже, связь с расходом нужно снять или показать конфликт."""
    category = await balances._setup()
    await record_notice(category)
    await sync(replace(PAYMENT, direction='unknown'))
    await queries.auto_link_exact(OWNER, 'UZS', settings.to_utc)
    await sync(replace(PAYMENT, direction='in'))
    await queries.auto_link_exact(OWNER, 'UZS', settings.to_utc)
    await queries.check_ledger(OWNER, 'UZS')
    [tx] = await queries.all_transactions(OWNER)
    assert tx.direction == 'in'
    questions = await queries.open_discrepancies(OWNER)
    assert tx.delivery == 'new' or any(q.transaction_id == tx.id for q in questions), (
        tx.direction, tx.delivery, await accounting._get_balance(OWNER), questions)


@pg
async def test_currency_change_does_not_relabel_history(db, harness):
    """Смена валюты отображения не должна превращать 100 000 сум в 100 000 долларов."""
    category = await balances._setup()
    await user.set_currency(OWNER, 'UZS')
    harness.settings['currency'] = 'UZS'
    await accounting._add_operation(OWNER, category, D('100000'), OperationType.expenditure)
    await harness.feed(make_callback('cur:USD'))
    _, code = await user.get_settings(OWNER)
    current = await accounting._get_balance(OWNER)
    assert (code, current) != ('USD', D('-100000')), money.fmt(current, code)


@pg
async def test_equal_inflow_and_outflow_refresh_both_totals(db):
    """Итоговый баланс не меняется, но поступления и списания должны обновиться."""
    await balances._setup()
    await balances._two_checks(closing='1000000')
    await bq.recompute(OWNER, balances.LATER, **balances.TIMING)
    await sync(PAYMENT, replace(PAYMENT, direction='in', occurred_at=LOCAL + timedelta(hours=1)))
    await bq.recompute(OWNER, balances.LATER, **balances.TIMING)
    interval = await balances._interval()
    assert (interval.incoming, interval.outgoing) == (D('50000'), D('50000'))


@pg
@pytest.mark.skipif(not hasattr(SourceTransaction, 'missing_at'), reason='Проверка механизма исчезновения платежей из PR №7')
async def test_missing_match_does_not_ask_for_the_same_expense_twice(db):
    """Платёж исчез после сопоставления. Уже записанную сумму нельзя заново предлагать как неизвестную."""
    category = await balances._setup()
    await balances._two_checks(closing='950000')
    await bq.recompute(OWNER, balances.LATER, **balances.TIMING)
    interval = await balances._interval()
    operation = bq.operation_values(D('50000'), OperationType.expenditure, 'Тест', balances.T1, None, None, None)
    assert await bq.explain(OWNER, interval.id, 'case7', 'expense', 'out', D('50000'), category, operation) == 'ok'
    other = replace(PAYMENT, occurred_at=LOCAL - timedelta(days=5), amount=D('1000'))
    await sync(other, PAYMENT)
    assert await bq.auto_match(OWNER, settings.to_utc, settings.from_utc) == 1
    await bq.recompute(OWNER, balances.LATER, **balances.TIMING)
    assert (await balances._interval()).remaining == 0
    await sync(other)
    assert any(t.missing_at for t in await queries.all_transactions(OWNER))
    await bq.recompute(OWNER, balances.LATER, **balances.TIMING)
    assert await accounting._get_balance(OWNER) == D('-50000')
    questions = await bq.open_intervals(OWNER, balances.LATER)
    assert not questions, [(i.status, i.remaining) for i in questions]
