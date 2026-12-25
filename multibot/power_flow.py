"""Главный переключатель «Включить/Выключить бота» для пользователя.

Выключение останавливает мониторинг замен и автоответ от имени пользователя,
отменяет ещё не отправленные уведомления (заявки, heartbeat, служебные).
Настройки (предметы, доступность, что присылать) при этом сохраняются.
"""
from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from .config import Settings
from .db import Database, User
from .ui import NO_PREVIEW, ensure_user, main_menu_kb, status_text

router = Router(name="power_flow")


async def _show_main(
    callback: CallbackQuery, user: User, *, is_admin: bool = False
) -> None:
    text = "🏠 <b>Главное меню</b>\n\n" + status_text(user)
    markup = main_menu_kb(user, is_admin=is_admin)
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


@router.callback_query(F.data == "bot_toggle")
async def cb_bot_toggle(
    callback: CallbackQuery, db: Database, settings: Settings
) -> None:
    user = ensure_user(callback.from_user, db)
    new_state = not user.bot_enabled_value
    db.set_bot_enabled(user.tg_user_id, new_state)
    if new_state:
        db.audit(user.tg_user_id, "bot_enabled", "monitoring and auto-reply resumed")
    else:
        cancelled = db.cancel_pending_notifications(user.tg_user_id)
        db.audit(
            user.tg_user_id,
            "bot_disabled",
            f"monitoring and auto-reply paused; pending cancelled={cancelled}",
        )
    updated = db.get_user(user.tg_user_id)
    await callback.answer("Бот включён" if new_state else "Бот выключен")
    if updated is not None:
        await _show_main(
            callback,
            updated,
            is_admin=callback.from_user.id in settings.admin_ids,
        )
