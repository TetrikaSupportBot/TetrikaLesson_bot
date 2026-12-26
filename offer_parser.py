"""Детерминированный (без ИИ) парсер сообщений ветки «Отмены/замены» Тетрики.

На вход: текст сообщения + дата/время публикации (МСК).
На выход: список слотов занятий (Slot) с датой, временем, предметом, группой,
длительностью, типом замены, дедлайном и флагами уверенности.

Модуль не делает сетевых запросов и не зависит от Telethon.
"""
from __future__ import annotations

import os
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from itertools import product
from typing import Optional

MSK = timezone(timedelta(hours=3))


def _parse_staff_ids() -> frozenset[int]:
    raw = os.getenv("ZAMENY_STAFF_IDS") or ""
    out: set[int] = set()
    for part in re.split(r"[,;\s]+", raw.strip()):
        if part.isdigit():
            out.add(int(part))
    return frozenset(out)


# ID сотрудников, публикующих заявки. Задаётся в .env (ZAMENY_STAFF_IDS),
# в коде не хранится. Если список пуст — автор сообщения не проверяется.
STAFF_IDS = _parse_staff_ids()


def _offer_root_topic() -> Optional[int]:
    raw = (os.getenv("ZAMENY_TOPIC_ID") or os.getenv("MULTIBOT_TARGET_TOPIC_ID") or "").strip()
    return int(raw) if raw.isdigit() else None


def _indiv_topic() -> Optional[int]:
    raw = (
        os.getenv("MULTIBOT_INDIV_TOPIC_ID")
        or os.getenv("ZAMENY_INDIV_TOPIC_ID")
        or ""
    ).strip()
    return int(raw) if raw.isdigit() else None


OFFER_ROOT_TOPIC_ID = _offer_root_topic()
# Вторая ветка — «Индивидуальные занятия»: заявки там публикуют преподаватели,
# а не сотрудники, и разбор идёт по тем же правилам слотов.
INDIV_TOPIC_ID = _indiv_topic()

# Канонические названия предметов — как в сообщении Тетрики:
#   «Визуальное программирование блочные языки» — Scratch 1-2 класс
#   «Визуальное программирование блочные языки Pro» — Scratch 3-4 класс
#   «Программирование на Python» — Python
#   «Программирование на Python Pro» — Python Pro
#   «Мастер программирования разработка 3D игр» — Блоксели/Мастер программирования
#   «Программирование на языке Lua в Roblox Studio» — Roblox Lua
#   «Программирование на языке Lua в Roblox Studio. Pro» — Roblox Lua Pro
#   «Веб-разработка HTML, CSS, JS» — Web разработка
#   «Разработка игр на Unity» — Unity
#   «3D-моделирование и геймдизайн» — 3D-геймдизайн
# Порядок важен: так предметы показываются в меню бота.
SUBJECTS: tuple[str, ...] = (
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

# (каноническое имя, алиасы). Длинные алиасы проверяются раньше коротких.
# "Scratch" без класса — базовый алиас: класс (1-2 или 3-4) определяется по
# контексту строки в resolve_subject(); по умолчанию считаем 1-2 класс.
SUBJECT_ALIASES: list[tuple[str, list[str]]] = [
    ("Scratch 3-4 класс", [
        "визуальное программирование блочные языки. pro",
        "визуальное программирование блочные языки pro",
        "визуальное программирование блочные языки pro.",
        "блочные языки. pro", "блочные языки pro",
        "scratch 3-4 класс", "scratch 3-4класс", "scratch 3-4",
        "scratch 3 - 4 класс", "scratch 3–4 класс", "scratch 3—4 класс",
        "scratch 3 - 4", "скретч 3-4 класс", "скрэтч 3-4 класс",
    ]),
    ("Scratch 1-2 класс", [
        "визуальное программирование блочные языки",
        "scratch 1-2 класс", "scratch 1-2класс", "scratch 1-2",
        "scratch 1 - 2 класс", "scratch 1–2 класс", "scratch 1—2 класс",
        "scratch 1 - 2", "скретч 1-2 класс", "скрэтч 1-2 класс",
        "блочные языки",
    ]),
    ("Roblox Lua Pro", [
        "программирование на языке lua в roblox studio. pro",
        "программирование на языке lua в roblox studio pro",
        "программирование на языке луа в roblox studio. pro",
        "программирование на языке луа в roblox studio pro",
        "программирование на языке lua pro",
        "программирование на языке луа pro",
        "lua в roblox studio. pro", "луа в roblox studio. pro",
        "roblox lua pro", "роблокс lua pro", "lua pro", "луа pro",
    ]),
    ("Roblox Lua", [
        "программирование на языке lua в roblox studio",
        "программирование на языке луа в roblox studio",
        "lua в roblox studio", "луа в roblox studio",
        "roblox lua", "роблокс lua",
        "программирование на языке lua", "программирование на языке луа",
        "программирование lua", "программирование луа",
        "lua", "луа", "луя", "роблокс", "roblox",
    ]),
    ("Блоксели/Мастер программирования", [
        "мастер программирования разработка 3d игр",
        "мастер программирования. разработка 3d игр",
        "мастер программирования: разработка 3d игр",
        "мастер программирования - разработка 3d игр",
        "мастер программирования (разработка 3d игр)",
        "разработка 3d игр",
        "блоксели/мастер программирования",
        "блоксели / мастер программирования",
        "мастер программирования", "мастер-программирования",
        "мастеру программирования", "мастера программирования",
        "мастером программирования",
        "блоксели", "blockse",
    ]),
    ("Web разработка", [
        "веб-разработка html, css, js", "веб-разработка html css js",
        "веб-разработка html, css и js", "веб разработка html, css, js",
        "web-разработка html, css, js", "web-разработка html css js",
        "web разработка html, css, js",
        "web разработка", "web-разработка", "веб-разработка", "веб разработка",
    ]),
    ("3D-геймдизайн", [
        "3d-моделирование и геймдизайн", "3д-моделирование и геймдизайн",
        "3d-моделирование и гейм-дизайн", "3д-моделирование и гейм-дизайн",
        "3d моделирование и геймдизайн", "3д моделирование и геймдизайн",
        "3d-геймдизайн", "3д-геймдизайн",
        "3d геймдизайн", "3д геймдизайн",
        "3d моделирование", "3д моделирование",
    ]),
    ("Python Pro", [
        "программирование на python pro", "программирование на пайтон pro",
        "программирование на языке python pro",
        "python pro", "пайтон про", "питон про",
    ]),
    ("Python", [
        "программирование на python", "программирование на пайтон",
        "программирование на языке python", "программирование на языке пайтон",
        "python", "пайтон", "питон",
    ]),
    ("Unity", ["разработка игр на unity", "unity", "юнити"]),
    # Базовый алиас Scratch без класса; класс уточняется в resolve_subject().
    ("Scratch", ["scratch", "скретч", "скрэтч", "скреч"]),
]

# Короткие обозначения направлений (только после явных меток «Предмет/Направление»)
SHORT_SUBJECTS = {"мп": "Блоксели/Мастер программирования"}

_AVOID = r"A-Za-zА-Яа-яЁё"
_CLASS_RE = re.compile(
    r"(\d)\s*[-–—]\s*(\d)\s*(?:класс\w*|кл\.?)(?![A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)
_SCRATCH_34_RE = re.compile(
    r"(?<!\d)3\s*[-–—]\s*4(?:\s*(?:класс\w*|кл\.?))?(?!\d)",
    re.IGNORECASE,
)


def resolve_subject(subject: Optional[str], context: str = "") -> Optional[str]:
    """Уточняет базовый предмет по контексту (для Scratch — класс 1-2 или 3-4)."""
    if subject != "Scratch":
        return subject
    m = _CLASS_RE.search(context or "")
    if m:
        return "Scratch 3-4 класс" if m.group(1) == "3" else "Scratch 1-2 класс"
    if _SCRATCH_34_RE.search(context or ""):
        return "Scratch 3-4 класс"
    return "Scratch 1-2 класс"


def _subj_regex(alias: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![{_AVOID}]){re.escape(alias)}(?![{_AVOID}])", re.IGNORECASE)


_SUBJECT_PATTERNS: list[tuple[str, re.Pattern[str]]] = []
for _canon, _aliases in SUBJECT_ALIASES:
    for _a in _aliases:
        _SUBJECT_PATTERNS.append((_canon, _subj_regex(_a)))


@dataclass
class SubjectHit:
    start: int
    end: int
    subject: str
    raw: str


def find_subjects(text: str) -> list[SubjectHit]:
    """Все упоминания направлений; пересечения решаются в пользу более длинного алиаса."""
    raw_hits: list[SubjectHit] = []
    for canon, pat in _SUBJECT_PATTERNS:
        for m in pat.finditer(text):
            raw_hits.append(SubjectHit(m.start(), m.end(), canon, m.group(0)))
    # явная метка «Предмет/Направление: МП»
    for m in re.finditer(r"(?i)(?:предмет|направлени\w*)\s*[:\-–—]?\s*(мп)(?![\wА-Яа-яЁё])", text):
        raw_hits.append(SubjectHit(m.start(1), m.end(1), SHORT_SUBJECTS["мп"], m.group(1)))
    # «по МП» / «МП» в ветке = Мастер программирования
    for m in re.finditer(r"(?<![A-Za-zА-Яа-яЁё])МП(?![A-Za-zА-Яа-яЁё])", text):
        raw_hits.append(SubjectHit(m.start(), m.end(), SHORT_SUBJECTS["мп"], m.group(0)))
    raw_hits.sort(key=lambda h: (h.start, -(h.end - h.start)))
    chosen: list[SubjectHit] = []
    for h in raw_hits:
        if any(not (h.end <= c.start or h.start >= c.end) for c in chosen):
            continue
        chosen.append(h)
    chosen.sort(key=lambda h: h.start)
    return chosen


def canonical_subject(text: str) -> Optional[str]:
    hits = find_subjects(text)
    return hits[0].subject if hits else None


# ---------------------------------------------------------------------------
# Даты
# ---------------------------------------------------------------------------

MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5,
    "июн": 6, "июл": 7, "август": 8, "сентябр": 9, "октябр": 10,
    "ноябр": 11, "декабр": 12,
}
_MONTH_RE = (
    r"(январ[яь]|феврал[яь]|марта?|апрел[яь]|ма[йя]|июн[яь]|июл[яь]|"
    r"августа?|сентябр[яь]|октябр[яь]|ноябр[яь]|декабр[яь])"
)

_NUM_DATE_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?:\.(\d{2}|\d{4}))?(?![\d.])"
)
_MONTH_DATE_RE = re.compile(rf"(?<!\d)(\d{{1,2}})\s+{_MONTH_RE}(?!\w)", re.IGNORECASE)
# «13 и 20 декабря», «13, 20 декабря» — несколько дней при одном месяце
_CHAIN_MONTH_RE = re.compile(
    rf"(?<![\d.])(\d{{1,2}})((?:\s*(?:,|и)\s*\d{{1,2}})+)\s+{_MONTH_RE}(?!\w)",
    re.IGNORECASE,
)
_REL_DATE_RE = re.compile(r"(?i)(?<![\wА-Яа-яЁё])(послезавтра|сегодня|завтра)(?![\wА-Яа-яЁё])")

_WEEKDAY_NAMES = {
    "понедельник": 0, "понедельникам": 0, "понедельники": 0,
    "вторник": 1, "вторникам": 1, "вторники": 1,
    "среда": 2, "среду": 2, "средам": 2, "среды": 2,
    "четверг": 3, "четвергам": 3, "четверги": 3,
    "пятница": 4, "пятницу": 4, "пятницам": 4, "пятницы": 4,
    "суббота": 5, "субботу": 5, "субботам": 5, "субботы": 5,
    "воскресенье": 6, "воскресеньям": 6, "воскресенья": 6,
}
_WEEKDAY_FULL_RE = re.compile(
    r"(?i)(?<![\wА-Яа-яЁё])(" + "|".join(sorted(_WEEKDAY_NAMES, key=len, reverse=True)) + r")(?![\wА-Яа-яЁё])"
)
_WEEKDAY_SHORT_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё])(пн|вт|ср|чт|пт|сб|вс)(?![A-Za-zА-Яа-яЁё])", re.IGNORECASE)
_SHORT_WD = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}


@dataclass
class DateHit:
    start: int
    end: int
    date: date
    kind: str  # numeric | month | relative | weekday | weekday_short
    raw: str


def _valid_date(y: int, m: int, d: int) -> Optional[date]:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _year_for(day: int, month: int, posted: date) -> int:
    y = posted.year
    cand = _valid_date(y, month, day)
    if cand is None:
        return y
    if cand < posted - timedelta(days=45):
        return y + 1
    return y


def _next_weekday(posted: date, wd: int) -> date:
    delta = (wd - posted.weekday()) % 7
    return posted + timedelta(days=delta)


def find_dates(line: str, posted: date) -> list[DateHit]:
    """Находит даты в строке (числовые, «19 декабря», сегодня/завтра, день недели)."""
    hits: list[DateHit] = []
    for m in _NUM_DATE_RE.finditer(line):
        d, mo = int(m.group(1)), int(m.group(2))
        if not (1 <= mo <= 12 and 1 <= d <= 31):
            continue
        if m.group(3):
            ys = m.group(3)
            y = int(ys) + 2000 if len(ys) == 2 else int(ys)
        else:
            y = _year_for(d, mo, posted)
        dt = _valid_date(y, mo, d)
        if dt:
            hits.append(DateHit(m.start(), m.end(), dt, "numeric", m.group(0)))
    chain_spans: list[tuple[int, int]] = []
    for m in _CHAIN_MONTH_RE.finditer(line):
        days = [int(m.group(1))] + [int(x) for x in re.findall(r"\d{1,2}", m.group(2))]
        mw = m.group(3).lower()
        mo = None
        for pref, num in MONTHS.items():
            if mw.startswith(pref):
                mo = num
                break
        if not mo:
            continue
        for d in days:
            y = _year_for(d, mo, posted)
            dt = _valid_date(y, mo, d)
            if dt:
                hits.append(DateHit(m.start(), m.end(), dt, "month", m.group(0)))
        chain_spans.append((m.start(), m.end()))
    for m in _MONTH_DATE_RE.finditer(line):
        if any(not (m.end() <= s or m.start() >= e) for s, e in chain_spans):
            continue
        d = int(m.group(1))
        mw = m.group(2).lower()
        mo = None
        for pref, num in MONTHS.items():
            if mw.startswith(pref):
                mo = num
                break
        if not mo:
            continue
        y = _year_for(d, mo, posted)
        dt = _valid_date(y, mo, d)
        if dt:
            hits.append(DateHit(m.start(), m.end(), dt, "month", m.group(0)))
    for m in _REL_DATE_RE.finditer(line):
        w = m.group(1).lower()
        shift = {"сегодня": 0, "завтра": 1, "послезавтра": 2}[w]
        hits.append(DateHit(m.start(), m.end(), posted + timedelta(days=shift), "relative", m.group(0)))

    def overlaps(h: DateHit) -> bool:
        return any(not (h.end <= x.start or h.start >= x.end) for x in hits)

    for m in _WEEKDAY_FULL_RE.finditer(line):
        w = m.group(1).lower()
        if w in _WEEKDAY_NAMES:
            h = DateHit(m.start(), m.end(), _next_weekday(posted, _WEEKDAY_NAMES[w]), "weekday", m.group(0))
            if not overlaps(h):
                hits.append(h)
    for m in _WEEKDAY_SHORT_RE.finditer(line):
        h = DateHit(m.start(), m.end(), _next_weekday(posted, _SHORT_WD[m.group(1).lower()]), "weekday_short", m.group(0))
        if not overlaps(h):
            hits.append(h)
    hits.sort(key=lambda h: h.start)
    return hits


def _dedupe_dates(hits: list[DateHit]) -> list[DateHit]:
    seen: set[date] = set()
    out: list[DateHit] = []
    for h in hits:
        if h.date in seen:
            continue
        seen.add(h.date)
        out.append(h)
    return out


# ---------------------------------------------------------------------------
# Время
# ---------------------------------------------------------------------------

_DASH = r"[-–—−‑~]"
_RANGE_RE = re.compile(
    rf"(?<![\d:])(\d{{1,2}}):(\d{{2}})\s*(?:{_DASH}+|до|по)\s*(\d{{1,2}}):(\d{{2}})(?![\d:])",
    re.IGNORECASE,
)
# «с 16-00 до 19-00» — изредка время пишут через дефис вместо двоеточия
_RANGE_DASH_RE = re.compile(
    r"(?<![\d:])(\d{1,2})-(\d{2})\s+до\s+(\d{1,2})-(\d{2})(?![\d:])",
    re.IGNORECASE,
)
_SINGLE_TIME_RE = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])")
_DEADLINE_RES = [
    re.compile(r"(?i)(?:жд[её]м|жду|ждём)?\s*ответ\w*\s*до\s*(\d{1,2}):(\d{2})"),
    re.compile(r"(?i)ответить\s+до\s*(\d{1,2}):(\d{2})"),
]


@dataclass
class TimeInfo:
    start: time
    end: Optional[time] = None
    window: bool = False
    ambiguous: bool = False
    raw: str = ""
    role_hint: Optional[str] = None
    pos: int = -1

    @property
    def start_minutes(self) -> int:
        return self.start.hour * 60 + self.start.minute

    @property
    def end_minutes(self) -> Optional[int]:
        return None if self.end is None else self.end.hour * 60 + self.end.minute


def _mk_time(h: int, m: int) -> Optional[time]:
    if 0 <= h <= 23 and 0 <= m <= 59:
        return time(h, m)
    return None


def mask_spans(line: str, spans: list[tuple[int, int]]) -> str:
    chars = list(line)
    for s, e in spans:
        for i in range(max(0, s), min(len(chars), e)):
            chars[i] = " "
    return "".join(chars)


def extract_deadline(line: str) -> tuple[Optional[time], list[tuple[int, int]]]:
    spans: list[tuple[int, int]] = []
    deadline: Optional[time] = None
    low = line.lower()
    # «Ждем ответ до 19:00», «ответ до 18:30», «успеть до 19:00»
    pats = list(_DEADLINE_RES)
    if re.search(r"(?i)(ответ|жд[её]м|жду|успе\w*|звоните|сообщи\w*|законч\w*|заверш\w*)", low):
        pats.append(re.compile(r"(?i)\bдо\s+(\d{1,2}):(\d{2})"))
    for pat in pats:
        for m in pat.finditer(line):
            t = _mk_time(int(m.group(1)), int(m.group(2)))
            if t and deadline is None:
                deadline = t
            spans.append((m.start(), m.end()))
    # «до 19:00 закончить» / «закончить до 19:00» / «успеть до 19:00»
    for rx in (
        re.compile(r"(?i)до\s+(\d{1,2}):(\d{2})\s*(?:законч\w*|заверш\w*|усп\w*)"),
        re.compile(r"(?i)(?:законч\w*|заверш\w*|усп\w*)\s+до\s+(\d{1,2}):(\d{2})"),
    ):
        for m in rx.finditer(line):
            t = _mk_time(int(m.group(1)), int(m.group(2)))
            if t and deadline is None:
                deadline = t
            spans.append((m.start(), m.end()))
    return deadline, spans


def _role_hint_from_text(txt: str) -> Optional[str]:
    low = txt.lower()
    if re.search(r"доп\.?\s*урок|дополнительн\w*\s+урок|доурок", low):
        return "доп"
    if re.search(r"(?:^|[^\wА-Яа-яЁё])доп\.?(?:\s|$)", low):
        return "доп"
    if re.search(r"установочн", low):
        return "установочный"
    if re.search(r"вводн", low):
        return "вводный"
    if re.search(r"основн\w*\s+урок", low):
        return "основной"
    return None


def find_times(line: str, duration_hint: Optional[int] = None) -> tuple[list[TimeInfo], Optional[time], list[tuple[int, int]]]:
    """Возвращает (список времён/диапазонов, дедлайн, занятые спаны)."""
    deadline, deadline_spans = extract_deadline(line)
    masked = mask_spans(line, deadline_spans)
    positioned: list[tuple[int, int, TimeInfo]] = []
    spans: list[tuple[int, int]] = list(deadline_spans)

    # 0) «17:45/18:00-19:15/19:30» — плавающие границы, одно окно
    for m in re.finditer(
        r"(?<![\d:])(\d{1,2}):(\d{2})\s*/\s*(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})\s*/\s*(\d{1,2}):(\d{2})(?![\d:])",
        masked,
    ):
        s1, m1, s2, m2, e1, f1, e2, f2 = (int(m.group(i)) for i in range(1, 9))
        t_nom_s, t_nom_e = _mk_time(s2, m2), _mk_time(e2, f2)
        t_alt_s, t_alt_e = _mk_time(s1, m1), _mk_time(e1, f1)
        if t_nom_s and t_nom_e and t_alt_s and t_alt_e:
            positioned.append((m.start(), m.end(), TimeInfo(t_nom_s, t_nom_e, ambiguous=True, raw=m.group(0))))
            positioned.append((m.start(), m.end(), TimeInfo(t_alt_s, t_alt_e, ambiguous=True, raw=m.group(0))))
            spans.append((m.start(), m.end()))

    # 1) диапазоны
    for rx in (_RANGE_RE, _RANGE_DASH_RE):
        for m in rx.finditer(masked):
            if any(not (m.end() <= s or m.start() >= e) for s, e in spans):
                continue
            t1 = _mk_time(int(m.group(1)), int(m.group(2)))
            t2 = _mk_time(int(m.group(3)), int(m.group(4)))
            if not t1 or not t2:
                continue
            minutes = (t2.hour * 60 + t2.minute) - (t1.hour * 60 + t1.minute)
            if minutes < 0:
                minutes += 24 * 60
            ctx = masked[max(0, m.start() - 30):m.start()].lower()
            window = minutes > 120 or ("на выбор" in masked.lower()) or ("окно" in ctx)
            if duration_hint and duration_hint <= 120 and minutes > duration_hint + 30 and minutes > 120:
                window = True
            ti = TimeInfo(t1, t2, window=window, raw=m.group(0))
            positioned.append((m.start(), m.end(), ti))
            spans.append((m.start(), m.end()))

    # 2) одиночные времена на оставшемся тексте
    single_mask = mask_spans(masked, spans)
    for m in _SINGLE_TIME_RE.finditer(single_mask):
        t = _mk_time(int(m.group(1)), int(m.group(2)))
        if not t:
            continue
        positioned.append((m.start(), m.end(), TimeInfo(t, None, raw=m.group(0))))
        spans.append((m.start(), m.end()))

    positioned.sort(key=lambda x: x[0])
    # роль урока (основной / доп / вводный / установочный) по ближайшему контексту
    for ps, pe, ti in positioned:
        prefix = masked[max(0, ps - 30):ps]
        hint = _role_hint_from_text(prefix)
        if not hint:
            suffix = masked[pe:pe + 18]
            m = re.match(r"\s*[-–—−]\s*", suffix)
            if m:
                hint = _role_hint_from_text(suffix[m.end():])
        ti.role_hint = hint
        ti.pos = ps

    times = [t for _, _, t in positioned]
    # неоднозначность вида «17:45/18:00-19:15/19:30» или «10:00/11:00»
    if re.search(r"\d{1,2}:\d{2}\s*/\s*\d{1,2}:\d{2}", masked):
        for t in times:
            t.ambiguous = True
    return times, deadline, spans


# ---------------------------------------------------------------------------
# Группы, предметы, длительность
# ---------------------------------------------------------------------------

_DURATION_RE = re.compile(r"(?<!\d)(\d{1,3})\s*мин(?:ут[аы]?|\.)?(?!\w)", re.IGNORECASE)
# Пакет индивидуальных/обычных уроков: «3 индива по 30 минут», «2 по 30 минут(1час)»,
# «3 урока по 30 минут». Возвращает (количество, длительность одного урока).
_PACKAGE_RES = (
    re.compile(
        r"(?<![\d:])(\d{1,2})\s*(?:индив\w*|урок\w*|занят\w*|"
        r"индивидуальн\w*(?:\s+(?:урок\w*|занят\w*))?)\s*(?:(?:по|на)\s*)?(\d{1,3})\s*мин",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![\d:.])(\d{1,2})\s+по\s+(\d{1,3})\s*мин",
        re.IGNORECASE,
    ),
)


def find_package(line: str) -> Optional[tuple[int, int]]:
    """Находит пакет «N индивов/уроков по M минут» -> (N, M)."""
    for rx in _PACKAGE_RES:
        for m in rx.finditer(line):
            count, per = int(m.group(1)), int(m.group(2))
            if 1 <= count <= 10 and 10 <= per <= 240:
                return count, per
    return None


# Отдельное слово «индив»/«индива»/«индивов» (но не «индивидуальный урок»).
_INDIV_WORD_RE = re.compile(
    r"(?i)(?<![\wА-Яа-яЁё])индив(?:ов|а|ы|у|е|ом)?(?![\wА-Яа-яЁё])"
)
_ALT_WORD_RE = re.compile(
    r"(?i)(?<![\wА-Яа-яЁё])(?:или|либо)(?![\wА-Яа-яЁё])"
)
_ONE_PER_DAY_RE = re.compile(
    r"(?i)по\s+одному|\bв\s+день\b|каждый\s+день|ежедневно"
)
_ANY_TIME_RE = re.compile(r"(?i)люб\w+\s+время")

_CODE_RE = re.compile(r"_\s*(\d{1,4})(?!\d)")
_BARE_NUM_RE = re.compile(r"(?<![\wА-Яа-яЁё])(\d{2,4})(?!\d)(?!\s*мин)")
_NEW_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё])(?:new|NEW|New)(?![A-Za-zА-Яа-яЁё])")
_EXCLUDE_GROUP_LINE = re.compile(
    r"(?i)(ищем|ищу\b|требуется|требуются|нужен|нужна|нужно|тема\s+(?:прошлого|последнего)|"
    r"выплат|оплат|спасибо|прошл\w+ тем|последн\w+ тем|могу|возьму|беру|если\s+готовы\s+взять)"
)
_KIND_RE = re.compile(r"(?i)(доп\.?\s*урок|дополнительн\w*\s+урок|доп\.?\s*урока|установочн\w*|вводн\w*|постоянн\w*|разов\w*|срочн\w*|замен\w*|нов\w*\s+групп)")


def find_duration(line: str) -> Optional[int]:
    for m in _DURATION_RE.finditer(line):
        prefix = line[max(0, m.start() - 10):m.start()].lower()
        if re.search(r"через\s*$", prefix):
            continue  # «через 15 минут» — это не длительность урока
        v = int(m.group(1))
        if 10 <= v <= 240:
            return v
    return None


def find_class(line: str) -> Optional[str]:
    m = _CLASS_RE.search(line)
    return f"{m.group(1)}-{m.group(2)} класс" if m else None


@dataclass
class GroupInfo:
    subject: Optional[str]
    group_num: Optional[str]
    class_label: Optional[str]
    duration_min: Optional[int]
    is_new: bool
    raw: str

    @property
    def group_label(self) -> Optional[str]:
        if self.subject and self.group_num:
            return f"{self.subject}_{self.group_num}"
        return self.subject


def find_groups(line: str) -> list[GroupInfo]:
    masked_line = line
    results: list[tuple[int, GroupInfo]] = []
    used_spans: list[tuple[int, int]] = []

    # 1) группы вида Subject_N
    for m in _CODE_RE.finditer(line):
        if not (1 <= len(m.group(1)) <= 4):
            continue
        num = m.group(1)
        prefix_start = max(0, m.start() - 70)
        prefix = line[prefix_start:m.start()]
        subj_hits = find_subjects(prefix)
        subject = resolve_subject(subj_hits[-1].subject, line) if subj_hits else None
        if subj_hits:
            used_spans.append((prefix_start + subj_hits[-1].start, m.end()))
        else:
            # без известного предмета — берём последнее слово перед _N
            tail = re.search(r"([A-Za-zА-Яа-яЁ][A-Za-zА-Яа-яЁ0-9.\-]*)\s*$", prefix)
            subject = tail.group(1) if tail else None
            used_spans.append((prefix_start + (tail.start() if tail else 0), m.end()))
        results.append((m.start(), GroupInfo(
            subject=subject,
            group_num=num,
            class_label=find_class(line),
            duration_min=find_duration(line),
            is_new=bool(_NEW_RE.search(line)) or bool(re.search(r"(?i)нов\w*\s+групп", line)),
            raw=line.strip(),
        )))

    # 2) группы без подчёркивания: «Scratch 640 NEW», «Python 247 (90 минут)»
    if not results:
        for hit in find_subjects(line):
            tail = line[hit.end:hit.end + 14]
            m = re.match(r"\s*(\d{2,4})(?!\d)(?!\s*мин)", tail)
            if m and (hit.subject not in ("Программирование на языке Lua", "Python") or True):
                results.append((hit.start, GroupInfo(
                    subject=resolve_subject(hit.subject, line),
                    group_num=m.group(1),
                    class_label=find_class(line),
                    duration_min=find_duration(line),
                    is_new=bool(_NEW_RE.search(line)) or bool(re.search(r"(?i)нов\w*\s+групп", line)),
                    raw=line.strip(),
                )))
                used_spans.append((hit.start, hit.end + m.end()))

    # 3) просто направление без номера: «Направление: Scratch (60 минут)», «Scratch New 1-2 класс», «Scratch по субботам...»
    if not results:
        subj_hits = find_subjects(line)
        if subj_hits:
            stripped = line.strip()
            has_dur = find_duration(line) is not None
            has_cls = find_class(line) is not None
            has_label = bool(re.search(r"(?i)(группа|направление|предмет|курс)\s*[:\-–—]?\s*", stripped))
            has_time = bool(_SINGLE_TIME_RE.search(line))
            has_date = any(_NUM_DATE_RE.match(s) or _MONTH_DATE_RE.match(s) for s in [line])
            excluded = bool(_EXCLUDE_GROUP_LINE.search(line))
            if not excluded:
                looks_like_catalog = bool(re.search(r"(?i)\b(направлени\w*|предмет|курс)\b", stripped))
                # строка-каталог: «Направление: Scratch (60 минут)»
                ok = has_label and (has_dur or has_cls or len(stripped) <= 60)
                # короткая строка-название: «Scratch New 1-2 класс»
                if not ok and (has_dur or has_cls or _NEW_RE.search(line)):
                    rest = line
                    for h in subj_hits:
                        rest = rest.replace(h.raw, " ")
                    rest = _DURATION_RE.sub(" ", rest)
                    rest = _CLASS_RE.sub(" ", rest)
                    rest = re.sub(r"(?i)\b(new|группа|направление|предмет|класс|1-2|3-4|5-6)\b", " ", rest)
                    rest = re.sub(r"[\s\d.,:;()\-–—•⚡️❗️‼️]+", "", rest)
                    if len(rest) <= 6 or looks_like_catalog:
                        ok = True
                    if bool(re.search(r"(?i)(по\s+(понедельник|вторник|сред|четверг|пятниц|суббот|воскресень)|с\s+\d)", line)):
                        ok = True
                if ok:
                    results.append((subj_hits[0].start, GroupInfo(
                        subject=resolve_subject(subj_hits[0].subject, line),
                        group_num=None,
                        class_label=find_class(line),
                        duration_min=find_duration(line),
                        is_new=bool(_NEW_RE.search(line)) or bool(re.search(r"(?i)нов\w*\s+групп", line)),
                        raw=line.strip(),
                    )))

    results.sort(key=lambda x: x[0])
    seen: set[tuple] = set()
    out: list[GroupInfo] = []
    for _, g in results:
        key = (g.subject, g.group_num)
        if key in seen:
            continue
        seen.add(key)
        out.append(g)
    return out


def detect_kind(text: str) -> Optional[str]:
    low = text.lower()
    if re.search(r"нов\w*\s+групп|групп\w*\s+нов", low):
        return "новая группа"
    if re.search(r"доп\.?\s*урок|дополнительн\w*\s+урок|доп\.?\s*урока|доп\.?\s*урок", low):
        return "доп"
    if re.search(r"установочн\w*", low):
        return "установочный"
    if re.search(r"вводн\w*\s+урок", low):
        return "вводный"
    if "постоянн" in low:
        return "постоянная"
    if "разов" in low:
        return "разовая"
    if "замен" in low:
        return "замена"
    return None


def detect_new_group(line: str) -> bool:
    return bool(re.search(r"(?i)(нов\w*\s+групп|\bNEW\b)", line))


# ---------------------------------------------------------------------------
# Результат
# ---------------------------------------------------------------------------

@dataclass
class Slot:
    message_id: Optional[int] = None
    posted_at: Optional[datetime] = None
    date: Optional[date] = None
    start: Optional[time] = None
    end: Optional[time] = None
    start_dt: Optional[datetime] = None
    end_dt: Optional[datetime] = None
    duration_min: Optional[int] = None
    subject: Optional[str] = None
    group_num: Optional[str] = None
    group_label: Optional[str] = None
    class_label: Optional[str] = None
    is_new: bool = False
    kind: Optional[str] = None
    role: str = "main"  # main | доп | вводный | основной | установочный
    urgent: bool = False
    increased_rate: bool = False
    deadline: Optional[datetime] = None
    theme: Optional[str] = None
    date_source: Optional[str] = None  # explicit | context | relative | weekday | inferred_today | None
    flexible: bool = False
    option_id: Optional[str] = None  # одинаковый id — части одного варианта пакета
    warnings: list[str] = field(default_factory=list)
    raw: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        for k in ("date", "start", "end"):
            if d[k] is not None:
                d[k] = getattr(self, k).isoformat()
        for k in ("posted_at", "start_dt", "end_dt", "deadline"):
            if d[k] is not None:
                d[k] = getattr(self, k).isoformat()
        return d


@dataclass
class ParseResult:
    message_id: Optional[int] = None
    posted_at: Optional[datetime] = None
    slots: list[Slot] = field(default_factory=list)
    flexible: list[dict] = field(default_factory=list)
    incomplete: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    message_subject: Optional[str] = None
    message_kind: Optional[str] = None
    is_indiv: bool = False


@dataclass
class _PendingTime:
    info: TimeInfo
    weekday: Optional[date] = None
    duration_min: Optional[int] = None
    kind: Optional[str] = None
    exact_date: Optional[date] = None
    ctx_dates: list[date] = field(default_factory=list)
    package: Optional[tuple[int, int]] = None


def _add_minutes(t: time, minutes: int) -> time:
    total = (t.hour * 60 + t.minute + minutes) % (24 * 60)
    return time(total // 60, total % 60)


def _minutes_between(a: time, b: time) -> int:
    d = (b.hour * 60 + b.minute) - (a.hour * 60 + a.minute)
    return d + 24 * 60 if d < 0 else d


def _role_from_line(line: str) -> Optional[str]:
    low = line.lower()
    if re.search(r"доп\.?\s*урок|дополнительн\w*\s+урок|доп\.?\s*урок", low):
        return "доп"
    if re.search(r"вводн\w*\s+урок", low) or "вводный" in low:
        return "вводный"
    if re.search(r"основн\w*\s+урок", low) or "основной урок" in low:
        return "основной"
    if re.search(r"установочн", low):
        return "установочный"
    return None


def _dedupe_date_hits_by_date(hits: list[DateHit]) -> list[DateHit]:
    seen: set[date] = set()
    out: list[DateHit] = []
    for h in sorted(hits, key=lambda x: x.start):
        if h.date in seen:
            continue
        seen.add(h.date)
        out.append(h)
    return out


def _dedupe_time_infos(times: list[TimeInfo]) -> list[TimeInfo]:
    seen: set[tuple] = set()
    out: list[TimeInfo] = []
    for t in times:
        key = (t.start, t.end, t.window)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    return out


def _indiv_trigger(norm: str) -> bool:
    """Индивидуальная заявка: есть пакет «N по M минут» или слово «индив» и время."""
    if not re.search(r"\d{1,2}:\d{2}", norm) and not _ANY_TIME_RE.search(norm):
        return False
    return bool(find_package(norm) or _INDIV_WORD_RE.search(norm))


def _parse_indiv_message(
    norm: str,
    posted_msk: datetime,
    posted_date: date,
    message_id: Optional[int],
    sender_id: Optional[int],
    msg_subject: Optional[str],
    msg_kind: Optional[str],
    msg_urgent: bool,
    msg_rate: bool,
    msg_theme: Optional[str],
    deadline_time: Optional[time],
    finish_before: Optional[time],
) -> Optional[ParseResult]:
    """Разбор заявок из темы «Индивидуальные занятия».

    Учитывает пакеты «N индивов по M минут» (N последовательных слотов),
    альтернативные даты/времена (варианты через option_id), диапазоны
    «с 13:00 до 14:30», «по одному индиву в день» и «любое время до 19:00».
    Возвращает None, если сообщение не похоже на индивидуальную заявку.
    """
    if not _indiv_trigger(norm):
        return None

    res = ParseResult(message_id=message_id, posted_at=posted_msk, is_indiv=True)
    res.message_subject = msg_subject
    res.message_kind = msg_kind

    pkg = find_package(norm)
    dur_single = find_duration(norm)
    if pkg is not None:
        pkg_n, pkg_m = pkg
        assumed_duration = False
    else:
        pkg_n = 1
        if dur_single is not None:
            pkg_m = dur_single
            assumed_duration = False
        else:
            pkg_m = 30
            assumed_duration = True
    total_min = pkg_n * pkg_m
    has_explicit_pkg = pkg is not None

    raw_line = norm.strip()[:2000]
    is_new = detect_new_group(norm)

    def deadline_for(slot_date: Optional[date], start_dt: Optional[datetime]) -> Optional[datetime]:
        if not deadline_time or not slot_date:
            return None
        if finish_before is not None and finish_before == deadline_time:
            return None
        cand = datetime.combine(slot_date, deadline_time, MSK)
        if start_dt and cand > start_dt:
            cand = datetime.combine(posted_date, deadline_time, MSK)
        return cand

    opt_counter = [0]

    def next_option() -> str:
        opt_counter[0] += 1
        return f"o{opt_counter[0]}"

    def add_flex_entry(
        dates: list[date],
        start_t: time,
        end_t: time,
        duration_min: int,
        extra_warnings: list[str],
    ) -> None:
        res.flexible.append({
            "message_id": message_id,
            "date": dates[0].isoformat() if len(dates) == 1 else None,
            "dates": [d.isoformat() for d in dates],
            "start": start_t.isoformat(),
            "end": end_t.isoformat(),
            "duration_min": duration_min,
            "subject": msg_subject,
            "group_label": msg_subject,
            "kind": msg_kind,
            "role": "main",
            "reason": "time_window",
            "urgent": msg_urgent,
            "increased_rate": msg_rate,
            "raw": raw_line,
            "finish_before": (
                finish_before.isoformat() if finish_before is not None else end_t.isoformat()
            ),
        })
        for w in extra_warnings:
            if w not in res.warnings:
                res.warnings.append(w)

    def add_slot(
        slot_date: Optional[date],
        start_t: time,
        duration_min: int,
        option_id: str,
        date_source: Optional[str],
        extra_warnings: list[str],
    ) -> None:
        end_t = _add_minutes(start_t, duration_min)
        start_dt = datetime.combine(slot_date, start_t, MSK) if slot_date else None
        end_dt = start_dt + timedelta(minutes=duration_min) if start_dt else None
        warnings = list(extra_warnings)
        if assumed_duration and "assumed_duration_30" not in warnings:
            warnings.append("assumed_duration_30")
        if slot_date is None and "no_date" not in warnings:
            warnings.append("no_date")
        res.slots.append(Slot(
            message_id=message_id,
            posted_at=posted_msk,
            date=slot_date,
            start=start_t,
            end=end_t,
            start_dt=start_dt,
            end_dt=end_dt,
            duration_min=duration_min,
            subject=msg_subject,
            group_num=None,
            group_label=msg_subject,
            class_label=None,
            is_new=is_new,
            kind=msg_kind,
            role="main",
            urgent=msg_urgent,
            increased_rate=msg_rate,
            deadline=deadline_for(slot_date, start_dt),
            theme=msg_theme,
            date_source=date_source,
            flexible=False,
            option_id=option_id,
            warnings=warnings,
            raw=raw_line,
        ))

    chunks = [c for c in _ALT_WORD_RE.split(norm) if c.strip()]
    groups: dict[tuple[tuple[date, ...], bool], list[TimeInfo]] = {}
    group_sources: dict[tuple[tuple[date, ...], bool], dict[date, str]] = {}
    flex_jobs: list[tuple[list[date], dict[date, str]]] = []
    pending_alt_dates: list[date] = []
    pending_sources: dict[date, str] = {}
    last_dates: tuple[date, ...] = ()
    last_alt = True
    last_sources: dict[date, str] = {}

    def add_group(
        dates_seq: tuple[date, ...],
        alt: bool,
        times_list: list[TimeInfo],
        sources: dict[date, str],
    ) -> None:
        key = (dates_seq, alt)
        groups.setdefault(key, []).extend(times_list)
        group_sources.setdefault(key, {}).update(sources)

    for ci, chunk in enumerate(chunks):
        raw_hits = find_dates(chunk, posted_date)
        dhits = _dedupe_date_hits_by_date(raw_hits)
        masked = mask_spans(chunk, [(h.start, h.end) for h in raw_hits])
        times, _dl, _sp = find_times(masked)
        any_time = bool(_ANY_TIME_RE.search(chunk))
        own_dates = [h.date for h in dhits]
        source_map = {
            h.date: ("weekday" if h.kind in ("weekday", "weekday_short") else "explicit")
            for h in dhits
        }
        has_times = bool(times)

        if own_dates and not has_times and not any_time:
            # Дата без времени: приклеиваем к следующему фрагменту как альтернативу.
            for d in own_dates:
                if d not in pending_alt_dates:
                    pending_alt_dates.append(d)
            pending_sources.update(source_map)
            continue
        if not own_dates and not has_times and not any_time:
            continue

        came_from_pending = False
        if pending_alt_dates:
            came_from_pending = True
            dates_list = list(dict.fromkeys(pending_alt_dates + own_dates))
            for d, s in pending_sources.items():
                source_map.setdefault(d, s)
            pending_alt_dates = []
            pending_sources = {}
        elif own_dates:
            dates_list = list(own_dates)
        else:
            dates_list = list(last_dates)
            source_map = dict(last_sources)

        dates_seq = tuple(dates_list)
        if len(dates_seq) <= 1:
            alt = True
        elif came_from_pending:
            alt = True
        elif ci == 0 or not own_dates:
            alt = bool(last_alt) if not own_dates else False
        else:
            alt = True
        if not own_dates:
            source_map = dict(last_sources)

        if any_time:
            flex_jobs.append((list(dates_seq), dict(source_map)))
            if not times:
                last_dates, last_alt, last_sources = dates_seq, alt, dict(source_map)
                continue

        # «05.12.2026 в 10:00, 06.12.2026 в 09:30» — время привязано к своей дате.
        if (not came_from_pending and not any_time and len(dhits) > 1
                and len(times) > 1 and alt is False):
            paired: dict[date, list[TimeInfo]] = {}
            ok = True
            for idx, h in enumerate(dhits):
                next_pos = dhits[idx + 1].start if idx + 1 < len(dhits) else len(chunk) + 1
                ts = [t for t in times if h.end <= t.pos < next_pos]
                if not ts:
                    ok = False
                    break
                paired[h.date] = ts
            if ok:
                for d, ts in paired.items():
                    add_group((d,), True, _dedupe_time_infos(ts), {d: source_map.get(d, "explicit")})
                last_dates, last_alt, last_sources = dates_seq, alt, dict(source_map)
                continue

        add_group(dates_seq, alt, times, source_map)
        last_dates, last_alt, last_sources = dates_seq, alt, dict(source_map)

    # «любое время до 19:00 закончить» — гибкое окно на всю длину пакета.
    for dates_list, sources in flex_jobs:
        if not dates_list:
            continue
        win_end = finish_before or time(23, 59)
        add_flex_entry(dates_list, time(0, 0), win_end, total_min, [])

    def build_variants(times_list: list[TimeInfo]) -> list[tuple[TimeInfo, time, int, int, list[str]]]:
        """(исходный TimeInfo, время старта, длительность урока, число уроков, warnings)."""
        out: list[tuple[TimeInfo, time, int, int, list[str]]] = []
        for t in _dedupe_time_infos(times_list):
            warns: list[str] = []
            sessions = pkg_n
            duration = pkg_m
            if t.end is not None:
                range_dur = _minutes_between(t.start, t.end)
                if has_explicit_pkg:
                    if range_dur != total_min:
                        warns.append(f"package_range_mismatch:{total_min}!={range_dur}")
                else:
                    sessions = 1
                    duration = range_dur
            out.append((t, t.start, duration, sessions, warns))
        return out

    def variants_differ(variants: list[tuple]) -> bool:
        return len(variants) > 1

    for (dates_seq, alt), times_list in groups.items():
        if not times_list:
            continue
        variants = build_variants(times_list)
        window_variants = [v for v in variants if v[0].window]
        plain_variants = [v for v in variants if not v[0].window]
        src_map = group_sources.get((dates_seq, alt), {})
        for _t, vstart, vdur, _sessions, _w in window_variants:
            add_flex_entry(list(dates_seq), vstart, _t.end or finish_before or time(23, 59),
                           total_min, [])
        if not plain_variants:
            continue

        if not dates_seq:
            # Без даты всё равно создаём слоты, чтобы заявка попала в отчёт с no_date.
            for v in plain_variants:
                opt = next_option()
                for i in range(v[3]):
                    add_slot(None, _add_minutes(v[1], i * v[2]), v[2], opt, None, v[4])
            continue

        if alt or len(dates_seq) == 1:
            # Каждая дата самостоятельна (альтернатива); внутри даты — альтернативные времена.
            for d in dates_seq:
                for v in plain_variants:
                    opt = next_option()
                    for i in range(v[3]):
                        add_slot(
                            d,
                            _add_minutes(v[1], i * v[2]),
                            v[2],
                            opt,
                            src_map.get(d, "explicit"),
                            v[4],
                        )
            continue

        # Несколько дат без «или»: пакет распределяется по дням.
        n_dates = len(dates_seq)
        if pkg_n <= 1:
            # Один урок на нескольких датах — это альтернативные даты.
            for d in dates_seq:
                for v in plain_variants:
                    opt = next_option()
                    for i in range(v[3]):
                        add_slot(
                            d,
                            _add_minutes(v[1], i * v[2]),
                            v[2],
                            opt,
                            src_map.get(d, "explicit"),
                            v[4],
                        )
            continue

        base, rem = divmod(pkg_n, n_dates)
        counts = [base + (1 if idx < rem else 0) for idx in range(n_dates)]
        # Времена на каждый день — альтернативы; перебираем сочетания по датам.
        per_date_variants = [plain_variants for _ in range(n_dates)]
        for combo in product(*per_date_variants):
            opt = next_option()
            for idx, d in enumerate(dates_seq):
                v = combo[idx]
                for i in range(counts[idx]):
                    add_slot(
                        d,
                        _add_minutes(v[1], i * v[2]),
                        v[2],
                        opt,
                        src_map.get(d, "explicit"),
                        v[4],
                    )

    return res


def parse_message(
    text: str,
    posted_at: datetime,
    message_id: Optional[int] = None,
    sender_id: Optional[int] = None,
) -> ParseResult:
    """Разбирает одно сообщение ветки в список слотов.

    posted_at — время публикации сообщения (если naive, считается МСК).
    sender_id в разборе не используется, оставлен для удобства вызовов.
    """
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=MSK)
    posted_msk = posted_at.astimezone(MSK)
    posted_date = posted_msk.date()

    norm = text.replace("\xa0", " ").replace("\u200b", "").replace("\u200c", "")
    # явная опечатка в выгрузке: «окно: с 89:00 до 13:00»
    norm = re.sub(r"(?<!\d)89:(\d{2})(?!\d)", r"09:\1", norm)
    low = norm.lower()
    msg_urgent = "срочн" in low
    msg_rate = "повышенн" in low

    res = ParseResult(message_id=message_id, posted_at=posted_msk)
    msg_subjects = find_subjects(norm)
    res.message_subject = resolve_subject(msg_subjects[0].subject, norm) if msg_subjects else None
    msg_kind = detect_kind(norm)
    res.message_kind = msg_kind

    # общий дедлайн сообщения («Ждем ответ до 19:00 (МСК)»)
    deadline_time, _ = extract_deadline(norm)

    theme_m = re.search(
        r"(?i)(?:тема\s+(?:прошлого|последнего)\s+урока|прошл\w*\s+тема|последн\w*\s+тема)"
        r"\s*[:\-–—;]*\s*([^\n]+)",
        norm,
    )
    msg_theme = theme_m.group(1).strip() if theme_m else None

    sec_dates: list[date] = []
    sec_kind = msg_kind
    sec_new = False
    default_duration: Optional[int] = None
    default_package: Optional[tuple[int, int]] = None
    pending_groups: list[GroupInfo] = []
    pending_times: list[_PendingTime] = []
    last_group: Optional[GroupInfo] = None
    all_explicit_dates: list[date] = []
    ctx_weekday: Optional[date] = None

    # «до 19:00 закончить» — не время начала урока, а крайний срок окончания
    finish_before: Optional[time] = None
    finish_m = re.search(
        r"(?i)(?:до\s+(\d{1,2}):(\d{2})\s*(?:законч\w*|заверш\w*|усп\w*)|"
        r"(?:законч\w*|заверш\w*|усп\w*)\s+до\s+(\d{1,2}):(\d{2}))",
        norm,
    )
    if finish_m:
        fh = finish_m.group(1) or finish_m.group(3)
        fm = finish_m.group(2) or finish_m.group(4)
        if fh and fm:
            finish_before = _mk_time(int(fh), int(fm))

    indiv = _parse_indiv_message(
        norm, posted_msk, posted_date, message_id, sender_id,
        res.message_subject, msg_kind, msg_urgent, msg_rate, msg_theme,
        deadline_time, finish_before,
    )
    if indiv is not None:
        return indiv

    def deadline_for(slot_date: Optional[date], start_dt: Optional[datetime]) -> Optional[datetime]:
        if not deadline_time or not slot_date:
            return None
        cand = datetime.combine(slot_date, deadline_time, MSK)
        if start_dt and cand > start_dt:
            cand = datetime.combine(posted_date, deadline_time, MSK)
        return cand

    def add_flexible(
        tinfo: TimeInfo,
        group: Optional[GroupInfo],
        k: Optional[str],
        r: str,
        dates: list[date],
        subject: Optional[str],
        label: Optional[str],
        reason: str,
        raw: str,
    ) -> None:
        dur = (group.duration_min if group and group.duration_min else None) or default_duration
        end = tinfo.end
        if end is None and dur and reason != "time_window":
            end = _add_minutes(tinfo.start, dur)
        if r == "основной":
            r = "main"
        subj = subject if subject is not None else (group.subject if group else None)
        subj = resolve_subject(subj, raw or (group.raw if group else ""))
        res.flexible.append({
            "message_id": message_id,
            "date": dates[0].isoformat() if len(dates) == 1 else None,
            "dates": [d.isoformat() for d in dates],
            "start": tinfo.start.isoformat(),
            "end": end.isoformat() if end else None,
            "duration_min": dur,
            "subject": subj,
            "group_label": label if label is not None else (group.group_label if group else None),
            "kind": k,
            "role": r,
            "reason": reason,
            "urgent": msg_urgent,
            "increased_rate": msg_rate,
            "raw": raw,
        })

    def emit(
        group: Optional[GroupInfo],
        tinfo: TimeInfo,
        slot_date: Optional[date],
        date_src: Optional[str],
        kind: Optional[str],
        role: str = "main",
        extra_warnings: Optional[list[str]] = None,
        anchor_start: Optional[time] = None,
        duration_override: Optional[int] = None,
    ) -> None:
        warnings = list(extra_warnings or [])
        label = group.group_label if group else res.message_subject
        exercise = group.subject if group else res.message_subject

        if tinfo.window:
            add_flexible(
                tinfo, group, kind, role, [slot_date] if slot_date else [],
                exercise, label, "time_window", tinfo.raw,
            )
            return

        if tinfo.ambiguous:
            warnings.append("ambiguous_time")

        start = tinfo.start
        end = tinfo.end
        group_dur = group.duration_min if group else None
        declared: Optional[int]
        if role != "main":
            declared = default_duration if default_duration and default_duration <= 60 else None
        elif kind in ("доп", "установочный", "вводный") and default_duration:
            declared = default_duration
        else:
            declared = group_dur or default_duration
        duration: Optional[int] = None

        if end is not None:
            duration = _minutes_between(start, end)
            if duration <= 0:
                warnings.append("end_before_start")
            effective_declared = group_dur if role == "main" else None
            if effective_declared and effective_declared != duration and role == "main" \
                    and kind not in ("доп", "установочный", "вводный"):
                warnings.append(f"duration_mismatch:{effective_declared}!={duration}")
        else:
            duration = duration_override if (duration_override is not None and role == "main") else declared
            if duration is None and role in ("доп", "вводный", "основной", "установочный"):
                duration = 30
                warnings.append("assumed_duration_30")
            elif duration is None and kind in ("доп", "установочный", "вводный"):
                duration = 30
                warnings.append("assumed_duration_30")
            if duration and role in ("доп", "вводный", "установочный") and anchor_start is not None:
                # одиночное время перед основным уроком: длительность = разрыв до основного
                gap = _minutes_between(start, anchor_start)
                if 0 < gap <= 90:
                    duration = gap
            if duration:
                end = _add_minutes(start, duration)
            else:
                warnings.append("no_duration")

        if slot_date is None:
            warnings.append("no_date")

        start_dt = datetime.combine(slot_date, start, MSK) if slot_date else None
        end_dt = datetime.combine(slot_date, end, MSK) if slot_date and end else None
        if slot_date is None and end is None:
            end_dt = None

        slot = Slot(
            message_id=message_id,
            posted_at=posted_msk,
            date=slot_date,
            start=start,
            end=end,
            start_dt=start_dt,
            end_dt=end_dt,
            duration_min=duration,
            subject=exercise,
            group_num=group.group_num if group else None,
            group_label=label,
            class_label=group.class_label if group else None,
            is_new=bool((group.is_new if group else False) or sec_new),
            kind=kind,
            role=role,
            urgent=msg_urgent,
            increased_rate=msg_rate,
            deadline=deadline_for(slot_date, start_dt),
            theme=msg_theme or (group.raw if False else None),
            date_source=date_src,
            flexible=tinfo.ambiguous,
            warnings=warnings,
            raw=norm.strip()[:2000],
        )
        res.slots.append(slot)

    def resolve_dates(
        line_explicit: list[DateHit],
        weekday_hits: list[DateHit],
    ) -> list[tuple[Optional[date], Optional[str]]]:
        if line_explicit:
            if len(line_explicit) == 1:
                return [(line_explicit[0].date, "explicit")]
            return [(h.date, "explicit") for h in line_explicit]
        if sec_dates:
            return [(d, "context") for d in sec_dates]
        if weekday_hits:
            return [(weekday_hits[0].date, "weekday")]
        if ctx_weekday is not None:
            return [(ctx_weekday, "weekday")]
        return [(None, None)]

    for raw_line in norm.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # «с 14.11 урок будет начинаться с 10:00 до 11:30» — примечание о будущем расписании, не слот
        if re.search(
            r"(?i)(?:с\s+\d{1,2}\.\d{1,2}\s+)?урок\w*\s+буд(?:ет|ут)\s+(?:начинаться|проходить|сдвиг|смещаться)"
            r"|начиная\s+с\s+\d{1,2}\.\d{1,2}",
            line,
        ):
            res.warnings.append(f"future_schedule_note:{line[:80]}")
            continue

        dates = find_dates(line, posted_date)
        explicit_hits = _dedupe_dates([h for h in dates if h.kind in ("numeric", "month", "relative")])
        weekday_hits = [h for h in dates if h.kind in ("weekday", "weekday_short")]

        # даты маскируем, чтобы «27.12» не принялось за время
        masked_dates = mask_spans(line, [(h.start, h.end) for h in dates])
        times, _line_deadline, _tspans = find_times(masked_dates)
        groups = find_groups(line)
        if any(g.subject and g.subject.isupper() for g in groups) or any(g.subject == "ПРОГРАММИРОВАНИЯ" for g in groups):
            fixed = []
            for g in groups:
                if g.subject == "ПРОГРАММИРОВАНИЯ" and "мастер" in low:
                    fixed.append(GroupInfo("Блоксели/Мастер программирования", g.group_num, g.class_label,
                                           g.duration_min, g.is_new, g.raw))
                else:
                    fixed.append(g)
            groups = fixed
        line_kind = detect_kind(line)
        line_new = detect_new_group(line)
        role = _role_from_line(line)

        # обновление контекста дат
        if explicit_hits:
            sec_dates = [h.date for h in explicit_hits]
            for h in explicit_hits:
                if h.date not in all_explicit_dates:
                    all_explicit_dates.append(h.date)

        # строка-дата после слота: «Дата старта - 20.10.2026», «С 29.10»
        date_only_line = (
            bool(explicit_hits) and len(explicit_hits) == 1 and not groups and not times
            and bool(re.match(r"(?i)\s*(?:дата(?:\s+старта)?|старт|с|со)\b", line))
        )
        if date_only_line:
            d_only = explicit_hits[0].date
            if pending_times and pending_times[-1].exact_date is None:
                pending_times[-1].exact_date = d_only
            for s in reversed(res.slots):
                if s.date is not None and s.date_source != "weekday":
                    break
                s.date = d_only
                s.date_source = "following_line"
                s.warnings = [w for w in s.warnings if w != "no_date"]
                s.start_dt = datetime.combine(d_only, s.start, MSK)
                if s.end is not None:
                    s.end_dt = datetime.combine(d_only, s.end, MSK)
                s.deadline = deadline_for(d_only, s.start_dt)

        dur_line = find_duration(line)
        if dur_line and not groups:
            default_duration = dur_line

        if not groups:
            if line_kind and not times:
                sec_kind = line_kind
            if line_new:
                sec_new = True
            elif re.search(r"(?i)разов", line):
                sec_new = False

        wd_unique = list(dict.fromkeys(h.date for h in weekday_hits))
        weekday_only = wd_unique[0] if (len(wd_unique) == 1 and not explicit_hits) else None
        if weekday_only is not None and not groups and not times:
            ctx_weekday = weekday_only

        flex_words = bool(re.search(
            r"(?i)можно рассмотреть|рассмотреть|на выбор|либо|смещени|сдвинуть|примерно|приблизительн|альтернатив|окно\b|временное\s+окно",
            line,
        ))
        hinted = [t for t in times if t.role_hint in ("доп", "вводный", "основной", "установочный")]
        plain = [t for t in times if t not in hinted]

        def emit_time(g, t, slot_role=None, anchor=None, extra_warn=None):
            k = line_kind or sec_kind
            r = slot_role
            if r is None:
                r = t.role_hint or role or "main"
            # в строке вида «16:30 + доп.урок 17:30» kind «доп» относится к доп. уроку, не к основному
            if r == "main" and hinted and k in ("доп", "установочный", "вводный"):
                k = sec_kind if sec_kind != k else None
            if r in ("доп", "установочный", "вводный") and k in (None, "замена", "разовая", "постоянная", "новая группа"):
                k = r
            for d, src in resolve_dates(explicit_hits, weekday_hits):
                emit(g, t, d, src, kind=k, role=r, anchor_start=anchor, extra_warnings=extra_warn)

        if groups and times:
            main_t = plain[0] if plain else None
            for g in groups:
                if main_t is not None:
                    emit_time(
                        g, main_t, "main",
                        extra_warn=["multi_date"] if len(explicit_hits) > 1 else None,
                    )
                for t in hinted:
                    anchor = None
                    if main_t is not None and t.role_hint in ("доп", "вводный", "установочный") and t.start != main_t.start:
                        anchor = main_t.start
                    emit_time(g, t, t.role_hint, anchor=anchor, extra_warn=["extra_lesson"])
                for t in plain[1:]:
                    if t.ambiguous:
                        emit_time(g, t, "main", extra_warn=["alternative_time"])
                    elif flex_words:
                        add_flexible(
                            t, g, line_kind or sec_kind, role or "main",
                            list(sec_dates) if sec_dates else ([weekday_only] if weekday_only else []),
                            None, None, "flexible_time", line[:200],
                        )
                    else:
                        res.warnings.append(f"extra_time_ignored:{line[:80]}")
                last_group = g
            pending_times.clear()
            continue

        if groups and not times:
            for g in groups:
                if pending_times:
                    pt = pending_times.pop(0)
                    date_pairs = resolve_dates([], [])
                    if date_pairs == [(None, None)] and pt.weekday is not None:
                        date_pairs = [(pt.weekday, "weekday")]
                    r = pt.info.role_hint or ("main" if role is None else role)
                    k = line_kind or sec_kind
                    if r in ("доп", "установочный", "вводный") and k in (None, "замена", "разовая", "постоянная"):
                        k = r
                    for d, src in date_pairs:
                        emit(g, pt.info, d, src, kind=k, role=r)
                    last_group = g
                else:
                    pending_groups.append(g)
            continue

        if not groups and times:
            if flex_words and not pending_groups:
                for t in times:
                    add_flexible(
                        t, last_group, line_kind or sec_kind, role or "main",
                        list(sec_dates) if sec_dates else ([weekday_only] if weekday_only else []),
                        res.message_subject if not last_group else None,
                        last_group.group_label if last_group else None,
                        "time_window" if t.window else "flexible_time", line[:200],
                    )
                continue
            # «8:30 установочный урок, далее группа с 9:00» — установочный + основной урок группы
            setup_then_group = (
                role == "установочный"
                and len(times) >= 2
                and bool(re.search(
                    r"(?i)(?:далее|потом|затем)\s+(?:группа|заняти\w*|урок\w*)?\s*с\s+\d",
                    line,
                ))
                and (pending_groups or last_group)
            )
            if setup_then_group:
                g = pending_groups.pop(0) if pending_groups else last_group
                setup_t = times[0]
                main_t = times[-1]
                k_main = sec_kind or (line_kind if line_kind != "установочный" else None)
                for d, src in resolve_dates(explicit_hits, weekday_hits):
                    emit(
                        g, setup_t, d, src,
                        kind="установочный", role="установочный",
                        anchor_start=main_t.start, extra_warnings=["extra_lesson"],
                    )
                    emit(g, main_t, d, src, kind=k_main, role="main")
                last_group = g
                pending_times.clear()
                continue
            # «05.12.2026 в 10:00, 06.12.2026 в 09:30» — время привязано к своей дате
            exact_date_by_idx: dict[int, date] = {}
            if explicit_hits and len(times) > 1 and len(explicit_hits) > 1:
                assigned: list[date] = []
                for t in times:
                    prev = [h for h in explicit_hits if h.start < t.pos]
                    assigned.append(prev[-1].date if prev else None)  # type: ignore[arg-type]
                if all(assigned) and len(set(assigned)) == len(assigned) and len(set(assigned)) == len(set(h.date for h in explicit_hits)):
                    exact_date_by_idx = {i: d for i, d in enumerate(assigned)}
            line_has_role_hints = any(t.role_hint in ("доп", "вводный", "основной", "установочный") for t in times)
            for idx, t in enumerate(times):
                forced_role = t.role_hint or (None if line_has_role_hints else role)
                if forced_role in ("доп", "вводный", "основной", "установочный") and (pending_groups or last_group):
                    g = pending_groups.pop(0) if pending_groups else last_group
                    emit_time(g, t, forced_role, extra_warn=["extra_lesson"])
                    last_group = g
                elif pending_groups:
                    g = pending_groups.pop(0)
                    emit_time(g, t, "main")
                    last_group = g
                elif idx > 0 and explicit_hits and last_group and t.ambiguous:
                    emit_time(last_group, t, "main", extra_warn=["alternative_time"])
                else:
                    k_hint = line_kind or sec_kind
                    if t.window:
                        add_flexible(
                            t, last_group, k_hint, forced_role or "main",
                            list(sec_dates) if sec_dates else ([weekday_only] if weekday_only else []),
                            res.message_subject if not last_group else None,
                            last_group.group_label if last_group else None,
                            "time_window", line[:200],
                        )
                        continue
                    pending_times.append(_PendingTime(
                        t,
                        weekday=weekday_only,
                        duration_min=dur_line if dur_line is not None else default_duration,
                        kind=k_hint,
                        exact_date=exact_date_by_idx.get(idx),
                        ctx_dates=list(sec_dates),
                    ))
            continue

    # --- хвосты: время без группы, но с предметом из текста -----------------
    offer_phrase = bool(re.search(
        r"(?i)(ищем|ищу\b|требуется|требуются|нужен|нужна|нужно|ваканс|открыт\w*\s+слот|"
        r"срочн\w*\s+замен|замен\w*\s+на|постоянн\w*\s+замен|разов\w*\s+замен|доп\.?\s*урок|"
        r"дополнительн\w*\s+урок|установочн\w*\s+урок|вводн\w*\s+урок)",
        norm,
    ))
    if pending_times:
        for pt in pending_times:
            subj = res.message_subject
            kind = pt.kind or sec_kind or msg_kind
            is_general_offer = offer_phrase or (subj is not None and not re.search(r"(?i)сможе(?:те|шь)|возьм[её](?:те|шь)|\?", norm))
            if (subj or kind in ("доп", "установочный", "вводный")) and is_general_offer:
                g = GroupInfo(subject=subj, group_num=None, class_label=None,
                              duration_min=pt.duration_min, is_new=sec_new, raw="")
                if pt.exact_date is not None:
                    date_pairs = [(pt.exact_date, "explicit")]
                elif pt.ctx_dates:
                    date_pairs = [(d, "context") for d in pt.ctx_dates]
                else:
                    date_pairs = resolve_dates([], [])
                    if date_pairs == [(None, None)] and pt.weekday is not None:
                        date_pairs = [(pt.weekday, "weekday")]
                for d, src in date_pairs:
                    last_group = g
                    emit(
                        g, pt.info, d, src,
                        kind=kind, role="main",
                        extra_warnings=["message_level_subject"] if subj else None,
                    )
            else:
                res.incomplete.append({
                    "message_id": message_id,
                    "reason": "time_without_group_or_subject",
                    "start": pt.info.start.isoformat(),
                    "raw": norm.strip()[:200],
                })
    if pending_groups:
        # «СРОЧНАЯ ЗАМЕНА / ЧЕРЕЗ 20 минут / Группа: Scratch_727 (60 минут)» — время не указано,
        # но его можно оценить как момент публикации + N минут (округляем вниз до 5 минут)
        m_cherez = re.search(r"(?i)через\s+(\d+)\s*мин", norm)
        if m_cherez and offer_phrase and pending_groups:
            est = posted_msk + timedelta(minutes=int(m_cherez.group(1)))
            est_time = time(est.hour, (est.minute // 5) * 5)
            g = pending_groups.pop(0)
            emit(
                g, TimeInfo(est_time, None), posted_date, "inferred_relative",
                kind=sec_kind or msg_kind, role="main",
                extra_warnings=["time_from_relative"],
            )
        # неконкретные заявки (окна, «по субботам» без даты и т.п.)
        for g in pending_groups:
            res.incomplete.append({
                "message_id": message_id,
                "reason": "group_without_time",
                "subject": g.subject,
                "group_label": g.group_label,
                "duration_min": g.duration_min,
                "raw": g.raw[:200],
            })

    # --- пост-обработка дат: дата могла стоять в сообщении ниже слота -------
    has_cherez = bool(re.search(r"(?i)через\s+\d+\s*мин", norm))
    unique_dates = list(dict.fromkeys(all_explicit_dates))
    for f in res.flexible:
        if not f.get("dates") and unique_dates:
            f["dates"] = [d.isoformat() for d in unique_dates]
            f["date"] = unique_dates[0].isoformat() if len(unique_dates) == 1 else None
    question_like = bool(re.search(
        r"(?i)сможе(?:те|шь)|могли\s+бы|подскажите|верно\s*\?|получится\s*\?|возьм[её](?:те|шь)",
        norm,
    ))
    for slot in res.slots:
        if slot.date is None:
            if len(unique_dates) == 1:
                slot.date = unique_dates[0]
                slot.date_source = "explicit_message"
            elif msg_urgent or has_cherez:
                slot.date = posted_date
                slot.date_source = "inferred_today"
            elif slot.group_label and slot.start is not None and not question_like and (
                offer_phrase or sender_id in STAFF_IDS
            ):
                slot.date = posted_date
                slot.date_source = "inferred_today"
            if slot.date is not None:
                slot.warnings = [w for w in slot.warnings if w != "no_date"]
                slot.start_dt = datetime.combine(slot.date, slot.start, MSK)
                if slot.end is not None:
                    slot.end_dt = datetime.combine(slot.date, slot.end, MSK)
                slot.deadline = deadline_for(slot.date, slot.start_dt)

    # одинаковые слоты в одном сообщении (дубли в тексте или повторный разбор) — сворачиваем
    uniq: list[Slot] = []
    seen_slot: dict[tuple, Slot] = {}
    for s in res.slots:
        if s.date and (s.date - posted_date).days > 75:
            if "far_future_date" not in s.warnings:
                s.warnings.append("far_future_date")
        key = (s.date, s.start, s.end, s.group_label, s.subject, s.role)
        kept = seen_slot.get(key)
        if kept is None and s.role == "main":
            # «Scratch_285 ... 9:00-10:30» и затем fallback «Scratch 9:00-10:30» без номера
            for u in uniq:
                if (u.date == s.date and u.start == s.start and u.end == s.end
                        and u.subject == s.subject and u.role == s.role
                        and (u.group_num is None) != (s.group_num is None)):
                    kept = u
                    # оставляем слот с номером группы
                    if s.group_num is not None and u.group_num is None:
                        u.group_num, u.group_label, u.group_num = s.group_num, s.group_label, s.group_num
                        u.class_label = u.class_label or s.class_label
                        u.is_new = u.is_new or s.is_new
                        u.raw = s.raw
                        for w in s.warnings:
                            if w not in u.warnings:
                                u.warnings.append(w)
                        seen_slot[key] = u
                    break
        if kept is not None:
            for w in s.warnings:
                if w not in kept.warnings:
                    kept.warnings.append(w)
            continue
        seen_slot[key] = s
        uniq.append(s)
    res.slots = uniq
    return res


def is_offer_sender(sender_id: Optional[int]) -> bool:
    if not STAFF_IDS:
        return sender_id is not None
    return sender_id in STAFF_IDS


_OFFER_HEADER_RE = re.compile(
    r"(?i)(ищем|ищу\b|требуются|требуется|нужен\s+(?:преподават|педагог|учител|специалист)\w*|"
    r"нужен\s+индив|нужна\s+замена|нужны\s+преподават|"
    r"актуальн\w*\s+замен|срочн\w*\s+замен|разов\w*\s+замен|постоянн\w*\s+замен|постоянн\w*\s+основ|"
    r"ваканс|открыт\w*\s+слот|открытие\s+слот|замен\w*\s+на\b|замен\w*\s+урок|"
    r"новая\s+группа|новую\s+группу|новые\s+группы|новых\s+групп|новой\s+группы|"
    r"доп\.?\s*урок|дополнительн\w*\s+урок|установочн\w*\s+урок|вводн\w*\s+урок|"
    r"нужен\s+слот|нужны\s+слоты|срочн\w*\s+постоянн|актуальные\s+разовые|"
    r"дозапись|индив\w*\s+(?:урок|занят)|остались\s+(?:группы|замены|слоты))"
)

# Явно личные/ответные реплики менеджеров, которые не являются общей заявкой
_PERSONAL_RE = re.compile(
    r"(?i)(прошу прощения|перепутала|перепутали информацию|могли\s+бы\s+(?:вы\s+)?взять|"
    r"сможе(?:те|шь)\s+(?:взять|взяться|подойти|на\s+\w+)|сможе(?:те|шь)\s*\?|"
    r"у\s+вас\s+(?:урок|стоит|получается|пересечение)|вам\s+поставили|поставила\s+вам|"
    r"поставлю|заняли|отметила|передам|подскажите|верно\s*\?|получится\s*\?|"
    r"спасибо|если\s+никто\s+не\s+откликнется|давайте\s+подождем|написали\s+в\s+бот|"
    r"вы\s+стёрли|вы\s+стерли|информацию\s+передала|могли\s+бы\s+взять|"
    r"вам\s+поставили|поставила\s+вам|вас\s+пересечение)"
)


def is_offer_message(
    text: str,
    sender_id: Optional[int] = None,
    reply_to: Optional[int] = None,
    topic_id: Optional[int] = None,
) -> bool:
    """Общая заявка на замену/новую группу (а не реплика в диалоге с преподавателем).

    sender_id — id автора; если задан ZAMENY_STAFF_IDS и автор не из списка,
    сообщение не считаем заявкой (кроме темы индивидуальных занятий, где
    заявки публикуют преподаватели).
    reply_to — id сообщения, на которое это ответ (корень форум-топика задаётся
    через ZAMENY_TOPIC_ID / MULTIBOT_TARGET_TOPIC_ID / MULTIBOT_INDIV_TOPIC_ID).
    topic_id — тема, в которой находится сообщение (если известна).
    """
    txt = text.strip()
    if not txt:
        return False

    effective_topic = topic_id
    if effective_topic is None and reply_to is not None:
        if OFFER_ROOT_TOPIC_ID is not None and reply_to == OFFER_ROOT_TOPIC_ID:
            effective_topic = OFFER_ROOT_TOPIC_ID
        elif INDIV_TOPIC_ID is not None and reply_to == INDIV_TOPIC_ID:
            effective_topic = INDIV_TOPIC_ID
    is_indiv = (
        effective_topic is not None
        and INDIV_TOPIC_ID is not None
        and effective_topic == INDIV_TOPIC_ID
    ) or (
        effective_topic is None
        and INDIV_TOPIC_ID is None
        and bool(_INDIV_WORD_RE.search(txt))
    )

    if not is_indiv and STAFF_IDS and sender_id is not None and sender_id not in STAFF_IDS:
        return False
    if _PERSONAL_RE.search(txt) and not re.search(r"(?i)ищем\s+преподавател", txt):
        return False
    if _OFFER_HEADER_RE.search(txt):
        return True
    # короткие «голые» объявления вроде «Scratch_640 NEW 1-2 класс (60 минут) 15:00 — 16:00»
    roots = {t for t in (OFFER_ROOT_TOPIC_ID, INDIV_TOPIC_ID, effective_topic) if t}
    top_level = reply_to is None or (bool(roots) and reply_to in roots)
    if top_level and len(txt) <= 600 and bool(find_groups(txt)) and bool(re.search(r"\d{1,2}:\d{2}", txt)):
        return True
    return False


def looks_like_offer(text: str, sender_id: Optional[int] = None) -> bool:
    """Совместимость: грубый детектор заявки."""
    return is_offer_message(text, sender_id=sender_id)

