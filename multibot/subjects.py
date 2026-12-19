from __future__ import annotations

import json
from typing import Any, Iterable, Optional

# Порядок важен: в этом порядке предметы показываются в меню бота.
# Должен совпадать с SUBJECTS в offer_parser.py и ALLOWED_SUBJECTS в match_ksenia.py.
# Короткие названия — как в официальном сообщении Тетрики.
ALLOWED_SUBJECTS: tuple[str, ...] = (
    "Scratch 1-2 класс",
    "Scratch 3-4 класс",
    "Python",
    "Python Pro",
    "Блоксели/Мастер программирования",
    "Roblox Lua",
    "Roblox Lua Pro",
    "Web разработка",
    "Unity",
    "3D-геймдизайн",
)

# Старые названия из прежних версий бота/БД -> новые канонические.
# Должен совпадать с LEGACY_SUBJECT_ALIASES в offer_parser.py.
LEGACY_SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "Scratch": ("Scratch 1-2 класс", "Scratch 3-4 класс"),
    "Мастер программирования": ("Блоксели/Мастер программирования",),
    "Блоксели": ("Блоксели/Мастер программирования",),
    "Роблокс": ("Roblox Lua",),
    "Программирование на языке Lua": ("Roblox Lua",),
    "Программирование на языке Lua Pro": ("Roblox Lua Pro",),
    "Web-разработка": ("Web разработка",),
    "Блочные языки": ("Scratch 1-2 класс",),
}


def normalize_subjects(values: Iterable[Any]) -> list[str]:
    """Оставляет только разрешённые предметы в каноническом порядке, без дублей.

    Старые названия (Scratch, Мастер программирования, Роблокс, ...) переводятся
    в новые, чтобы сохранённые настройки не потерялись после обновления.
    """
    expanded: set[str] = set()
    for value in values:
        subject = str(value)
        if subject in ALLOWED_SUBJECTS:
            expanded.add(subject)
        elif subject in LEGACY_SUBJECT_ALIASES:
            expanded.update(LEGACY_SUBJECT_ALIASES[subject])
    return [subject for subject in ALLOWED_SUBJECTS if subject in expanded]


def parse_tracked_subjects(raw: Optional[str]) -> list[str]:
    """NULL/битый JSON трактуем как «все предметы» (значение по умолчанию)."""
    if raw is None:
        return list(ALLOWED_SUBJECTS)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return list(ALLOWED_SUBJECTS)
    if not isinstance(data, list):
        return list(ALLOWED_SUBJECTS)
    return normalize_subjects(data)


def dump_tracked_subjects(subjects: Iterable[Any]) -> str:
    return json.dumps(normalize_subjects(subjects), ensure_ascii=False)
