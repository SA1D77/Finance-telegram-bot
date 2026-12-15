"""Owner-only preview, category selection, confirmation and undo for merchant groups."""
from html import escape

from aiogram import F, Router, types

from budgets.notify import schedule_budget_check
from config import OWNER_ID
from middleware.accounting import _get_category, _show_all_categories
from money import current_currency, fmt
from telegram.buttons import category_grid
from . import batches, queries
from .ui import edit_text

router = Router(name='click_batches')
router.callback_query.filter(F.from_user.id == OWNER_ID)
PAGE = 6


def button(text, data):
    return types.InlineKeyboardButton(text=text, callback_data=data)


async def show(callback, text, rows):
    await callback.answer()
    await edit_text(callback.message, text=text, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows))


def summary(rows):
    tx = rows[0]
    lines = [f'📦 <b>{escape(tx.description)}</b> · ••••{tx.account[-4:]}', '']
    lines += [f'{p.occurred_at:%d.%m.%Y %H:%M}   −{fmt(p.amount)}' for p in rows]
    lines += ['', f'<b>Расходы ({len(rows)}) · {fmt(sum(p.amount for p in rows))}</b>']
    return '\n'.join(lines)


@router.callback_query(F.data.regexp(r'^cg:list:[0-9]{1,6}$'))
async def listing(callback: types.CallbackQuery):
    page = int(callback.data.split(':')[-1])
    groups = await batches.groups(OWNER_ID, current_currency())
    page = min(page, max(0, (len(groups) - 1) // PAGE))
    rows = [[button(f'{g[0].description[:30]} · ••••{g[0].account[-4:]} · {len(g)} шт.', f'cg:pick:{g[0].id}')]
            for g in groups[page * PAGE:(page + 1) * PAGE]]
    text = ('📦 <b>Покупки по продавцам</b>\n\nВыберите продавца. Покажу до 10 покупок с одной карты перед записью.'
            if rows else 'Нет групп из двух и более покупок в валюте учёта. Остальные платежи можно разобрать по одному.')
    nav = []
    if page:
        nav.append(button('◀️', f'cg:list:{page - 1}'))
    if (page + 1) * PAGE < len(groups):
        nav.append(button('▶️', f'cg:list:{page + 1}'))
    if nav:
        rows.append(nav)
    rows.append([button('⬅️ К Click', 'cs:home')])
    await show(callback, text, rows)


@router.callback_query(F.data.regexp(r'^cg:pick:[0-9]{1,10}$'))
async def pick(callback: types.CallbackQuery):
    anchor = int(callback.data.split(':')[-1])
    payments = await batches.preview(OWNER_ID, current_currency(), anchor)
    if not payments:
        await show(callback, 'Список изменился или есть возможные совпадения с учётом. Проверьте платежи отдельно.',
                   [[button('🧾 По одному', 'cs:q')], [button('⬅️ Назад', 'cg:list:0')]])
        return
    categories = await _show_all_categories(OWNER_ID, 'expense')
    remembered = await queries.remembered_category(OWNER_ID, payments[0].description, 'expense')
    categories = sorted(categories, key=lambda c: c.id != remembered)
    rows = category_grid(categories, f'cg:cat:{anchor}:')
    if categories and categories[0].id == remembered:
        rows[0][0] = button(f'⭐ {categories[0].name.capitalize()}', rows[0][0].callback_data)
    rows.append([button('⬅️ Назад', 'cg:list:0')])
    await show(callback, summary(payments) + '\n\nВыберите категорию для этих покупок.', rows)


@router.callback_query(F.data.regexp(r'^cg:cat:[0-9]{1,10}:[0-9]{1,10}$'))
async def category(callback: types.CallbackQuery):
    anchor, category_id = map(int, callback.data.split(':')[2:])
    payments = await batches.preview(OWNER_ID, current_currency(), anchor)
    chosen = await _get_category(category_id, OWNER_ID)
    if not payments or not chosen or chosen.kind not in (None, 'expense'):
        await callback.answer('Список изменился. Откройте /click заново.', show_alert=True)
        return
    key = batches.signature(payments, category_id)
    rows = [[button('✅ Записать расходы', f'cg:save:{anchor}:{category_id}:{key}')],
            [button('⬅️ Выбрать другую категорию', f'cg:pick:{anchor}'), button('Отмена', 'cg:list:0')]]
    await show(callback, summary(payments) + f'\nКатегория · {escape(chosen.name)}\n\nЗаписать все эти покупки?', rows)


@router.callback_query(F.data.regexp(r'^cg:save:[0-9]{1,10}:[0-9]{1,10}:[a-f0-9]{16}$'))
async def save(callback: types.CallbackQuery):
    anchor, category_id, digest = callback.data.split(':')[2:]
    result = await batches.confirm(OWNER_ID, current_currency(), int(anchor), int(category_id), digest)
    if not result:
        await callback.answer('Список изменился или уже записан. Проверьте /click.', show_alert=True)
        return
    count, total, token = result
    await show(callback, f'✅ Записано покупок · {count}\nОбщая сумма · {fmt(total)}',
               [[button('↩️ Отменить всю группу', f'cg:undo:{category_id}:{token}')],
                [button('📦 Другие продавцы', 'cg:list:0'), button('К Click', 'cs:home')]])
    await schedule_budget_check(OWNER_ID)


@router.callback_query(F.data.regexp(r'^cg:undo:[0-9]{1,10}:[a-f0-9]{14}$'))
async def undo(callback: types.CallbackQuery):
    category_id, token = callback.data.split(':')[2:]
    if not await batches.undo(OWNER_ID, int(category_id), token):
        await callback.answer('Группа уже изменилась. Ничего не удалено. Проверьте /history.', show_alert=True)
        return
    await show(callback, '↩️ Запись отменена. Все покупки снова ждут разбора.',
               [[button('📦 По продавцам', 'cg:list:0'), button('К Click', 'cs:home')]])
    await schedule_budget_check(OWNER_ID)
