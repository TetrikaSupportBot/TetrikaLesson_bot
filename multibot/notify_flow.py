"""Выбор того, что присылать пользователю: только успешные замены или все сообщения,
и нужен ли ежечасный отчёт о работе бота."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from .db import Database
from .ui import NO_PREVIEW, ensure_user, notify_kb, notify_menu_text

router = Router(name="notify_flow")


async def _show_notify(callback: CallbackQuery, user, *, edit: bool) -> None:
    text = notify_menu_text(user)
    markup = notify_kb(user)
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


@router.message(Command("notifications"))
async def cmd_notifications(message: Message, db: Database) -> None:
    user = ensure_user(message.from_user, db)
    await message.answer(
        notify_menu_text(user),
        reply_markup=notify_kb(user),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "notif_menu")
async def cb_notif_menu(callback: CallbackQuery, db: Database) -> None:
    await callback.answer()
    user = ensure_user(callback.from_user, db)
    await _show_notify(callback, user, edit=True)


@router.callback_query(F.data.startswith("notif_scope:"))
async def cb_notif_scope(callback: CallbackQuery, db: Database) -> None:
    scope = (callback.data or "").split(":", 1)[1]
    if scope not in {"success", "all"}:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    user = ensure_user(callback.from_user, db)
    db.set_notify_scope(user.tg_user_id, scope)
    db.audit(
        user.tg_user_id,
        "notify_scope_updated",
        "all" if scope == "all" else "success",
    )
    updated = db.get_user(user.tg_user_id)
    await callback.answer(
        "Буду присылать все сообщения" if scope == "all" else "Только успешные замены"
    )
    await _show_notify(callback, updated, edit=True)


@router.callback_query(F.data.startswith("notif_heartbeat:"))
async def cb_notif_heartbeat(callback: CallbackQuery, db: Database) -> None:
    value = (callback.data or "").split(":", 1)[1]
    if value not in {"on", "off"}:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    user = ensure_user(callback.from_user, db)
    enabled = value == "on"
    db.set_notify_heartbeat(user.tg_user_id, enabled)
    db.audit(
        user.tg_user_id,
        "notify_heartbeat_updated",
        "on" if enabled else "off",
    )
    updated = db.get_user(user.tg_user_id)
    await callback.answer(
        "Ежечасный отчёт включён" if enabled else "Ежечасный отчёт выключен"
    )
    await _show_notify(callback, updated, edit=True)
