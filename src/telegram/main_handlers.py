from decimal import Decimal
from html import escape
from typing import Optional

from aiogram import Router, F, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext

from accounting.models import Categories
from telegram import buttons
from config import FEATURE_CLICK_SYNC, OWNER_ID
from money import current_currency, fmt
from i18n import _, __
from telegram.states import (
    IncomeState,
    ExpenditureState,
)
from .messages import FLOAT_NUMBER_ERROR
from .validation import normalize_category_name, normalize_expression, parse_amount, parse_category_id
from quick_input.calc import is_expression
from middleware.accounting import (
    _get_balance,
    _add_income,
    _add_expenditure,
)
from middleware.accounting import _add_new_category, _find_active_category, _show_all_categories
from middleware.general_handlers import category_does_not_exist
from exception import CategoryDoesNotExist
from budgets.notify import schedule_budget_check

router = Router(name='main')


async def _own_category(callback_query: types.CallbackQuery, state: FSMContext) -> Optional[Categories]:
    """Callback data comes from the client: accept only the user's own active categories."""
    category_id = parse_category_id(callback_query.data)
    try:
        if category_id is None:
            raise CategoryDoesNotExist
        return await category_does_not_exist(category_id=category_id, user_id=callback_query.from_user.id)
    except CategoryDoesNotExist:
        await callback_query.message.answer(text=_('Мне кажется или такой категории нет?'), reply_markup=await buttons.get_button_manage_money())
        await state.clear()
        await callback_query.answer()
        return None


@router.message(F.text == __('➕ Доход'), StateFilter(None))
async def income_handler(message: types.Message, state: FSMContext):
    await state.set_state(IncomeState.income_input)

    await message.answer(text=_('ДОХОД:'), reply_markup=types.ReplyKeyboardRemove())
    await message.answer(text=_('Введите ваш доход'))


@router.message(F.text == __('➖ Расход'), StateFilter(None))
async def expenditure_handler(message: types.Message, state: FSMContext):
    await state.set_state(ExpenditureState.expenditure_input)

    await message.answer(text=_('РАСХОД:'), reply_markup=types.ReplyKeyboardRemove())
    await message.answer(text=_('Введите ваш расход'))


@router.message(F.text == __('📊 Баланс'), StateFilter(None))
async def balance_show_handler(message: types.Message):
    user_balance = await _get_balance(message.from_user.id)
    if FEATURE_CLICK_SYNC and message.from_user.id == OWNER_ID and current_currency():
        from clicksync.card_handlers import dashboard
        text, markup = await dashboard()
        text += f'\n\n📚 По всем записям, включая наличные · {fmt(user_balance)}'
        rates = types.InlineKeyboardButton(text='💱 Общий баланс в других валютах', callback_data='ca:rates')
        markup.inline_keyboard.append([rates])
        await message.answer(text=text, reply_markup=markup)
        return
    await message.answer(text=_('ВАШ ТЕКУЩИЙ БАЛАНС:'))

    from telegram.settings_handlers import approx_in
    approx = await approx_in(user_balance)
    text = f'<b>{fmt(user_balance)}</b>' + (f'\n{approx}' if approx else '')
    await message.answer(text=text, reply_markup=await buttons.get_button_manage_money())


async def _amount_input(message: types.Message, state: FSMContext, next_state) -> None:
    total = parse_amount(message.text)
    if total is None:
        await message.answer(text=_(FLOAT_NUMBER_ERROR), reply_markup=await buttons.get_button_manage_money())
        return

    await state.set_state(next_state)
    kind = 'income' if next_state == IncomeState.category_input else 'expense'
    all_categories = await _show_all_categories(message.from_user.id, kind)
    text = _('Введите категорию')
    expression = normalize_expression(message.text)
    if is_expression(expression):
        text = f'🧮 {escape(expression)} = <b>{fmt(total)}</b>\n\n' + text
    await message.answer(text=text, reply_markup=await buttons.categories_buttons(categories=all_categories, new_button=True))
    # FSM data is stored as JSON in Redis, so the Decimal travels as a string.
    await state.update_data(total=str(total))


@router.message(IncomeState.income_input)
async def income_input_handler(message: types.Message, state: FSMContext):
    await _amount_input(message, state, IncomeState.category_input)


@router.message(ExpenditureState.expenditure_input)
async def expenditure_input_handler(message: types.Message, state: FSMContext):
    await _amount_input(message, state, ExpenditureState.category_input)


async def _save(message: types.Message, state: FSMContext, user_id: int, category, income: bool, edit: bool) -> None:
    total = Decimal((await state.get_data())['total'])
    if income:
        operation_id = await _add_income(user_id=user_id, category_id=category.id, quantity=total)
    else:
        operation_id = await _add_expenditure(user_id=user_id, category_id=category.id, quantity=total)
        await schedule_budget_check(user_id)

    if edit:
        await message.edit_text(text=_('Новая запись:'), reply_markup=buttons.undo_markup(operation_id))
    else:
        await message.answer(text=_('Новая запись:'), reply_markup=buttons.undo_markup(operation_id))
    label = _('ДОХОД') if income else _('РАСХОД')
    await message.answer(text=label + f' <b>{fmt(total)} {escape(category.name)}</b>', reply_markup=await buttons.get_button_manage_money())
    await state.clear()


@router.callback_query(F.data.startswith('category'), IncomeState.category_input)
async def income_category_input_handler(callback_query: types.CallbackQuery, state: FSMContext):
    category = await _own_category(callback_query, state)
    if category is None:
        return
    await _save(callback_query.message, state, callback_query.from_user.id, category, income=True, edit=True)
    await callback_query.answer()


@router.callback_query(F.data.startswith('category'), ExpenditureState.category_input)
async def expenditure_category_input_handler(callback_query: types.CallbackQuery, state: FSMContext):
    category = await _own_category(callback_query, state)
    if category is None:
        return
    await _save(callback_query.message, state, callback_query.from_user.id, category, income=False, edit=True)
    await callback_query.answer()


@router.callback_query(F.data == 'newcat', StateFilter(IncomeState.category_input, ExpenditureState.category_input))
async def new_category_start(callback_query: types.CallbackQuery, state: FSMContext):
    income = await state.get_state() == IncomeState.category_input.state
    await state.set_state(IncomeState.new_category if income else ExpenditureState.new_category)
    await callback_query.message.edit_text(text=_('Введите название новой категории'), reply_markup=await buttons.get_button_cancel())
    await callback_query.answer()


@router.message(StateFilter(IncomeState.new_category, ExpenditureState.new_category))
async def new_category_input(message: types.Message, state: FSMContext):
    income = await state.get_state() == IncomeState.new_category.state
    name = normalize_category_name(message.text)
    if name is None:
        await message.answer(text=_('Название категории должно быть от 1 до 64 символов'), reply_markup=await buttons.get_button_cancel())
        return
    user_id = message.from_user.id
    await _add_new_category(category_name=name, user_id=user_id, kind='income' if income else 'expense')
    category = await _find_active_category(name=name, user_id=user_id)
    await _save(message, state, user_id, category, income=income, edit=False)
