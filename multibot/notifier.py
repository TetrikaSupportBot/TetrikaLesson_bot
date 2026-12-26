from __future__ import annotations

import asyncio
import html
import json
import logging
from datetime import datetime
from typing import Any, Optional

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import LinkPreviewOptions

import availability as av
import delivery_rules as rules
from offer_slots import (
    SOURCE_CUSTOM,
    SOURCE_SCHEDULE,
    slot_accepts_kind_info,
    slot_accepts_offer,
)

from .availability_service import (
    UserFreeWindowsCache,
    extract_offer_availability,
    fits_user_availability,
)
from .config import Settings
from .crypto import SecretBox
from .db import Database

log = logging.getLogger("multibot.notifier")

POLL_INTERVAL_SEC = 2.0
BATCH_SIZE = 20
MAX_ATTEMPTS = 5
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def _render(body: str) -> str:
    # Тексты заявок формируются как обычный текст; экранируем под parse_mode=HTML.
    return html.escape(body, quote=False)


async def _offer_fits_recipient(
    db: Database,
    notification: dict[str, Any],
    free_cache: Optional[UserFreeWindowsCache],
) -> Optional[str]:
    """Возвращает причину пропуска, если заявка не подходит получателю, иначе None."""
    kind = notification.get("kind") or "offer"
    user_id = int(notification["tg_user_id"])
    user = None
    if kind in {"offer", "heartbeat", "service"}:
        user = await asyncio.to_thread(db.get_user, user_id)
        if user is not None and not user.bot_enabled_value:
            # Пользователь сам выключил бота: не шлём ни заявки, ни отчёты, ни служебные.
            return "бот выключен пользователем"
    if kind != "offer":
        return None
    if user is None:
        user = await asyncio.to_thread(db.get_user, user_id)
    if user is None:
        return None
    payload_data: Any = None
    payload_raw = notification.get("payload")
    if payload_raw:
        try:
            payload_data = json.loads(payload_raw)
        except (TypeError, ValueError):
            payload_data = None
    if (
        isinstance(payload_data, dict)
        and payload_data.get("is_indiv")
        and not user.indiv_enabled_value
    ):
        return "индивидуальные замены выключены"
    slots = list(user.slots or ())
    if not slots:
        # Пустой список слотов — заявки не подходят.
        return "слоты поиска замен не настроены"
    if rules.is_always_notified_user(user_id):
        # Ксении все заявки приходят в бот без фильтра доступности и времени,
        # но её слоты всё равно определяют фильтр типов замен/выплаты.
        if isinstance(payload_data, dict) and not any(
            slot_accepts_kind_info(slot, payload_data) for slot in slots
        ):
            return "не подходит по типу замены / выплате"
        return None
    status = payload_data.get("status") if isinstance(payload_data, dict) else None
    if user.notify_scope_value == "success" and status and status != "ok":
        return f"только успешные замены (статус {status})"
    offer_avail = extract_offer_availability(notification.get("payload"))
    free = None
    free_error = None
    if (
        offer_avail is not None
        and free_cache is not None
        and any(slot.source_value == SOURCE_SCHEDULE for slot in slots)
    ):
        free, free_error = await free_cache.get(user_id)
    fits = False
    for slot in slots:
        if slot.source_value == SOURCE_CUSTOM:
            slot_free: Any = av.CustomFreeDays(slot.custom_windows)
        else:
            slot_free = free
        if await asyncio.to_thread(
            slot_accepts_offer, slot, payload_data, offer_avail, slot_free
        ):
            fits = True
            break
    if not fits:
        return "не подходит ни под один слот (типы/выплата или время)"
    if free_error:
        log.warning(
            "Уведомление %s: не удалось проверить расписание пользователя %s (%s) — отправляю без фильтра",
            notification.get("id"), user_id, free_error,
        )
    return None


async def deliver_notification(
    bot: Bot,
    db: Database,
    notification: dict[str, Any],
    *,
    free_cache: Optional[UserFreeWindowsCache] = None,
    now: Optional[datetime] = None,
) -> str:
    """Доставляет одно уведомление и обновляет его статус. Возвращает новый статус."""
    nid = int(notification["id"])
    user_id = int(notification["tg_user_id"])
    attempts = int(notification.get("attempts") or 0)
    if rules.in_quiet_hours(now):
        # Глобальные тихие часы: не отправляем, уведомление остаётся pending до 08:00 МСК
        log.info(
            "Уведомление %s отложено до %s (тихие часы %s)",
            nid,
            rules.next_quiet_end(now).strftime("%d.%m %H:%M"),
            rules.quiet_hours_text(),
        )
        return "pending"
    try:
        skip_reason = await _offer_fits_recipient(db, notification, free_cache)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Ошибка проверки доступности уведомления %s", nid)
        skip_reason = None
    if skip_reason:
        await asyncio.to_thread(db.mark_notification_filtered, nid, skip_reason)
        log.info("Уведомление %s не отправлено: %s", nid, skip_reason)
        return "filtered"
    try:
        await bot.send_message(
            user_id,
            _render(str(notification.get("body") or "")),
            link_preview_options=NO_PREVIEW,
        )
    except TelegramRetryAfter as exc:
        retry_after = max(1, int(getattr(exc, "retry_after", 5)))
        keep = await asyncio.to_thread(
            db.defer_notification,
            nid,
            f"TelegramRetryAfter: {exc}",
            retry_after,
            max_attempts=MAX_ATTEMPTS,
        )
        log.warning(
            "Уведомление %s: Telegram просит подождать %s сек (остаётся pending=%s)",
            nid, retry_after, keep,
        )
        return "pending" if keep else "failed"
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        await asyncio.to_thread(db.mark_notification_failed, nid, str(exc))
        log.warning("Уведомление %s не доставлено пользователю %s: %s", nid, user_id, exc)
        return "failed"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        delay = min(300, 5 * (2 ** min(attempts, 6)))
        keep = await asyncio.to_thread(
            db.defer_notification,
            nid,
            f"{type(exc).__name__}: {exc}",
            delay,
            max_attempts=MAX_ATTEMPTS,
        )
        log.exception(
            "Ошибка отправки уведомления %s пользователю %s (pending=%s)", nid, user_id, keep
        )
        return "pending" if keep else "failed"
    else:
        await asyncio.to_thread(db.mark_notification_sent, nid)
        log.info("Уведомление %s отправлено пользователю %s", nid, user_id)
        return "sent"


async def notification_loop(
    bot: Bot,
    db: Database,
    *,
    box: Optional[SecretBox] = None,
    settings: Optional[Settings] = None,
) -> None:
    """Фоновый диспетчер outbox-таблицы notifications."""
    free_cache = (
        UserFreeWindowsCache(db, box, settings)
        if box is not None and settings is not None
        else None
    )
    log.info(
        "Диспетчер уведомлений запущен (интервал %.1f с, тихие часы %s)%s",
        POLL_INTERVAL_SEC,
        rules.quiet_hours_text(),
        "" if free_cache is not None else " — без проверки расписания",
    )
    quiet_logged = False
    while True:
        try:
            now = rules.to_msk()
            if rules.in_quiet_hours(now):
                if not quiet_logged:
                    log.info(
                        "Тихие часы %s: уведомления отложены до %s",
                        rules.quiet_hours_text(),
                        rules.next_quiet_end(now).strftime("%d.%m %H:%M"),
                    )
                    quiet_logged = True
                until = rules.next_quiet_end(now)
                sleep_sec = max(0.5, min(60.0, (until - now).total_seconds()))
                await asyncio.sleep(sleep_sec)
                continue
            quiet_logged = False
            pending = await asyncio.to_thread(db.pending_notifications, BATCH_SIZE)
            if pending:
                for item in pending:
                    now = rules.to_msk()
                    if rules.in_quiet_hours(now):
                        break
                    await deliver_notification(
                        bot, db, item, free_cache=free_cache, now=now
                    )
                continue
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Ошибка в цикле уведомлений")
        await asyncio.sleep(POLL_INTERVAL_SEC)
