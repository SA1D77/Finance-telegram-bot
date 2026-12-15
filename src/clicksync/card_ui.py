"""Owner's card overview. Buttons and text are shared by Telegram handlers and the Click worker."""
from timeutils import format_local
from .balance_texts import card_name, gap_text, money


def button(text, data):
    return {'text': text, 'callback_data': data}


def _picker(cards):
    return [[button(f'{card_name(c.last4)} · {money(c.amount, c.currency)}', f'ca:pick:{c.id}')] for c in cards]


def report(check, *, picker=False, prompt=False):
    card, opening = check.current, check.opening
    rows = []
    if picker or not card:
        lines = ['💳 <b>Сверка с Click</b>']
        if check.cards:
            lines += [f'Данные на {format_local(check.cards[0].observed_at)}',
                      'Выберите карту для сверки. Каждая карта считается отдельно.']
            rows.extend(_picker(check.cards))
        if check.stale:
            lines.append('⚠️ ' + check.stale)
    else:
        lines = [f'💳 <b>Click · {card_name(card.last4)}</b>',
                 f'На {format_local(card.observed_at)} · <b>{money(card.amount, card.currency)}</b>']
        if check.stale:
            lines.append('⚠️ ' + check.stale)
        else:
            if opening:
                lines += ['', f'Старт {format_local(opening.observed_at)} · {money(opening.amount, card.currency)}',
                          f'По записям с этой карты · {money(check.entries, card.currency)}']
            else:
                lines += ['', f'По записям этой карты без начального остатка · {money(check.entries, card.currency)}']
            if check.adjustments:
                lines.append(f'Другие движения по карте · {money(check.adjustments, card.currency)}')
            if opening or check.adjustments:
                lines.append(f'Расчётный остаток · {money(check.expected, card.currency)}')
            if check.difference:
                size = money(abs(check.difference), card.currency)
                sign = 'больше' if check.difference > 0 else 'меньше'
                lines.append(f'В Click на <b>{size}</b> {sign}, чем по расчёту.')
            elif opening and not check.issue and not check.uncertain and not check.pending:
                lines.append('✅ Остатки совпадают.')
            else:
                lines.append('Суммы совпадают на момент проверки.')
            if check.pending:
                lines.append(f'🧾 Ждут разбора в Click · {check.pending}. Проверьте их перед исправлениями.')
                rows.append([button('🧾 Разобрать платежи', 'cs:q')])
            if check.uncertain:
                lines.append('⏳ ' + check.uncertain)
            if not opening:
                lines += ['', 'Часть денег могла быть на карте ещё до начала учёта. Взять остаток Click за точку отсчёта?']
                rows.insert(0, [button('📌 Начать с остатка Click', f'ca:preview:{card.id}')])
            elif check.issue and check.issue.status == 'uncertain':
                lines += ['', 'Сверка пока не завершена. Посмотрите, какие данные нужно проверить.']
                rows.insert(0, [button('⚠️ Проверить расхождение', f'cb:v:{check.issue.id}')])
            elif check.issue:
                if check.issue.gap_options:
                    lines += ['', 'Расхождение по отчёту · ' + gap_text(check.issue)]
                elif check.difference:
                    lines += ['', 'Есть необъяснённое изменение по карте. Откройте его и укажите причину.']
                else:
                    lines += ['', 'В отчёте Click есть расхождение. Если запись уже есть в истории, свяжите её с проверкой.']
                rows.insert(0, [button('❓ Объяснить разницу', f'cb:v:{check.issue.id}')])
            elif check.difference and not check.uncertain:
                lines += ['', 'Что могло изменить остаток? Проверьте платежи и записи по этой карте.']
                rows.append([button('🔎 Проверить записи', 'cs:rec')])
            if opening and check.difference and check.can_start:
                rows.append([button('📌 Задать новый старт', f'ca:preview:{card.id}')])
            lines.append('Наличные и записи без привязки к карте в расчёт не входят.')
        if len(check.cards) > 1:
            rows.append([button('💳 Другая карта', 'ca:cards')])
    if check.needs_reports and card and not check.stale:
        lines.append('Для автоматической сверки платежей укажите дату начала импорта.')
        rows.append([button('📅 Настроить импорт Click', 'cs:start')])
    if prompt:
        rows.append([button('⏰ Отложить на сутки', 'ca:later')])
    if check.active_id and not picker and (opening or not card):
        rows.append([button('↩️ Отменить стартовый остаток', f'ca:undo:{check.active_id}')])
    rows.append([button('🔄 Обновить из Click', 'ca:refresh'), button('⚖️ Все проверки', 'cb:list')])
    return '\n'.join(lines), {'inline_keyboard': rows}


def preview(check):
    card = check.current
    lines = [f'📌 <b>Начать сверку с {format_local(card.observed_at)}?</b>',
             f'На карте {card_name(card.last4)} в Click · <b>{money(card.amount, card.currency)}</b>',
             '', 'Эта карта станет основной на экране «Баланс». Более ранние платежи уже входят в остаток.',
             'Бот сохранит точку отсчёта. Доходы, расходы и история останутся без изменений.']
    if check.pending:
        lines.append('Старые платежи можно будет разобрать позже без повторного списания с этого остатка.')
    return '\n'.join(lines), {'inline_keyboard': [
        [button('✅ Подтвердить остаток', f'ca:save:{card.id}:{check.token}')],
        [button('Отмена', 'ca:home')]]}
