from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://tetrika-school.ru"
TZ = timezone(timedelta(hours=3))
COOKIE_FILE = Path(__file__).with_name("tetrika_cookie.txt")


def load_cookie() -> str:
    raw = COOKIE_FILE.read_text(encoding="utf-8-sig").strip()
    return " ".join(raw.splitlines()).strip()


def fetch_calendar(cookie: str, start: datetime, end: datetime) -> dict:
    qs = urllib.parse.urlencode(
        {
            "start_time": int(start.timestamp()),
            "end_time": int(end.timestamp()),
        }
    )
    req = urllib.request.Request(
        f"{BASE}/api/calendar?{qs}",
        headers={
            "Cookie": cookie,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_ts(value: float) -> datetime:
    return datetime.fromtimestamp(value, TZ)


def merge(intervals: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    if not intervals:
        return []
    intervals = sorted(intervals)
    out = [list(intervals[0])]
    for start, end in intervals[1:]:
        if start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return [(s, e) for s, e in out]


def subtract(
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


def minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


def fmt_ranges(items: list[tuple[datetime, datetime]]) -> str:
    if not items:
        return "—"
    parts = []
    for start, end in items:
        parts.append(f"{start:%H:%M}–{end:%H:%M} ({minutes(end - start)} мин)")
    return ", ".join(parts)


def main() -> None:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 21
    now = datetime.now(TZ)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=days)

    data = fetch_calendar(load_cookie(), start, end)
    payload = data["payload"]

    open_slots: dict = {}
    for item in payload.get("free_slot_occurrences") or []:
        open_slots[item["event_id"]] = (
            parse_ts(item["start_time"]),
            parse_ts(item["end_time"]),
        )

    lessons: dict = {}
    for key in ("lesson_occurrences", "minigroup_occurrences", "overbooking_occurrences"):
        for item in payload.get(key) or []:
            if item.get("state") in {"cancelled", "canceled", "deleted"}:
                continue
            lessons[item["id"]] = (
                parse_ts(item["start_time"]),
                parse_ts(item["end_time"]),
                item.get("type"),
                item.get("human_subject") or item.get("minigroup_name"),
                item.get("state"),
            )

    event_data = payload.get("event_data") or {}

    by_day_open: dict = {}
    for start_dt, end_dt in open_slots.values():
        by_day_open.setdefault(start_dt.date(), []).append((start_dt, end_dt))

    by_day_lessons: dict = {}
    for start_dt, end_dt, kind, subject, state in lessons.values():
        by_day_lessons.setdefault(start_dt.date(), []).append((start_dt, end_dt, kind, subject, state))

    print(f"Аккаунт: см. /api/me | период: {start:%d.%m.%Y} – {end:%d.%m.%Y} (UTC+3)")
    print(f"Открытых окон (слотов): {len(open_slots)} | занятий: {len(lessons)} | событий в календаре: {len(event_data)}")
    print()

    total_open = 0
    total_lessons = 0
    total_free = 0

    day = start.date()
    while day <= end.date():
        day_start = datetime.combine(day, datetime.min.time(), TZ)
        day_end = day_start + timedelta(days=1)
        opens = merge(
            [(max(s, day_start), min(e, day_end)) for s, e in by_day_open.get(day, []) if s < day_end and e > day_start]
        )
        less = merge(
            [(max(s, day_start), min(e, day_end)) for s, e, *_ in by_day_lessons.get(day, []) if s < day_end and e > day_start]
        )
        if opens or less:
            free = subtract(opens, less)
            open_min = sum(minutes(e - s) for s, e in opens)
            lesson_min = sum(minutes(e - s) for s, e in less)
            free_min = sum(minutes(e - s) for s, e in free)
            total_open += open_min
            total_lessons += lesson_min
            total_free += free_min

            print(f"{day:%d.%m.%Y (%a)}")
            print(f"  открыто: {fmt_ranges(opens)}")
            print(f"  уроки:   {fmt_ranges(less)}")
            print(f"  свободно: {fmt_ranges(free)}  → {free_min // 60} ч {free_min % 60} мин")
        day += timedelta(days=1)

    print()
    print("=== ИТОГО ===")
    print(f"Открыто (готов работать):   {total_open // 60} ч {total_open % 60} мин")
    print(f"Занято уроками:             {total_lessons // 60} ч {total_lessons % 60} мин")
    print(f"Свободные промежутки:       {total_free // 60} ч {total_free % 60} мин")


if __name__ == "__main__":
    main()
