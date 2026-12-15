"""Private owner controls. A payday setting never creates a scheduled operation."""
from datetime import datetime
from uuid import UUID

from aiogram import F, Router, types
from aiogram.filters import Command, StateFilter

from clicksync.ui import edit_text
from config import BASE_CURRENCY, FEATURE_CLICK_SYNC, OWNER_ID
from money import fmt
from timeutils import format_local, local_now
from . import service

router = Router(name='payday')
router.message.filter(F.from_user.id == OWNER_ID)
router.callback_query.filter(F.from_user.id == OWNER_ID)


def button(text, action):
    return types.InlineKeyboardButton(text=text, callback_data=f'pay:{action}')


async def income_picker(owner, page):
    now = local_now()
    start, _ = service.cycle(now.date(), owner.payday)
    payments = await service.incomes(owner, now, page)
    text = (f'💵 <b>Зарплата за период с {start:%d.%m.%Y}</b>\n\n'
            'Выберите уже записанный доход. Обзор начнётся с момента зачисления. Баланс останется прежним.')
    if not payments:
        text += '\n\nНет подходящих доходов. Сначала запишите зачисление в учёт.'
    rows = []
    for op in payments[:8]:
        label = f'{format_local(op.created_at, with_year=False)} · {fmt(op.quantity, owner.currency)}'
        if op.comment:
            label += ' · ' + op.comment[:20]
        rows.append([button(('✅ ' if op.payday_for else '') + label, f'salary:{start:%Y%m%d}:{op.id.hex}')])
    nav = []
    if page:
        nav.append(button('◀️', f'income:{page - 1}'))
    if len(payments) > 8:
        nav.append(button('▶️', f'income:{page + 1}'))
    if nav:
        rows.append(nav)
    rows += [[button('Считать с даты по календарю', f'salary:{start:%Y%m%d}:clear')], [button('⬅️ Назад', 'home')]]
    return dict(text=text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))


async def screen(owner, menu='home'):
    if menu == 'day' or not owner.payday:
        text = await service.render(owner, local_now()) if not owner.payday else '📆 Выберите день выплаты зарплаты.'
        text += '\nЕсли такого числа в месяце нет, бот возьмёт последний день.'
        choices = [button(str(day), f'day:{day}') for day in range(1, 32)]
        rows = [choices[i:i + 7] for i in range(0, 31, 7)]
        if owner.payday:
            rows.append([button('⬅️ Назад', 'home')])
    elif menu == 'source':
        cards = await service.cards(owner.id, owner.currency or BASE_CURRENCY)
        text = 'Выберите источник остатка. Суммы по карте и учёту не складываются.'
        if not cards:
            text += ('\nНет однозначно определённых карт в валюте учёта. Обновите баланс в /click.'
                     if FEATURE_CLICK_SYNC else '\nСинхронизация с Click выключена.')
        rows = [[button('📚 Общий остаток в учёте', 'ledger')]]
        rows += [[button(f'💳 ••••{suffix}', f'card:{suffix}')] for suffix in sorted(cards)]
        rows.append([button('⬅️ Назад', 'home')])
    else:
        text = await service.render(owner, local_now())
        rows = [[button('🔄 Обновить', 'home'), button(f'📆 День выплаты · {owner.payday}', 'day')]]
        rows.append([button('💵 Указать зачисление зарплаты', 'income:0')])
        if FEATURE_CLICK_SYNC or owner.payday_card:
            rows.append([button('💳 Выбрать источник остатка', 'source')])
        rows.append([button('🔕 Выключить сводку в 09:00', 'off') if owner.payday_digest
                     else button('🔔 Получать сводку в 09:00', 'on')])
    return dict(text=text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))


@router.message(Command('payday'), StateFilter(None))
async def payday(message: types.Message):
    await message.answer(**await screen(await service.profile(OWNER_ID)))


@router.callback_query(F.data.startswith('pay:'))
async def settings(callback: types.CallbackQuery):
    action = callback.data[4:]
    owner = await service.profile(OWNER_ID)
    if owner.payday and action.startswith('income:') and action[7:].isdigit() and len(action[7:]) <= 5:
        await callback.answer()
        await edit_text(callback.message, **await income_picker(owner, int(action[7:])))
        return
    if owner.payday and action.startswith('salary:'):
        try:
            _, date_str, value = action.split(':')
            scheduled = datetime.strptime(date_str, '%Y%m%d').date()
            operation_id = UUID(value) if value != 'clear' else None
        except ValueError:
            await callback.answer('Обновите экран командой /payday.', show_alert=True)
            return
        if not await service.mark_salary(OWNER_ID, local_now(), scheduled, operation_id):
            await callback.answer('Период или операция изменились. Обновите /payday.', show_alert=True)
            return
    elif action.startswith('day:') and action[4:] in {str(d) for d in range(1, 32)}:
        await service.configure(OWNER_ID, day=int(action[4:]))
    elif action.startswith('card:') and action[5:] in await service.cards(OWNER_ID, owner.currency or BASE_CURRENCY):
        await service.configure(OWNER_ID, card=action[5:])
    elif action == 'ledger':
        await service.configure(OWNER_ID, card='')
    elif action in ('on', 'off') and owner.payday:
        await service.configure(OWNER_ID, digest=action == 'on')
    elif action not in ('home', 'source', 'day'):
        await callback.answer('Обновите экран командой /payday.', show_alert=True)
        return
    await callback.answer()
    await edit_text(callback.message, **await screen(await service.profile(OWNER_ID), action))
