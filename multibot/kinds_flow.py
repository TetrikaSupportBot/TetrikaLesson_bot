"""Выбор типов замен: разовые/постоянные и только с повышенной выплатой."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from offer_kinds import FILTER_KINDS, KIND_LABELS, normalize_offer_kinds

from .db import Database
from .ui import NO_PREVIEW, ensure_user, kinds_kb, kinds_menu_text

router = Router(name="kinds_flow")


async def _show_kinds(callback: CallbackQuery, user, *, edit: bool) -> None:
    text = kinds_menu_text(user)
    markup = kinds_kb(user)
    if edit:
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


@router.message(Command("kinds"))
async def cmd_kinds(message: Message, db: Database) -> None:
    user = ensure_user(message.from_user, db)
    await message.answer(
        kinds_menu_text(user),
        reply_markup=kinds_kb(user),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "kinds_menu")
async def cb_kinds_menu(callback: CallbackQuery, db: Database) -> None:
    await callback.answer()
    user = ensure_user(callback.from_user, db)
    await _show_kinds(callback, user, edit=True)


@router.callback_query(F.data.startswith("kinds_toggle:"))
async def cb_kinds_toggle(callback: CallbackQuery, db: Database) -> None:
    kind = (callback.data or "").split(":", 1)[1]
    if kind not in FILTER_KINDS:
        await callback.answer("Неизвестный тип замены", show_alert=True)
        return
    user = ensure_user(callback.from_user, db)
    chosen = set(user.offer_kinds_list)
    if kind in chosen:
        chosen.discard(kind)
    else:
        chosen.add(kind)
    db.set_offer_kinds(user.tg_user_id, chosen)
    db.audit(
        user.tg_user_id,
        "offer_kinds_updated",
        ",".join(normalize_offer_kinds(chosen)) or "none",
    )
    updated = db.get_user(user.tg_user_id)
    await callback.answer(
        f"{KIND_LABELS[kind]}: {'включены' if kind in chosen else 'выключены'}"
    )
    await _show_kinds(callback, updated, edit=True)


@router.callback_query(F.data.startswith("kinds_rate:"))
async def cb_kinds_rate(callback: CallbackQuery, db: Database) -> None:
    value = (callback.data or "").split(":", 1)[1]
    if value not in {"on", "off"}:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    user = ensure_user(callback.from_user, db)
    enabled = value == "on"
    db.set_offer_increased_only(user.tg_user_id, enabled)
    db.audit(
        user.tg_user_id,
        "offer_increased_only_updated",
        "on" if enabled else "off",
    )
    updated = db.get_user(user.tg_user_id)
    await callback.answer(
        "Только с повышенной выплатой" if enabled else "Любая выплата"
    )
    await _show_kinds(callback, updated, edit=True)
