"""Слоты поиска замен: список, создание, редактирование и удаление."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from availability import (
    MODE_CUSTOM,
    MODE_SCHEDULE,
    CustomAvailabilityError,
    dump_custom_availability,
    format_custom_availability,
    parse_custom_text,
)
from offer_kinds import FILTER_KINDS, KIND_LABELS, normalize_offer_kinds
from offer_slots import (
    MAX_SLOTS,
    SOURCE_CUSTOM,
    SOURCE_SCHEDULE,
    slot_label,
)

from .db import Database
from .states import ConnectStates
from .ui import (
    NO_PREVIEW,
    e,
    ensure_user,
    slot_delete_kb,
    slot_delete_text,
    slot_input_cancel_kb,
    slot_kb,
    slot_menu_text,
    slots_kb,
    slots_menu_text,
)

router = Router(name="slots_flow")

SLOT_TITLE_PROMPT = (
    "✏️ <b>Название слота</b>\n\n"
    "Пришли новое название одним сообщением (до 40 символов).\n"
    "Например: «Утро», «Выходные» или «Только повышенные».\n\n"
    "Сейчас: «{now}»"
)


def _custom_prompt(slot) -> str:
    text = (
        "🕓 <b>Свои промежутки для слота</b>\n\n"
        "Напиши дни недели и время, когда этот слот должен искать замены. "
        "Один день — один или несколько интервалов:\n\n"
        "<code>пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00</code>\n\n"
        "Можно несколько интервалов в день: <code>пн 16:00-20:00, 20:30-21:30</code>;\n"
        "диапазон дней: <code>пн-пт 16:00-20:00</code>;\n"
        "полные названия дней: <code>суббота 10:00-15:00</code>.\n\n"
        "Время московское. Урок должен целиком помещаться в промежуток, а до его "
        "начала должно оставаться не меньше 60 минут."
    )
    if slot is not None and slot.custom_windows:
        text += (
            "\n\nСейчас задано: <code>"
            + e(format_custom_availability(slot.custom_windows))
            + "</code>"
        )
    text += "\n\nПришли текст одним сообщением или нажми «❌ Отменить ввод»."
    return text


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


async def _show_slots(callback: CallbackQuery, user, *, edit: bool = True) -> None:
    text = slots_menu_text(user)
    markup = slots_kb(user)
    if edit:
        await _edit_or_answer(callback, text, markup)
    else:
        await callback.message.answer(
            text, reply_markup=markup, link_preview_options=NO_PREVIEW
        )


async def _show_slot(
    callback: CallbackQuery,
    db: Database,
    user_id: int,
    slot_id: int,
    *,
    edit: bool = True,
    prefix: str = "",
) -> None:
    user = db.get_user(int(user_id))
    slot = db.get_user_slot(int(user_id), int(slot_id))
    if user is None or slot is None:
        if user is not None:
            await _show_slots(callback, user, edit=edit)
        return
    text = (prefix + "\n\n" if prefix else "") + slot_menu_text(user, slot)
    markup = slot_kb(user, slot)
    if edit:
        await _edit_or_answer(callback, text, markup)
    else:
        await callback.message.answer(
            text, reply_markup=markup, link_preview_options=NO_PREVIEW
        )


def _parse_int(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _slot_from_callback(
    callback: CallbackQuery, db: Database
) -> tuple[int, object | None]:
    user = ensure_user(callback.from_user, db)
    parts = (callback.data or "").split(":")
    slot_id = _parse_int(parts[1]) if len(parts) > 1 else None
    slot = db.get_user_slot(user.tg_user_id, slot_id) if slot_id is not None else None
    if slot is None:
        await callback.answer("Слот не найден", show_alert=True)
    return user.tg_user_id, slot


@router.message(Command("slots"))
async def cmd_slots(message: Message, db: Database) -> None:
    user = ensure_user(message.from_user, db)
    await message.answer(
        slots_menu_text(user),
        reply_markup=slots_kb(user),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "slots_menu")
async def cb_slots_menu(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await callback.answer()
    await state.clear()
    user = ensure_user(callback.from_user, db)
    await _show_slots(callback, user, edit=True)


@router.callback_query(F.data == "slot_add")
async def cb_slot_add(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await state.clear()
    user = ensure_user(callback.from_user, db)
    if len(user.slots) >= MAX_SLOTS:
        await callback.answer(
            f"Достигнут лимит слотов ({MAX_SLOTS}) — удали ненужный слот",
            show_alert=True,
        )
        return
    slot = db.create_slot(user.tg_user_id)
    if slot is None:
        await callback.answer(
            f"Достигнут лимит слотов ({MAX_SLOTS})", show_alert=True
        )
        return
    db.audit(user.tg_user_id, "slot_created", f"{slot.id}:{slot.source_value}")
    await callback.answer("Слот создан — настрой его под себя")
    await _show_slot(
        callback,
        db,
        user.tg_user_id,
        int(slot.id),
        edit=True,
        prefix="✅ <b>Слот добавлен.</b>",
    )


@router.callback_query(F.data.startswith("slot_open:"))
async def cb_slot_open(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    await state.clear()
    user = ensure_user(callback.from_user, db)
    slot_id = _parse_int((callback.data or "").split(":", 1)[1])
    slot = db.get_user_slot(user.tg_user_id, slot_id) if slot_id is not None else None
    if slot is None:
        await callback.answer("Слот не найден", show_alert=True)
        await _show_slots(callback, user, edit=True)
        return
    await callback.answer()
    await _show_slot(callback, db, user.tg_user_id, slot_id, edit=True)


@router.callback_query(F.data.startswith("slot_title:"))
async def cb_slot_title(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    await callback.answer()
    await state.set_state(ConnectStates.waiting_slot_title)
    await state.update_data(slot_id=slot.id)
    idx = 1
    user = db.get_user(user_id)
    if user is not None:
        for i, item in enumerate(user.slots, 1):
            if item.id == slot.id:
                idx = i
                break
    text = SLOT_TITLE_PROMPT.format(now=e(slot_label(slot, idx)))
    await _edit_or_answer(callback, text, slot_input_cancel_kb(slot.id))


@router.callback_query(F.data.startswith("slot_src:"))
async def cb_slot_src(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    await state.clear()
    parts = (callback.data or "").split(":")
    source = parts[2] if len(parts) > 2 else ""
    if source == SOURCE_SCHEDULE:
        db.set_slot_source(slot.id, user_id, SOURCE_SCHEDULE)
        db.audit(user_id, "slot_source_updated", f"{slot.id}:schedule")
        await callback.answer("Источник: расписание Тетрики")
        await _show_slot(callback, db, user_id, int(slot.id), edit=True)
        return
    if source == SOURCE_CUSTOM:
        if slot.custom_windows:
            db.set_slot_source(slot.id, user_id, SOURCE_CUSTOM)
            db.audit(user_id, "slot_source_updated", f"{slot.id}:custom")
            await callback.answer("Источник: свои промежутки")
            await _show_slot(callback, db, user_id, int(slot.id), edit=True)
            return
        await callback.answer("Задай свои промежутки")
        await state.set_state(ConnectStates.waiting_slot_custom)
        await state.update_data(slot_id=slot.id)
        await _edit_or_answer(callback, _custom_prompt(slot), slot_input_cancel_kb(slot.id))
        return
    await callback.answer("Неизвестный источник", show_alert=True)


@router.callback_query(F.data.startswith("slot_custom:"))
async def cb_slot_custom(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    await callback.answer()
    await state.set_state(ConnectStates.waiting_slot_custom)
    await state.update_data(slot_id=slot.id)
    await _edit_or_answer(callback, _custom_prompt(slot), slot_input_cancel_kb(slot.id))


@router.callback_query(F.data.startswith("slot_kind:"))
async def cb_slot_kind(callback: CallbackQuery, db: Database) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    kind = (callback.data or "").split(":")[2] if len((callback.data or "").split(":")) > 2 else ""
    if kind not in FILTER_KINDS:
        await callback.answer("Неизвестный тип замены", show_alert=True)
        return
    chosen = set(slot.allowed_kinds_list)
    if kind in chosen:
        chosen.discard(kind)
    else:
        chosen.add(kind)
    db.set_slot_offer_kinds(slot.id, user_id, chosen)
    db.audit(
        user_id,
        "slot_kinds_updated",
        f"{slot.id}:" + (",".join(normalize_offer_kinds(chosen)) or "none"),
    )
    await callback.answer(
        f"{KIND_LABELS[kind]}: {'включены' if kind in chosen else 'выключены'}"
    )
    await _show_slot(callback, db, user_id, int(slot.id), edit=True)


@router.callback_query(F.data.startswith("slot_rate:"))
async def cb_slot_rate(callback: CallbackQuery, db: Database) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    parts = (callback.data or "").split(":")
    value = parts[2] if len(parts) > 2 else ""
    if value not in {"on", "off"}:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    enabled = value == "on"
    db.set_slot_increased_only(slot.id, user_id, enabled)
    db.audit(
        user_id,
        "slot_increased_only_updated",
        f"{slot.id}:{'on' if enabled else 'off'}",
    )
    await callback.answer(
        "Только с повышенной выплатой" if enabled else "Любая выплата"
    )
    await _show_slot(callback, db, user_id, int(slot.id), edit=True)


@router.callback_query(F.data.startswith("slot_del:"))
async def cb_slot_del(callback: CallbackQuery, db: Database) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    await callback.answer()
    user = db.get_user(user_id)
    await _edit_or_answer(
        callback, slot_delete_text(user, slot), slot_delete_kb(slot.id)
    )


@router.callback_query(F.data.startswith("slot_del_yes:"))
async def cb_slot_del_yes(
    callback: CallbackQuery, state: FSMContext, db: Database
) -> None:
    user_id, slot = await _slot_from_callback(callback, db)
    if slot is None:
        return
    await state.clear()
    removed = db.delete_slot(slot.id, tg_user_id=user_id)
    if removed:
        db.audit(
            user_id,
            "slot_deleted",
            f"{slot.id}:{(slot.title or '').strip() or 'без названия'}",
        )
        await callback.answer("Слот удалён")
    else:
        await callback.answer("Слот не найден", show_alert=True)
    user = db.get_user(user_id)
    if user is not None:
        await _show_slots(callback, user, edit=True)


@router.message(StateFilter(ConnectStates.waiting_slot_title))
async def msg_slot_title(
    message: Message, state: FSMContext, db: Database
) -> None:
    user = ensure_user(message.from_user, db)
    data = await state.get_data()
    slot_id = _parse_int(str(data.get("slot_id", "")))
    slot = db.get_user_slot(user.tg_user_id, slot_id) if slot_id is not None else None
    if slot is None:
        await state.clear()
        await message.answer(
            "⚠️ Слот не найден — возможно, он уже удалён.",
            reply_markup=slots_kb(user),
            link_preview_options=NO_PREVIEW,
        )
        return
    title = " ".join((message.text or "").split())[:40]
    if not title:
        await message.answer(
            "⚠️ Название не может быть пустым. Пришли текст или нажми «❌ Отменить ввод».",
            reply_markup=slot_input_cancel_kb(slot.id),
            link_preview_options=NO_PREVIEW,
        )
        return
    db.set_slot_title(slot.id, user.tg_user_id, title)
    db.audit(user.tg_user_id, "slot_title_updated", f"{slot.id}:{title}")
    await state.clear()
    updated = db.get_user(user.tg_user_id)
    updated_slot = db.get_user_slot(user.tg_user_id, slot_id)
    if updated is not None and updated_slot is not None:
        await message.answer(
            "✅ Название слота сохранено.\n\n" + slot_menu_text(updated, updated_slot),
            reply_markup=slot_kb(updated, updated_slot),
            link_preview_options=NO_PREVIEW,
        )


@router.message(StateFilter(ConnectStates.waiting_slot_custom))
async def msg_slot_custom(
    message: Message, state: FSMContext, db: Database
) -> None:
    user = ensure_user(message.from_user, db)
    data = await state.get_data()
    slot_id = _parse_int(str(data.get("slot_id", "")))
    slot = db.get_user_slot(user.tg_user_id, slot_id) if slot_id is not None else None
    if slot is None:
        await state.clear()
        await message.answer(
            "⚠️ Слот не найден — возможно, он уже удалён.",
            reply_markup=slots_kb(user),
            link_preview_options=NO_PREVIEW,
        )
        return
    try:
        windows = parse_custom_text(message.text or "")
    except CustomAvailabilityError as exc:
        await message.answer(
            f"⚠️ Не получилось разобрать: {e(exc)}\n\n"
            "Пример: <code>пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00</code>\n"
            "Пришли ещё раз или нажми «❌ Отменить ввод».",
            reply_markup=slot_input_cancel_kb(slot.id),
            link_preview_options=NO_PREVIEW,
        )
        return
    raw = dump_custom_availability(windows)
    updated_slot = db.set_slot_custom_availability(
        slot.id, user.tg_user_id, raw, source=SOURCE_CUSTOM
    )
    summary = format_custom_availability(windows)
    db.audit(
        user.tg_user_id, "slot_custom_updated", f"{slot.id}:{summary}"
    )
    await state.clear()
    updated = db.get_user(user.tg_user_id)
    if updated is not None and updated_slot is not None:
        await message.answer(
            "✅ <b>Промежутки слота сохранены.</b>\n\n"
            + slot_menu_text(updated, updated_slot),
            reply_markup=slot_kb(updated, updated_slot),
            link_preview_options=NO_PREVIEW,
        )
