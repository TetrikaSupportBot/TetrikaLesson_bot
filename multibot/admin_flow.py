"""Админ-панель: статистика, активные воркеры и журнал действий кнопками."""
from __future__ import annotations

import html

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from .config import Settings
from .db import Database
from .ui import (
    ADMIN_PANEL_TEXT,
    NO_PREVIEW,
    admin_back_kb,
    admin_panel_kb,
)

router = Router(name="admin_flow")


def _e(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


def _is_admin(callback: CallbackQuery, settings: Settings) -> bool:
    return callback.from_user.id in settings.admin_ids


async def _deny(callback: CallbackQuery) -> None:
    await callback.answer("Доступно только администратору", show_alert=True)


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


def stats_text(stats: dict) -> str:
    return (
        "👥 <b>Статистика онбординга</b>\n"
        f"Пользователей: {stats['total']}\n"
        f"Telegram подключён: {stats['tg_linked']}\n"
        f"Чат замен найден: {stats['tg_chat_ok']}\n"
        f"Тетрика подключена: {stats['tetrika_linked']}\n"
        f"Автоответ включён: {stats['auto_reply']}\n"
        f"Свои промежутки доступности: {stats.get('availability_custom', 0)}\n"
        f"Слотов поиска замен: {stats.get('slots_total', 0)} "
        f"(из них свои промежутки: {stats.get('slots_custom', 0)})\n"
        f"Уведомления «все сообщения»: {stats.get('notify_all', 0)}\n"
        f"Ежечасные отчёты включены: {stats.get('notify_heartbeat', 0)}\n"
        f"Бот включён: {stats.get('bot_enabled', 0)}, выключен: {stats.get('bot_disabled', 0)}\n"
        f"Уведомления: отправлено {stats['notifications_sent']}, "
        f"в очереди {stats['notifications_pending']}, "
        f"отфильтровано по доступности {stats.get('notifications_filtered', 0)}, "
        f"ошибок {stats['notifications_failed']}"
    )


def audit_text(rows: list[dict]) -> str:
    if not rows:
        return "🧾 Журнал действий пуст."
    lines = ["🧾 <b>Последние действия пользователей</b>", ""]
    for row in rows:
        lines.append(
            f"• {_e(row.get('created_at', ''))} — "
            f"{_e(row.get('tg_user_id') or '—')} — "
            f"<code>{_e(row.get('action', ''))}</code>"
            + (f" — {_e(row.get('details', ''))}" if row.get("details") else "")
        )
    return "\n".join(lines)


@router.callback_query(F.data == "admin_panel")
async def cb_admin_panel(callback: CallbackQuery, settings: Settings) -> None:
    if not _is_admin(callback, settings):
        await _deny(callback)
        return
    await callback.answer()
    await _edit_or_answer(callback, ADMIN_PANEL_TEXT, admin_panel_kb())


@router.callback_query(F.data == "admin_stats")
async def cb_admin_stats(
    callback: CallbackQuery, settings: Settings, db: Database
) -> None:
    if not _is_admin(callback, settings):
        await _deny(callback)
        return
    await callback.answer()
    await _edit_or_answer(callback, stats_text(db.stats()), admin_back_kb())


@router.callback_query(F.data == "admin_workers")
async def cb_admin_workers(
    callback: CallbackQuery,
    settings: Settings,
    zameny_manager=None,
) -> None:
    if not _is_admin(callback, settings):
        await _deny(callback)
        return
    await callback.answer()
    if zameny_manager is None:
        await callback.message.answer(
            "Мониторинг замен ещё не запущен.",
            reply_markup=admin_back_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return
    text = await zameny_manager.build_digest()
    await callback.message.answer(
        text,
        reply_markup=admin_back_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "admin_audit")
async def cb_admin_audit(
    callback: CallbackQuery, settings: Settings, db: Database
) -> None:
    if not _is_admin(callback, settings):
        await _deny(callback)
        return
    await callback.answer()
    await _edit_or_answer(callback, audit_text(db.recent_audit(20)), admin_back_kb())
