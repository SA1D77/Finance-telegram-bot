"""Short Telegram screens with explicit paths back to the selected month and category page."""
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from i18n import _
from money import fmt
from timeutils import format_local
from . import metrics
from .service import category_totals, expenses_by_category, operation_page

SIZE = 5
SECTIONS = ('cats', 'sources', 'largest', 'recent', 'income', 'latest', 'compare', 'plan')


def button(label, data):
    return InlineKeyboardButton(text=label, callback_data='a:' + data)


def screen(lines, rows):
    return '\n'.join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def short(value, size=64):
    text = ' '.join((value or '').split())
    return text if len(text) <= size else text[:size - 1] + '…'


def name(value):
    return value[:1].upper() + value[1:]


def percent(value):
    return f'{value}%' if value is not None else '—'


def pager(rows, page, count, link):
    last = max(0, (count - 1) // SIZE)
    if not last:
        return
    nav = []
    if page > 0:
        nav.append(button(f'◀ {page}/{last + 1}', link(page - 1)))
    if page < last:
        nav.append(button(f'{page + 2}/{last + 1} ▶', link(page + 1)))
    if nav:
        rows.append(nav)


def back(period):
    return [button(_('↩️ К итогам месяца'), f'm:{period.key}')]


def summary(amount, entries):
    return _('Всего <b>{amount}</b> · операций {n}').format(amount=fmt(amount), n=entries)


async def categories(uid, period, view, page):
    income = view == 'sources'
    data = await category_totals(uid, *period.window(), income)
    page = min(page, max(0, (len(data) - 1) // SIZE))
    total = sum((r.amount for r in data), metrics.ZERO)
    title = _('💰 Источники дохода') if income else _('💸 Категории расходов')
    lines = [f'{title} · {period.label}', summary(total, sum(r.entries for r in data)), '']
    buttons = []
    start = page * SIZE
    target = 'income' if income else 'largest'
    for index, r in enumerate(data[start:start + SIZE], start + 1):
        label = name(short(r.name))
        share = percent(metrics.percent(r.amount, total))
        lines.append(f'{index}. {escape(label)} · {share}\n   <b>{fmt(r.amount)}</b> · ' + _('операций {n}').format(n=r.entries))
        buttons.append(button(f'{index}. {short(label, 15)}', f'{target}:{period.key}:0:{r.id}:{page}'))
    if data:
        lines += ['', _('Нажмите на категорию, чтобы увидеть операции.')]
    else:
        lines.append(_('Операций нет.'))
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    pager(rows, page, len(data), lambda p: f'{view}:{period.key}:{p}')
    if income:
        rows.append([button(_('💸 К расходам'), f'cats:{period.key}:0')])
    else:
        rows.append([button(_('💰 Источники дохода'), f'sources:{period.key}:0')])
    rows.append(back(period))
    return screen(lines, rows)


async def purchases(uid, period, view, page, category_id, parent):
    income = view in ('income', 'latest')
    recent = view in ('recent', 'latest')
    data = await operation_page(uid, *period.window(), income=income, recent=recent, category_id=category_id,
                                offset=page * SIZE, size=SIZE)
    if not data and page:
        return await purchases(uid, period, view, 0, category_id, parent)
    title = _('💰 Поступления') if income else _('🧾 Расходы')
    if category_id and data:
        title += ' · ' + escape(name(short(data[0].category)))
    lines = [f'{title} · {period.label}']
    rows = []
    suffix = f':{category_id}:{parent}' if category_id else ''
    if data:
        lines.extend([summary(data[0].amount, data[0].entries), _('Сначала новые') if recent else _('Сначала крупные')])
        for row in data:
            lines += ['', f'<b>{fmt(row.quantity)}</b> · {format_local(row.created_at, with_year=False)}']
            what = [name(short(row.category))] if not category_id else []
            if row.comment:
                what.append(short(row.comment, 110))
            if what:
                lines.append(escape(' · '.join(what)))
        pager(rows, page, data[0].entries, lambda p: f'{view}:{period.key}:{p}{suffix}')
        other = {'largest': 'recent', 'recent': 'largest', 'income': 'latest', 'latest': 'income'}[view]
        rows.append([button(_('↓ По сумме') if recent else _('↓ По дате'), f'{other}:{period.key}:0{suffix}')])
    else:
        lines += ['', _('Операций нет.')]
    if not category_id:
        rows.append([button(_('💸 К расходам'), f'largest:{period.key}:0') if income else
                     button(_('💰 Поступления'), f'income:{period.key}:0')])
    target = 'sources' if income else 'cats'
    rows += [[button(_('🗂 Категории'), f'{target}:{period.key}:{parent}')], back(period)]
    return screen(lines, rows)


async def comparison(uid, period, page):
    length, old_window, new_window = period.comparison()
    previous = dict(await expenses_by_category(uid, *old_window))
    current = dict(await expenses_by_category(uid, *new_window))
    was = sum(previous.values(), metrics.ZERO)
    now = sum(current.values(), metrics.ZERO)
    delta = metrics.percent(now - was, was)
    limit = len(previous) + len(current)
    items = metrics.compare(current, previous, limit=limit)
    items.sort(key=lambda r: -abs(r.diff))
    page = min(page, max(0, (len(items) - 1) // SIZE))
    lines = [_('📊 Расходы за первые {days} дн.').format(days=length),
             f'{period.previous.label} → {period.label}',
             f'{fmt(was)} → {fmt(now)}',
             _('Изменение · {amount}').format(amount=f'<b>{fmt(now - was, signed=True)}</b>') +
             (f' ({percent(delta)})' if delta is not None else '')]
    if not previous:
        lines.append(_('За прошлый период расходов в учёте нет.'))
    start = page * SIZE
    for row in items[start:start + SIZE]:
        change = _('новая') if row.change is None else percent(row.change)
        lines += ['', f'{escape(name(short(row.name)))} · <b>{fmt(row.diff, signed=True)}</b> ({change})',
                  f'{fmt(row.previous)} → {fmt(row.current)}']
    rows = []
    pager(rows, page, len(items), lambda p: f'compare:{period.key}:{p}')
    rows += [[button(_('🗂 Категории'), f'cats:{period.key}:0')], back(period)]
    return screen(lines, rows)
