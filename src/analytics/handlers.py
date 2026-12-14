"""/stats: monthly analytics with month navigation and a 12-month dynamics chart."""
import asyncio
import os
import re
import shutil
import tempfile
from decimal import Decimal
from html import escape
from typing import Optional, Tuple

from aiogram import F, Router, types
from aiogram.filters import Command, StateFilter
from aiogram.types import FSInputFile

from clicksync.ui import edit_text
from config import FEATURE_BUDGETS
from money import fmt
from i18n import _, __, i18n
from report.headers import EXPENDITURE, INCOME
from timeutils import local_now, month_range, shift_month
from . import metrics, pages
from .pages import button, screen
from .period import Period
from .charts import draw_monthly, months_between
from .service import expenses_by_category, monthly_totals, totals

router = Router(name='analytics')

_MONTH_RE = re.compile(r'^([0-9]{4})-([0-9]{2})$')
DYNAMICS_MONTHS = 12


def _month_label(year: int, month: int) -> str:
    return f'{month:02d}.{year}'


def _parse_month(raw: str) -> Optional[Tuple[int, int]]:
    match = _MONTH_RE.fullmatch(raw)
    if not match:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12 or year < 2000:
        return None
    now = local_now()
    if (year, month) > (now.year, now.month):  # no future months
        return None
    return year, month


async def _overall_budget_left(user_id: int) -> Optional[Decimal]:
    if not FEATURE_BUDGETS:
        return None
    from budgets.service import budget_statuses
    overall = [s for s in await budget_statuses(user_id) if s.category_id is None]
    return overall[0].left if overall else None


async def render(user_id: int, year: int, month: int) -> Tuple[str, types.InlineKeyboardMarkup]:
    period = Period(year, month, local_now())
    income, expense = await totals(user_id, *period.window())
    lines = [_('📈 Аналитика · {month}').format(month=period.label)]
    if period.current:
        lines.append(_('С начала месяца по {day}').format(day=period.now.strftime('%d.%m')))
    if income or expense:
        lines += ['', _('💰 Доходы: {amount}').format(amount=fmt(income)),
                  _('💸 Расходы: {amount}').format(amount=fmt(expense)),
                  '<b>' + _('Итог за период · {amount}').format(amount=fmt(income - expense, signed=True)) + '</b>']
        if expense:
            lines += ['', _('📆 Средний расход в день: {amount}').format(
                amount=fmt(metrics.average_per_day(expense, period.elapsed)))]
            categories = await expenses_by_category(user_id, *period.window())
            if categories:
                name, amount = max(categories, key=lambda r: (r[1], r[0]))
                lines.append(_('Больше всего · {name} · {amount} ({share})').format(
                    name=escape(pages.name(pages.short(name, 32))), amount=fmt(amount),
                    share=pages.percent(metrics.percent(amount, expense))))
    else:
        lines.extend(['', _('Операций нет.')])

    key = period.key
    nav = []
    if (year, month) > (2000, 1):
        nav.append(button(f'◀ {period.previous.label}', f'm:{period.previous.key}'))
    if not period.current:
        nxt = Period(*shift_month(year, month, 1), period.now)
        if not nxt.current:
            nav.append(button(_('Текущий месяц'), f'm:{period.now:%Y-%m}'))
        nav.append(button(f'{nxt.label} ▶', f'm:{nxt.key}'))
    else:
        nav.append(button(_('🔄 Обновить'), f'm:{key}'))
    rows = [[button(_('🗂 Категории'), f'cats:{key}:0'), button(_('🧾 Операции'), f'largest:{key}:0')],
            [button(_('📊 Сравнить'), f'compare:{key}:0'),
             button(_('📅 План до конца месяца') if period.current else _('📅 Итоги месяца'), f'plan:{key}:0')],
            [button(_('📊 Динамика за 12 месяцев'), f'dyn:{key}')], nav]
    return screen(lines, rows)


async def plan(uid, period):
    income, expense = await totals(uid, *period.window())
    lines = [_('📅 План до конца месяца') if period.current else _('📅 Итоги месяца'), period.label, '',
             _('💰 Доходы: {amount}').format(amount=fmt(income)),
             _('💸 Расходы: {amount}').format(amount=fmt(expense))]
    rate = metrics.savings_rate(income, expense)
    if rate is not None:
        lines.append(_('🏦 Норма сбережений: {rate}%').format(rate=rate))
    lines.append(_('📆 Средний расход в день: {amount}').format(amount=fmt(metrics.average_per_day(expense, period.elapsed))))
    if period.current:
        left = period.days - period.elapsed + 1
        budget = await _overall_budget_left(uid)
        available = income - expense if budget is None else budget
        lines += ['', _('До конца месяца, включая сегодня · {days} дн.').format(days=left),
                  (_('Остаток бюджета · {amount}') if budget is not None else _('Доходы минус расходы · {amount}')).format(
                      amount=fmt(available))]
        if available > 0:
            lines.append('<b>' + _('Ориентир в день · {amount}').format(
                amount=fmt(metrics.daily_allowance(available, left))) + '</b>')
        elif budget is not None:
            lines.append(_('Общий бюджет исчерпан.'))
        else:
            lines.append(_('По записям этого месяца свободного дохода нет.'))
        if expense:
            lines += ['', _('Прогноз при таком темпе · {amount}').format(
                amount=fmt(metrics.forecast(expense, period.elapsed, period.days)))]
        lines += ['', _('Расчёт по записям за месяц. Остаток карты смотрите в «Балансе».')]
    else:
        lines += ['', _('Итог за период · {amount}').format(amount=fmt(income - expense, signed=True))]
    return screen(lines, [[button(_('📊 Сравнить'), f'compare:{period.key}:0')], pages.back(period)])


@router.message(Command('stats'), StateFilter(None))
@router.message(F.text == __('📈 Аналитика'), StateFilter(None))
async def stats_command(message: types.Message):
    now = local_now()
    text, markup = await render(message.from_user.id, now.year, now.month)
    await message.answer(text=text, reply_markup=markup)


@router.callback_query(F.data.startswith('a:m:'))
async def month_handler(callback_query: types.CallbackQuery):
    month = _parse_month(callback_query.data[len('a:m:'):])
    if month is None:
        await callback_query.answer()
        return
    text, markup = await render(callback_query.from_user.id, *month)
    await edit_text(callback_query.message, text=text, reply_markup=markup)
    await callback_query.answer()


_DETAIL = re.compile(r'a:([a-z]+):([0-9]{4}-[0-9]{2}):([0-9]{1,6})(?::([1-9][0-9]{0,9}):([0-9]{1,6}))?')


@router.callback_query(F.data.startswith('a:') & ~F.data.startswith('a:dyn:'))
async def detail(callback: types.CallbackQuery):
    match = _DETAIL.fullmatch(callback.data)
    month = _parse_month(match[2]) if match else None
    if not month or match[1] not in pages.SECTIONS:
        await callback.answer()
        return
    view, page = match[1], int(match[3])
    uid = callback.from_user.id
    period = Period(*month, local_now())
    if view in ('cats', 'sources'):
        result = await pages.categories(uid, period, view, page)
    elif view == 'compare':
        result = await pages.comparison(uid, period, page)
    elif view == 'plan':
        result = await plan(uid, period)
    else:
        category_id, parent = int(match[4] or 0), int(match[5] or 0)
        if category_id > 2147483647:
            await callback.answer()
            return
        result = await pages.purchases(uid, period, view, page, category_id, parent)
    text, markup = result
    await edit_text(callback.message, text=text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data.startswith('a:dyn:'))
async def dynamics_handler(callback_query: types.CallbackQuery):
    last = _parse_month(callback_query.data[len('a:dyn:'):])
    if last is None:
        await callback_query.answer()
        return
    await callback_query.answer()
    first = shift_month(*last, -(DYNAMICS_MONTHS - 1))
    since, _unused = month_range(*first)
    _unused, until = Period(*last, local_now()).window()
    data = await monthly_totals(callback_query.from_user.id, since, until)
    if not data:
        await callback_query.message.answer(_('Операций нет.'))
        return
    lang = i18n.current_locale if i18n.current_locale in INCOME else 'ru'

    directory = tempfile.mkdtemp(prefix='dynamics-')
    path = os.path.join(directory, 'dynamics.png')
    try:
        await asyncio.to_thread(draw_monthly, path, months_between(first, last), data, INCOME[lang], EXPENDITURE[lang])
        caption = _('📊 Доходы и расходы: {first} — {last}').format(first=_month_label(*first), last=_month_label(*last))
        income = sum((r[0] for r in data.values()), metrics.ZERO)
        expense = sum((r[1] for r in data.values()), metrics.ZERO)
        caption = '\n'.join([caption, _('💰 Доходы: {amount}').format(amount=fmt(income)),
                             _('💸 Расходы: {amount}').format(amount=fmt(expense)),
                             _('Итог за период · {amount}').format(amount=fmt(income - expense, signed=True))])
        await callback_query.message.answer_photo(photo=FSInputFile(path), caption=caption)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
