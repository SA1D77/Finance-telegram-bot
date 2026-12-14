"""The userbot process: python -m clicksync.worker (the `clicksync` service in docker compose).

Every TICK seconds it reports that it is alive and decides whether to synchronise: when "sync now" was
pressed in the bot, or when CLICK_SYNC_INTERVAL_MIN passed since the last run (unless paused). Any failure
ends the run with an error recorded in sync_state; the next run starts over from the database, which holds
everything needed to resume (periods not completed are read again).
Notifications go to the owner through the accounting bot (Bot API), never from the owner's account.
"""
import asyncio
import logging
import sys
from datetime import date, datetime, timedelta
from typing import Awaitable, Callable, Dict, Optional, Tuple

from config import OWNER_ID, TELEGRAM
from . import balance_queries, card_ledger, card_ui, queries, settings
from .balance import BalanceRejected
from .balance_texts import balances_text, card_name, review_text
from .clickuz import ClickAdapter
from .engine import RunResult, SyncError, run_sync
from .texts import discrepancy_text
from timeutils import utc_now

logger = logging.getLogger('clicksync')

TICK = 30           # seconds between checks of sync_state
RETRY_AFTER = 15    # minutes: an automatic run that failed is retried sooner than the full interval


def is_due(state, now: datetime, interval_minutes: int) -> bool:
    if state is None or state.start_date is None:
        return False
    if state.sync_requested:
        return True     # an explicit request works even while automatic runs are paused
    if state.paused:
        return False
    if state.last_started_at is None:
        return True
    failed = state.last_error is not None and (state.last_finished_at or now) >= state.last_started_at
    wait = min(interval_minutes, RETRY_AFTER) if failed else interval_minutes
    return now - state.last_started_at >= timedelta(minutes=wait)


# Returns whether Telegram accepted the message.
Notifier = Callable[[str, Optional[dict]], Awaitable[bool]]


async def notify_findings(user_id: int, notify: Notifier) -> int:
    """Sends every open discrepancy not yet announced, once (notified_at), with a button to open it.

    Only what Telegram accepted is marked as announced: a failed send is tried again after the next run.
    """
    sent = []
    for d in await queries.unnotified_discrepancies(user_id):
        period = await queries.get_period(user_id, d.period_id)
        transactions = await queries.period_transactions(user_id, d.period_id) if period is not None else []
        tx = await queries.get_transaction(user_id, d.transaction_id) if d.transaction_id else None
        markup = {'inline_keyboard': [[{'text': 'Открыть вопрос', 'callback_data': f'cs:dv:{d.id}'}]]}
        if await notify(discrepancy_text(d, period, transactions, tx), markup):
            sent.append(d.id)
    if sent:
        await queries.mark_notified(user_id, sent)
    return len(sent)


def partial_failure(result: RunResult) -> Optional[str]:
    """A run that went through but left periods unread is not a success: it is retried soon."""
    if not result.periods_failed and not result.periods_incomplete:
        return None
    parts = []
    if result.periods_failed:
        parts.append(f'с ошибкой: {result.periods_failed}')
    if result.periods_incomplete:
        parts.append(f'прочитано не полностью: {result.periods_incomplete}')
    return 'часть периодов не загружена (' + ', '.join(parts) + '), повторю позже. Подробности: /click → ❗ Вопросы'


def balance_due(state, now: datetime, interval_minutes: int, enabled: bool = True) -> bool:
    """A /balance check is due: asked for in the bot (works while paused and with automatic checks off), or the
    interval passed (a failed check is retried after RETRY_AFTER)."""
    if state is None:
        return False
    if state.balance_requested:
        return True
    if not enabled or state.paused:
        return False
    if state.last_balance_at is None:
        return True
    failed = state.last_balance_error is not None
    wait = min(interval_minutes, RETRY_AFTER) if failed else interval_minutes
    return now - state.last_balance_at >= timedelta(minutes=wait)


def review_due(state, local_now: datetime, at: Tuple[int, int]) -> Optional[date]:
    """The local date of a daily review that should be sent now, or None (not yet time, or already sent today).

    Restart-safe: the date sent is stored (sync_state.last_review_on); a review missed while the worker was down
    is sent once when it is back the same day, never for past days."""
    if state is None:
        return None
    today = local_now.date()
    if (local_now.hour, local_now.minute) < at:
        return None
    if state.last_review_on is not None and state.last_review_on >= today:
        return None
    return today


def _timing():
    return dict(grace=timedelta(hours=settings.BALANCE_GRACE_HOURS),
                boundary=timedelta(minutes=settings.BALANCE_BOUNDARY_MINUTES),
                recheck_days=settings.BALANCE_RECHECK_DAYS, to_utc=settings.to_utc, from_utc=settings.from_utc)


async def refresh_intervals(user_id: int) -> Dict[str, int]:
    """New intervals from new snapshots, strong matches of explanations, then every recent interval recomputed."""
    await balance_queries.build_intervals(user_id)
    await balance_queries.auto_match(user_id, settings.to_utc, settings.from_utc)
    return await balance_queries.recompute(user_id, utc_now(), **_timing())


async def check_balance(user_id: int, adapter_factory: Callable[[], Awaitable[ClickAdapter]], notify: Notifier) -> bool:
    """One /balance check. A reply that cannot be read safely is recorded as rejected; nothing is read as zero
    and the snapshots stay as they were. Returns whether a snapshot was stored."""
    previous = await queries.get_state(user_id)
    manual = previous is not None and previous.balance_requested
    requested_at = utc_now()
    error, stored = None, False
    try:
        adapter = await adapter_factory()
        reply, message_id = await adapter.read_balance()
        await balance_queries.save_observation(user_id, requested_at, utc_now(), message_id, reply)
        stored = True
    except BalanceRejected as rejected:
        error = f'ответ Click на /balance не распознан: {rejected}'
        await balance_queries.save_rejection(user_id, requested_at, utc_now(), error)
    except SyncError as failure:
        error = str(failure)
    except (ConnectionError, OSError, asyncio.TimeoutError) as failure:
        error = f'нет связи с Telegram ({type(failure).__name__}), повторю позже'
    except Exception as failure:
        logger.exception('Balance check failed')
        error = f'внутренняя ошибка: {type(failure).__name__}'
    manual = await balance_queries.mark_balance(user_id, error) or manual
    if error and (manual or previous is None or previous.last_balance_error != error):
        await notify(f'⚠️ Проверка баланса Click не удалась: {error}', None)
    if stored:
        try:
            counts = await refresh_intervals(user_id)
        except Exception as failure:
            # A valid bank reply must remain available even if historical reconciliation failed.
            logger.warning('Card reconciliation failed: %s', type(failure).__name__)
            if manual:
                when, snapshots = await balance_queries.latest_balances(user_id)
                text = balances_text(when, snapshots, settings.from_utc)
                await notify(text + '\n\n⚠️ Остаток получен, сверку завершить не удалось. Повторите /balance.', None)
        else:
            await _card_result(user_id, notify, manual, counts)
    return stored


async def _card_result(user_id, notify, manual, counts):
    observed_at, snapshots = await balance_queries.latest_balances(user_id)
    key = None
    if snapshots:
        check = await card_ledger.compare(user_id)
        key = await card_ledger.claim_notice(user_id, check, utc_now())
        if not manual and not key:
            return
        text, markup = card_ui.report(check, prompt=bool(key))
        if not check.cards:
            text = balances_text(observed_at, snapshots, settings.from_utc) + '\n\n' + text
    elif manual:
        text = balances_text(observed_at, snapshots, settings.from_utc)
        markup = {'inline_keyboard': [[card_ui.button('⚖️ Баланс карт', 'cb:list')]]}
    else:
        return
    if manual:
        questions = len(await balance_queries.open_intervals(user_id, utc_now()))
        if questions:
            text += f'\n\nНеясных изменений баланса · {questions}'
        elif not snapshots and not counts.get('uncertain'):
            text += '\n\nНеясных изменений нет.'
        if counts.get('waiting'):
            text += f'\nЖдут отчёта Click · {counts["waiting"]}'
    sent = False
    try:
        sent = await notify(text, markup)
    finally:
        if key and not sent:
            await card_ledger.release_notice(user_id, key)


async def send_review(user_id: int, notify: Notifier, today: date) -> bool:
    """The daily review, at most once a day: the date is claimed first and given back if Telegram refused."""
    claimed = await balance_queries.claim_review(user_id, today)
    if claimed is None:
        return False
    delivered = False
    try:
        now = utc_now()
        active = await balance_queries.open_intervals(user_id, now)
        # Uncertain periods need a warning, not a daily demand to invent an operation.
        asked = [i for i in active if i.status == 'unexplained' or i.notified_at is None]
        if not asked:
            delivered = True
            return True
        asked.sort(key=lambda i: getattr(i, 'notified_at', None) is not None)
        others = await balance_queries.other_intervals(user_id, now)
        rows = []
        for i in asked[:8]:
            mark = '⚠️' if i.status == 'uncertain' else '❓'
            label = f'{mark} {card_name(i.last4, i.card)} · {settings.from_utc(i.end_at):%d.%m %H:%M}'
            rows.append([{'text': label, 'callback_data': f'cb:v:{i.id}'}])
        rows.append([{'text': '⚖️ Все проверки', 'callback_data': 'cb:list'}])
        delivered = await notify(review_text(asked, others, settings.from_utc), {'inline_keyboard': rows})
        if delivered:
            await balance_queries.mark_intervals_notified(user_id, [i.id for i in asked[:8]])
        return delivered
    finally:
        if not delivered:
            await balance_queries.release_review(user_id, today, claimed)


async def run_once(user_id: int, adapter_factory: Callable[[], Awaitable[ClickAdapter]], notify: Notifier,
                   today, user_currency: Optional[str]) -> Optional[RunResult]:
    """One synchronisation with its bookkeeping. Returns None when it failed (the error is stored)."""
    previous = await queries.get_state(user_id)
    await queries.mark_started(user_id)
    pending_before = await queries.pending_count(user_id)
    result, error, partial = None, None, False
    try:
        adapter = await adapter_factory()
        result = await run_sync(adapter, queries.DbStore(user_id), today, settings.OVERLAP_DAYS)
        await queries.auto_link_exact(user_id, user_currency, settings.to_utc)
        await queries.check_ledger(user_id, user_currency)
        error = partial_failure(result)
        partial = error is not None
    except SyncError as failure:
        error = str(failure)
    except (ConnectionError, OSError, asyncio.TimeoutError) as failure:
        error = f'нет связи с Telegram ({type(failure).__name__}), повторю позже'
    except Exception as failure:     # never let one bad run stop the process
        logger.exception('Sync run failed')
        error = f'внутренняя ошибка: {type(failure).__name__}'
    await queries.mark_finished(user_id, error, partial)

    new = await queries.pending_count(user_id) - pending_before
    if new > 0:
        await notify(f'🧾 Из Click загружено новых платежей: {new}. Разобрать: /click', None)
    if error and (previous is None or previous.last_error != error):   # the same failure is reported once
        await notify(f'⚠️ Синхронизация с Click не удалась: {error}', None)
    await notify_findings(user_id, notify)
    if result is not None and settings.TIMEZONE:
        try:    # new payments may explain (or match explanations of) balance intervals
            await refresh_intervals(user_id)
        except Exception:
            logger.exception('Balance intervals not refreshed')
    return result


def _bot_notifier() -> Notifier:
    from aiogram import Bot
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.types import InlineKeyboardMarkup

    bot = Bot(token=TELEGRAM, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    async def notify(text: str, markup: Optional[dict]) -> bool:
        try:
            await bot.send_message(OWNER_ID, text, reply_markup=InlineKeyboardMarkup.model_validate(markup) if markup else None)
        except Exception as failure:
            logger.warning('Notification not sent: %s', type(failure).__name__)
            return False
        return True

    return notify


async def _user_currency(user_id: int) -> Optional[str]:
    from config import BASE_CURRENCY
    from middleware.user import get_settings
    _locale, currency = await get_settings(user_id)
    return currency or BASE_CURRENCY or None


async def _heartbeat(user_id: int) -> None:
    """Keep reporting liveness while Click takes several minutes to prepare an export."""
    while True:
        try:
            await queries.heartbeat(user_id)
        except Exception as error:
            logger.warning('Heartbeat failed: %s', type(error).__name__)
        await asyncio.sleep(TICK)


async def main() -> int:
    logging.basicConfig(level=logging.INFO)
    if OWNER_ID is None:
        logger.critical('OWNER_ID is not set')
        return 1
    try:
        settings.zone()
        settings.api_credentials()
        review_at = settings.review_time()
    except settings.ConfigError as error:
        logger.critical('%s', error)
        return 1
    from .telethon_port import TelethonPort, make_client
    client = make_client()
    notify = _bot_notifier()
    port: Optional[TelethonPort] = None

    async def adapter_factory() -> ClickAdapter:
        nonlocal port
        if not client.is_connected():
            await client.connect()
            port = None
        if not await client.is_user_authorized():
            raise SyncError('Telegram-сессия не авторизована. Выполните вход: python -m clicksync.login (см. CLICK.md).')
        if port is None:
            if (await client.get_me()).id != OWNER_ID:
                raise SyncError('Сессия принадлежит не владельцу бота. Синхронизация остановлена.')
            port = TelethonPort(client, settings.BOT)
            await port.start()
        return ClickAdapter(port, settings.profile(), download_dir=settings.DATA_DIR / 'reports',
                            step_delay=settings.STEP_DELAY, reply_timeout=settings.REPLY_TIMEOUT,
                            file_timeout=settings.FILE_TIMEOUT, on_month=lambda day: queries.mark_month(OWNER_ID, day))

    logger.info('Click sync worker started')
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_heartbeat(OWNER_ID))
        await _poll(client, adapter_factory, notify, review_at)


async def _poll(client, adapter_factory, notify, review_at):
    while True:
        try:
            await queries.ensure_state(OWNER_ID)
            state = await queries.get_state(OWNER_ID)
            if state and state.balance_requested:
                # A manual check should not wait behind a multi-month payment import.
                await check_balance(OWNER_ID, adapter_factory, notify)
                state = await queries.get_state(OWNER_ID)
            if is_due(state, utc_now(), settings.INTERVAL_MINUTES):
                today = datetime.now(settings.zone()).date()
                result = await run_once(OWNER_ID, adapter_factory, notify, today, await _user_currency(OWNER_ID))
                if result is not None:
                    logger.info('Sync done: %d periods, %d new, %d updated', len(result.visited), result.inserted, result.updated)
                state = await queries.get_state(OWNER_ID)
            if balance_due(state, utc_now(), settings.BALANCE_INTERVAL_MINUTES, settings.BALANCE_ENABLED):
                stored = await check_balance(OWNER_ID, adapter_factory, notify)
                logger.info('Balance check: %s', 'stored' if stored else 'not stored')
            day = review_due(state, datetime.now(settings.zone()).replace(tzinfo=None), review_at)
            if settings.BALANCE_ENABLED and day is not None:
                await send_review(OWNER_ID, notify, day)
        except Exception as failure:    # database restarting and the like: try again on the next tick
            logger.warning('Worker tick failed: %s', type(failure).__name__)
            try:
                await client.disconnect()
            except Exception:
                pass
        await asyncio.sleep(TICK)


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
