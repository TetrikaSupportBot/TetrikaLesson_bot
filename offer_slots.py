"""Слоты поиска замен: источник свободных окон + фильтр типов/выплаты.

У пользователя может быть несколько независимых слотов. Каждый слот задаёт:
  * источник окон: `schedule` — свободные окна из расписания Тетрики,
    `custom` — свои промежутки по дням недели;
  * фильтр типов замен (разовые/постоянные) и признак «только с повышенной
    выплатой».

Заявка считается подходящей, если она целиком помещается хотя бы в один слот
и проходит его фильтр типов/выплаты. Модуль не зависит от aiogram/Telethon:
его используют БД мультибота, воркер, диспетчер уведомлений и тесты.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

import availability as av
from offer_kinds import (
    FILTER_KINDS,
    format_kind_filter,
    normalize_offer_kinds,
    offer_matches_filter,
    parse_offer_kinds,
)

SOURCE_SCHEDULE = av.MODE_SCHEDULE  # "schedule"
SOURCE_CUSTOM = av.MODE_CUSTOM  # "custom"
SOURCES: tuple[str, ...] = (SOURCE_SCHEDULE, SOURCE_CUSTOM)
MAX_SLOTS = 20


def normalize_slot_source(value: Optional[str]) -> str:
    return SOURCE_CUSTOM if (value or "").strip().lower() == SOURCE_CUSTOM else SOURCE_SCHEDULE


def slot_source_title(source: Optional[str]) -> str:
    if normalize_slot_source(source) == SOURCE_CUSTOM:
        return "🕓 свои промежутки"
    return "📅 расписание Тетрики"


@dataclass(frozen=True)
class UserSlot:
    """Один слот пользователя в том виде, в каком он хранится в SQLite."""

    id: Optional[int]
    tg_user_id: Optional[int] = None
    position: int = 0
    title: str = ""
    source: str = SOURCE_SCHEDULE
    custom_availability: Optional[str] = None
    offer_kinds: Optional[str] = None
    offer_increased_only: int = 0

    @property
    def source_value(self) -> str:
        return normalize_slot_source(self.source)

    @property
    def custom_windows(self) -> dict[int, list[tuple[int, int]]]:
        return av.parse_custom_availability(self.custom_availability)

    @property
    def allowed_kinds_list(self) -> list[str]:
        """NULL/битый JSON — оба типа включены; [] — оба типа выключены."""
        return parse_offer_kinds(self.offer_kinds)

    @property
    def increased_only_value(self) -> bool:
        return bool(self.offer_increased_only)


@dataclass
class SlotSpec:
    """Слот с уже вычисленными свободными окнами — для проверки заявки."""

    slot_id: Optional[int]
    title: str
    source: str
    free_by_day: Any
    allowed_kinds: tuple[str, ...] = tuple(FILTER_KINDS)
    increased_only: bool = False

    @property
    def filter_text(self) -> str:
        return format_kind_filter(self.allowed_kinds, self.increased_only)

    @property
    def source_text(self) -> str:
        return slot_source_title(self.source)


def slot_display_name(title: Optional[str], index: int) -> str:
    clean = (title or "").strip()
    return clean or f"Слот {index}"


def format_slot_source(slot: UserSlot) -> str:
    if slot.source_value == SOURCE_CUSTOM:
        return "🕓 свои промежутки — " + av.format_custom_availability(slot.custom_windows)
    return "📅 по свободным часам из расписания Тетрики"


def format_slot_summary(slot: UserSlot) -> str:
    return (
        f"{format_slot_source(slot)} · типы: "
        f"{format_kind_filter(slot.allowed_kinds_list, slot.increased_only_value)}"
    )


def slot_short_summary(slot: UserSlot) -> str:
    """Короткая подпись для кнопки списка слотов."""
    kind_txt = format_kind_filter(slot.allowed_kinds_list, slot.increased_only_value)
    if slot.source_value == SOURCE_CUSTOM:
        src = "🕓 " + av.format_custom_availability(slot.custom_windows)
    else:
        src = "📅 расписание"
    return f"{src} · {kind_txt}"


def slot_label(slot: UserSlot, index: int) -> str:
    return slot_display_name(slot.title, index)


def format_slots_summary(slots: Iterable[UserSlot]) -> str:
    items = list(slots)
    if not items:
        return "слоты не настроены"
    parts = [
        f"{slot_label(slot, idx)}: {format_slot_summary(slot)}"
        for idx, slot in enumerate(items, 1)
    ]
    return "; ".join(parts)


def build_slot_specs(
    slots: Iterable[UserSlot],
    *,
    base_free: Optional[Mapping[Any, Any]] = None,
    reserved: Iterable[tuple[Any, Any]] = (),
) -> list[SlotSpec]:
    """Собирает слоты с готовыми свободными окнами из расписания/промежутков."""
    reserved_list = list(reserved or ())
    specs: list[SlotSpec] = []
    schedule_free: Optional[dict] = None
    for idx, slot in enumerate(slots, 1):
        if slot.source_value == SOURCE_CUSTOM:
            free: Any = av.CustomFreeDays(slot.custom_windows, reserved=reserved_list)
        elif base_free is not None:
            if schedule_free is None:
                schedule_free = av.apply_reservations(base_free, reserved_list)
            free = schedule_free
        else:
            free = None
        specs.append(
            SlotSpec(
                slot_id=slot.id,
                title=slot_label(slot, idx),
                source=slot.source_value,
                free_by_day=free,
                allowed_kinds=tuple(slot.allowed_kinds_list),
                increased_only=slot.increased_only_value,
            )
        )
    return specs


# ---------------------------------------------------------------------------
# Проверка заявки под слот (используется и при доставке уведомлений)
# ---------------------------------------------------------------------------

def offer_kind_info_matches(
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
    offer_kinds: Iterable[Any],
    increased_rate: bool,
) -> bool:
    """Проверяет верхнеуровневый список типов заявки (без разбивки по слотам)."""
    allowed = set(
        FILTER_KINDS
        if allowed_kinds is None
        else normalize_offer_kinds(allowed_kinds)
    )
    kinds = {str(k) for k in offer_kinds or [] if str(k)}
    if not kinds:
        return True
    if not allowed or not any(k in allowed for k in kinds):
        return False
    if increased_only and not increased_rate:
        return False
    return True


def _unit_parts(unit: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = unit.get("parts")
    if isinstance(raw, list):
        return [p for p in raw if isinstance(p, dict)]
    return []


def availability_has_item_kinds(availability: Any) -> bool:
    if not isinstance(availability, dict):
        return False
    for unit in availability.get("units") or []:
        if not isinstance(unit, dict):
            continue
        if "kind" in unit or "increased_rate" in unit or _unit_parts(unit):
            return True
    for item in availability.get("flex") or []:
        if not isinstance(item, dict):
            continue
        if "kind" in item or "increased_rate" in item:
            return True
        nested = item.get("flex")
        if isinstance(nested, dict) and ("kind" in nested or "increased_rate" in nested):
            return True
    return False


def _unit_matches_slot(
    unit: Mapping[str, Any],
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
) -> Optional[bool]:
    """True/False — есть ли метаданные типа; None — метаданных нет."""
    parts = _unit_parts(unit)
    if parts:
        return all(
            offer_matches_filter(
                p.get("kind"),
                bool(p.get("increased_rate")),
                allowed_kinds,
                increased_only,
            )
            for p in parts
        )
    if "kind" in unit or "increased_rate" in unit:
        return offer_matches_filter(
            unit.get("kind"),
            bool(unit.get("increased_rate")),
            allowed_kinds,
            increased_only,
        )
    return None


def _flex_matches_slot(
    item: Mapping[str, Any],
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
) -> Optional[bool]:
    if "kind" in item or "increased_rate" in item:
        return offer_matches_filter(
            item.get("kind"),
            bool(item.get("increased_rate")),
            allowed_kinds,
            increased_only,
        )
    nested = item.get("flex")
    if isinstance(nested, Mapping) and (
        "kind" in nested or "increased_rate" in nested
    ):
        return offer_matches_filter(
            nested.get("kind"),
            bool(nested.get("increased_rate")),
            allowed_kinds,
            increased_only,
        )
    return None


def filter_availability_by_slot(
    availability: Any,
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
) -> Optional[dict[str, Any]]:
    """Оставляет в описании заявки только части, проходящие фильтр слота.

    Новый формат payload хранит тип/выплату у каждого слота/гибкого окна,
    поэтому смешанные сообщения проверяются точно. Для старых payload без
    метаданных у элементов используется верхнеуровневый список `offer_kinds`.
    """
    if not isinstance(availability, dict):
        return None
    units = [u for u in (availability.get("units") or []) if isinstance(u, dict)]
    flex = [f for f in (availability.get("flex") or []) if isinstance(f, dict)]

    if availability_has_item_kinds(availability):
        kept_units: list[dict[str, Any]] = []
        for unit in units:
            verdict = _unit_matches_slot(unit, allowed_kinds, increased_only)
            if verdict is False:
                continue
            kept_units.append(unit)
        kept_flex: list[dict[str, Any]] = []
        for item in flex:
            verdict = _flex_matches_slot(item, allowed_kinds, increased_only)
            if verdict is False:
                continue
            kept_flex.append(item)
    else:
        offer_kinds = availability.get("offer_kinds")
        if (
            isinstance(offer_kinds, (list, tuple))
            and offer_kinds
            and not offer_kind_info_matches(
                allowed_kinds,
                increased_only,
                offer_kinds,
                bool(availability.get("increased_rate")),
            )
        ):
            kept_units, kept_flex = [], []
        else:
            kept_units, kept_flex = units, flex

    return {
        "posted_at": availability.get("posted_at"),
        "units": kept_units,
        "flex": kept_flex,
    }


def offer_matches_slot(
    availability: Any,
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
    free_by_day: Any = None,
) -> bool:
    """Подходит ли заявка под слот: тип/выплата и (если окна известны) время."""
    if not isinstance(availability, dict):
        return True
    filtered = filter_availability_by_slot(availability, allowed_kinds, increased_only)
    if filtered is None:
        return True
    if not filtered.get("units") and not filtered.get("flex"):
        return False
    if free_by_day is None:
        # Не удалось получить расписание/окна: проверен только фильтр типов.
        return True
    return av.offer_matches_availability(filtered, free_by_day)


def slot_accepts_offer(
    slot: UserSlot,
    payload_data: Optional[Mapping[str, Any]],
    offer_availability: Any,
    free_by_day: Any = None,
) -> bool:
    """Подходит ли заявка (payload уведомления) под конкретный слот пользователя."""
    allowed = slot.allowed_kinds_list
    increased_only = slot.increased_only_value
    if isinstance(offer_availability, dict) and (
        offer_availability.get("units") or offer_availability.get("flex")
    ):
        return offer_matches_slot(offer_availability, allowed, increased_only, free_by_day)
    if isinstance(payload_data, Mapping):
        kinds = payload_data.get("offer_kinds")
        if isinstance(kinds, (list, tuple)) and kinds:
            return offer_kind_info_matches(
                allowed,
                increased_only,
                kinds,
                bool(payload_data.get("increased_rate")),
            )
    return True


def slot_accepts_kind_info(
    slot: UserSlot,
    payload_data: Optional[Mapping[str, Any]],
) -> bool:
    """Проверка только типа/выплаты (без времени): для получателей «всех заявок»."""
    if not isinstance(payload_data, Mapping):
        return True
    allowed = slot.allowed_kinds_list
    increased_only = slot.increased_only_value
    availability = payload_data.get("availability")
    if isinstance(availability, dict) and (
        availability.get("units") or availability.get("flex")
    ):
        filtered = filter_availability_by_slot(availability, allowed, increased_only)
        return bool(filtered and (filtered.get("units") or filtered.get("flex")))
    kinds = payload_data.get("offer_kinds")
    if isinstance(kinds, (list, tuple)) and kinds:
        return offer_kind_info_matches(
            allowed,
            increased_only,
            kinds,
            bool(payload_data.get("increased_rate")),
        )
    return True
