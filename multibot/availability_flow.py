"""Выбор режима доступности для поиска замен: расписание Тетрики или свои промежутки."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from availability import (
    MODE_CUSTOM,
    MODE_SCHEDULE,
    MODES,
    CustomAvailabilityError,
    dump_custom_availability,
    format_custom_availability,
    parse_custom_text,
)

from .db import Database
from .states import ConnectStates
from .ui import (
    NO_PREVIEW,
    availability_kb,
    availability_menu_text,
    avail_cancel_kb,
    e,
    ensure_user,
)

router = Router(name="availability_flow")

AVAIL_PROMPT = (
    "🕓 <b>Свои промежутки для замен</b>\n\n"
    "Напиши дни недели и время, когда тебе удобно брать замены. Один день — один или "
    "несколько интервалов:\n\n"
    "<code>пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00</code>\n\n"
    "Можно несколько интервалов в день: <code>пн 16:00-20:00, 20:30-21:30</code>;\n"
    "диапазон дней: <code>пн-пт 16:00-20:00</code>;\n"
    "полные названия дней: <code>суббота 10:00-15:00</code>.\n\n"
    "Время московское. Урок должен целиком помещаться в промежуток, а до его начала "
    "должно оставаться не меньше 60 минут.\n\n"
    "Пришли текст одним сообщением или нажми «❌ Отменить ввод»."
)


async def _edit_or_answer(callback: CallbackQuery, text: str, markup) -> None:
    try:
        await callback.message.edit_text(
            text,
            reply_markup=markup,
            link_preview_options=NO_PREVIEW,
        )
        return
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc):
            return
    await callback.message.answer(
        text,
        reply_markup=markup,
        link_preview_options=NO_PREVIEW,
    )


async def _show_availability(callback: CallbackQuery, user, *, edit: bool = True) -> None:
    text = availability_menu_text(user)
    markup = availability_kb(user)
    if edit:
        await _edit_or_answer(callback, text, markup)
    else:
        await callback.message.answer(
            text, reply_markup=markup, link_preview_options=NO_PREVIEW
        )


async def _ask_intervals(callback: CallbackQuery, state: FSMContext, user, *, edit: bool) -> None:
    await state.set_state(ConnectStates.waiting_availability)
    text = AVAIL_PROMPT
    if user.custom_windows:
        text += (
            "\n\nСейчас задано: <code>"
            + e(format_custom_availability(user.custom_windows))
            + "</code>"
        )
    if edit:
        await _edit_or_answer(callback, text, avail_cancel_kb())
    else:
        await callback.message.answer(
            text, reply_markup=avail_cancel_kb(), link_preview_options=NO_PREVIEW
        )


@router.message(Command("availability"))
async def cmd_availability(message: Message, db: Database) -> None:
    user = ensure_user(message.from_user, db)
    await message.answer(
        availability_menu_text(user),
        reply_markup=availability_kb(user),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "avail_menu")
async def cb_avail_menu(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await callback.answer()
    await state.clear()
    user = ensure_user(callback.from_user, db)
    await _show_availability(callback, user, edit=True)


@router.callback_query(F.data.startswith("avail_mode:"))
async def cb_avail_mode(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    mode = (callback.data or "").split(":", 1)[1]
    if mode not in MODES:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    user = ensure_user(callback.from_user, db)
    if mode == MODE_CUSTOM and not user.custom_windows:
        await callback.answer("Задай свои промежутки")
        await _ask_intervals(callback, state, user, edit=True)
        return
    await state.clear()
    if user.availability_mode_value != mode:
        db.set_availability_mode(user.tg_user_id, mode)
        db.audit(user.tg_user_id, "availability_mode_updated", mode)
    updated = db.get_user(user.tg_user_id)
    await callback.answer(
        "Режим: свои промежутки" if mode == MODE_CUSTOM else "Режим: по расписанию Тетрики"
    )
    await _show_availability(callback, updated, edit=True)


@router.callback_query(F.data == "avail_edit")
async def cb_avail_edit(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    user = ensure_user(callback.from_user, db)
    await callback.answer("Пришли дни и часы одним сообщением")
    await _ask_intervals(callback, state, user, edit=True)


@router.callback_query(F.data == "avail_clear")
async def cb_avail_clear(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    user = ensure_user(callback.from_user, db)
    db.set_custom_availability(user.tg_user_id, None, mode=MODE_SCHEDULE)
    db.audit(user.tg_user_id, "availability_cleared", "")
    updated = db.get_user(user.tg_user_id)
    await callback.answer("Промежутки очищены — режим: по расписанию Тетрики")
    await _show_availability(callback, updated, edit=True)


@router.callback_query(F.data == "avail_cancel")
async def cb_avail_cancel(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    await state.clear()
    user = ensure_user(callback.from_user, db)
    await callback.answer("Отменено")
    await _show_availability(callback, user, edit=True)


@router.message(StateFilter(ConnectStates.waiting_availability))
async def msg_custom_availability(
    message: Message, state: FSMContext, db: Database
) -> None:
    user = ensure_user(message.from_user, db)
    text = message.text or ""
    try:
        windows = parse_custom_text(text)
    except CustomAvailabilityError as exc:
        await message.answer(
            f"⚠️ Не получилось разобрать: {e(exc)}\n\n"
            "Пример: <code>пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00</code>\n"
            "Пришли ещё раз или нажми «❌ Отменить ввод».",
            reply_markup=avail_cancel_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return

    raw = dump_custom_availability(windows)
    db.set_custom_availability(user.tg_user_id, raw, mode=MODE_CUSTOM)
    summary = format_custom_availability(windows)
    db.audit(user.tg_user_id, "availability_updated", summary)
    await state.clear()
    updated = db.get_user(user.tg_user_id)
    await message.answer(
        "✅ <b>Промежутки сохранены.</b>\n\n" + availability_menu_text(updated),
        reply_markup=availability_kb(updated),
        link_preview_options=NO_PREVIEW,
    )
