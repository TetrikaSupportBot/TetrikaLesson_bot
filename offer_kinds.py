"""Типы замен для фильтра пользователя: разовые/постоянные и повышенная выплата."""
from __future__ import annotations

import json
from typing import Iterable, Optional

# Канонические ключи фильтра (хранятся в users.offer_kinds как JSON-список).
KIND_ONE_TIME = "one_time"
KIND_PERMANENT = "permanent"
FILTER_KINDS: tuple[str, ...] = (KIND_ONE_TIME, KIND_PERMANENT)
KIND_LABELS: dict[str, str] = {
    KIND_ONE_TIME: "Разовые",
    KIND_PERMANENT: "Постоянные",
}
KIND_LABELS_SHORT: dict[str, str] = {
    KIND_ONE_TIME: "разовые",
    KIND_PERMANENT: "постоянные",
}

# Как типы из offer_parser.detect_kind раскладываются по двум группам.
# Срочная замена, доп. урок, установочный и вводный — это разовые заявки.
# Новая группа — постоянная. Если тип не распознан, считаем заявку разовой:
# так не теряются редкие форматы вроде «Ищем преподавателя на 2 недели».
ONE_TIME_KINDS: frozenset[str] = frozenset({
    "разовая",
    "замена",
    "доп",
    "установочный",
    "вводный",
})
PERMANENT_KINDS: frozenset[str] = frozenset({
    "постоянная",
    "новая группа",
})


def kind_bucket(kind: Optional[str]) -> str:
    """Возвращает каноническую группу типа замены."""
    clean = (kind or "").strip().lower()
    if clean in PERMANENT_KINDS:
        return KIND_PERMANENT
    return KIND_ONE_TIME


def normalize_offer_kinds(values: Iterable[object]) -> list[str]:
    chosen = {str(v).strip().lower() for v in values}
    return [kind for kind in FILTER_KINDS if kind in chosen]


def parse_offer_kinds(raw: Optional[str]) -> list[str]:
    """NULL/битый JSON трактуем как «включены все типы» (по умолчанию)."""
    if raw is None:
        return list(FILTER_KINDS)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return list(FILTER_KINDS)
    if not isinstance(data, list):
        return list(FILTER_KINDS)
    return normalize_offer_kinds(data)


def dump_offer_kinds(values: Iterable[object]) -> str:
    return json.dumps(normalize_offer_kinds(values), ensure_ascii=False)


def offer_kind_exclusion_reason(
    kind: Optional[str],
    increased_rate: bool,
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
) -> Optional[str]:
    """Причина, по которой слот не проходит фильтр типов, или None."""
    allowed = (
        set(FILTER_KINDS)
        if allowed_kinds is None
        else set(normalize_offer_kinds(allowed_kinds))
    )
    label = (kind or "без типа").strip() or "без типа"
    if kind_bucket(kind) not in allowed:
        return f"{label} (тип выключен)"
    if increased_only and not increased_rate:
        return f"{label} (без повыш. выплаты)"
    return None


def offer_matches_filter(
    kind: Optional[str],
    increased_rate: bool,
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool,
) -> bool:
    return (
        offer_kind_exclusion_reason(kind, increased_rate, allowed_kinds, increased_only)
        is None
    )


def decision_offer_kind_info(decision: object) -> tuple[list[str], bool]:
    """Возвращает (группы типов замен, есть ли повышенная выплата) для решения.

    Смотрит слоты и гибкие окна, которые остались в решении. Используется,
    чтобы положить в payload уведомления данные для повторной проверки
    пользовательского фильтра перед доставкой.
    """
    kinds: set[str] = set()
    has_increased_rate = False
    for unit in getattr(decision, "units", None) or []:
        for slot in getattr(unit, "slots", None) or []:
            kinds.add(kind_bucket(getattr(slot, "kind", None)))
            if getattr(slot, "increased_rate", False):
                has_increased_rate = True
    for flex_result in getattr(decision, "flex", None) or []:
        flex_data = getattr(flex_result, "flex", None)
        if not isinstance(flex_data, dict):
            flex_data = flex_result if isinstance(flex_result, dict) else {}
        kinds.add(kind_bucket(flex_data.get("kind")))
        if flex_data.get("increased_rate"):
            has_increased_rate = True
    return sorted(kinds), has_increased_rate


def format_kind_filter(
    allowed_kinds: Optional[Iterable[str]],
    increased_only: bool = False,
) -> str:
    """Короткое описание фильтра для отчётов, heartbeat и меню."""
    kinds = (
        list(FILTER_KINDS)
        if allowed_kinds is None
        else normalize_offer_kinds(allowed_kinds)
    )
    if not kinds:
        base = "типы выключены"
    elif set(kinds) == set(FILTER_KINDS):
        base = "разовые и постоянные"
    else:
        base = "только " + " и ".join(KIND_LABELS_SHORT[k] for k in kinds)
    if increased_only:
        base += "; только с повышенной выплатой"
    return base
