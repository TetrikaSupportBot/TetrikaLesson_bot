from __future__ import annotations

import asyncio
import html
import logging

from aiogram import Bot, F, Router
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .admin_flow import router as admin_router
from .config import Settings
from .crypto import SecretBox
from .db import Database
from .subjects_flow import router as subjects_router
from .reply_flow import router as reply_router
from .notify_flow import router as notify_router
from .slots_flow import router as slots_router
from .power_flow import router as power_router
from .telegram_auth import check_target_chat, display_name, make_client
from .tetrika import validate_tetrika
from .tetrika_flow import begin_tetrika, router as tetrika_router
from .tg_flow import cancel_pending, router as tg_router
from .texts import (
    CANCELLED,
    HELP_TEXT,
    START_TEXT,
    STEP1_INTRO,
)
from .ui import (
    NO_PREVIEW,
    back_menu_kb,
    chat_result_text,
    completion_text,
    delete_confirm_kb,
    disconnect_menu_kb,
    ensure_user,
    main_menu_kb,
    methods_kb,
    status_kb,
    status_text,
)

log = logging.getLogger("multibot")
router = Router(name="multibot")
router.include_router(tg_router)
router.include_router(tetrika_router)
router.include_router(subjects_router)
router.include_router(reply_router)
router.include_router(notify_router)
router.include_router(slots_router)
router.include_router(admin_router)
router.include_router(power_router)


def _e(value: object) -> str:
    return html.escape(str(value or ""), quote=False)


# ---------------------------------------------------------------------------
# Единственная команда /start: всё остальное настраивается кнопками
# ---------------------------------------------------------------------------


@router.message(CommandStart())
async def cmd_start(
    message: Message,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    user_id = message.from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()
    user = ensure_user(message.from_user, db)
    is_admin = user_id in settings.admin_ids
    if user.has_telegram or user.has_tetrika:
        await message.answer(
            "🏠 <b>Главное меню</b>\n\n" + status_text(user),
            reply_markup=main_menu_kb(user, is_admin=is_admin),
            link_preview_options=NO_PREVIEW,
        )
    else:
        await message.answer(
            START_TEXT,
            reply_markup=main_menu_kb(user, is_admin=is_admin),
            link_preview_options=NO_PREVIEW,
        )


# ---------------------------------------------------------------------------
# Главное меню и шаги регистрации
# ---------------------------------------------------------------------------


@router.callback_query(F.data == "menu")
async def cb_menu(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()
    user = ensure_user(callback.from_user, db)
    await callback.message.answer(
        "🏠 <b>Главное меню</b>\n\n" + status_text(user),
        reply_markup=main_menu_kb(user, is_admin=user_id in settings.admin_ids),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "flow_next")
async def cb_flow_next(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    chat_id = callback.message.chat.id
    await cancel_pending(user_id, bot)
    await state.clear()
    user = ensure_user(callback.from_user, db)
    is_admin = user_id in settings.admin_ids

    if not user.has_telegram:
        await bot.send_message(
            chat_id,
            STEP1_INTRO,
            reply_markup=methods_kb(),
            link_preview_options=NO_PREVIEW,
        )
    elif not user.has_tetrika:
        await begin_tetrika(bot, chat_id, user_id, state, db)
    else:
        await bot.send_message(
            chat_id,
            completion_text(user),
            reply_markup=main_menu_kb(user, is_admin=is_admin),
            link_preview_options=NO_PREVIEW,
        )


@router.callback_query(F.data == "how_it_works")
async def cb_how_it_works(callback: CallbackQuery, db: Database) -> None:
    await callback.answer()
    ensure_user(callback.from_user, db)
    await callback.message.answer(
        HELP_TEXT,
        reply_markup=back_menu_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "cancel_flow")
async def cb_cancel_flow(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await callback.answer("Отменено")
    user_id = callback.from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()
    user = ensure_user(callback.from_user, db)
    await callback.message.answer(
        CANCELLED,
        reply_markup=main_menu_kb(user, is_admin=user_id in settings.admin_ids),
        link_preview_options=NO_PREVIEW,
    )


# ---------------------------------------------------------------------------
# Статус и проверки
# ---------------------------------------------------------------------------


@router.callback_query(F.data == "status")
async def cb_status(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    await callback.answer()
    user = ensure_user(callback.from_user, db)
    await callback.message.answer(
        status_text(user),
        reply_markup=status_kb(user, is_admin=callback.from_user.id in settings.admin_ids),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "check_tg")
async def cb_check_tg(
    callback: CallbackQuery,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    await callback.answer("Проверяю Telegram…")
    is_admin = callback.from_user.id in settings.admin_ids
    user = db.get_user(callback.from_user.id)
    if user is None or not user.has_telegram:
        await callback.message.answer(
            "Telegram ещё не подключён. Нажми «🚀 Начать регистрацию» в меню.",
            reply_markup=main_menu_kb(user, is_admin=is_admin),
        )
        return

    session = box.decrypt(user.tg_session_enc)
    if not session:
        await callback.message.answer(
            "⚠️ Не удалось расшифровать сессию. Подключи Telegram заново.",
            reply_markup=methods_kb(),
        )
        return

    client = make_client(settings, session)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            await callback.message.answer(
                "❌ Сессия Telegram отозвана или недействительна.\n"
                "Подключи Telegram заново: «🔐 Переподключить Telegram».",
                reply_markup=main_menu_kb(user, is_admin=is_admin),
            )
            return
        me = await client.get_me()
        refreshed = box.encrypt(client.session.save())
        if refreshed:
            db.set_tg_session(
                user.tg_user_id,
                refreshed,
                int(me.id),
                getattr(me, "username", None),
                display_name(me),
            )
        chat_found, chat_info = await check_target_chat(client, settings.target_chat_id)
        db.set_tg_chat(user.tg_user_id, chat_found, chat_info)
        updated = db.get_user(user.tg_user_id)
        username = f" (@{_e(me.username)})" if getattr(me, "username", None) else ""
        await callback.message.answer(
            f"✅ Telegram на связи: {_e(display_name(me))}{username}\n\n"
            + chat_result_text(chat_found, chat_info, settings.target_chat_title),
            reply_markup=status_kb(updated, is_admin=is_admin),
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Ошибка проверки Telegram-сессии")
        await callback.message.answer(
            f"⚠️ Ошибка проверки Telegram: {type(exc).__name__}: {_e(exc)}"
        )
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass


@router.callback_query(F.data == "check_tetrika")
async def cb_check_tetrika(
    callback: CallbackQuery,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    await callback.answer("Проверяю Тетрику…")
    is_admin = callback.from_user.id in settings.admin_ids
    user = db.get_user(callback.from_user.id)
    if user is None or not user.has_tetrika:
        await callback.message.answer(
            "Доступ к Тетрике ещё не подключён. Нажми «▶️ Продолжить: подключить Тетрику».",
            reply_markup=main_menu_kb(user, is_admin=is_admin),
        )
        return

    stored = box.decrypt(user.tetrika_cookie_enc)
    if not stored:
        await callback.message.answer(
            "⚠️ Не удалось расшифровать сохранённый доступ к Тетрике. Подключи Тетрику заново.",
            reply_markup=main_menu_kb(user, is_admin=is_admin),
        )
        return

    ok, status, refreshed = await asyncio.to_thread(
        validate_tetrika,
        stored,
        url=settings.calendar_url,
        timeout=settings.calendar_timeout,
    )
    stored_enc = user.tetrika_cookie_enc
    if refreshed:
        updated_enc = box.encrypt(refreshed)
        if updated_enc:
            stored_enc = updated_enc
    db.set_tetrika_cookie(user.tg_user_id, stored_enc, status)
    updated = db.get_user(user.tg_user_id)
    if ok:
        await callback.message.answer(
            f"✅ Тетрика на связи: {_e(status)}",
            reply_markup=status_kb(updated, is_admin=is_admin),
        )
    else:
        await callback.message.answer(
            f"❌ Тетрика не приняла сохранённый доступ: {_e(status)}\n\n"
            "Возможно, вход устарел. Нажми «🔑 Обновить доступ к Тетрике» — "
            "можно войти по SMS-коду или по cookie.",
            reply_markup=main_menu_kb(updated, is_admin=is_admin),
        )


# ---------------------------------------------------------------------------
# Отключение и удаление данных
# ---------------------------------------------------------------------------


@router.callback_query(F.data == "disconnect_menu")
async def cb_disconnect_menu(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()
    user = ensure_user(callback.from_user, db)
    await callback.message.answer(
        "🚫 <b>Отключение и удаление данных</b>\n\n"
        "• «Отключить Telegram» — удалит сохранённую сессию Telegram из бота.\n"
        "• «Удалить доступ к Тетрике» — удалит сохранённый вход в Тетрику "
        "(сессию по SMS или cookie).\n"
        "• «Удалить все данные» — удалит и то, и другое.\n\n"
        "Что сделать?",
        reply_markup=disconnect_menu_kb(user),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "disconnect_tg")
async def cb_disconnect_tg(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    is_admin = user_id in settings.admin_ids
    await cancel_pending(user_id, bot)
    await state.clear()
    user = db.get_user(user_id)
    if user is None or not user.has_telegram:
        await callback.message.answer(
            "Telegram уже отключён.",
            reply_markup=main_menu_kb(user, is_admin=is_admin),
        )
        return
    db.clear_tg(user_id)
    db.set_auto_reply(user_id, False)
    db.audit(user_id, "telegram_disconnected")
    await callback.message.answer(
        "✅ <b>Telegram отключён.</b>\n\n"
        "Сохранённая сессия удалена из бота. Чтобы отозвать доступ полностью, "
        "удали устройство в Telegram → Настройки → Устройства.",
        reply_markup=main_menu_kb(db.get_user(user_id), is_admin=is_admin),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "disconnect_tetrika")
async def cb_disconnect_tetrika(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
    settings: Settings,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    is_admin = user_id in settings.admin_ids
    await cancel_pending(user_id, bot)
    await state.clear()
    user = db.get_user(user_id)
    if user is None or not user.has_tetrika:
        await callback.message.answer(
            "Доступ к Тетрике уже удалён.",
            reply_markup=main_menu_kb(user, is_admin=is_admin),
        )
        return
    db.clear_tetrika(user_id)
    db.audit(user_id, "tetrika_disconnected")
    await callback.message.answer(
        "✅ <b>Доступ к Тетрике удалён.</b>\n\n"
        "Сохранённые токены или cookie стёрты из бота.",
        reply_markup=main_menu_kb(db.get_user(user_id), is_admin=is_admin),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "delete_all")
async def cb_delete_all(callback: CallbackQuery, db: Database) -> None:
    await callback.answer()
    ensure_user(callback.from_user, db)
    await callback.message.answer(
        "🗑 <b>Удалить все данные?</b>\n\n"
        "Это необратимо: сохранённая сессия Telegram и доступ к Тетрике будут удалены "
        "из бота. Аккаунт в Telegram и доступ к Тетрике при этом не пострадают.",
        reply_markup=delete_confirm_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "confirm_delete_all")
async def cb_confirm_delete_all(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()
    db.delete_user(user_id)
    db.audit(user_id, "user_deleted")
    await callback.message.answer(
        "🗑 <b>Все данные удалены.</b>\n\n"
        "Чтобы отозвать доступ к Telegram полностью, удали устройство в "
        "Telegram → Настройки → Устройства.\n\n"
        "Начать заново: /start",
        reply_markup=main_menu_kb(None),
        link_preview_options=NO_PREVIEW,
    )
