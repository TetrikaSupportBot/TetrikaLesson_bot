from __future__ import annotations

import asyncio
import io
import logging
from typing import Any, Optional

import qrcode
from telethon import TelegramClient
from telethon.sessions import StringSession

from .config import Settings

log = logging.getLogger("multibot.telegram_auth")


def make_client(settings: Settings, session_string: str | None = None) -> TelegramClient:
    session = StringSession(session_string) if session_string else StringSession()
    return TelegramClient(
        session,
        settings.api_id,
        settings.api_hash,
        device_model="Zameny Onboarding",
        system_version="1.0",
        app_version="1.0",
        lang_code="ru",
        system_lang_code="ru",
    )


def render_qr_png(url: str) -> bytes:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def normalize_phone(raw: str) -> str | None:
    cleaned = "".join(ch for ch in (raw or "") if ch.isdigit() or ch == "+")
    if not cleaned:
        return None
    if cleaned.startswith("8") and len(cleaned) == 11:
        cleaned = "+7" + cleaned[1:]
    elif not cleaned.startswith("+"):
        cleaned = "+" + cleaned
    digits = cleaned[1:]
    if not digits.isdigit() or not (8 <= len(digits) <= 15):
        return None
    return cleaned


async def check_target_chat(
    client: TelegramClient, chat_id: int, *, timeout: float = 45.0
) -> tuple[bool, str]:
    """Ищет наш чат (ZAMENY_CHAT_ID) среди диалогов пользователя.

    Возвращает (найден, название_чата_или_описание_ошибки).
    Пустая строка при found=False означает «в диалогах нет».
    """

    async def scan() -> tuple[bool, str]:
        try:
            async for dialog in client.iter_dialogs():
                if dialog.id == chat_id:
                    return True, getattr(dialog, "name", "") or ""
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось проверить чаты пользователя: %s", exc)
            return False, f"проверка не удалась: {type(exc).__name__}"
        return False, ""

    try:
        return await asyncio.wait_for(scan(), timeout=timeout)
    except asyncio.TimeoutError:
        return False, "проверка заняла слишком долго"
    except Exception as exc:  # noqa: BLE001
        return False, f"проверка не удалась: {type(exc).__name__}"


def display_name(entity: Any) -> str:
    parts = [
        getattr(entity, "first_name", None),
        getattr(entity, "last_name", None),
    ]
    name = " ".join(part for part in parts if part).strip()
    if name:
        return name
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    return "без имени"
