"""Прогон заявок из ветки «Отмены/замены» через свободные окна Ксении.

Правила подбора:
  * предмет из белого списка (SUBJECTS из offer_parser.py):
    Scratch 1-2 класс, Scratch 3-4 класс, Python, Python Pro,
    Блоксели/Мастер программирования, Roblox Lua, Roblox Lua Pro,
    Web разработка, Unity, 3D-геймдизайн;
  * урок целиком помещается в свободное окно Ксении (свободные слоты минус её уроки);
  * стык в стык с другими уроками разрешён, наложение — нет;
  * от публикации сообщения до начала урока — не меньше 60 минут;
  * если заявка — пакет (основной урок + доп./установочный для той же группы и даты),
    учитываем пакет целиком: он подходит, только если помещаются все его части.

Запуск:
    .\\.venv\\Scripts\\python.exe match_ksenia.py
    .\\.venv\\Scripts\\python.exe match_ksenia.py --list-rejected
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from pathlib import Path

from offer_parser import MSK, STAFF_IDS, SUBJECTS, is_offer_message, parse_message
from schedule_report import merge, parse_ts, subtract

ROOT = Path(__file__).resolve().parent
DEFAULT_DATA = ROOT / "data" / "topic_zameny_2m.json"
DEFAULT_CALENDAR = ROOT / "data" / "calendar_nov_jan.json"
PERIOD_START = datetime(2026, 11, 16, 0, 0, tzinfo=MSK)
PERIOD_END = datetime(2026, 12, 17, 0, 0, tzinfo=MSK)  # не включая
MIN_LEAD_MIN = 60

# Белый список предметов = канонические направления из сообщения Тетрики.
# Порядок совпадает с SUBJECTS в offer_parser.py и меню мультибота.
ALLOWED_SUBJECTS = SUBJECTS
MAIN_ROLES = {"main", "основной"}
CANCELLED_STATES = {"cancelled", "canceled", "deleted"}


def build_free_windows(payload: dict) -> dict[date, list[tuple[datetime, datetime]]]:
    opens_by_day: dict[date, list[tuple[datetime, datetime]]] = defaultdict(list)
    for item in payload.get("free_slot_occurrences") or []:
        if item.get("state") in CANCELLED_STATES:
            continue
        start, end = parse_ts(item["start_time"]), parse_ts(item["end_time"])
        opens_by_day[start.date()].append((start, end))

    lessons_by_day: dict[date, list[tuple[datetime, datetime]]] = defaultdict(list)
    for key in ("lesson_occurrences", "minigroup_occurrences", "overbooking_occurrences"):
        for item in payload.get(key) or []:
            if item.get("state") in CANCELLED_STATES:
                continue
            start, end = parse_ts(item["start_time"]), parse_ts(item["end_time"])
            lessons_by_day[start.date()].append((start, end))

    free_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for day in sorted(set(opens_by_day) | set(lessons_by_day)):
        opens = merge(opens_by_day.get(day, []))
        lessons = merge(lessons_by_day.get(day, []))
        free_by_day[day] = subtract(opens, lessons)
    return free_by_day


def slot_interval(slot) -> tuple[datetime, datetime] | None:
    if slot.date is None or slot.start is None:
        return None
    start = slot.start_dt or datetime.combine(slot.date, slot.start, MSK)
    if slot.end_dt is not None:
        end = slot.end_dt
    elif slot.end is not None:
        end = datetime.combine(slot.date, slot.end, MSK)
    elif slot.duration_min:
        end = start + timedelta(minutes=slot.duration_min)
    else:
        return None
    if end <= start:
        return None
    return start, end


def fmt_slot(slot) -> str:
    iv = slot_interval(slot)
    if iv is None:
        return f"{slot.date} {slot.start}-{slot.end} ({slot.subject})"
    start, end = iv
    role = "" if slot.role in MAIN_ROLES else f" [{slot.role}]"
    mins = int((end - start).total_seconds() // 60)
    return f"{start:%d.%m %H:%M}-{end:%H:%M} ({mins} мин){role}"


def build_units(slots: list) -> list[list]:
    """Группирует слоты одной заявки в пакеты (main + доп./установочный и т.п.).

    Слоты с одинаковым option_id — части одного варианта пакета (например,
    «2 индива по 30 минут» или «3 индива по дням»); разные option_id —
    альтернативные варианты, любой из которых может подойти.
    """
    grouped: dict[tuple, list] = defaultdict(list)
    for slot in slots:
        option_id = getattr(slot, "option_id", None)
        if option_id is not None:
            grouped[("option", option_id)].append(slot)
        else:
            key = ("group", slot.date, slot.group_label or slot.subject)
            grouped[key].append(slot)

    units: list[list] = []
    for group_slots in grouped.values():
        mains = [s for s in group_slots if s.role in MAIN_ROLES]
        extras = [s for s in group_slots if s.role not in MAIN_ROLES]
        if not mains:
            units.extend([s] for s in extras)
        elif len(mains) == 1:
            units.append([mains[0], *extras])
        else:
            # несколько основных уроков: либо один вариант пакета (option_id),
            # либо старые независимые слоты одного дня/группы
            option_ids = {getattr(s, "option_id", None) for s in group_slots}
            if len(option_ids) == 1 and None not in option_ids:
                units.append([*mains, *extras])
                continue
            buckets: dict[int, list] = {id(m): [m] for m in mains}
            for extra in extras:
                def distance(main_slot) -> float:
                    a = slot_interval(main_slot)
                    b = slot_interval(extra)
                    if not a or not b:
                        return 10**9
                    return min(abs((a[0] - b[0]).total_seconds()), abs((a[1] - b[1]).total_seconds()))
                best = min(mains, key=distance)
                buckets[id(best)].append(extra)
            units.extend(buckets.values())
    return units


def fits_window(start: datetime, end: datetime, free_by_day: dict) -> tuple[datetime, datetime] | None:
    # Стык в стык разрешён: начало/конец могут совпадать с границей свободного окна.
    for fs, fe in free_by_day.get(start.date(), []):
        if fs <= start and end <= fe:
            return fs, fe
    return None


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--calendar", default=str(DEFAULT_CALENDAR))
    ap.add_argument("--list-rejected", action="store_true")
    args = ap.parse_args()

    messages = sorted(json.load(open(args.data, encoding="utf-8")), key=lambda m: m["id"])
    calendar = json.load(open(args.calendar, encoding="utf-8-sig"))
    payload = calendar.get("payload", calendar)
    free_by_day = build_free_windows(payload)

    free_days = sorted(d for d in free_by_day if PERIOD_START.date() <= d < PERIOD_END.date())
    print(f"Период заявок: {PERIOD_START:%d.%m.%Y} - {(PERIOD_END - timedelta(days=1)):%d.%m.%Y} (МСК)")
    print(f"Предметы: {', '.join(ALLOWED_SUBJECTS)}")
    print(f"Мин. запас до урока: {MIN_LEAD_MIN} мин; стык в стык разрешён, наложения нет")
    print()
    print("=== СВОБОДНЫЕ ОКНА КСЕНИИ (с учётом её уроков) ===")
    for day in free_days:
        parts = [f"{s:%H:%M}-{e:%H:%M}" for s, e in free_by_day[day]]
        print(f"  {day:%d.%m} ({day:%a}): {', '.join(parts) if parts else '-'}")

    offers = []
    for m in messages:
        posted = datetime.fromisoformat(m["date"]).astimezone(MSK)
        if not (PERIOD_START <= posted < PERIOD_END):
            continue
        if m["sender_id"] not in STAFF_IDS:
            continue
        if not is_offer_message(m["text"], m["sender_id"], m.get("reply_to")):
            continue
        result = parse_message(m["text"], posted, m["id"], m["sender_id"])
        offers.append((m, posted, result))

    total_slots = sum(len(r.slots) for _, _, r in offers)
    allowed_offers = []
    skipped_subjects = Counter()
    for m, posted, r in offers:
        allowed_slots = [s for s in r.slots if s.subject in ALLOWED_SUBJECTS]
        allowed_flex = [f for f in r.flexible if f.get("subject") in ALLOWED_SUBJECTS]
        if allowed_slots or allowed_flex:
            allowed_offers.append((m, posted, r, allowed_slots, allowed_flex))
        for s in r.slots:
            if s.subject not in ALLOWED_SUBJECTS:
                skipped_subjects[s.subject or "без предмета"] += 1
        for f in r.flexible:
            if f.get("subject") not in ALLOWED_SUBJECTS:
                skipped_subjects[f.get("subject") or "без предмета"] += 1

    ok_units = []          # (m, posted, unit, intervals, free_win, lead_min)
    rejected_units = []    # (status, m, posted, unit, info)
    candidate_units = 0
    candidate_slots = 0

    for m, posted, r, allowed_slots, allowed_flex in allowed_offers:
        candidate_slots += len(allowed_slots)
        for unit in build_units(allowed_slots):
            candidate_units += 1
            intervals = [slot_interval(s) for s in unit]
            if any(iv is None for iv in intervals):
                rejected_units.append(("bad_time", m, posted, unit, "нет даты/времени/конца"))
                continue
            earliest = min(st for st, _ in intervals)
            lead_min = (earliest - posted).total_seconds() / 60
            if lead_min < MIN_LEAD_MIN:
                rejected_units.append(("lead<60", m, posted, unit, lead_min))
                continue
            windows = []
            bad = None
            for (st, en) in intervals:
                win = fits_window(st, en, free_by_day)
                if win is None:
                    bad = (st, en)
                    break
                windows.append(win)
            if bad is not None:
                rejected_units.append(("no_window", m, posted, unit, windows))
                continue
            # для пакета берём общее окно (части идут подряд/внутри одного окна)
            win = (min(w[0] for w in windows), max(w[1] for w in windows))
            ok_units.append((m, posted, unit, intervals, win, lead_min))

    # --- гибкие окна ---------------------------------------------------------
    flex_ok = []
    flex_rejected = []
    for m, posted, r, allowed_slots, allowed_flex in allowed_offers:
        for f in allowed_flex:
            dates = f.get("dates") or ([f["date"]] if f.get("date") else [])
            if not dates:
                flex_rejected.append(("no_date", m, f))
                continue
            if f["start"] is None or f["end"] is None or not f.get("duration_min"):
                flex_rejected.append(("incomplete", m, f))
                continue
            st_t = time.fromisoformat(f["start"])
            en_t = time.fromisoformat(f["end"])
            dur = int(f["duration_min"])
            for ds in dates:
                day = date.fromisoformat(ds)
                if f.get("reason") == "time_window":
                    win_s = datetime.combine(day, st_t, MSK)
                    win_e = datetime.combine(day, en_t, MSK)
                    earliest = max(win_s, posted + timedelta(minutes=MIN_LEAD_MIN))
                    latest_start = win_e - timedelta(minutes=dur)
                    if earliest > latest_start:
                        flex_rejected.append(("lead<60", m, f))
                        continue
                    blocks = []
                    for fs, fe in free_by_day.get(day, []):
                        a = max(fs, earliest)
                        b = min(fe, win_e)
                        if b - a >= timedelta(minutes=dur):
                            blocks.append((a, b))
                    if blocks:
                        flex_ok.append((m, posted, f, day, dur, blocks))
                    else:
                        flex_rejected.append(("no_window", m, f))
                else:
                    st = datetime.combine(day, st_t, MSK)
                    en = datetime.combine(day, en_t, MSK)
                    lead_min = (st - posted).total_seconds() / 60
                    if lead_min < MIN_LEAD_MIN:
                        flex_rejected.append(("lead<60", m, f))
                    elif fits_window(st, en, free_by_day) is None:
                        flex_rejected.append(("no_window", m, f))
                    else:
                        flex_ok.append((m, posted, f, day, dur, [(st, en)]))

    # --- сводка --------------------------------------------------------------
    ok_messages = sorted({m["id"] for m, *_ in ok_units})
    ok_slots = sum(len(unit) for _, _, unit, *_ in ok_units)
    by_subject = Counter(unit_primary_subject for _, _, unit, *_ in ok_units
                         for unit_primary_subject in [next((s.subject for s in unit if s.subject), None)])

    def unit_signature(unit):
        return tuple(sorted((s.role, slot_interval(s)) for s in unit))

    unique_lessons: dict[tuple, list] = {}
    for rec in ok_units:
        m, posted, unit, intervals, win, lead_min = rec
        primary = next((s for s in unit if s.role in MAIN_ROLES), unit[0])
        first_start = min(st for st, _ in intervals)
        last_end = max(en for _, en in intervals)
        sig = (primary.date, primary.subject, primary.group_label, unit_signature(unit))
        unique_lessons.setdefault(sig, []).append(rec)

    unique_time_windows: dict[tuple, list] = {}
    for rec in ok_units:
        m, posted, unit, intervals, win, lead_min = rec
        primary = next((s for s in unit if s.role in MAIN_ROLES), unit[0])
        first_start = min(st for st, _ in intervals)
        last_end = max(en for _, en in intervals)
        sig = (first_start, last_end, primary.subject)
        unique_time_windows.setdefault(sig, []).append(rec)

    future_unique = 0
    now = datetime.now(MSK)
    for recs in unique_lessons.values():
        _, _, _, intervals, _, _ = recs[0]
        if max(en for _, en in intervals) > now:
            future_unique += 1

    print()
    print("=== СВОДКА ===")
    print(f"  Всего заявок staff за период: {len(offers)} (слотов в них: {total_slots})")
    print(f"  Заявок с нашими предметами: {len(allowed_offers)}")
    print(f"  Кандидатов-слотов: {candidate_slots}; пакетов (заявка+дата+группа): {candidate_units}")
    print(f"  Исключено по предмету (слоты/окна): {dict(skipped_subjects.most_common())}")
    print()
    print(f"  ПОДХОДИТ по окнам и правилу 60 минут:")
    print(f"    слотов (с учётом повторов и частей пакетов): {ok_slots}")
    print(f"    пакетов/замен (сообщение+дата+группа): {len(ok_units)}")
    print(f"    сообщений с хотя бы одной подходящей заменой: {len(ok_messages)}")
    print(f"    уникальных уроков (без повторов заявок): {len(unique_lessons)}")
    print(f"    уникальных времён (дата+время+предмет): {len(unique_time_windows)}")
    print(f"    из уникальных уроков ещё впереди (после {now:%d.%m %H:%M}): {future_unique}")
    print(f"    по предметам (пакеты): {dict(by_subject)}")
    print()
    print("  ГИБКИЕ ОКНА (новые группы / выбор времени):")
    print(f"    подходит: {len(flex_ok)}, не подходит: {len(flex_rejected)}")
    for m, posted, f, day, dur, blocks in flex_ok:
        ranges = ", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in blocks)
        starts = ", ".join(
            f"{a:%H:%M}" + (f"..{(b - timedelta(minutes=dur)):%H:%M}" if b - a > timedelta(minutes=dur) else "")
            for a, b in blocks
        )
        print(f"    ✓ {day:%d.%m} {f.get('subject')} {dur} мин ({f.get('kind')}), сообщение {m['id']} ({posted:%d.%m %H:%M}): "
              f"окно заявки {f['start'][:5]}-{f['end'][:5]}, можно старт {starts}; пересечение со свободным окном {ranges}")

    print()
    print("=== ПОДХОДЯЩИЕ УРОКИ (уникальные, по датам) ===")
    rows = []
    for recs in unique_lessons.values():
        recs_sorted = sorted(recs, key=lambda x: x[1])
        m0, posted0, unit0, intervals0, win0, lead0 = recs_sorted[0]
        primary = next((s for s in unit0 if s.role in MAIN_ROLES), unit0[0])
        total_dur = sum(int((en - st).total_seconds() // 60) for st, en in intervals0)
        ids = sorted({x[0]["id"] for x in recs})
        first_start = min(st for st, _ in intervals0)
        last_end = max(en for _, en in intervals0)
        rows.append((first_start, last_end, primary.subject, primary.group_label,
                     primary.kind, total_dur, ids, posted0, lead0, win0, unit0))
    rows.sort(key=lambda x: (x[0], x[2] or ""))
    for i, (first_start, last_end, subject, group_label, kind, total_dur, ids, posted0, lead0, win0, unit0) in enumerate(rows, 1):
        ordered = sorted(unit0, key=lambda s: (slot_interval(s) or (datetime.max.replace(tzinfo=MSK),))[0])
        parts = " + ".join(fmt_slot(s) for s in ordered)
        ids_s = ",".join(str(x) for x in ids)
        print(f"  {i:2d}. {parts} | {group_label} | {kind} | заявка {ids_s} | запас {lead0:.0f} мин | окно {win0[0]:%H:%M}-{win0[1]:%H:%M}")

    print()
    print("=== ОТКАЗЫ (среди наших предметов) ===")
    print("  по причинам (пакеты):", Counter(st for st, *_ in rejected_units))
    print("  гибкие окна:", Counter(st for st, *_ in flex_rejected))

    if args.list_rejected:
        print()
        print("--- lead<60 ---")
        for st, m, posted, unit, info in rejected_units:
            if st == "lead<60":
                print(f"  {m['id']} ({posted:%d.%m %H:%M}) запас {info:.0f} мин: " + " + ".join(fmt_slot(s) for s in unit))
        print("--- no_window (наши предметы) ---")
        for st, m, posted, unit, info in rejected_units:
            if st == "no_window":
                print(f"  {m['id']} ({posted:%d.%m %H:%M}): " + " + ".join(fmt_slot(s) for s in unit))
        print("--- гибкие отказы ---")
        for st, m, f in flex_rejected:
            print(f"  {st} {m['id']}: {f.get('dates')} {f.get('start')}-{f.get('end')} {f.get('duration_min')} {f.get('subject')}")


if __name__ == "__main__":
    main()
