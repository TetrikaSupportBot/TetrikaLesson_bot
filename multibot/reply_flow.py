"""Автоответ в группе замен: включение и выключение кнопкой."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from .db import Database
from .ui import NO_PREVIEW, ensure_user, reply_kb, reply_menu_text

router = Router(name="reply_flow")


async def _show_reply(callback: CallbackQuery, user, *, edit: bool = True) -> None:
    text = reply_menu_text(user)
    markup = reply_kb(user)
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


@router.callback_query(F.data == "reply_menu")
async def cb_reply_menu(callback: CallbackQuery, db: Database) -> None:
    await callback.answer()
    user = ensure_user(callback.from_user, db)
    await _show_reply(callback, user, edit=True)


@router.callback_query(F.data.startswith("auto_reply:"))
async def cb_auto_reply(callback: CallbackQuery, db: Database) -> None:
    value = (callback.data or "").split(":", 1)[1]
    if value not in {"on", "off"}:
        await callback.answer("Неизвестный режим", show_alert=True)
        return
    user = ensure_user(callback.from_user, db)
    enabled = value == "on"
    db.set_auto_reply(user.tg_user_id, enabled)
    db.audit(
        user.tg_user_id,
        "auto_reply_updated",
        "on" if enabled else "off",
    )
    updated = db.get_user(user.tg_user_id)
    await callback.answer(
        "Автоответ включён" if enabled else "Автоответ выключен"
    )
    await _show_reply(callback, updated, edit=True)
