from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Any

from aiogram import Bot, F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .config import Settings
from .crypto import SecretBox
from .db import Database
from .states import ConnectStates
from .tetrika import (
    confirm_sms,
    normalize_cookie,
    normalize_tetrika_phone,
    request_sms,
    validate_tetrika,
)
from .texts import (
    STEP2_TETRIKA,
    TETRIKA_BAD_FORMAT,
    TETRIKA_CODE_FORMAT,
    TETRIKA_CODE_INVALID,
    TETRIKA_CODE_SENT,
    TETRIKA_HELP,
    TETRIKA_INTRO,
    TETRIKA_PHONE_ASK,
    TETRIKA_PHONE_INVALID,
    TETRIKA_SMS_ERROR,
    failure_text,
    tokens_failure_text,
)
from .ui import (
    NO_PREVIEW,
    completion_text,
    ensure_user,
    main_menu_kb,
    tetrika_code_kb,
    tetrika_cookie_kb,
    tetrika_methods_kb,
    tetrika_phone_kb,
    tetrika_problem_kb,
)

log = logging.getLogger("multibot.tetrika")
router = Router(name="tetrika_flow")

_FATAL_SMS_ERRORS = {
    "captcha_error",
    "captcha_limit",
    "captcha_token_expired",
    "limit_error",
    "too_many_attempts",
    "redirect",
    "invalid_phone",
}


async def begin_tetrika(
    bot: Bot,
    chat_id: int,
    user_id: int,
    state: FSMContext,
    db: Database,
) -> None:
    """Показывает шаг 2: выбор способа входа в Тетрику."""
    await state.clear()
    await bot.send_message(
        chat_id,
        TETRIKA_INTRO,
        reply_markup=tetrika_methods_kb(),
        link_preview_options=NO_PREVIEW,
    )


async def begin_tetrika_cookie(bot: Bot, chat_id: int, state: FSMContext) -> None:
    """Показывает подробную инструкцию для входа по cookie и ждёт cookie."""
    await state.set_state(ConnectStates.waiting_tetrika_cookie)
    await bot.send_message(
        chat_id,
        STEP2_TETRIKA,
        reply_markup=tetrika_cookie_kb(),
        link_preview_options=NO_PREVIEW,
    )


async def _safe_delete(message: Message) -> bool:
    try:
        await message.delete()
        return True
    except Exception:  # noqa: BLE001
        return False


def _sms_failure(reason: str) -> str:
    return TETRIKA_SMS_ERROR.format(reason=html.escape(reason, quote=False))


# ---------------------------------------------------------------------------
# Выбор способа и вход по SMS
# ---------------------------------------------------------------------------


@router.callback_query(F.data == "connect_tetrika")
async def cb_connect_tetrika(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    await callback.answer()
    ensure_user(callback.from_user, db)
    await begin_tetrika(bot, callback.message.chat.id, callback.from_user.id, state, db)


@router.callback_query(F.data == "tet_help")
async def cb_tet_help(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.answer(
        TETRIKA_HELP,
        reply_markup=tetrika_methods_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "tet_phone")
async def cb_tet_phone(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
) -> None:
    await callback.answer()
    ensure_user(callback.from_user, db)
    await state.clear()
    await state.set_state(ConnectStates.waiting_tetrika_phone)
    await callback.message.answer(
        TETRIKA_PHONE_ASK,
        reply_markup=tetrika_phone_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "tet_cookie")
async def cb_tet_cookie(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    await callback.answer()
    ensure_user(callback.from_user, db)
    await state.clear()
    await begin_tetrika_cookie(bot, callback.message.chat.id, state)


@router.message(StateFilter(ConnectStates.waiting_tetrika_phone))
async def msg_tetrika_phone(
    message: Message,
    state: FSMContext,
    settings: Settings,
) -> None:
    phone = normalize_tetrika_phone(message.text or "")
    if not phone:
        await message.answer(TETRIKA_PHONE_INVALID, reply_markup=tetrika_phone_kb())
        return

    deleted = await _safe_delete(message)
    privacy = (
        "🔒 Сообщение с номером удалено из чата."
        if deleted
        else "⚠️ Не смог удалить сообщение с номером — можешь удалить его вручную."
    )
    await message.answer(
        f"⏳ Прошу Тетрику отправить SMS-код…\n\n{privacy}",
        link_preview_options=NO_PREVIEW,
    )
    result = await asyncio.to_thread(
        request_sms, phone, url=settings.calendar_url, timeout=settings.calendar_timeout
    )
    if not result.get("ok"):
        err = str(result.get("error") or "")
        await message.answer(
            _sms_failure(result.get("error_text") or err or "неизвестная ошибка"),
            reply_markup=(
                tetrika_problem_kb() if err in _FATAL_SMS_ERRORS else tetrika_phone_kb()
            ),
            link_preview_options=NO_PREVIEW,
        )
        return

    await state.update_data(tet_phone=phone, tet_cookie=result.get("cookie") or "")
    await state.set_state(ConnectStates.waiting_tetrika_code)
    await message.answer(
        TETRIKA_CODE_SENT.format(phone=html.escape(phone, quote=False)),
        reply_markup=tetrika_code_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "tet_resend")
async def cb_tet_resend(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    data = await state.get_data()
    phone = str(data.get("tet_phone") or "")
    current_state = await state.get_state()
    if not phone or current_state != ConnectStates.waiting_tetrika_code.state:
        await callback.answer("Сессия устарела")
        await callback.message.answer(
            "⌛ Сессия входа в Тетрику устарела. Начни подключение Тетрики заново.",
            reply_markup=tetrika_methods_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return

    await callback.answer("Отправляю код ещё раз…")
    result = await asyncio.to_thread(
        request_sms, phone, url=settings.calendar_url, timeout=settings.calendar_timeout
    )
    if not result.get("ok"):
        err = str(result.get("error") or "")
        await callback.message.answer(
            _sms_failure(result.get("error_text") or err or "неизвестная ошибка"),
            reply_markup=(
                tetrika_problem_kb() if err in _FATAL_SMS_ERRORS else tetrika_code_kb()
            ),
            link_preview_options=NO_PREVIEW,
        )
        return

    await state.update_data(tet_cookie=result.get("cookie") or "")
    await state.set_state(ConnectStates.waiting_tetrika_code)
    await callback.message.answer(
        TETRIKA_CODE_SENT.format(phone=html.escape(phone, quote=False)),
        reply_markup=tetrika_code_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.message(StateFilter(ConnectStates.waiting_tetrika_code))
async def msg_tetrika_code(
    message: Message,
    state: FSMContext,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    user_id = message.from_user.id
    data = await state.get_data()
    phone = str(data.get("tet_phone") or "")
    cookie = str(data.get("tet_cookie") or "")
    if not phone:
        await state.clear()
        await message.answer(
            "⌛ Сессия входа в Тетрику устарела.\n\nНачни подключение Тетрики заново.",
            reply_markup=tetrika_methods_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return

    code = re.sub(r"\D", "", message.text or "")
    if not code:
        await message.answer(
            "Пришли код из SMS одним сообщением — только 6 цифр.",
            reply_markup=tetrika_code_kb(),
        )
        return
    if len(code) != 6:
        await message.answer(TETRIKA_CODE_FORMAT, reply_markup=tetrika_code_kb())
        return

    deleted = await _safe_delete(message)
    privacy = (
        "🔒 Сообщение с кодом удалено из чата."
        if deleted
        else "⚠️ Не смог удалить сообщение с кодом — удали его вручную."
    )
    await message.answer(
        f"⏳ Проверяю код…\n\n{privacy}",
        link_preview_options=NO_PREVIEW,
    )

    result = await asyncio.to_thread(
        confirm_sms,
        phone,
        code,
        cookie=cookie,
        url=settings.calendar_url,
        timeout=settings.calendar_timeout,
    )
    if not result.get("ok"):
        err = str(result.get("error") or "")
        if err == "code_error":
            await message.answer(
                TETRIKA_CODE_INVALID,
                reply_markup=tetrika_code_kb(),
                link_preview_options=NO_PREVIEW,
            )
            return
        await message.answer(
            _sms_failure(result.get("error_text") or err or "неизвестная ошибка"),
            reply_markup=(
                tetrika_problem_kb() if err in _FATAL_SMS_ERRORS else tetrika_code_kb()
            ),
            link_preview_options=NO_PREVIEW,
        )
        if err in _FATAL_SMS_ERRORS:
            await state.clear()
        return

    storage = str(result.get("storage") or "")
    encrypted = box.encrypt(storage)
    if not encrypted:
        await state.clear()
        await message.answer(
            "⚠️ Не удалось зашифровать доступ к Тетрике. Попробуй войти ещё раз.",
            reply_markup=tetrika_problem_kb(),
        )
        return

    ok, status, refreshed = await asyncio.to_thread(
        validate_tetrika, storage, url=settings.calendar_url, timeout=settings.calendar_timeout
    )
    if refreshed:
        updated_encrypted = box.encrypt(refreshed)
        if updated_encrypted:
            encrypted = updated_encrypted
    if not ok:
        await state.clear()
        await message.answer(
            tokens_failure_text(status),
            reply_markup=tetrika_problem_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return

    user: Any = ensure_user(message.from_user, db)
    db.set_tetrika_cookie(user.tg_user_id, encrypted, status)
    db.audit(user.tg_user_id, "tetrika_sms_linked", status)
    await state.clear()

    updated = db.get_user(user.tg_user_id)
    if updated is None:
        await message.answer("⚠️ Профиль не найден. Нажми /start.")
        return
    await message.answer(
        completion_text(updated),
        reply_markup=main_menu_kb(updated, is_admin=user_id in settings.admin_ids),
        link_preview_options=NO_PREVIEW,
    )


# ---------------------------------------------------------------------------
# Вход по cookie (запасной способ)
# ---------------------------------------------------------------------------


async def _read_cookie_payload(message: Message, bot: Bot) -> str | None:
    """Возвращает сырой текст cookie или None, если не удалось прочитать."""
    if message.document:
        size = message.document.file_size or 0
        if size > 500_000:
            await message.answer(
                "Файл слишком большой (больше 500 КБ). Пришли файл cookies.txt поменьше "
                "или саму строку cookie текстом."
            )
            return None
        try:
            stream = await bot.download(message.document)
            return stream.read().decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            log.exception("Не удалось прочитать файл cookie")
            await message.answer(
                f"⚠️ Не удалось прочитать файл: {type(exc).__name__}. Попробуй ещё раз."
            )
            return None
    if message.text:
        return message.text
    return None


@router.message(StateFilter(ConnectStates.waiting_tetrika_cookie))
async def msg_tetrika_cookie(
    message: Message,
    state: FSMContext,
    settings: Settings,
    db: Database,
    box: SecretBox,
    bot: Bot,
) -> None:
    raw = await _read_cookie_payload(message, bot)
    if raw is None:
        if not message.document:
            await message.answer(
                "Пришли cookie текстом одним сообщением или прикрепи файл cookies.txt.",
                reply_markup=tetrika_cookie_kb(),
            )
        return

    cookie = normalize_cookie(raw)
    if not cookie or "=" not in cookie:
        await message.answer(TETRIKA_BAD_FORMAT, reply_markup=tetrika_cookie_kb())
        return

    # Секрет не должен оставаться в истории чата.
    deleted = await _safe_delete(message)
    privacy_note = (
        "🔒 Сообщение с cookie удалено из чата."
        if deleted
        else "⚠️ Не смог удалить сообщение с cookie — удали его вручную (долгое нажатие → Удалить)."
    )
    await message.answer(f"⏳ Проверяю cookie в Тетрике…\n\n{privacy_note}")

    ok, status, refreshed = await asyncio.to_thread(
        validate_tetrika,
        cookie,
        url=settings.calendar_url,
        timeout=settings.calendar_timeout,
    )
    if not ok:
        await message.answer(
            failure_text(html.escape(status, quote=False)),
            reply_markup=tetrika_cookie_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return

    stored = refreshed or cookie
    user: Any = ensure_user(message.from_user, db)
    encrypted = box.encrypt(stored)
    if not encrypted:
        await message.answer("⚠️ Не удалось зашифровать cookie. Попробуй прислать ещё раз.")
        return

    db.set_tetrika_cookie(user.tg_user_id, encrypted, status)
    db.audit(user.tg_user_id, "tetrika_cookie_linked", status)
    await state.clear()

    updated = db.get_user(user.tg_user_id)
    if updated is None:
        await message.answer("⚠️ Профиль не найден. Нажми /start.")
        return
    await message.answer(
        completion_text(updated),
        reply_markup=main_menu_kb(
            updated, is_admin=message.from_user.id in settings.admin_ids
        ),
        link_preview_options=NO_PREVIEW,
    )
