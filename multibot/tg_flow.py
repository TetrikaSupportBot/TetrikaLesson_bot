from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

from aiogram import Bot, F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InputMediaPhoto,
    Message,
)
from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeEmptyError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)

from .config import Settings
from .crypto import SecretBox
from .db import Database
from .states import ConnectStates
from .telegram_auth import (
    check_target_chat,
    display_name,
    make_client,
    normalize_phone,
    render_qr_png,
)
from .tetrika_flow import begin_tetrika
from .texts import (
    CODE_EXPIRED,
    CODE_INVALID,
    CODE_SENT,
    PASSWORD_INVALID,
    PHONE_ASK,
    PHONE_INVALID,
    QR_ACCEPTED,
    QR_CANCELLED,
    QR_CAPTION,
    QR_CHOOSE_HELP,
    QR_EXPIRED,
    QR_FAILED,
    STEP1_INTRO,
    STEP1_RECONNECT_NOTE,
    TEXT_2FA,
)
from .ui import (
    NO_PREVIEW,
    cancel_kb,
    chat_result_text,
    empty_kb,
    ensure_user,
    main_menu_kb,
    methods_kb,
    phone_retry_kb,
    qr_retry_kb,
)

log = logging.getLogger("multibot.tg")
router = Router(name="tg_flow")


@dataclass
class PendingPhone:
    client: TelegramClient
    phone: str
    phone_code_hash: str


@dataclass
class PendingQR:
    client: TelegramClient
    qr: Any
    chat_id: int
    message_id: int
    task: Optional[asyncio.Task] = None


_pending_phone: dict[int, PendingPhone] = {}
_pending_2fa: dict[int, TelegramClient] = {}
_pending_qr: dict[int, PendingQR] = {}


async def _quiet_disconnect(client: TelegramClient) -> None:
    try:
        await client.disconnect()
    except Exception:  # noqa: BLE001
        pass


async def _safe_delete(message: Message) -> bool:
    try:
        await message.delete()
        return True
    except Exception:  # noqa: BLE001
        return False


async def cancel_pending(user_id: int, bot: Optional[Bot] = None) -> None:
    """Прерывает незавершённый вход (телефон, 2FA или QR) и освобождает соединения."""
    phone = _pending_phone.pop(user_id, None)
    if phone is not None:
        await _quiet_disconnect(phone.client)

    two_factor = _pending_2fa.pop(user_id, None)
    if two_factor is not None:
        await _quiet_disconnect(two_factor)

    qr = _pending_qr.pop(user_id, None)
    if qr is not None:
        if qr.task is not None:
            qr.task.cancel()
            await asyncio.gather(qr.task, return_exceptions=True)
        await _quiet_disconnect(qr.client)
        if bot is not None:
            try:
                await bot.edit_message_caption(
                    chat_id=qr.chat_id,
                    message_id=qr.message_id,
                    caption=QR_CANCELLED,
                    reply_markup=empty_kb(),
                )
            except Exception:  # noqa: BLE001
                pass


def _format_account(me: Any) -> str:
    name = html.escape(display_name(me) or "без имени", quote=False)
    username = ""
    if getattr(me, "username", None):
        username = f" (@{html.escape(me.username, quote=False)})"
    return f"<b>{name}</b>{username}"


async def _finish_login(
    bot: Bot,
    chat_id: int,
    user_id: int,
    me: Any,
    client: TelegramClient,
    db: Database,
    box: SecretBox,
    from_user: Any,
    state: FSMContext,
    settings: Settings,
    note: Optional[str] = None,
) -> None:
    try:
        session = client.session.save()
        encrypted = box.encrypt(session)
        if not encrypted:
            raise RuntimeError("не удалось зашифровать сессию")
        db.upsert_user(
            user_id,
            getattr(from_user, "username", None),
            getattr(from_user, "first_name", None),
        )
        db.set_tg_session(
            user_id,
            encrypted,
            int(me.id),
            getattr(me, "username", None),
            display_name(me),
        )
        db.audit(user_id, "telegram_linked", f"account_id={me.id}")
        user = db.get_user(user_id)
    except Exception as exc:  # noqa: BLE001
        log.exception("Не удалось сохранить Telegram-сессию для %s", user_id)
        await _quiet_disconnect(client)
        await state.clear()
        await bot.send_message(
            chat_id,
            f"⚠️ Не удалось сохранить сессию Telegram: {type(exc).__name__}.\n"
            "Попробуй подключить Telegram ещё раз.",
            reply_markup=methods_kb(),
        )
        return

    # Проверяем, что в Telegram пользователя есть наш чат замен.
    chat_found, chat_info = await check_target_chat(client, settings.target_chat_id)
    try:
        db.set_tg_chat(user_id, chat_found, chat_info)
        db.audit(
            user_id,
            "telegram_target_chat_check",
            f"found={int(chat_found)} {chat_info}".strip(),
        )
        user = db.get_user(user_id)
    except Exception:  # noqa: BLE001
        log.exception("Не удалось сохранить результат проверки чата замен")

    await _quiet_disconnect(client)

    lines = [
        "✅ <b>Шаг 1 из 2 выполнен — Telegram подключён!</b>",
        "",
        f"Аккаунт: {_format_account(me)}",
        "",
        chat_result_text(chat_found, chat_info, settings.target_chat_title),
        "",
        "Сессия сохранена в зашифрованном виде. Отозвать доступ можно в "
        "Telegram → Настройки → Устройства.",
    ]
    if note:
        lines += ["", note]

    if user is not None and user.has_tetrika:
        lines += ["", "Тетрика уже была подключена ранее — доступ остался на месте."]
        await bot.send_message(
            chat_id,
            "\n".join(lines),
            reply_markup=main_menu_kb(user, is_admin=user_id in settings.admin_ids),
        )
    else:
        await bot.send_message(chat_id, "\n".join(lines))
        await begin_tetrika(bot, chat_id, user_id, state, db)


async def _start_qr(
    bot: Bot,
    from_user: Any,
    chat_id: int,
    state: FSMContext,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    user_id = from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()

    client = make_client(settings)
    try:
        await client.connect()
        qr = await client.qr_login()
        png = render_qr_png(qr.url)
        msg = await bot.send_photo(
            chat_id,
            BufferedInputFile(png, filename="tg_qr.png"),
            caption=QR_CAPTION,
            reply_markup=cancel_kb(),
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Не удалось начать QR-вход")
        await _quiet_disconnect(client)
        await bot.send_message(
            chat_id,
            f"⚠️ Не удалось начать QR-вход: {type(exc).__name__}.\n"
            "Попробуй ещё раз или войди по телефону.",
            reply_markup=qr_retry_kb(),
        )
        return

    pending = PendingQR(client=client, qr=qr, chat_id=chat_id, message_id=msg.message_id)
    pending.task = asyncio.create_task(
        _qr_wait_loop(bot, pending, from_user, state, settings, db, box)
    )
    _pending_qr[user_id] = pending


async def _edit_qr_photo(bot: Bot, pending: PendingQR, png: bytes, caption: str) -> None:
    media = InputMediaPhoto(
        media=BufferedInputFile(png, filename="tg_qr.png"),
        caption=caption,
    )
    try:
        await bot.edit_message_media(
            chat_id=pending.chat_id,
            message_id=pending.message_id,
            media=media,
            reply_markup=cancel_kb(),
        )
    except Exception:  # noqa: BLE001
        log.warning("Не удалось обновить QR в сообщении, отправляю новое", exc_info=True)
        sent = await bot.send_photo(
            pending.chat_id,
            BufferedInputFile(png, filename="tg_qr.png"),
            caption=caption,
            reply_markup=cancel_kb(),
        )
        pending.message_id = sent.message_id


async def _edit_qr_caption(
    bot: Bot,
    pending: PendingQR,
    caption: str,
    reply_markup: Any = None,
) -> None:
    try:
        await bot.edit_message_caption(
            chat_id=pending.chat_id,
            message_id=pending.message_id,
            caption=caption,
            reply_markup=reply_markup if reply_markup is not None else empty_kb(),
        )
    except Exception:  # noqa: BLE001
        pass


async def _qr_wait_loop(
    bot: Bot,
    pending: PendingQR,
    from_user: Any,
    state: FSMContext,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    user_id = from_user.id
    client = pending.client
    qr = pending.qr
    chat_id = pending.chat_id
    deadline = time.monotonic() + settings.flow_timeout_sec

    try:
        while time.monotonic() < deadline:
            if _pending_qr.get(user_id) is not pending:
                return
            try:
                me = await qr.wait(timeout=25)
            except asyncio.TimeoutError:
                if _pending_qr.get(user_id) is not pending:
                    return
                try:
                    await qr.recreate()
                except Exception as exc:  # noqa: BLE001
                    log.exception("Не удалось обновить QR-код")
                    if _pending_qr.get(user_id) is pending:
                        _pending_qr.pop(user_id, None)
                    await bot.send_message(
                        chat_id,
                        f"{QR_FAILED}\n\n{type(exc).__name__}",
                        reply_markup=qr_retry_kb(),
                    )
                    return
                if _pending_qr.get(user_id) is not pending:
                    return
                png = render_qr_png(qr.url)
                await _edit_qr_photo(bot, pending, png, QR_CAPTION)
                continue
            except SessionPasswordNeededError:
                # QR подтверждён, но у аккаунта включена 2FA.
                _pending_2fa[user_id] = client
                _pending_qr.pop(user_id, None)
                await state.set_state(ConnectStates.waiting_password)
                await _edit_qr_caption(
                    bot,
                    pending,
                    "✅ <b>QR-код принят.</b>\n\nОсталось ввести пароль от Telegram "
                    "(2FA) — напиши его следующим сообщением.",
                )
                await bot.send_message(
                    chat_id,
                    TEXT_2FA,
                    reply_markup=cancel_kb(),
                    link_preview_options=NO_PREVIEW,
                )
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("Ошибка QR-входа")
                _pending_qr.pop(user_id, None)
                await bot.send_message(
                    chat_id,
                    f"{QR_FAILED}\n\n{type(exc).__name__}",
                    reply_markup=qr_retry_kb(),
                )
                return
            else:
                _pending_qr.pop(user_id, None)
                await _edit_qr_caption(bot, pending, QR_ACCEPTED)
                await state.clear()
                await _finish_login(
                    bot, chat_id, user_id, me, client, db, box, from_user, state, settings
                )
                return

        # Время ожидания QR истекло.
        if _pending_qr.get(user_id) is pending:
            _pending_qr.pop(user_id, None)
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=pending.message_id,
                caption=QR_EXPIRED,
                reply_markup=qr_retry_kb(),
            )
        except Exception:  # noqa: BLE001
            await bot.send_message(chat_id, QR_EXPIRED, reply_markup=qr_retry_kb())
    finally:
        if _pending_qr.get(user_id) is pending:
            _pending_qr.pop(user_id, None)
        if _pending_2fa.get(user_id) is not client:
            await _quiet_disconnect(client)


# ---------------------------------------------------------------------------
# Кнопки шага 1
# ---------------------------------------------------------------------------


@router.callback_query(F.data == "connect_tg")
async def cb_connect_tg(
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
    text = STEP1_INTRO + (STEP1_RECONNECT_NOTE if user.has_telegram else "")
    await callback.message.answer(
        text,
        reply_markup=methods_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "tg_choose_help")
async def cb_tg_choose_help(callback: CallbackQuery) -> None:
    await callback.answer()
    await callback.message.answer(
        QR_CHOOSE_HELP,
        reply_markup=methods_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.callback_query(F.data == "tg_qr")
async def cb_tg_qr(
    callback: CallbackQuery,
    state: FSMContext,
    bot: Bot,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    await callback.answer()
    await _start_qr(
        bot,
        callback.from_user,
        callback.message.chat.id,
        state,
        settings,
        db,
        box,
    )


@router.callback_query(F.data == "tg_phone")
async def cb_tg_phone(
    callback: CallbackQuery,
    state: FSMContext,
    db: Database,
    bot: Bot,
) -> None:
    await callback.answer()
    user_id = callback.from_user.id
    await cancel_pending(user_id, bot)
    await state.clear()
    ensure_user(callback.from_user, db)
    await state.set_state(ConnectStates.waiting_phone)
    await callback.message.answer(
        PHONE_ASK,
        reply_markup=cancel_kb(),
        link_preview_options=NO_PREVIEW,
    )


# ---------------------------------------------------------------------------
# Телефон → код → (2FA)
# ---------------------------------------------------------------------------


@router.message(ConnectStates.waiting_phone)
async def msg_phone(
    message: Message,
    state: FSMContext,
    settings: Settings,
) -> None:
    phone = normalize_phone(message.text or "")
    if not phone:
        await message.answer(PHONE_INVALID, reply_markup=cancel_kb())
        return

    user_id = message.from_user.id
    await cancel_pending(user_id)
    client = make_client(settings)
    try:
        await client.connect()
        sent = await client.send_code_request(phone)
    except FloodWaitError as exc:
        await _quiet_disconnect(client)
        await message.answer(
            f"⏳ Telegram просит подождать {exc.seconds} сек. перед следующим кодом.\n"
            "Попробуй позже.",
            reply_markup=cancel_kb(),
        )
        return
    except PhoneNumberInvalidError:
        await _quiet_disconnect(client)
        await message.answer(
            "❌ Telegram считает номер неверным.\n\n"
            "Проверь формат: <b>+79001234567</b> (код страны и номер). "
            "Пришли номер ещё раз.",
            reply_markup=cancel_kb(),
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("Не удалось отправить код")
        await _quiet_disconnect(client)
        await message.answer(
            f"⚠️ Не удалось отправить код: {type(exc).__name__}.\n"
            "Попробуй ещё раз чуть позже или выбери другой способ.",
            reply_markup=phone_retry_kb(),
        )
        return

    _pending_phone[user_id] = PendingPhone(
        client=client,
        phone=phone,
        phone_code_hash=sent.phone_code_hash,
    )
    await state.set_state(ConnectStates.waiting_code)
    await message.answer(
        CODE_SENT,
        reply_markup=cancel_kb(),
        link_preview_options=NO_PREVIEW,
    )


@router.message(ConnectStates.waiting_code)
async def msg_code(
    message: Message,
    state: FSMContext,
    bot: Bot,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    user_id = message.from_user.id
    pending = _pending_phone.get(user_id)
    if pending is None:
        await state.clear()
        await message.answer(
            "⌛ Сессия входа устарела.\n\nНажми «🔄 Попробовать снова» и запроси новый код.",
            reply_markup=phone_retry_kb(),
        )
        return

    code = re.sub(r"\s+", "", message.text or "")
    if not code:
        await message.answer("Пришли код текстом одним сообщением.", reply_markup=cancel_kb())
        return

    try:
        await pending.client.sign_in(
            phone=pending.phone,
            code=code,
            phone_code_hash=pending.phone_code_hash,
        )
    except SessionPasswordNeededError:
        _pending_phone.pop(user_id, None)
        _pending_2fa[user_id] = pending.client
        await state.set_state(ConnectStates.waiting_password)
        await _safe_delete(message)
        await message.answer(
            TEXT_2FA,
            reply_markup=cancel_kb(),
            link_preview_options=NO_PREVIEW,
        )
        return
    except (PhoneCodeInvalidError, PhoneCodeEmptyError):
        await _safe_delete(message)
        await message.answer(CODE_INVALID, reply_markup=cancel_kb())
        return
    except PhoneCodeExpiredError:
        _pending_phone.pop(user_id, None)
        await state.clear()
        await _quiet_disconnect(pending.client)
        await message.answer(CODE_EXPIRED, reply_markup=phone_retry_kb())
        return
    except FloodWaitError as exc:
        await message.answer(
            f"⏳ Слишком много попыток. Telegram просит подождать {exc.seconds} сек.",
            reply_markup=cancel_kb(),
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("Ошибка входа по коду")
        _pending_phone.pop(user_id, None)
        await state.clear()
        await _quiet_disconnect(pending.client)
        await message.answer(
            f"⚠️ Не удалось войти по коду: {type(exc).__name__}.\nПопробуй ещё раз.",
            reply_markup=phone_retry_kb(),
        )
        return

    _pending_phone.pop(user_id, None)
    deleted = await _safe_delete(message)
    try:
        me = await pending.client.get_me()
    except Exception as exc:  # noqa: BLE001
        log.exception("Не удалось получить данные аккаунта")
        await _quiet_disconnect(pending.client)
        await state.clear()
        await message.answer(
            f"⚠️ Не удалось получить данные аккаунта: {type(exc).__name__}.",
            reply_markup=phone_retry_kb(),
        )
        return

    await state.clear()
    note = None if deleted else "⚠️ Не смог удалить сообщение с кодом — удали его вручную."
    await _finish_login(
        bot,
        message.chat.id,
        user_id,
        me,
        pending.client,
        db,
        box,
        message.from_user,
        state,
        settings,
        note=note,
    )


@router.message(ConnectStates.waiting_password)
async def msg_password(
    message: Message,
    state: FSMContext,
    bot: Bot,
    settings: Settings,
    db: Database,
    box: SecretBox,
) -> None:
    user_id = message.from_user.id
    client = _pending_2fa.get(user_id)
    if client is None:
        await state.clear()
        await message.answer(
            "⌛ Сессия входа устарела.\n\nНачни регистрацию заново.",
            reply_markup=phone_retry_kb(),
        )
        return

    password = message.text or ""
    if not password:
        await message.answer(
            "Пришли пароль текстом одним сообщением.", reply_markup=cancel_kb()
        )
        return

    try:
        await client.sign_in(password=password)
    except PasswordHashInvalidError:
        await _safe_delete(message)
        await message.answer(PASSWORD_INVALID, reply_markup=cancel_kb())
        return
    except FloodWaitError as exc:
        await message.answer(
            f"⏳ Слишком много попыток. Telegram просит подождать {exc.seconds} сек.",
            reply_markup=cancel_kb(),
        )
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("Ошибка 2FA")
        _pending_2fa.pop(user_id, None)
        await state.clear()
        await _quiet_disconnect(client)
        await message.answer(
            f"⚠️ Не удалось войти с паролем: {type(exc).__name__}.\nПопробуй заново.",
            reply_markup=phone_retry_kb(),
        )
        return

    _pending_2fa.pop(user_id, None)
    deleted = await _safe_delete(message)
    await state.clear()
    try:
        me = await client.get_me()
    except Exception as exc:  # noqa: BLE001
        log.exception("Не удалось получить данные аккаунта")
        await _quiet_disconnect(client)
        await message.answer(
            f"⚠️ Не удалось получить данные аккаунта: {type(exc).__name__}.",
            reply_markup=phone_retry_kb(),
        )
        return

    note = (
        None
        if deleted
        else "⚠️ Не смог удалить сообщение с паролем — удали его вручную "
        "(долгое нажатие → Удалить)."
    )
    await _finish_login(
        bot,
        message.chat.id,
        user_id,
        me,
        client,
        db,
        box,
        message.from_user,
        state,
        settings,
        note=note,
    )
