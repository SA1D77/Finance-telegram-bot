"""Integration tests for the personal version. All rows come from synthetic reports."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select, update

from accounting.models import Accounting, OperationType
from clicksync import balance_queries as bq, batches, queries, settings
from clicksync.models import SourceTransaction as Tx
from conftest import make_callback
from middleware import accounting, service, user
from statements import handlers as statements
from test_clicksync_balance_db import _setup, _two_checks, _interval, TIMING, LATER, T1
from test_db_layer import db, OWNER, OTHER, TEST_PG_URL  # noqa: F401
from test_finance_review import PAYMENT, LOCAL, sync, notice, record_notice
import money

pytestmark = pytest.mark.skipif(not TEST_PG_URL, reason='TEST_PG_URL is not set')


async def setup():
    category = await _setup()
    await user.set_currency(OWNER, 'UZS')
    money.set_currency('UZS')
    return category


async def operations():
    return await service._execute_select_command(select(Accounting).where(Accounting.user_id == OWNER))


async def prepared():
    category = await setup()
    await sync(PAYMENT, replace(PAYMENT, amount=D('2400'), occurred_at=LOCAL + timedelta(hours=1)),
               replace(PAYMENT, direction='unknown', occurred_at=LOCAL + timedelta(hours=3)),
               replace(PAYMENT, status='failed', occurred_at=LOCAL + timedelta(hours=4)),
               replace(PAYMENT, account='TEST***9999', occurred_at=LOCAL + timedelta(hours=5)))
    [group] = await batches.groups(OWNER, 'UZS')
    anchor = group[0].id
    rows = await batches.preview(OWNER, 'UZS', anchor)
    assert len(rows) == 2
    return anchor, category, batches.signature(rows, category)


async def test_atomic_confirmation_concurrent_and_reversible(db):
    args = await prepared()
    assert await batches.groups(OTHER, 'UZS') == []
    assert await batches.groups(OWNER, 'USD') == []
    assert not await batches.preview(OTHER, 'UZS', args[0])
    results = await asyncio.gather(*(batches.confirm(OWNER, 'UZS', *args) for _ in range(2)))
    [recorded] = [r for r in results if r is not None]
    assert recorded[:2] == (2, D('52400'))
    assert await accounting._get_balance(OWNER) == D('-52400')
    assert not await batches.undo(OTHER, args[1], recorded[2])
    assert await batches.undo(OWNER, args[1], recorded[2])
    assert not await batches.undo(OWNER, args[1], recorded[2])
    assert not await batches.confirm(OWNER, 'UZS', *args)  # stale confirmation after undo
    assert await operations() == []
    assert await queries.pending_count(OWNER) == 4


async def test_undo_does_not_delete_edited_rows(db):
    args = await prepared()
    _, _, token = await batches.confirm(OWNER, 'UZS', *args)
    op = (await operations())[0]
    await service._execute_insert_update_delete_command(update(Accounting).where(Accounting.id == op.id).values(comment='изменено'))
    assert not await batches.undo(OWNER, args[1], token)
    assert len(await operations()) == 2


async def test_changed_payment_or_existing_receipt_blocks_batch(db):
    args = await prepared()
    await service._execute_insert_update_delete_command(update(Tx).where(Tx.id == args[0]).values(amount=D('100')))
    assert not await batches.confirm(OWNER, 'UZS', *args)
    assert await operations() == []
    await service._execute_insert_update_delete_command(update(Tx).where(Tx.id == args[0]).values(amount=D('50000')))
    await record_notice(args[1])
    assert not await batches.confirm(OWNER, 'UZS', *args)
    assert len(await operations()) == 1


async def test_group_bot_flow_requires_explicit_confirmation(db, harness):
    args = await prepared()
    harness.settings['currency'] = 'UZS'

    async def tap(action):
        await harness.feed(make_callback(action))
        response = harness.session.requests[-1]
        assert response.text
        return [button.callback_data for row in response.reply_markup.inline_keyboard for button in row]

    pick = (await tap('cg:list:0'))[0]
    choice = (await tap(pick))[0]
    [save] = [d for d in await tap(choice) if d.startswith('cg:save:')]
    assert str(args[1]) in save and len(save.encode()) <= 64
    assert await operations() == []
    undo = (await tap(save))[0]
    assert len(await operations()) == 2
    await tap(undo)
    assert await operations() == []


async def test_statement_two_real_purchases_and_replays(db):
    category = await setup()
    body = notice('➖') + '\n' + notice('➖')
    items = (await statements._prepare(OWNER, body))['items']
    results = await asyncio.gather(*(statements._save(OWNER, items[0], category) for _ in range(2)))
    assert sorted(results) == [False, True]
    assert await statements._save(OWNER, items[1], category)
    assert (await statements._prepare(OWNER, body))['items'] == []
    assert len(await operations()) == 2
    assert len((await statements._prepare(OWNER, notice('➖').replace('6104', '9999')))['items']) == 1


async def test_unknown_and_wrong_sign_never_automatically_claim_an_expense(db):
    category = await setup()
    await record_notice(category)
    await sync(replace(PAYMENT, direction='unknown'))
    assert not await queries.auto_link_exact(OWNER, 'UZS', settings.to_utc)
    await sync(replace(PAYMENT, direction='in'))
    tx = await queries.next_pending(OWNER)
    assert not await queries.link(OWNER, tx.id, (await operations())[0].id)
    assert await queries.pending_count(OWNER) == 1


async def test_two_identical_candidates_never_auto_claim_the_first(db):
    category = await setup()
    await record_notice(category)
    await accounting._add_operation(OWNER, category, PAYMENT.amount, OperationType.expenditure, PAYMENT.description,
                                    settings.to_utc(LOCAL))
    await sync(PAYMENT)
    assert await queries.auto_link_exact(OWNER, 'UZS', settings.to_utc) == 0
    assert await queries.pending_count(OWNER) == 1


async def test_reappearing_payment_resumes_explanation_without_double_count(db):
    category = await setup()
    await _two_checks()
    await bq.recompute(OWNER, LATER, **TIMING)
    interval = await _interval()
    operation = bq.operation_values(PAYMENT.amount, OperationType.expenditure, 'Тест', T1, None, None, None)
    await bq.explain(OWNER, interval.id, 'reappear', 'expense', 'out', PAYMENT.amount, category, operation)
    # A completely empty report is suspect. Keep another card so this is a real disappearance.
    other = replace(PAYMENT, account='TEST***8888', amount=D('500'))
    for payments in ([PAYMENT], [], [PAYMENT]):
        await sync(*payments, other)
        await bq.auto_match(OWNER, settings.to_utc, settings.from_utc)
        await bq.recompute(OWNER, LATER, **TIMING)
        assert (await _interval()).remaining == 0
        assert not await bq.open_intervals(OWNER, LATER)
        assert len(await operations()) == 1


async def test_receipt_received_while_click_card_is_open(db, harness):
    category = await setup()
    harness.settings['currency'] = 'UZS'
    await sync(PAYMENT)
    tx = await queries.next_pending(OWNER)
    await record_notice(category)
    await harness.feed(make_callback(f'cs:c:{tx.id}:{category}'))
    preview = harness.session.requests[-1]
    assert 'уже есть похожая операция' in preview.text
    [separate] = [b.callback_data for row in preview.reply_markup.inline_keyboard for b in row
                  if b.callback_data.startswith('cs:add:')]
    assert len(separate.encode()) <= 64 and len(await operations()) == 1
    assert await queries.pending_count(OWNER) == 1
    await harness.feed(make_callback(separate))
    assert len(await operations()) == 2
    assert await queries.pending_count(OWNER) == 0


async def test_foreign_payment_never_silently_changes_unit(db, monkeypatch):
    from clicksync import handlers

    await setup()
    for module in (handlers, statements):
        monkeypatch.setattr(module, 'currencies_active', lambda: False)
    batch = await statements._prepare(OWNER, notice('➖').replace('UZS', 'USD'))
    assert not batch['items'] and batch['unconverted'] == 1
    assert await handlers._amounts(replace(PAYMENT, currency='USD')) is None
    assert not await operations()


@pytest.mark.parametrize('plan', ['goal', 'budget', 'recurring'])
async def test_setup_buttons_cannot_relabel_existing_plans(db, harness, plan):
    from budgets.service import set_budget
    from goals.service import create as create_goal
    from recurring.service import create as create_recurring

    category = await setup()
    if plan == 'goal':
        await create_goal(OWNER, 'Поездка', D('900000'), None)
    elif plan == 'budget':
        await set_budget(OWNER, None, D('2000000'))
    else:
        await create_recurring(OWNER, category, OperationType.expenditure, D('70000'), None,
                               'monthly', 5, LOCAL.date().replace(day=5), 0)
    harness.settings['currency'] = 'UZS'
    for button in ('cur:USD', 'onb:cur:USD'):
        await harness.feed(make_callback(button))
        assert harness.session.requests[-1].show_alert
        assert (await user.get_settings(OWNER))[1] == 'UZS'
    assert await user.set_currency(OWNER, 'UZS')
    await user.ensure_user(OTHER, None)
    assert await user.set_currency(OTHER, 'USD')
