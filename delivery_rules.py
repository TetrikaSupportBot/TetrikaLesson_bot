"""Общие правила доставки сообщений (тихие часы, получатели «всех заявок»).

Лежит в корне проекта и копируется в /opt/multibot и /opt/zameny_bot.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

MSK = timezone(timedelta(hours=3))

# Глобальные тихие часы по МСК: с 22:00 до 08:00 ничего не отправляем.
QUIET_START_HOUR = 22
QUIET_END_HOUR = 8

# По умолчанию все заявки (как отчёты) в чат с ботом получает Ксения.
DEFAULT_ALL_OFFERS_USER_IDS = (700000001,)


def to_msk(now: Optional[datetime] = None) -> datetime:
    """Приводит момент времени к МСК (naive считается уже московским)."""
    if now is None:
        return datetime.now(MSK)
    if now.tzinfo is None:
        return now.replace(tzinfo=MSK)
    return now.astimezone(MSK)


def in_quiet_hours(now: Optional[datetime] = None) -> bool:
    """True, если сейчас тихие часы 22:00–08:00 МСК."""
    msk = to_msk(now)
    return msk.hour >= QUIET_START_HOUR or msk.hour < QUIET_END_HOUR


def next_quiet_end(now: Optional[datetime] = None) -> datetime:
    """Ближайшие 08:00 МСК (момент, когда снова можно отправлять)."""
    msk = to_msk(now)
    end = msk.replace(hour=QUIET_END_HOUR, minute=0, second=0, microsecond=0)
    if msk.hour >= QUIET_START_HOUR:
        return end + timedelta(days=1)
    if msk.hour < QUIET_END_HOUR:
        return end
    return msk


def quiet_hours_text() -> str:
    return f"{QUIET_START_HOUR:02d}:00–{QUIET_END_HOUR:02d}:00 МСК"


def always_notify_user_ids() -> set[int]:
    """Telegram ID получателей, которым уведомления идут по всем заявкам.

    Задаётся env MULTIBOT_ALL_OFFERS_USER_IDS (через запятую); по умолчанию —
    Ксения (700000001). none/off/нет — отключить.
    """
    raw = os.getenv("MULTIBOT_ALL_OFFERS_USER_IDS")
    if raw is None or not raw.strip():
        return set(DEFAULT_ALL_OFFERS_USER_IDS)
    text = raw.strip().lower()
    if text in {"none", "off", "нет", "выкл", "выкл.", "-", "0"}:
        return set()
    out: set[int] = set()
    for part in re.split(r"[,;\s]+", raw):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def is_always_notified_user(tg_user_id: int) -> bool:
    return int(tg_user_id) in always_notify_user_ids()
