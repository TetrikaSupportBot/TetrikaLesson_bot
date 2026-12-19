"""Проверка доступности заявок для пользователей мультибота.

Два режима (users.availability_mode):
  * schedule — свободные окна из календаря Тетрики пользователя
    (забираются по его сохранённому доступу и кэшируются);
  * custom   — свои промежутки по дням недели и часам (users.custom_availability).

Модуль используется диспетчером уведомлений (multibot/notifier.py):
заявка не отправляется, если её время не попадает в доступность получателя.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import date, datetime
from typing import Any, Mapping, Optional

import availability as av

from .config import Settings
from .crypto import SecretBox
from .db import Database, User
from .tetrika import fetch_calendar_payload

log = logging.getLogger("multibot.availability")

FreeByDay = dict[date, list[tuple[datetime, datetime]]]


def extract_offer_availability(payload_raw: Optional[str]) -> Optional[dict[str, Any]]:
    """Достаёт из payload уведомления описание времени заявки."""
    if not payload_raw:
        return None
    try:
        data = json.loads(payload_raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    avail = data.get("availability")
    if isinstance(avail, dict):
        return avail
    if "posted_at" in data and ("units" in data or "flex" in data):
        return data
    return None


def fits_user_availability(
    user: User,
    offer_availability: Optional[dict[str, Any]],
    free_by_day: Optional[Mapping[date, list[tuple[datetime, datetime]]]] = None,
) -> bool:
    """Подходит ли заявка под доступность пользователя.

    Если в уведомлении нет данных о времени заявки — не фильтруем (True).
    Для schedule без переданных окон (не удалось получить календарь) — True,
    чтобы не терять заявки при временных сбоях.
    """
    if not isinstance(offer_availability, dict):
        return True
    if user.availability_mode_value == av.MODE_CUSTOM:
        windows = user.custom_windows
        return av.offer_matches_availability(
            offer_availability, av.CustomFreeDays(windows)
        )
    if free_by_day is None:
        return True
    return av.offer_matches_availability(offer_availability, free_by_day)


class UserFreeWindowsCache:
    """Кэш свободных окон из расписания Тетрики для режима schedule."""

    def __init__(
        self,
        db: Database,
        box: SecretBox,
        settings: Settings,
        *,
        ttl_sec: float = 300.0,
        error_ttl_sec: float = 60.0,
    ) -> None:
        self.db = db
        self.box = box
        self.settings = settings
        self.ttl_sec = ttl_sec
        self.error_ttl_sec = error_ttl_sec
        self._lock = threading.Lock()
        self._entries: dict[
            int, tuple[float, Optional[FreeByDay], Optional[str]]
        ] = {}

    def invalidate(self, tg_user_id: Optional[int] = None) -> None:
        with self._lock:
            if tg_user_id is None:
                self._entries.clear()
            else:
                self._entries.pop(tg_user_id, None)

    def _cached(
        self, tg_user_id: int
    ) -> tuple[bool, Optional[FreeByDay], Optional[str]]:
        with self._lock:
            entry = self._entries.get(tg_user_id)
        if entry is None:
            return False, None, None
        expires_at, free, error = entry
        if expires_at <= time.monotonic():
            return False, None, None
        return True, free, error

    def _store(
        self, tg_user_id: int, free: Optional[FreeByDay], error: Optional[str]
    ) -> None:
        ttl = self.ttl_sec if free is not None else self.error_ttl_sec
        with self._lock:
            self._entries[tg_user_id] = (time.monotonic() + ttl, free, error)

    def get_sync(
        self, tg_user_id: int, *, force: bool = False
    ) -> tuple[Optional[FreeByDay], Optional[str]]:
        if not force:
            hit, free, error = self._cached(tg_user_id)
            if hit:
                return free, error

        user = self.db.get_user(tg_user_id)
        if user is None or not user.has_tetrika:
            error = "нет доступа к Тетрике"
            self._store(tg_user_id, None, error)
            return None, error

        stored = (
            self.box.decrypt(user.tetrika_cookie_enc)
            if user.tetrika_cookie_enc
            else None
        )
        if not stored:
            error = "не удалось расшифровать доступ к Тетрике"
            self._store(tg_user_id, None, error)
            return None, error

        try:
            ok, status, payload, updated = fetch_calendar_payload(
                stored,
                url=self.settings.calendar_url,
                timeout=self.settings.calendar_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            log.warning("Календарь Тетрики для пользователя %s: %s", tg_user_id, error)
            self._store(tg_user_id, None, error)
            return None, error

        if updated:
            enc = self.box.encrypt(updated)
            if enc:
                self.db.set_tetrika_cookie(tg_user_id, enc, status)

        if not ok or not isinstance(payload, dict):
            log.warning(
                "Календарь Тетрики для пользователя %s не получен: %s",
                tg_user_id,
                status,
            )
            self._store(tg_user_id, None, status)
            return None, status

        free = av.build_free_windows_from_payload(payload)
        self._store(tg_user_id, free, None)
        return free, None

    async def get(
        self, tg_user_id: int, *, force: bool = False
    ) -> tuple[Optional[FreeByDay], Optional[str]]:
        return await asyncio.to_thread(self.get_sync, tg_user_id, force=force)
