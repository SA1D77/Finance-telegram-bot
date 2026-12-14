"""Card vs. book at startup and after import. No bank, Telegram or production data."""
import asyncio
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from accounting.models import Accounting, OperationType as Kind
from clicksync import balance_queries as bq, card_ledger as ledger, card_ui, queries, settings, worker
from clicksync.balance import BalanceRejected
from clicksync.engine import SyncError
from clicksync.models import CardOpening, SourceTransaction as Tx
from clicksync.telethon_port import TelethonPort
from conftest import make_callback, make_message
from middleware import accounting, service, user
from test_clicksync_balance import FakeChat, Port, REPLY, adapter
from test_clicksync_balance_db import T0, T1, LATER, TIMING, _setup, _payment, reply
from test_db_layer import OTHER, OWNER, TEST_PG_URL, db  # noqa: F401
from timeutils import utc_now

pg = pytest.mark.skipif(not TEST_PG_URL, reason='TEST_PG_URL is not set')
CARD = 'HAMK***6104'
SECOND = 'HUMO***1234'


async def test_stale_telegram_reply_when_last_message_was_outgoing(tmp_path):
    # The latest outgoing item is filtered out from recent(limit=1). An older bank reply must not win.
    old = SimpleNamespace(id=7, raw_text=REPLY, out=False, buttons=[], document=None)
    previous = SimpleNamespace(id=9, out=True)
    client = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(id=11)),
                             get_messages=AsyncMock(side_effect=lambda entity, limit: [previous, old][:limit]))
    port = TelethonPort(client, 'clickuz')
    with pytest.raises(SyncError, match='не ответил'):
        await adapter(port, tmp_path).read_balance()
    client.send_message.assert_awaited_once_with(None, '/balance')


async def test_unstable_bank_reply_is_not_a_snapshot(tmp_path):
    class Changing(FakeChat):
        async def recent(self, limit=8):
            if self.sent:
                self.messages[-1].text += ' '
            return await super().recent(limit)

    with pytest.raises(SyncError, match='обновляет'):
        await adapter(Changing(REPLY), tmp_path).read_balance()


async def setup():
    category = await _setup()
    assert await user.set_currency(OWNER, 'UZS')
    return category


async def snapshot(at, value, *other, label=CARD):
    await bq.save_observation(OWNER, at, at, 42, reply((label, str(value)), *other))
    return await ledger.compare(OWNER, now=at)


async def record(category, at, amount, card='6104', kind=Kind.expenditure):
    op = await accounting._add_operation(OWNER, category, D(amount), kind, 'Тест', at)
    if card:
        await service._execute_insert_update_delete_command(update(Accounting).where(Accounting.id == op).values(card_last4=card))
    return op


async def start(at=T0, value='1000000'):
    check = await snapshot(at, value)
    opening = await ledger.confirm(OWNER, check.current.id, check.token, now=at)
    assert opening
    return opening


@pg
async def test_initial_gap_has_no_effect_on_income_or_other_cards(db):
    category = await setup()
    before = T0 - timedelta(hours=1)
    await record(category, before, '50000')
    await record(category, before, '20000', '1234')
    await record(category, before, '90000', None)
    screen = await snapshot(T0, '1011111.29')
    assert screen.entries == -50000
    assert screen.difference == D('1061111.29')
    args = (OWNER, screen.current.id, screen.token)
    results = await asyncio.gather(*(ledger.confirm(*args, now=T0) for _ in range(2)))
    [key] = [v for v in results if v]
    assert (await ledger.compare(OWNER, now=T0)).difference == 0
    assert await accounting._get_balance(OWNER) == -160000
    assert not await ledger.undo(OTHER, key)
    assert await ledger.undo(OWNER, key) and not await ledger.undo(OWNER, key)
    assert not await ledger.confirm(*args, now=T0)  # earlier menu after undo
    assert (await ledger.compare(OWNER, now=T0)).difference == screen.difference
    assert len(await service._execute_select_command(select(Accounting))) == 3


@pg
async def test_only_this_card_and_this_window_are_counted(db):
    cat = await setup()
    await start()
    await record(cat, T0, '50000')  # late import, exactly at the checkpoint
    await record(cat, T0 - timedelta(hours=3), '20000')
    await record(cat, T1, '20000')
    await record(cat, T1 + timedelta(seconds=1), '40000')
    await record(cat, T1, '90000', '1234')
    await record(cat, T1, '60000', None)
    await record(cat, T1, '0.25', kind=Kind.income)
    report = await snapshot(T1, '980000.25', (SECOND, '300000'))
    assert report.current.last4 == '6104' and report.difference == 0
    assert report.entries == D('-19999.75')
    assert 'совпадают' in card_ui.report(report)[0]


@pg
async def test_legacy_receipt_own_transfers_and_fees(db):
    cat = await setup()
    await start()
    at = T0 + timedelta(hours=2)
    op = await record(cat, at, '35000', None)
    payment = await _payment('35000', settings.from_utc(at))
    assert await queries.link(OWNER, payment, op)
    transfer = await _payment('15000', settings.from_utc(at), direction='in')
    assert await queries.ignore(OWNER, transfer, own_transfer=True)
    await service._execute_insert_update_delete_command(update(Tx).where(Tx.id == transfer).values(fee=D(200), fee_included=False))
    await _payment('50000', settings.from_utc(at), status='failed')
    await _payment('50000', settings.from_utc(at), missing_at=at)
    check = await snapshot(T1, '979800')
    assert check.entries == -35000 and check.adjustments == 14800 and check.difference == 0
    assert await accounting._get_balance(OWNER) == -35000


@pg
async def test_card_choice_and_wrong_or_reused_suffix(db):
    await setup()
    many = await snapshot(T0, '999', (SECOND, '555'))
    assert not many.current and len(many.cards) == 2
    one = await ledger.compare(OWNER, many.cards[0].id, now=T0)
    await user.ensure_user(OTHER, None)
    assert not await ledger.confirm(OTHER, one.current.id, one.token, now=T0)
    assert await ledger.confirm(OWNER, one.current.id, one.token, now=T0)
    missing = await snapshot(T1, '100')
    assert not missing.current and 'отсутствует' in missing.stale
    collision = await snapshot(T1 + timedelta(seconds=2), '200', ('OTHER***6104', '350'))
    assert not collision.cards and not collision.can_start


@pg
async def test_changed_ledger_new_snapshot_rejection_and_expiry_invalidate_preview(db):
    category = await setup()
    before = await snapshot(T0, '100000')
    await record(category, T0, '75')
    assert not await ledger.confirm(OWNER, before.current.id, before.token, now=T0)
    check = await ledger.compare(OWNER, now=T0)
    assert not await ledger.confirm(OWNER, check.current.id, check.token, now=T0 + timedelta(days=1))
    newer = await snapshot(T1, '110000')
    assert not await ledger.confirm(OWNER, check.current.id, check.token, now=T1)
    await bq.save_rejection(OWNER, T1, T1, 'скрыт')
    assert not await ledger.confirm(OWNER, newer.current.id, newer.token, now=T1)
    shown = await ledger.compare(OWNER, now=T1)
    assert shown.current.amount == 110000 and shown.stale and not shown.can_start
    assert not await service._execute_select_command(select(CardOpening))


@pg
async def test_wait_ask_explain_and_match_late_report_once(db):
    category = await setup()
    await start()
    await snapshot(T1, 950000)
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, T1, **TIMING)
    waiting = await ledger.compare(OWNER, now=T1)
    assert 'Жду' in waiting.uncertain and not ledger.notice_key(waiting)
    await bq.recompute(OWNER, LATER, **TIMING)
    check = await ledger.compare(OWNER, now=T1)
    assert check.issue and check.difference == -50000 and not ledger.notice_key(check)
    assert card_ui.report(check)[1]['inline_keyboard'][0][0]['callback_data'] == f'cb:v:{check.issue.id}'
    op = bq.operation_values(D(50000), Kind.expenditure, 'Тест', T1, None, None, None)
    assert await bq.explain(OWNER, check.issue.id, 'abc', 'expense', 'out', D(50000), category, op) == 'ok'
    assert (await ledger.compare(OWNER, now=T1)).difference == 0
    await _payment(50000, settings.from_utc(T1 - timedelta(hours=2)))
    await bq.auto_match(OWNER, settings.to_utc, settings.from_utc)
    await bq.recompute(OWNER, LATER, **TIMING)
    report = await ledger.compare(OWNER, now=T1)
    assert report.entries == -50000 and report.difference == 0 and not report.issue


@pg
async def test_only_pre_start_questions_for_chosen_card_are_silenced(db):
    await setup()
    await snapshot(T0, 100000, (SECOND, '55000'))
    cards = await snapshot(T1, 90000, (SECOND, '40000'))
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    assert len(await bq.open_intervals(OWNER, LATER)) == 2
    target = await ledger.compare(OWNER, cards.cards[0].id, now=T1)
    key = await ledger.confirm(OWNER, target.current.id, target.token, now=T1)
    [open_gap] = await bq.open_intervals(OWNER, LATER)
    assert open_gap.last4 != target.current.last4
    assert await ledger.undo(OWNER, key)
    assert len(await bq.open_intervals(OWNER, LATER)) == 2


def buttons_of(message):
    return [b.callback_data for row in message.reply_markup.inline_keyboard for b in row]


@pg
async def test_telegram_flow_starts_from_real_reply_and_never_changes_book(db, harness):
    await setup()
    harness.settings['currency'] = 'UZS'
    await queries.heartbeat(OWNER)
    await harness.feed(make_message('📊 Баланс'))
    first = harness.session.requests[-1]
    assert 'в очереди' in first.text and 'ca:refresh' in buttons_of(first)
    assert (await queries.get_state(OWNER)).balance_requested
    notify = AsyncMock(return_value=True)
    factory = AsyncMock(return_value=Port(REPLY))
    assert await worker.check_balance(OWNER, factory, notify)
    assert not (await queries.get_state(OWNER)).balance_requested
    text, markup = notify.await_args.args
    assert '2 244 986.91' in text and '6104' in text and 'точку отсчёта' in text
    ask = markup['inline_keyboard'][0][0]['callback_data']
    await harness.feed(make_callback(ask))
    screen = harness.session.requests[-1]
    assert 'Подтвердить' in str(screen.reply_markup)
    save = buttons_of(screen)[0]
    assert len(save.encode()) <= 64 and save.startswith('ca:save:')
    assert not await service._execute_select_command(select(CardOpening))
    await harness.feed(make_callback(save))
    response = harness.session.requests[-1]
    assert 'совпадают' in response.text and 'Стартовый остаток сохранён' in response.text
    undo = buttons_of(response)[0]
    await harness.feed(make_callback(save))
    assert harness.session.requests[-1].show_alert
    await harness.feed(make_message('📊 Баланс'))
    assert 'По всем записям' in harness.session.texts()[-1] and '2 244 986.91' in harness.session.texts()[-1]
    assert not (await queries.get_state(OWNER)).balance_requested
    await harness.feed(make_callback(undo))
    assert not (await ledger.compare(OWNER)).active_id
    await harness.feed(make_message('/balance'))
    assert (await queries.get_state(OWNER)).balance_requested
    assert not await service._execute_select_command(select(Accounting))


@pg
async def test_service_prompts_once_and_retries_failed_send_and_snooze(db, harness):
    await setup()
    harness.settings['currency'] = 'UZS'
    notify = AsyncMock(side_effect=[False, True])
    factory = AsyncMock(return_value=Port(REPLY))
    for _ in range(3):
        await worker.check_balance(OWNER, factory, notify)
    assert notify.await_count == 2
    await harness.feed(make_callback('ca:later'))
    assert (await queries.get_state(OWNER)).card_snoozed_until > utc_now()
    await worker.check_balance(OWNER, factory, notify)
    assert notify.await_count == 2
    check = await ledger.compare(OWNER)
    assert await ledger.claim_notice(OWNER, check, utc_now() + timedelta(hours=25))


@pg
async def test_failed_bank_response_after_request_keeps_previous_total(db):
    await setup()
    notify = AsyncMock(return_value=True)
    await worker.check_balance(OWNER, AsyncMock(return_value=Port(REPLY)), notify)
    await bq.request_balance(OWNER)
    assert not await worker.check_balance(OWNER, AsyncMock(return_value=Port(BalanceRejected('скрыт'))), notify)
    check = await ledger.compare(OWNER)
    assert 'скрыт' in notify.await_args.args[0]
    assert check.current.amount == D('2244986.91') and check.stale and not check.can_start
    assert 'ca:preview:' not in str(card_ui.report(check))


@pg
async def test_pending_card_movement_sends_one_question_until_resolved(db):
    cat = await setup()
    await start()
    at = T0 + timedelta(hours=1)
    tx = await _payment(50000, settings.from_utc(at))
    await snapshot(T1, 950000)
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, T1, **TIMING)
    check = await ledger.compare(OWNER, now=T1)
    assert check.pending == 1 and check.difference == -50000 and 'cs:q' in str(card_ui.report(check))
    assert await ledger.claim_notice(OWNER, check, T1)
    assert not await ledger.claim_notice(OWNER, check, T1)
    assert await queries.deliver(OWNER, tx, cat, D('50000'), Kind.expenditure, 'OOO SHOP', at) == 'ok'
    check = await ledger.compare(OWNER, now=T1)
    assert not check.pending and not check.difference
    assert not await ledger.claim_notice(OWNER, check, T1)
    assert not (await queries.get_state(OWNER)).card_notice


@pg
async def test_matched_adjustment_or_own_transfer_is_not_doubled(db):
    await setup()
    await start()
    await snapshot(T1, 950000)
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    issue = (await ledger.compare(OWNER, now=T1)).issue
    assert await bq.explain(OWNER, issue.id, 'adj1', 'own_transfer', 'out', D(50000), None, None) == 'ok'
    assert (await ledger.compare(OWNER, now=T1)).difference == 0
    await _payment(50000, settings.from_utc(T0 + timedelta(hours=3)))
    await bq.auto_match(OWNER, settings.to_utc, settings.from_utc)
    await bq.recompute(OWNER, LATER, **TIMING)
    check = await ledger.compare(OWNER, now=T1)
    assert check.adjustments == -50000 and check.difference == 0
    assert await accounting._get_balance(OWNER) == 0


@pg
async def test_owner_can_use_existing_cash_entry_for_card_after_confirmation(db, harness):
    category = await setup()
    harness.settings['currency'] = 'UZS'
    await start()
    at = T0 + timedelta(hours=1)
    candidate = await record(category, at, '50000', None)
    await record(category, at, '50000', '9999')
    await record(category, at, '50000', None, kind=Kind.income)
    await record(category, T0, '50000', None)
    before = await accounting._get_balance(OWNER)
    await snapshot(T1, '950000')
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    item = (await ledger.compare(OWNER, now=T1)).issue
    assert [entry.id for entry in await bq.existing_entries(item)] == [candidate]
    await harness.feed(make_callback(f'cb:v:{item.id}'))
    assert f'cb:have:{item.id}' in buttons_of(harness.session.requests[-2])
    await harness.feed(make_callback(f'cb:have:{item.id}'))
    [pick, _] = buttons_of(harness.session.requests[-1])
    await harness.feed(make_callback(pick))
    [save, _] = buttons_of(harness.session.requests[-1])
    assert save.startswith('cb:b:') and len(save.encode()) <= 64
    assert (await ledger.compare(OWNER, now=T1)).difference == -50000
    await harness.feed(make_callback(save))
    assert 'Связано с записью' in harness.session.requests[-1].text
    await harness.feed(make_callback(save))
    assert harness.session.requests[-1].show_alert
    assert (await ledger.compare(OWNER, now=T1)).difference == 0
    assert await accounting._get_balance(OWNER) == before
    await _payment('50000', settings.from_utc(at))
    assert await bq.auto_match(OWNER, settings.to_utc, settings.from_utc) == 1
    await bq.recompute(OWNER, LATER, **TIMING)
    assert (await ledger.compare(OWNER, now=T1)).difference == 0
    assert not await queries.pending_count(OWNER)
    assert await accounting._get_balance(OWNER) == before


@pg
async def test_existing_record_is_rechecked_after_preview(db):
    category = await setup()
    await start()
    op = await record(category, T1, '50000', None)
    await snapshot(T1, 950000)
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    issue = (await ledger.compare(OWNER, now=T1)).issue
    [entry] = await bq.existing_entries(issue)
    token = bq.entry_token(issue, entry)
    await service._execute_insert_update_delete_command(update(Accounting).where(Accounting.id == op).values(comment='Edited'))
    assert await bq.explain(OWNER, issue.id, token, 'expense', 'out', D(50000), existing_id=op) == 'stale'
    assert not await bq.interval_explanations(OWNER, issue.id)


@pg
async def test_actual_click_time_beats_manual_entry_across_start(db):
    category = await setup()
    await start()
    early = await record(category, T0 + timedelta(minutes=3), '15000', None)
    tx = await _payment('15000', settings.from_utc(T0 - timedelta(minutes=5)))
    assert await queries.link(OWNER, tx, early)
    later = await record(category, T0 - timedelta(minutes=2), '25000', None)
    tx = await _payment('25000', settings.from_utc(T0 + timedelta(minutes=1)))
    assert await queries.link(OWNER, tx, later)
    check = await snapshot(T1, 975000)
    assert check.entries == -25000 and check.difference == 0


@pg
async def test_manual_request_during_background_refresh_is_not_lost(db):
    await setup()
    notify = AsyncMock(return_value=True)

    class InFlight:
        async def read_balance(self):
            await bq.request_balance(OWNER)
            return reply((CARD, '0')), 99

    await worker.check_balance(OWNER, AsyncMock(return_value=InFlight()), notify)
    assert notify.await_count == 1 and '0 сум' in notify.await_args.args[0]
    assert not (await queries.get_state(OWNER)).balance_requested


@pg
async def test_calculation_failure_still_returns_bank_balance(db, monkeypatch):
    await setup()
    await bq.request_balance(OWNER)
    monkeypatch.setattr(worker, 'refresh_intervals', AsyncMock(side_effect=RuntimeError()))
    notify = AsyncMock(return_value=True)
    assert await worker.check_balance(OWNER, AsyncMock(return_value=Port(REPLY)), notify)
    assert 'сверку завершить не удалось' in notify.await_args.args[0]
    assert '2 244 986.91' in notify.await_args.args[0]


@pg
async def test_owner_without_report_start_date_gets_setup_instead_of_silent_wait(db):
    await user.ensure_user(OWNER, None)
    await user.set_currency(OWNER, 'UZS')
    await queries.ensure_state(OWNER)
    await start()
    await snapshot(T1, 950000)
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, T1, **TIMING)
    check = await ledger.compare(OWNER, now=T1)
    assert check.needs_reports and check.difference == -50000
    assert 'cs:start' in str(card_ui.report(check))
    assert await ledger.claim_notice(OWNER, check, T1)
    assert not await ledger.claim_notice(OWNER, check, T1)


@pg
async def test_switching_the_confirmed_card_and_undo_restores_prior_origin(db):
    await setup()
    first = await start()
    report = await snapshot(T1, '1000000', (SECOND, '6455.78'))
    assert report.current.last4 == '6104'
    second = next(s for s in report.cards if s.last4 == '1234')
    selected = await ledger.compare(OWNER, second.id, now=T1)
    key = await ledger.confirm(OWNER, second.id, selected.token, now=T1)
    assert key and not await ledger.undo(OWNER, first)
    assert (await ledger.compare(OWNER, now=T1)).opening.amount == D('6455.78')
    assert await ledger.undo(OWNER, key)
    assert (await ledger.compare(OWNER, now=T1)).opening.last4 == '6104'


async def disputed_fee(closing='948000'):
    category = await setup()
    await start()
    at = T0 + timedelta(hours=2)
    op = await record(category, at, '50000')
    tx = await _payment('50000', settings.from_utc(at))
    assert await queries.link(OWNER, tx, op)
    await service._execute_insert_update_delete_command(update(Tx).where(Tx.id == tx).values(fee=D('1500')))
    await snapshot(T1, closing)
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    return category, (await bq.open_intervals(OWNER, LATER))[0]


@pg
@pytest.mark.parametrize('choice,fees', [('500', '1500'), ('2000', '0')])
async def test_owner_checks_a_fee_range_then_links_an_existing_expense_once(db, choice, fees):
    category, issue = await disputed_fee()
    assert issue.gap_options == [D('-2000'), D('-500')]
    check = await ledger.compare(OWNER, now=T1)
    assert '500–2 000 сум' in card_ui.report(check)[0]
    entry = await record(category, T0 + timedelta(hours=3), choice, None)
    [candidate] = await bq.existing_entries(issue)
    assert candidate.id == entry
    token = bq.entry_token(issue, candidate)
    assert await bq.explain(OWNER, issue.id, token, 'expense', 'out', D(choice), existing_id=entry) == 'ok'
    assert await bq.explain(OWNER, issue.id, token, 'expense', 'out', D(choice), existing_id=entry) == 'duplicate'
    for _i in range(2):
        settled = await bq.get_interval(OWNER, issue.id)
        assert (settled.gap_options, settled.remaining, settled.status, settled.fees) == (None, D(0), 'explained', D(fees))
        result = await ledger.compare(OWNER, now=T1)
        assert result.adjustments == -D(fees) and result.expected == D('948000') and not result.uncertain
        assert len(await service._execute_select_command(select(Accounting))) == 2
        await bq.recompute(OWNER, LATER, **TIMING)


@pg
async def test_partial_not_invented_gap_and_stale_confirm(db):
    _, item = await disputed_fee()
    version = bq.version(item)
    assert await bq.explain(OWNER, item.id, 'bad', 'adjustment', 'out', D('1000')) == 'too_much'
    assert await bq.explain(OWNER, item.id, 'part', 'adjustment', 'out', D('100')) == 'ok'
    updated = await bq.get_interval(OWNER, item.id)
    assert updated.gap_options == [D('-1900'), D('-400')]
    assert await bq.explain(OWNER, item.id, 'old', 'adjustment', 'out', D('400'), expected_version=version) == 'stale'
    assert await bq.explain(OWNER, item.id, 'rest', 'adjustment', 'out', D('1900'), expected_version=bq.version(updated)) == 'ok'
    assert (await ledger.compare(OWNER, now=T1)).difference == 0


@pg
async def test_mixed_direction_is_visible_but_cannot_be_booked_and_can_be_snoozed(db, monkeypatch):
    _, item = await disputed_fee('949000')
    assert item.status == 'uncertain' and item.gap_options == [D('-1000'), D('500')]
    assert await bq.explain(OWNER, item.id, 'test', 'expense', 'in', D('500')) == 'stale'
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, 'utc_now', lambda: LATER)
    await worker.send_review(OWNER, notify, LATER.date())
    assert 'Нужно проверить' in notify.await_args.args[0]
    await worker.send_review(OWNER, notify, LATER.date() + timedelta(days=1))
    assert notify.await_count == 1
    assert await bq.snooze(OWNER, item.id, LATER + timedelta(hours=2))
    assert await bq.open_intervals(OWNER, LATER) == []
    monkeypatch.setattr(worker, 'utc_now', lambda: LATER + timedelta(days=2))
    await worker.send_review(OWNER, notify, LATER.date() + timedelta(days=2))
    assert notify.await_count == 2


@pg
@pytest.mark.parametrize('choice,adjustment', [('20000', '-50000'), ('70000', '0')])
async def test_reversed_payment_only_moves_card_in_the_matching_reading(db, choice, adjustment):
    category = await setup()
    await start()
    await _payment('50000', settings.from_utc(T0 + timedelta(hours=1)), status='reversed')
    await snapshot(T1, '930000')
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    [item] = await bq.open_intervals(OWNER, LATER)
    assert item.gap_options == [D('-70000'), D('-20000')]
    operation = bq.operation_values(D(choice), Kind.expenditure, 'Тест', T1, None, None, None)
    assert await bq.explain(OWNER, item.id, 'confirmed', 'expense', 'out', D(choice), category, operation) == 'ok'
    await bq.recompute(OWNER, LATER, **TIMING)
    check = await ledger.compare(OWNER, now=T1)
    assert check.adjustments == D(adjustment) and check.entries == -D(choice)
    assert not check.uncertain and check.difference == 0


@pg
async def test_click_manual_check_and_daily_review_never_hide_small_shortfall(db, monkeypatch):
    _, issue = await disputed_fee()
    await bq.request_balance(OWNER)
    monkeypatch.setattr(worker, 'utc_now', lambda: LATER)
    monkeypatch.setattr(ledger, 'utc_now', lambda: LATER)
    adapter = AsyncMock()
    adapter.read_balance.return_value = reply((CARD, '948000')), 131
    notify = AsyncMock(return_value=True)
    assert await worker.check_balance(OWNER, AsyncMock(return_value=adapter), notify)
    text, markup = notify.await_args.args
    assert 'Неясных изменений нет' not in text and '500–2 000 сум' in text
    assert markup['inline_keyboard'][0][0]['callback_data'] == f'cb:v:{issue.id}'
    assert await worker.send_review(OWNER, notify, LATER.date())
    assert '500–2 000 сум' in notify.await_args.args[0]
    assert notify.await_count == 2


@pg
async def test_review_retries_exceptions_and_limits_messages(db, monkeypatch):
    _, issue = await disputed_fee()
    monkeypatch.setattr(worker, 'utc_now', lambda: LATER)
    notify = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await worker.send_review(OWNER, notify, LATER.date())
    notify = AsyncMock(return_value=True)
    monkeypatch.setattr(bq, 'open_intervals', AsyncMock(return_value=[issue] * 100))
    assert await worker.send_review(OWNER, notify, LATER.date())
    text, keyboard = notify.await_args.args
    assert len(text) < 4096 and '92' in text and len(keyboard['inline_keyboard']) == 9


@pg
async def test_amount_that_needs_several_reversals_is_not_offered_and_never_settles(db):
    category = await setup()
    await start()
    for hour, amount in ((1, '10000'), (2, '15000')):
        await _payment(amount, settings.from_utc(T0 + timedelta(hours=hour)), status='reversed')
    await snapshot(T1, '930000')
    await bq.build_intervals(OWNER)
    await bq.recompute(OWNER, LATER, **TIMING)
    [item] = await bq.open_intervals(OWNER, LATER)
    assert item.gap_options == [D('-70000'), D('-60000'), D('-55000')]
    operation = bq.operation_values(D('45000'), Kind.expenditure, 'Тест', T1, None, None, None)
    assert await bq.explain(OWNER, item.id, 'part', 'expense', 'out', D('45000'), category, operation) == 'ok'
    await bq.recompute(OWNER, LATER, **TIMING)
    assert (await bq.get_interval(OWNER, item.id)).status == 'uncertain'
    assert len(await service._execute_select_command(select(Accounting))) == 1
