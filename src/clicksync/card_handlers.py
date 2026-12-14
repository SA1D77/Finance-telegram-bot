"""Personal card controls. No callback accepts a balance or a card number supplied by Telegram."""
from datetime import timedelta

from aiogram import F, Router, types
from aiogram.filters import Command, StateFilter

from config import OWNER_ID
from middleware.accounting import _get_balance
from money import fmt
from timeutils import utc_now
from . import balance_queries, card_ledger, card_ui, queries, settings
from .ui import edit_text

router = Router(name='click_card_ledger')
router.message.filter(F.from_user.id == OWNER_ID)
router.callback_query.filter(F.from_user.id == OWNER_ID)


def _markup(data):
    return types.InlineKeyboardMarkup.model_validate(data)


async def dashboard(*, refresh=False):
    """A deliberate balance request queues a bank read. Repeated taps share a recent reply."""
    state = await queries.get_state(OWNER_ID)
    now = utc_now()
    automatic = settings.BALANCE_ENABLED and not (state and state.paused)
    recently_checked = state and state.last_balance_ok_at and now - state.last_balance_ok_at < timedelta(minutes=1)
    if (refresh or (automatic and not recently_checked)) and not (state and state.balance_requested):
        await balance_queries.request_balance(OWNER_ID)
    check = await card_ledger.compare(OWNER_ID)
    text, data = card_ui.report(check)
    if not state or not state.heartbeat_at or now - state.heartbeat_at > timedelta(minutes=3):
        text += '\n\n⚠️ Нет связи с помощником Click. Проверьте сервис clicksync в /click.'
    return text, _markup(data)


@router.message(Command('balance'), StateFilter(None))
async def balance(message: types.Message):
    text, markup = await dashboard(refresh=True)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data == 'ca:rates')
async def equivalents(callback: types.CallbackQuery):
    from telegram.settings_handlers import approx_in

    await callback.answer()
    amount = await _get_balance(OWNER_ID)
    approx = await approx_in(amount)
    await callback.message.answer(f'📚 По всем записям · {fmt(amount)}\n' + (approx or 'Курсы сейчас недоступны.'))


@router.callback_query(F.data == 'ca:refresh')
async def refresh(callback: types.CallbackQuery):
    text, markup = await dashboard(refresh=True)
    await callback.answer('Проверка в очереди. Дождитесь ответа Click.')
    await edit_text(callback.message, text=text, reply_markup=markup)


async def show(callback, view, note=None):
    text, data = view
    await callback.answer()
    await edit_text(callback.message, text=(note + '\n\n' if note else '') + text, reply_markup=_markup(data))


@router.callback_query(F.data.in_({'ca:cards', 'ca:home'}))
async def home(callback: types.CallbackQuery):
    check = await card_ledger.compare(OWNER_ID)
    await show(callback, card_ui.report(check, picker=callback.data == 'ca:cards'))


@router.callback_query(F.data.regexp(r'^ca:(pick|preview):[0-9]{1,10}$'))
async def pick(callback: types.CallbackQuery):
    _, action, value = callback.data.split(':')
    check = await card_ledger.compare(OWNER_ID, int(value))
    if not check.current or (action == 'preview' and not check.can_start):
        await callback.answer('Данные изменились или устарели. Откройте «Баланс» заново.', show_alert=True)
        return
    await show(callback, card_ui.preview(check) if action == 'preview' else card_ui.report(check))


@router.callback_query(F.data.regexp(r'^ca:save:[0-9]{1,10}:[a-f0-9]{18}$'))
async def save(callback: types.CallbackQuery):
    _, _, value, token = callback.data.split(':')
    if not await card_ledger.confirm(OWNER_ID, int(value), token):
        await callback.answer('Остаток уже подтверждён или изменился. Откройте «Баланс» заново.', show_alert=True)
        return
    await show(callback, card_ui.report(await card_ledger.compare(OWNER_ID)), '✅ Стартовый остаток сохранён. История не изменилась.')


@router.callback_query(F.data.regexp(r'^ca:undo:[0-9]{1,10}$'))
async def undo(callback: types.CallbackQuery):
    if not await card_ledger.undo(OWNER_ID, int(callback.data.split(':')[-1])):
        await callback.answer('Эта точка отсчёта уже не используется.', show_alert=True)
        return
    await show(callback, card_ui.report(await card_ledger.compare(OWNER_ID)), '↩️ Последняя точка отсчёта отменена.')


@router.callback_query(F.data == 'ca:later')
async def later(callback: types.CallbackQuery):
    await card_ledger.snooze(OWNER_ID)
    await show(callback, card_ui.report(await card_ledger.compare(OWNER_ID)), '⏰ Отложил вопрос на сутки.')
