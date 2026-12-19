from __future__ import annotations

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from .db import Database
from .subjects import ALLOWED_SUBJECTS
from .ui import (
    NO_PREVIEW,
    ensure_user,
    subjects_kb,
    subjects_menu_text,
)

router = Router(name="subjects_flow")


async def _show_subjects(callback: CallbackQuery, user, *, edit: bool) -> None:
    text = subjects_menu_text(user)
    markup = subjects_kb(user)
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


@router.message(Command("subjects"))
async def cmd_subjects(message: Message, db: Database) -> None:
    user = ensure_user(message.from_user, db)
    await message.answer(
        subjects_menu_text(user),
        reply_markup=subjects_kb(user),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "subjects_menu")
async def cb_subjects_menu(callback: CallbackQuery, db: Database) -> None:
    await callback.answer()
    user = ensure_user(callback.from_user, db)
    await _show_subjects(callback, user, edit=True)


@router.callback_query(F.data.startswith("subj_toggle:"))
async def cb_subject_toggle(callback: CallbackQuery, db: Database) -> None:
    raw_idx = (callback.data or "").split(":", 1)[1]
    if not raw_idx.isdigit() or int(raw_idx) >= len(ALLOWED_SUBJECTS):
        await callback.answer("Неизвестный предмет", show_alert=True)
        return
    subject = ALLOWED_SUBJECTS[int(raw_idx)]
    user = ensure_user(callback.from_user, db)
    chosen = set(user.tracked_subjects_list)
    if subject in chosen:
        chosen.remove(subject)
        action = "выключен"
    else:
        chosen.add(subject)
        action = "включён"
    db.set_tracked_subjects(user.tg_user_id, chosen)
    db.audit(
        user.tg_user_id,
        "subjects_updated",
        ", ".join(s for s in ALLOWED_SUBJECTS if s in chosen) or "none",
    )
    updated = db.get_user(user.tg_user_id)
    await callback.answer(f"{subject}: {action}")
    await _show_subjects(callback, updated, edit=True)


@router.callback_query(F.data == "subjects_all")
async def cb_subjects_all(callback: CallbackQuery, db: Database) -> None:
    user = ensure_user(callback.from_user, db)
    db.set_tracked_subjects(user.tg_user_id, ALLOWED_SUBJECTS)
    db.audit(user.tg_user_id, "subjects_updated", "all")
    updated = db.get_user(user.tg_user_id)
    await callback.answer("Включены все предметы")
    await _show_subjects(callback, updated, edit=True)


@router.callback_query(F.data == "subjects_none")
async def cb_subjects_none(callback: CallbackQuery, db: Database) -> None:
    user = ensure_user(callback.from_user, db)
    db.set_tracked_subjects(user.tg_user_id, [])
    db.audit(user.tg_user_id, "subjects_updated", "none")
    updated = db.get_user(user.tg_user_id)
    await callback.answer("Все предметы выключены — уведомления не приходят")
    await _show_subjects(callback, updated, edit=True)


@router.callback_query(F.data == "subj_test")
async def cb_notify_test(callback: CallbackQuery, db: Database) -> None:
    user = ensure_user(callback.from_user, db)
    body = (
        "🔔 Тестовое уведомление от бота.\n\n"
        "Если ты видишь это сообщение — уведомления о новых заявках по выбранным "
        "предметам будут приходить сюда, в этот чат."
    )
    db.enqueue_notification(user.tg_user_id, body, kind="test")
    db.audit(user.tg_user_id, "notification_test_enqueued")
    await callback.answer("🔔 Отправляю тестовое уведомление…")
