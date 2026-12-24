"""Режимы доступности для поиска замен.

Два режима:
  * schedule — искать замены только в свободные часы из расписания Тетрики
    (свободные слоты минус уроки/минигруппы/переброни);
  * custom   — искать замены в промежутках, которые пользователь задал сам:
    дни недели + интервалы времени (например, «пн 16:00-20:00; сб 10:00-15:00»).

Модуль не зависит от aiogram/Telethon: используется и мультиботом, и
рабочим ботом замен zameny_bot.py.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable, Mapping, Optional

MODE_SCHEDULE = "schedule"
MODE_CUSTOM = "custom"
MODES: tuple[str, ...] = (MODE_SCHEDULE, MODE_CUSTOM)

MSK = timezone(timedelta(hours=3))
MIN_LEAD_MIN = 60
CANCELLED_STATES = {"cancelled", "canceled", "deleted"}

WEEKDAY_SHORT: dict[int, str] = {
    1: "пн", 2: "вт", 3: "ср", 4: "чт", 5: "пт", 6: "сб", 7: "вс",
}
WEEKDAY_FULL: dict[int, str] = {
    1: "понедельник", 2: "вторник", 3: "среда", 4: "четверг",
    5: "пятница", 6: "суббота", 7: "воскресенье",
}
WEEKDAY_SHORT_TO_ISO = {v: k for k, v in WEEKDAY_SHORT.items()}

_DAY_FORMS: dict[str, int] = {
    "пн": 1, "понедельник": 1, "понедельникам": 1, "понедельники": 1, "понедельника": 1,
    "вт": 2, "вторник": 2, "вторникам": 2, "вторники": 2, "вторника": 2,
    "ср": 3, "среда": 3, "среду": 3, "средам": 3, "среды": 3,
    "чт": 4, "четверг": 4, "четвергам": 4, "четверги": 4, "четверга": 4,
    "пт": 5, "пятница": 5, "пятницу": 5, "пятницам": 5, "пятницы": 5,
    "сб": 6, "суббота": 6, "субботу": 6, "субботам": 6, "субботы": 6,
    "вс": 7, "воскресенье": 7, "воскресенья": 7, "воскресеньям": 7,
}
_DAY_ALT = "|".join(re.escape(w) for w in sorted(_DAY_FORMS, key=len, reverse=True))
_DAY_RE = re.compile(
    rf"(?<![A-Za-zА-Яа-яЁё])({_DAY_ALT})(?![A-Za-zА-Яа-яЁё])",
    re.IGNORECASE,
)
_TIME_RANGE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[:.]\s*(\d{2})\s*[-–—−‐‑~]\s*(\d{1,2})\s*[:.]\s*(\d{2})(?!\d)"
)
_TIME_SINGLE_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[:.]\s*(\d{2})(?!\d)")
_MAX_INTERVALS_PER_DAY = 24


class CustomAvailabilityError(ValueError):
    """Ошибка в пользовательском формате промежутков."""


# ---------------------------------------------------------------------------
# Промежутки: минуты от полуночи
# ---------------------------------------------------------------------------

def _fmt_minute(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_clock(hour: str, minute: str, *, allow_24: bool = False) -> int:
    h, m = int(hour), int(minute)
    if m > 59 or h > 24 or (h == 24 and (m != 0 or not allow_24)):
        raise CustomAvailabilityError(f"некорректное время {hour}:{minute}")
    return h * 60 + m


def _normalize_minutes(intervals: Iterable[Any]) -> list[tuple[int, int]]:
    """Сортирует и склеивает пересекающиеся/соседние интервалы (в минутах)."""
    parsed: list[tuple[int, int]] = []
    for item in intervals or []:
        try:
            a, b = int(item[0]), int(item[1])
        except Exception:  # noqa: BLE001
            continue
        if 0 <= a < b <= 24 * 60:
            parsed.append((a, b))
    if not parsed:
        return []
    parsed.sort()
    out: list[list[int]] = [list(parsed[0])]
    for a, b in parsed[1:]:
        if a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def parse_custom_text(text: str) -> dict[int, list[tuple[int, int]]]:
    """Разбирает текст пользователя в промежутки по дням недели.

    Формат: «пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00», можно несколько
    интервалов в день через запятую, диапазоны дней «пн-пт», полные названия
    дней, переносы строк. Ключи результата — ISO-дни недели 1..7 (пн=1).
    """
    raw = (text or "").strip().lower()
    if not raw:
        raise CustomAvailabilityError(
            "Пустое сообщение. Напиши дни и время, например: пн 16:00-20:00; сб 10:00-15:00"
        )
    raw = raw.replace("–", "-").replace("—", "-").replace("−", "-")
    raw = raw.replace("ё", "е")

    # Разбиваем на куски: новый день после уже указанного времени начинает
    # новый кусок («пн 16:00-20:00 ср 17:00-19:00»), а «пн-пт» и «пн, ср»
    # остаются одним куском.
    day_matches = list(_DAY_RE.finditer(raw))
    if not day_matches:
        raise CustomAvailabilityError(
            "Не вижу дни недели. Начни строку с дня: пн, вт, ср, чт, пт, сб, вс "
            "(или понедельник … воскресенье)."
        )
    chunks: list[str] = []
    chunk_start = 0
    for m in day_matches:
        between = raw[chunk_start:m.start()]
        if _TIME_RANGE_RE.search(between):
            chunks.append(raw[chunk_start:m.start()])
            chunk_start = m.start()
    chunks.append(raw[chunk_start:])

    result: dict[int, list[tuple[int, int]]] = {}
    for chunk in chunks:
        chunk = chunk.strip(" \t\r\n;,")
        if not chunk:
            continue
        parsed = _parse_custom_chunk(chunk)
        for day, intervals in parsed.items():
            result.setdefault(day, []).extend(intervals)

    for day in list(result):
        result[day] = _normalize_minutes(result[day])
        if len(result[day]) > _MAX_INTERVALS_PER_DAY:
            raise CustomAvailabilityError(
                f"слишком много промежутков на {WEEKDAY_SHORT[day]} (максимум {_MAX_INTERVALS_PER_DAY})"
            )
    if not result:
        raise CustomAvailabilityError(
            "Не получилось разобрать промежутки. Пример: пн 16:00-20:00; сб 10:00-15:00"
        )
    return dict(sorted(result.items()))


def _parse_custom_chunk(chunk: str) -> dict[int, list[tuple[int, int]]]:
    first_time = _TIME_RANGE_RE.search(chunk)
    if first_time is None:
        raise CustomAvailabilityError(
            f"не вижу время в «{chunk[:40]}». Нужно так: пн 16:00-20:00 (часы:минуты через дефис)."
        )
    days_part = chunk[:first_time.start()]
    times_part = chunk[first_time.start():]

    tokens = list(_DAY_RE.finditer(days_part))
    if not tokens:
        raise CustomAvailabilityError(
            f"не вижу день недели перед временем в «{chunk[:40]}»."
        )
    leftover = _DAY_RE.sub(" ", days_part)
    leftover = re.sub(r"[\s,./\\+\-–—и]", "", leftover)
    if leftover:
        raise CustomAvailabilityError(
            f"не понял дни недели в «{days_part.strip()[:40]}»: лишний текст «{leftover[:20]}»."
        )

    days: list[int] = []
    i = 0
    while i < len(tokens):
        d_from = _DAY_FORMS[tokens[i].group(1).lower()]
        if i + 1 < len(tokens):
            gap = days_part[tokens[i].end():tokens[i + 1].start()]
            if re.fullmatch(r"\s*-\s*", gap):
                d_to = _DAY_FORMS[tokens[i + 1].group(1).lower()]
                cur = d_from
                while True:
                    if cur not in days:
                        days.append(cur)
                    if cur == d_to:
                        break
                    cur = cur % 7 + 1
                i += 2
                continue
        if d_from not in days:
            days.append(d_from)
        i += 1

    intervals: list[tuple[int, int]] = []
    pos = 0
    for m in _TIME_RANGE_RE.finditer(times_part):
        gap = times_part[pos:m.start()]
        if not re.fullmatch(r"[\s,;и]*", gap):
            raise CustomAvailabilityError(
                f"лишний текст между интервалами: «{gap.strip()[:30]}». "
                "Интервалы разделяй запятой или точкой с запятой."
            )
        start = _parse_clock(m.group(1), m.group(2))
        end = _parse_clock(m.group(3), m.group(4), allow_24=True)
        if end <= start:
            raise CustomAvailabilityError(
                f"в интервале {m.group(0)} конец должен быть позже начала (урок не может переходить через полночь)."
            )
        intervals.append((start, end))
        pos = m.end()
    tail = times_part[pos:]
    if not re.fullmatch(r"[\s,;.]*", tail):
        raise CustomAvailabilityError(
            f"лишний текст после времени: «{tail.strip()[:30]}»."
        )
    if not intervals:
        raise CustomAvailabilityError(
            "не вижу ни одного интервала вида 16:00-20:00."
        )
    return {day: list(intervals) for day in days}


def dump_custom_availability(windows: Optional[Mapping[Any, Any]]) -> str:
    data: dict[str, list[list[str]]] = {}
    for day in range(1, 8):
        intervals = _normalize_minutes((windows or {}).get(day, []))
        if intervals:
            data[str(day)] = [[_fmt_minute(a), _fmt_minute(b)] for a, b in intervals]
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def parse_custom_availability(raw: Optional[str]) -> dict[int, list[tuple[int, int]]]:
    """Читает сохранённый JSON; пустой/битый — пустые промежутки."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[int, list[tuple[int, int]]] = {}
    for key, items in data.items():
        try:
            day = int(key)
        except (TypeError, ValueError):
            continue
        if not (1 <= day <= 7) or not isinstance(items, list):
            continue
        intervals: list[tuple[int, int]] = []
        for item in items:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                continue
            try:
                a = _parse_str_time_minutes(item[0])
                b = _parse_str_time_minutes(item[1])
            except (TypeError, ValueError, CustomAvailabilityError):
                continue
            if 0 <= a < b <= 24 * 60:
                intervals.append((a, b))
        normalized = _normalize_minutes(intervals)
        if normalized:
            out[day] = normalized
    return dict(sorted(out.items()))


def _parse_str_time_minutes(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("bool")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", text)
    if not m:
        raise ValueError(text)
    return _parse_clock(m.group(1), m.group(2), allow_24=True)


def format_custom_availability(windows: Optional[Mapping[Any, Any]]) -> str:
    """Короткая человекочитаемая запись: «пн 16:00–20:00; сб 10:00–15:00»."""
    parsed = parse_custom_availability(dump_custom_availability(windows))
    if not parsed:
        return "не заданы"
    parts: list[str] = []
    for day, intervals in parsed.items():
        ivs = ", ".join(f"{_fmt_minute(a)}–{_fmt_minute(b)}" for a, b in intervals)
        parts.append(f"{WEEKDAY_SHORT[day]} {ivs}")
    return "; ".join(parts)


def custom_availability_summary(windows: Optional[Mapping[Any, Any]]) -> str:
    return format_custom_availability(windows)


# ---------------------------------------------------------------------------
# Свободные окна: свои промежутки и расписание Тетрики
# ---------------------------------------------------------------------------

def _merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    intervals = sorted(intervals)
    out: list[list[datetime]] = [list(intervals[0])]
    for start, end in intervals[1:]:
        if start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(s, e) for s, e in out]


def _subtract_intervals(
    base: list[tuple[datetime, datetime]],
    cuts: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    result: list[tuple[datetime, datetime]] = []
    for start, end in base:
        pieces = [(start, end)]
        for c_start, c_end in cuts:
            next_pieces: list[tuple[datetime, datetime]] = []
            for p_start, p_end in pieces:
                if c_end <= p_start or c_start >= p_end:
                    next_pieces.append((p_start, p_end))
                    continue
                if c_start > p_start:
                    next_pieces.append((p_start, c_start))
                if c_end < p_end:
                    next_pieces.append((c_end, p_end))
            pieces = next_pieces
        result.extend(pieces)
    return result


class CustomFreeDays:
    """Словарь свободных окон по датам из недельного шаблона пользователя.

    Совместим с fits_window()/offer_matches_availability(): поддерживает .get(day).
    Если переданы reserved (уже взятые ботом уроки), они вычитаются по датам.
    """

    def __init__(
        self,
        windows: Optional[Mapping[Any, Any]],
        *,
        reserved: Optional[Iterable[tuple[datetime, datetime]]] = None,
    ) -> None:
        self.windows: dict[int, list[tuple[int, int]]] = {
            int(day): _normalize_minutes(ivs)
            for day, ivs in (windows or {}).items()
            if 1 <= int(day) <= 7
        }
        self.reserved_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
        for start, end in reserved or []:
            day = start.astimezone(MSK).date()
            self.reserved_by_day.setdefault(day, []).append((start, end))

    def get(
        self, day: Optional[date], default: Any = None
    ) -> list[tuple[datetime, datetime]]:
        if day is None:
            return [] if default is None else default
        iso = day.isoweekday()
        midnight = datetime.combine(day, time(0, 0), MSK)
        base = [
            (midnight + timedelta(minutes=a), midnight + timedelta(minutes=b))
            for a, b in self.windows.get(iso, [])
        ]
        cuts = self.reserved_by_day.get(day)
        if cuts:
            base = _subtract_intervals(base, _merge_intervals(list(cuts)))
        return base

    def __getitem__(self, day: date) -> list[tuple[datetime, datetime]]:
        return self.get(day, [])

    def __contains__(self, day: object) -> bool:
        return isinstance(day, date)

    def __iter__(self):
        return iter(())

    def __len__(self) -> int:
        return 0


def _parse_ts(value: Any) -> datetime:
    return datetime.fromtimestamp(float(value), MSK)


def build_free_windows_from_payload(payload: Any) -> dict[date, list[tuple[datetime, datetime]]]:
    """Считает свободные окна из ответа /api/calendar Тетрики (payload)."""
    if not isinstance(payload, dict):
        return {}
    data = payload.get("payload", payload)
    if not isinstance(data, dict):
        return {}

    opens_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for item in data.get("free_slot_occurrences") or []:
        if not isinstance(item, dict) or item.get("state") in CANCELLED_STATES:
            continue
        try:
            start, end = _parse_ts(item["start_time"]), _parse_ts(item["end_time"])
        except Exception:  # noqa: BLE001
            continue
        if end > start:
            opens_by_day.setdefault(start.date(), []).append((start, end))

    lessons_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for key in ("lesson_occurrences", "minigroup_occurrences", "overbooking_occurrences"):
        for item in data.get(key) or []:
            if not isinstance(item, dict) or item.get("state") in CANCELLED_STATES:
                continue
            try:
                start, end = _parse_ts(item["start_time"]), _parse_ts(item["end_time"])
            except Exception:  # noqa: BLE001
                continue
            if end > start:
                lessons_by_day.setdefault(start.date(), []).append((start, end))

    free_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for day in sorted(set(opens_by_day) | set(lessons_by_day)):
        opens = _merge_intervals(opens_by_day.get(day, []))
        lessons = _merge_intervals(lessons_by_day.get(day, []))
        free_by_day[day] = _subtract_intervals(opens, lessons)
    return free_by_day


# ---------------------------------------------------------------------------
# Подходит ли заявка под доступность пользователя
# ---------------------------------------------------------------------------

def _fits_window(
    start: datetime,
    end: datetime,
    free_by_day: Mapping[date, list[tuple[datetime, datetime]]],
) -> bool:
    for fs, fe in free_by_day.get(start.date(), []):
        if fs <= start and end <= fe:
            return True
    return False


def offer_matches_availability(
    availability: Any,
    free_by_day: Mapping[date, list[tuple[datetime, datetime]]],
    *,
    min_lead_min: int = MIN_LEAD_MIN,
) -> bool:
    """Проверяет, попадает ли хотя бы один слот/гибкое окно заявки в доступность.

    availability — компактное описание заявки из outbox-уведомления:
      {"posted_at": iso, "units": [{"intervals": [[iso, iso], ...]}],
       "flex": [{"day": "YYYY-MM-DD", "duration_min": 60, "flex": {...}}]}
    """
    if not isinstance(availability, dict):
        return True
    try:
        posted = datetime.fromisoformat(str(availability["posted_at"]))
    except Exception:  # noqa: BLE001
        return True
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=MSK)

    for unit in availability.get("units") or []:
        if not isinstance(unit, dict):
            continue
        intervals: list[tuple[datetime, datetime]] = []
        for pair in unit.get("intervals") or []:
            try:
                st = datetime.fromisoformat(str(pair[0]))
                en = datetime.fromisoformat(str(pair[1]))
            except Exception:  # noqa: BLE001
                continue
            if st.tzinfo is None:
                st = st.replace(tzinfo=MSK)
            if en.tzinfo is None:
                en = en.replace(tzinfo=MSK)
            if en > st:
                intervals.append((st, en))
        if not intervals:
            continue
        earliest = min(st for st, _ in intervals)
        if (earliest - posted).total_seconds() / 60 < min_lead_min:
            continue
        if all(_fits_window(st, en, free_by_day) for st, en in intervals):
            return True

    for item in availability.get("flex") or []:
        if not isinstance(item, dict):
            continue
        flex = item.get("flex") if isinstance(item.get("flex"), dict) else {}
        day_s = item.get("day") or flex.get("date")
        if not day_s:
            continue
        try:
            day = date.fromisoformat(str(day_s))
            dur = int(item.get("duration_min") or flex.get("duration_min") or 0)
            st_t = time.fromisoformat(str(flex.get("start")))
            en_t = time.fromisoformat(str(flex.get("end")))
        except Exception:  # noqa: BLE001
            continue
        if dur <= 0:
            continue
        if flex.get("reason") == "time_window":
            win_s = datetime.combine(day, st_t, MSK)
            win_e = datetime.combine(day, en_t, MSK)
            earliest = max(win_s, posted + timedelta(minutes=min_lead_min))
            latest_start = win_e - timedelta(minutes=dur)
            if earliest > latest_start:
                continue
            for fs, fe in free_by_day.get(day, []):
                a = max(fs, earliest)
                b = min(fe, win_e)
                if b - a >= timedelta(minutes=dur):
                    return True
        else:
            st = datetime.combine(day, st_t, MSK)
            en = datetime.combine(day, en_t, MSK)
            if (st - posted).total_seconds() / 60 < min_lead_min:
                continue
            if _fits_window(st, en, free_by_day):
                return True
    return False


def apply_reservations(
    free_by_day: Mapping[date, list[tuple[datetime, datetime]]],
    reserved: Iterable[tuple[datetime, datetime]],
) -> dict[date, list[tuple[datetime, datetime]]]:
    """Вычитает из свободных окон уже взятые ботом уроки (резервы)."""
    reserved_list = list(reserved or [])
    if not reserved_list:
        return dict(free_by_day)
    cuts_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for start, end in reserved_list:
        cuts_by_day.setdefault(start.astimezone(MSK).date(), []).append((start, end))
    out = dict(free_by_day)
    for day, cuts in cuts_by_day.items():
        out[day] = _subtract_intervals(out.get(day, []), _merge_intervals(cuts))
    return out


def build_availability_payload(
    posted_at: datetime,
    unit_intervals: Iterable[Any],
    flex_items: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Компактное описание времени заявки для проверки доступности получателя.

    Формат совместим с offer_matches_availability():
      {"posted_at": iso, "units": [{"intervals": [[iso, iso], ...]}],
       "flex": [{"day": "YYYY-MM-DD", "duration_min": 60, "flex": {...}}]}

    Элемент unit_intervals может быть как списком интервалов, так и словарём
    с готовыми полями (например, `kind`/`increased_rate`/`parts`) — они
    сохраняются в payload для точной повторной проверки фильтра слота.
    """
    units: list[dict[str, Any]] = []
    for entry in unit_intervals:
        if isinstance(entry, Mapping):
            raw_pairs = entry.get("intervals") or []
            item = {k: v for k, v in entry.items() if k != "intervals"}
            pairs: list[list[str]] = []
            for pair in raw_pairs:
                try:
                    a, b = pair[0], pair[1]
                except Exception:  # noqa: BLE001
                    continue
                if isinstance(a, datetime) and isinstance(b, datetime):
                    pairs.append([a.isoformat(), b.isoformat()])
                elif isinstance(a, str) and isinstance(b, str):
                    pairs.append([a, b])
            if pairs:
                item["intervals"] = pairs
                units.append(item)
            continue
        pairs = []
        for start, end in entry:
            if isinstance(start, datetime) and isinstance(end, datetime):
                pairs.append([start.isoformat(), end.isoformat()])
        if pairs:
            units.append({"intervals": pairs})
    flex: list[dict[str, Any]] = []
    for item in flex_items:
        if isinstance(item, Mapping):
            flex.append(dict(item))
    return {"posted_at": posted_at.isoformat(), "units": units, "flex": flex}


def describe_availability(mode: Optional[str], custom_raw: Optional[str]) -> str:
    """Текст для статуса/логов."""
    if (mode or MODE_SCHEDULE) == MODE_CUSTOM:
        windows = parse_custom_availability(custom_raw)
        return f"🕒 свои промежутки: {format_custom_availability(windows)}"
    return "📅 по свободным часам из расписания Тетрики"
