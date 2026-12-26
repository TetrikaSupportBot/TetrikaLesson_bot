r"""Бот-наблюдатель за веткой «Отмены/замены» Тетрики (Telethon, MTProto).

Два режима работы:
  * DRY-RUN (ZAMENY_AUTO_REPLY=0, по умолчанию): только разбор, подбор по окнам
    Ксении и отчёты в REPORT_CHAT_ID; в группу ничего не отправляется.
  * РАБОЧИЙ РЕЖИМ (ZAMENY_AUTO_REPLY=1): на каждую подходящую заявку отвечает
    в группе «Могу взять: ...» (ответ в тему замен), бронирует интервал урока
    у себя в SQLite, чтобы не взять два пересекающихся урока, и присылает отчёт
    в REPORT_CHAT_ID. Дополнительно раз в час шлёт heartbeat: связь с Telegram,
    свежесть расписания/куки Тетрики, сколько заявок обработано и сколько
    ответов отправлено.

Запуск:
    .\.venv\Scripts\python.exe zameny_bot.py --listen
    .\.venv\Scripts\python.exe zameny_bot.py --test-report
    .\.venv\Scripts\python.exe zameny_bot.py --benchmark
    .\.venv\Scripts\python.exe zameny_bot.py --replay-file data\topic_zameny_2m.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl import functions, types

from availability import (
    MODE_CUSTOM,
    MODE_SCHEDULE,
    CustomAvailabilityError,
    CustomFreeDays,
    build_availability_payload,
    format_custom_availability,
    offer_matches_availability,
    parse_custom_availability,
    parse_custom_text,
)
from delivery_rules import (
    always_notify_user_ids,
    in_quiet_hours,
    quiet_hours_text,
)
from match_ksenia import (
    ALLOWED_SUBJECTS,
    MAIN_ROLES,
    MIN_LEAD_MIN,
    build_free_windows,
    build_units,
    fits_window,
    fmt_slot,
    slot_interval,
)
from offer_parser import (
    LEGACY_SUBJECT_ALIASES,
    MSK,
    STAFF_IDS,
    is_offer_message,
    parse_message,
)
from offer_kinds import (
    FILTER_KINDS,
    decision_offer_kind_info,
    format_kind_filter,
    normalize_offer_kinds,
    offer_kind_exclusion_reason,
)
from offer_slots import (
    SlotSpec,
    UserSlot,
    build_slot_specs,
    slot_accepts_offer,
    slot_source_title,
)
from schedule_report import fetch_calendar, load_cookie, merge, subtract

ROOT = Path(__file__).resolve().parent
DEFAULT_SNAPSHOT = ROOT / "data" / "calendar_nov_jan.json"
CACHE_FILE = ROOT / "data" / "calendar_cache.json"
BOT_DB_PATH = ROOT / "data" / "zameny_bot.sqlite3"
SUBJECTS_TXT = ", ".join(ALLOWED_SUBJECTS)

log = logging.getLogger("zameny-bot")


def normalize_subject_set(values: Iterable[Any]) -> set[str]:
    """Приводит названия предметов (включая старые алиасы) к каноническим."""
    out: set[str] = set()
    for raw in values:
        name = str(raw).strip()
        if not name:
            continue
        if name in ALLOWED_SUBJECTS:
            out.add(name)
            continue
        folded = name.casefold()
        canonical_match = next(
            (s for s in ALLOWED_SUBJECTS if s.casefold() == folded), None
        )
        if canonical_match is not None:
            out.add(canonical_match)
            continue
        for alias, targets in LEGACY_SUBJECT_ALIASES.items():
            if alias.casefold() == folded:
                out.update(targets)
                break
    return out


def format_subject_filter(subjects: Iterable[str]) -> str:
    allowed = set(subjects)
    ordered = [s for s in ALLOWED_SUBJECTS if s in allowed]
    return ", ".join(ordered) if ordered else "все предметы выключены"


def parse_subjects_env(raw: str) -> set[str]:
    """Разбирает ZAMENY_SUBJECTS: канонические имена/старые алиасы через , ; или перенос."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("пустой список предметов")
    if text.casefold() in {"none", "нет", "off", "выкл", "выкл.", "-"}:
        return set()
    parts = [p.strip() for p in re.split(r"[,;\n]+", text) if p.strip()]
    if not parts:
        raise ValueError("пустой список предметов")
    unknown: list[str] = []
    out: set[str] = set()
    for part in parts:
        normalized = normalize_subject_set([part])
        if normalized:
            out.update(normalized)
        else:
            unknown.append(part)
    if unknown:
        raise ValueError("неизвестные предметы: " + ", ".join(unknown))
    return out


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def parse_report_targets(raw: str) -> list[int | str]:
    """Разбирает REPORT_CHAT_ID: один или несколько адресов через запятую (me, id, @username)."""
    targets: list[int | str] = []
    for part in (raw or "me").split(","):
        item = part.strip()
        if not item:
            continue
        if item.lower() in {"me", "self", "saved"}:
            targets.append("me")
        elif re.fullmatch(r"-?\d+", item):
            targets.append(int(item))
        else:
            targets.append(item if item.startswith("@") else "@" + item)
    return targets or ["me"]


def parse_report_target(raw: str) -> int | str:
    return parse_report_targets(raw)[0]


def make_message_link(chat_id: int, topic_id: int, message_id: int) -> str:
    internal = str(abs(chat_id))
    if internal.startswith("100") and len(internal) > 10:
        internal = internal[3:]
    return f"https://t.me/c/{internal}/{topic_id}/{message_id}"


def fmt_dt_short(dt: datetime) -> str:
    return f"{dt:%d.%m %H:%M}"


def fmt_free_windows(windows: list[tuple[datetime, datetime]]) -> str:
    if not windows:
        return "свободных окон нет"
    return ", ".join(f"{s:%H:%M}-{e:%H:%M}" for s, e in windows)


def fmt_intervals(intervals: list[tuple[datetime, datetime]]) -> str:
    return " + ".join(f"{s:%d.%m %H:%M}-{e:%H:%M}" for s, e in sorted(intervals))


# ---------------------------------------------------------------------------
# Работа с расписанием
# ---------------------------------------------------------------------------

class ScheduleCache:
    """Кэш свободных окон Ксении в памяти (обновляется в фоне, не в обработчике)."""

    def __init__(self, snapshot_path: Path = DEFAULT_SNAPSHOT, cache_path: Path = CACHE_FILE) -> None:
        self.free_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
        self.updated_at: Optional[datetime] = None
        self.refresh_error: Optional[str] = None
        self._lock = threading.Lock()
        for path in (cache_path, snapshot_path):
            if path.exists():
                try:
                    self._load_payload_file(path)
                    break
                except Exception:  # noqa: BLE001
                    log.exception("Не удалось загрузить снимок расписания %s", path)

    def _load_payload_file(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        payload = data.get("payload", data)
        self._apply_payload(payload)
        log.info("Расписание загружено из %s: дней с окнами/уроками %s", path, len(self.free_by_day))

    def _apply_payload(self, payload: dict) -> None:
        fresh = build_free_windows(payload)
        with self._lock:
            merged = dict(self.free_by_day)
            merged.update(fresh)
            self.free_by_day = merged
            self.updated_at = datetime.now(MSK)
            self.refresh_error = None

    def get(self, day: date) -> list[tuple[datetime, datetime]]:
        with self._lock:
            return list(self.free_by_day.get(day, []))

    def snapshot(self) -> dict[date, list[tuple[datetime, datetime]]]:
        with self._lock:
            return dict(self.free_by_day)

    def health(self) -> dict:
        with self._lock:
            return {
                "updated_at": self.updated_at,
                "refresh_error": self.refresh_error,
                "days": len(self.free_by_day),
            }

    async def refresh_once(self) -> float:
        """Забирает свежее расписание с Тетрики. Возвращает время запроса в мс."""
        t0 = time.perf_counter()
        now = datetime.now(MSK)
        start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        end = start + timedelta(days=90)
        payload = await asyncio.to_thread(fetch_calendar, load_cookie(), start, end)
        if payload.get("statusCode") not in (None, 200) or payload.get("error"):
            raise RuntimeError(f"Тетрика вернула ошибку: status={payload.get('statusCode')} error={payload.get('error')}")
        p = payload.get("payload") or payload
        self._apply_payload(p)
        # сохраняем свежий снимок для быстрого рестарта
        try:
            await asyncio.to_thread(
                CACHE_FILE.write_text,
                json.dumps(payload, ensure_ascii=False),
                "utf-8",
            )
        except Exception:  # noqa: BLE001
            log.exception("Не удалось сохранить кэш расписания")
        return (time.perf_counter() - t0) * 1000

    async def refresh_loop(self, notify, interval_sec: int) -> None:
        last_error_notice = 0.0
        while True:
            try:
                ms = await self.refresh_once()
                log.info("Расписание обновлено за %.0f мс (дней: %s)", ms, len(self.free_by_day))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.refresh_error = str(exc)
                log.warning("Не удалось обновить расписание: %s", exc)
                now = time.monotonic()
                if now - last_error_notice > 3600:
                    last_error_notice = now
                    await notify(f"⚠️ Не удалось обновить расписание Тетрики: {exc}\nИспользую последний кэш (от {self.updated_at:%d.%m %H:%M}).")
            await asyncio.sleep(max(30, interval_sec))


# ---------------------------------------------------------------------------
# Оценка заявки
# ---------------------------------------------------------------------------

@dataclass
class UnitResult:
    status: str  # ok | lead | no_window | bad_time
    slots: list = field(default_factory=list)
    intervals: list[tuple[datetime, datetime]] = field(default_factory=list)
    lead_min: Optional[float] = None
    window: Optional[tuple[datetime, datetime]] = None
    day_windows: list[tuple[datetime, datetime]] = field(default_factory=list)
    detail: str = ""


@dataclass
class FlexResult:
    status: str  # ok | no_window | lead | incomplete | no_date
    flex: dict
    day: Optional[date] = None
    duration_min: Optional[int] = None
    blocks: list[tuple[datetime, datetime]] = field(default_factory=list)
    detail: str = ""


@dataclass
class SlotEvaluation:
    """Результат проверки заявки под один слот пользователя."""

    slot_id: Optional[int] = None
    title: str = ""
    source: str = MODE_SCHEDULE
    allowed_kinds: tuple[str, ...] = ()
    increased_only: bool = False
    units: list[UnitResult] = field(default_factory=list)
    flex: list[FlexResult] = field(default_factory=list)
    excluded_kinds: Counter = field(default_factory=Counter)

    @property
    def ok_units(self) -> list[UnitResult]:
        return [u for u in self.units if u.status == "ok"]

    @property
    def ok_flex(self) -> list[FlexResult]:
        return [f for f in self.flex if f.status == "ok"]

    @property
    def is_ok(self) -> bool:
        return bool(self.ok_units or self.ok_flex)

    @property
    def filter_text(self) -> str:
        return format_kind_filter(self.allowed_kinds, self.increased_only)

    @property
    def source_text(self) -> str:
        return slot_source_title(self.source)


@dataclass
class OfferDecision:
    message_id: int
    posted_at: datetime
    status: str  # ok | rejected | excluded | unparsed | ignored
    parsed_slots: int = 0
    allowed_slots: int = 0
    allowed_flex: int = 0
    units: list[UnitResult] = field(default_factory=list)
    flex: list[FlexResult] = field(default_factory=list)
    subjects: Counter = field(default_factory=Counter)
    excluded_subjects: Counter = field(default_factory=Counter)
    excluded_kinds: Counter = field(default_factory=Counter)
    slot_results: list[SlotEvaluation] = field(default_factory=list)
    no_slots: bool = False
    allowed_subjects: tuple[str, ...] = ()
    allowed_kinds: tuple[str, ...] = ()
    increased_only: bool = False
    incomplete: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    draft_reply: Optional[str] = None
    parse_ms: float = 0.0
    match_ms: float = 0.0
    render_ms: float = 0.0
    internal_ms: float = 0.0
    delivery_lag_ms: Optional[float] = None
    queue_ms: Optional[float] = None
    report_send_ms: Optional[float] = None
    report_text: str = ""
    auto_reply: bool = False
    reply_attempted: bool = False
    reply_text: Optional[str] = None
    reply_sent: bool = False
    reply_message_id: Optional[int] = None
    reply_error: Optional[str] = None
    reply_ms: Optional[float] = None
    is_indiv: bool = False

    @property
    def ok_units(self) -> list[UnitResult]:
        return [u for u in self.units if u.status == "ok"]

    @property
    def ok_flex(self) -> list[FlexResult]:
        return [f for f in self.flex if f.status == "ok"]


def evaluate_slot_unit(
    unit: list,
    posted_at: datetime,
    free_by_day: dict,
    *,
    check_time: bool = True,
) -> UnitResult:
    intervals = [slot_interval(s) for s in unit]
    if any(iv is None for iv in intervals):
        return UnitResult("bad_time", slots=unit, detail="не определены дата/время/длительность")
    ivs = [iv for iv in intervals if iv is not None]
    earliest = min(st for st, _ in ivs)
    lead_min = (earliest - posted_at).total_seconds() / 60
    if not check_time:
        # Расписание недоступно: время не блокирует (фильтр типов уже применён).
        return UnitResult("ok", slots=unit, intervals=ivs, lead_min=lead_min, window=None)
    if lead_min < MIN_LEAD_MIN:
        return UnitResult("lead", slots=unit, intervals=ivs, lead_min=lead_min)
    windows = []
    for st, en in ivs:
        win = fits_window(st, en, free_by_day)
        if win is None:
            day = st.date()
            wins = free_by_day.get(day, [])
            return UnitResult("no_window", slots=unit, intervals=ivs, lead_min=lead_min,
                              day_windows=wins, detail=f"не помещается в окна на {day:%d.%m}")
        windows.append(win)
    win = (min(w[0] for w in windows), max(w[1] for w in windows))
    return UnitResult("ok", slots=unit, intervals=ivs, lead_min=lead_min, window=win)


def evaluate_flex(
    flex: dict,
    posted_at: datetime,
    free_by_day: dict,
    *,
    check_time: bool = True,
) -> list[FlexResult]:
    dates = flex.get("dates") or ([flex["date"]] if flex.get("date") else [])
    if not dates:
        return [FlexResult("no_date", flex)]
    if flex.get("start") is None or flex.get("end") is None or not flex.get("duration_min"):
        return [FlexResult("incomplete", flex)]
    st_t = dt_time.fromisoformat(flex["start"])
    en_t = dt_time.fromisoformat(flex["end"])
    finish_t: Optional[time] = None
    if flex.get("finish_before"):
        try:
            finish_t = dt_time.fromisoformat(str(flex["finish_before"]))
        except ValueError:
            finish_t = None
    dur = int(flex["duration_min"])
    out: list[FlexResult] = []
    for ds in dates:
        day = date.fromisoformat(ds)
        if not check_time:
            win_s = datetime.combine(day, st_t, MSK)
            win_e = datetime.combine(day, en_t, MSK)
            if flex.get("reason") == "time_window" and win_e > win_s:
                blocks = [(win_s, win_e)]
            else:
                if win_e <= win_s:
                    win_e = win_s + timedelta(minutes=dur)
                blocks = [(win_s, win_e)]
            out.append(FlexResult("ok", flex, day=day, duration_min=dur, blocks=blocks))
            continue
        if flex.get("reason") == "time_window":
            win_s = datetime.combine(day, st_t, MSK)
            win_e = datetime.combine(day, en_t, MSK)
            if finish_t is not None:
                deadline_dt = datetime.combine(day, finish_t, MSK)
                if deadline_dt < win_e:
                    win_e = deadline_dt
            earliest = max(win_s, posted_at + timedelta(minutes=MIN_LEAD_MIN))
            latest_start = win_e - timedelta(minutes=dur)
            if earliest > latest_start:
                out.append(FlexResult("lead", flex, day=day, duration_min=dur))
                continue
            blocks = []
            for fs, fe in free_by_day.get(day, []):
                a = max(fs, earliest)
                b = min(fe, win_e)
                if b - a >= timedelta(minutes=dur):
                    blocks.append((a, b))
            if blocks:
                out.append(FlexResult("ok", flex, day=day, duration_min=dur, blocks=blocks))
            else:
                out.append(FlexResult("no_window", flex, day=day, duration_min=dur))
        else:
            st = datetime.combine(day, st_t, MSK)
            en = datetime.combine(day, en_t, MSK)
            if finish_t is not None:
                deadline_dt = datetime.combine(day, finish_t, MSK)
                if deadline_dt < en:
                    out.append(FlexResult("no_window", flex, day=day, duration_min=dur))
                    continue
            lead_min = (st - posted_at).total_seconds() / 60
            if lead_min < MIN_LEAD_MIN:
                out.append(FlexResult("lead", flex, day=day, duration_min=dur))
            elif fits_window(st, en, free_by_day) is None:
                out.append(FlexResult("no_window", flex, day=day, duration_min=dur))
            else:
                out.append(FlexResult("ok", flex, day=day, duration_min=dur,
                                      blocks=[(st, en)]))
    return out


def apply_reservations(
    free_by_day: dict[date, list[tuple[datetime, datetime]]],
    reserved: list[tuple[datetime, datetime]],
) -> dict[date, list[tuple[datetime, datetime]]]:
    """Вычитает из свободных окон Ксении уже взятые ботом уроки (резервы)."""
    if not reserved:
        return free_by_day
    cuts_by_day: dict[date, list[tuple[datetime, datetime]]] = {}
    for start, end in reserved:
        cuts_by_day.setdefault(start.astimezone(MSK).date(), []).append((start, end))
    out = dict(free_by_day)
    for day, cuts in cuts_by_day.items():
        out[day] = subtract(out.get(day, []), merge(cuts))
    return out


@dataclass
class ReplyCandidate:
    intervals: list[tuple[datetime, datetime]]
    subject: Optional[str]
    group_label: Optional[str]
    start: datetime
    details: str


def _unit_reply_details(unit: UnitResult) -> tuple[str, datetime, Optional[str], Optional[str]]:
    ordered = sorted(
        unit.slots,
        key=lambda s: (slot_interval(s) or (datetime.max.replace(tzinfo=MSK),))[0],
    )
    primary = next((s for s in ordered if s.role in MAIN_ROLES), ordered[0])
    ivs = [iv for s in ordered if (iv := slot_interval(s)) is not None]
    days = {st.date() for st, _ in ivs}
    if len(days) == 1:
        day_txt = f"{ivs[0][0]:%d.%m} "
        times = " + ".join(f"{st:%H:%M}–{en:%H:%M}" for st, en in ivs)
    else:
        day_txt = ""
        times = " + ".join(f"{st:%d.%m %H:%M}–{en:%H:%M}" for st, en in ivs)
    details = f"{day_txt}{times}"
    label = primary.group_label or primary.subject
    if label:
        details += f", {label}"
    start = min(st for st, _ in ivs)
    return details, start, primary.subject, primary.group_label


def pick_reply_candidate(d: OfferDecision) -> Optional[ReplyCandidate]:
    """Выбирает один лучший вариант для ответа в группе (самый ранний по времени)."""
    candidates: list[ReplyCandidate] = []
    for u in d.ok_units:
        if not u.intervals:
            continue
        details, start, subject, label = _unit_reply_details(u)
        candidates.append(ReplyCandidate(list(u.intervals), subject, label, start, details))
    for f in d.ok_flex:
        if not f.blocks or not f.duration_min or f.day is None:
            continue
        a, _b = sorted(f.blocks)[0]
        st = a
        en = a + timedelta(minutes=f.duration_min)
        fl = f.flex
        label = fl.get("group_label") or fl.get("subject")
        details = f"{f.day:%d.%m} {st:%H:%M}–{en:%H:%M}"
        if label:
            details += f", {label}"
        candidates.append(ReplyCandidate([(st, en)], fl.get("subject"), label, st, details))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c.start, c.subject or ""))
    return candidates[0]


def _pick_excluded_reason(reasons: list[str]) -> str:
    if not reasons:
        return "нет подходящего слота"
    for reason in reasons:
        if "повыш" in reason:
            return reason
    return reasons[0]


def evaluate_message(
    *,
    text: str,
    posted_at: datetime,
    message_id: int,
    sender_id: Optional[int],
    reply_to: Optional[int],
    free_by_day: Optional[dict] = None,
    reply_text: str = "Могу взять",
    this_chat_id: int = 0,
    topic_id: int = 0,
    check_offer: bool = True,
    allowed_subjects: Optional[Iterable[str]] = None,
    allowed_kinds: Optional[Iterable[str]] = None,
    increased_only: bool = False,
    slots: Optional[Iterable[SlotSpec]] = None,
) -> OfferDecision:
    """Разбирает сообщение и принимает решение. Ничего никуда не отправляет.

    allowed_subjects — выбранные педагогом предметы (если не задано — все 10
    канонических). Заявки по остальным предметам получают статус excluded и
    не обрабатываются по времени.

    slots — независимые слоты пользователя (источник окон + фильтр типов и
    повышенной выплаты). Если переданы, проверка идёт по каждому слоту, и
    заявка считается подходящей, если проходит хотя бы один слот. `slots=None`
    сохраняет старое поведение: один слот из free_by_day + allowed_kinds /
    increased_only. Пустой список слотов — заявки не подходят.
    """
    d = OfferDecision(message_id=message_id, posted_at=posted_at, status="ignored")

    if check_offer and not is_offer_message(
        text, sender_id, reply_to, topic_id=(topic_id or None)
    ):
        return d

    if allowed_subjects is None:
        allowed = set(ALLOWED_SUBJECTS)
    else:
        allowed = normalize_subject_set(allowed_subjects)
    allowed &= set(ALLOWED_SUBJECTS)
    d.allowed_subjects = tuple(s for s in ALLOWED_SUBJECTS if s in allowed)

    if slots is None:
        selected_kinds = (
            list(FILTER_KINDS)
            if allowed_kinds is None
            else normalize_offer_kinds(allowed_kinds)
        )
        specs: list[SlotSpec] = [
            SlotSpec(
                slot_id=None,
                title="",
                source=MODE_SCHEDULE,
                free_by_day=free_by_day,
                allowed_kinds=tuple(selected_kinds),
                increased_only=bool(increased_only),
            )
        ]
        d.allowed_kinds = tuple(selected_kinds)
        d.increased_only = bool(increased_only)
    else:
        specs = list(slots)
        union_kinds: set[str] = set()
        for spec in specs:
            union_kinds.update(normalize_offer_kinds(spec.allowed_kinds))
        d.allowed_kinds = tuple(k for k in FILTER_KINDS if k in union_kinds)
        d.increased_only = bool(specs) and all(bool(s.increased_only) for s in specs)

    t0 = time.perf_counter()
    res = parse_message(text, posted_at, message_id=message_id, sender_id=sender_id)
    d.is_indiv = bool(getattr(res, "is_indiv", False))
    t1 = time.perf_counter()
    d.parse_ms = (t1 - t0) * 1000
    d.parsed_slots = len(res.slots)
    d.incomplete = list(res.incomplete)
    d.warnings = list(res.warnings)
    for s in res.slots:
        d.subjects[s.subject or "без предмета"] += 1
    for f in res.flexible:
        d.subjects[f.get("subject") or "без предмета"] += 1

    subject_slots = []
    for s in res.slots:
        if s.subject not in allowed:
            d.excluded_subjects[s.subject or "без предмета"] += 1
            continue
        subject_slots.append(s)
    subject_flex = []
    for f in res.flexible:
        if f.get("subject") not in allowed:
            d.excluded_subjects[f.get("subject") or "без предмета"] += 1
            continue
        subject_flex.append(f)

    spec_kinds: list[tuple[str, ...]] = [
        tuple(normalize_offer_kinds(spec.allowed_kinds)) for spec in specs
    ]
    spec_increased: list[bool] = [bool(spec.increased_only) for spec in specs]
    per_slot_slots: list[list] = [[] for _ in specs]
    per_slot_flex: list[list] = [[] for _ in specs]
    per_slot_excluded: list[Counter] = [Counter() for _ in specs]
    allowed_slots_by_subject: list = []
    allowed_flex_by_subject: list = []

    if specs:
        for s in subject_slots:
            reasons: list[str] = []
            accepted = False
            for idx, spec in enumerate(specs):
                reason = offer_kind_exclusion_reason(
                    s.kind, s.increased_rate, spec_kinds[idx], spec_increased[idx]
                )
                if reason is None:
                    accepted = True
                    per_slot_slots[idx].append(s)
                else:
                    reasons.append(reason)
                    per_slot_excluded[idx][reason] += 1
            if accepted:
                allowed_slots_by_subject.append(s)
            else:
                d.excluded_kinds[_pick_excluded_reason(reasons)] += 1
        for f in subject_flex:
            reasons = []
            accepted = False
            for idx, spec in enumerate(specs):
                reason = offer_kind_exclusion_reason(
                    f.get("kind"), bool(f.get("increased_rate")),
                    spec_kinds[idx], spec_increased[idx],
                )
                if reason is None:
                    accepted = True
                    per_slot_flex[idx].append(f)
                else:
                    reasons.append(reason)
                    per_slot_excluded[idx][reason] += 1
            if accepted:
                allowed_flex_by_subject.append(f)
            else:
                d.excluded_kinds[_pick_excluded_reason(reasons)] += 1

    d.allowed_slots = len(allowed_slots_by_subject)
    d.allowed_flex = len(allowed_flex_by_subject)

    for idx, spec in enumerate(specs):
        se = SlotEvaluation(
            slot_id=spec.slot_id,
            title=spec.title,
            source=spec.source,
            allowed_kinds=spec_kinds[idx],
            increased_only=spec_increased[idx],
            excluded_kinds=per_slot_excluded[idx],
        )
        check_time = spec.free_by_day is not None
        for unit in build_units(per_slot_slots[idx]):
            se.units.append(
                evaluate_slot_unit(unit, posted_at, spec.free_by_day, check_time=check_time)
            )
        for f in per_slot_flex[idx]:
            se.flex.extend(
                evaluate_flex(f, posted_at, spec.free_by_day, check_time=check_time)
            )
        d.slot_results.append(se)
        d.units.extend(se.units)
        d.flex.extend(se.flex)
    t2 = time.perf_counter()
    d.match_ms = (t2 - t1) * 1000

    if d.ok_units or d.ok_flex:
        d.status = "ok"
        d.draft_reply = reply_text
    elif not specs and (subject_slots or subject_flex or d.incomplete):
        d.no_slots = True
        d.status = "excluded"
    elif allowed_slots_by_subject or allowed_flex_by_subject or d.incomplete:
        if (
            not res.slots
            and not res.flexible
            and not (d.excluded_subjects or d.excluded_kinds)
        ):
            d.status = "unparsed"
        elif not allowed_slots_by_subject and not allowed_flex_by_subject:
            d.status = "excluded"
        else:
            d.status = "rejected"
    elif d.excluded_subjects or d.excluded_kinds:
        d.status = "excluded"
    else:
        d.status = "unparsed"

    t3 = time.perf_counter()
    d.report_text = render_report(d, text, this_chat_id=this_chat_id, topic_id=topic_id)
    t4 = time.perf_counter()
    d.render_ms = (t4 - t3) * 1000
    d.internal_ms = (t4 - t0) * 1000
    return d


def _describe_unit_reject(u: UnitResult) -> str:
    slot_txt = " + ".join(fmt_slot(s) for s in sorted(
        u.slots, key=lambda s: (slot_interval(s) or (datetime.max.replace(tzinfo=MSK),))[0]
    ))
    if u.status == "lead":
        return f"{slot_txt}: до начала {u.lead_min:.0f} мин < {MIN_LEAD_MIN} мин"
    if u.status == "no_window":
        wins = fmt_free_windows(u.day_windows)
        return f"{slot_txt}: не помещается в свободные окна ({u.detail}; свободно: {wins})"
    return f"{slot_txt}: {u.detail or 'не удалось определить время'}"


def _describe_flex_reject(f: FlexResult) -> str:
    fl = f.flex
    dur = f.duration_min or fl.get("duration_min")
    base = f"{fl.get('subject') or '?'} {dur or '?'} мин"
    if f.day:
        base += f", {f.day:%d.%m}"
    if f.status == "no_window":
        return f"{base}: окно заявки {fl.get('start', '')[:5]}-{fl.get('end', '')[:5]} не попадает в свободные окна"
    if f.status == "lead":
        return f"{base}: до возможного старта меньше {MIN_LEAD_MIN} мин"
    if f.status == "no_date":
        return f"{base}: не указана дата"
    return f"{base}: не хватает данных (окно/длительность)"


def _fmt_subjects(counter: Counter) -> str:
    if not counter:
        return "не распознаны"
    return ", ".join(f"{k} ×{v}" if v > 1 else str(k) for k, v in counter.items())


def _ok_unit_lines(u: UnitResult) -> list[str]:
    ordered = sorted(
        u.slots,
        key=lambda s: (slot_interval(s) or (datetime.max.replace(tzinfo=MSK),))[0],
    )
    parts = " + ".join(fmt_slot(s) for s in ordered)
    primary = next((s for s in ordered if s.role in MAIN_ROLES), ordered[0])
    win_txt = f"{u.window[0]:%H:%M}-{u.window[1]:%H:%M}" if u.window else "?"
    rate_txt = "; 💰 повышенная выплата" if primary.increased_rate else ""
    return [
        f"🎯 {parts} | {primary.group_label} | {primary.kind or 'заявка'}{rate_txt}\n"
        f"   окно Ксении: {win_txt}; запас до начала: {u.lead_min:.0f} мин"
    ]


def _ok_flex_lines(f: FlexResult) -> list[str]:
    fl = f.flex
    blocks = ", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in f.blocks)
    starts = []
    for a, b in f.blocks:
        end_start = b - timedelta(minutes=f.duration_min or 0)
        if end_start > a:
            starts.append(f"{a:%H:%M}-{end_start:%H:%M}")
        else:
            starts.append(f"{a:%H:%M}")
    return [
        f"🎯 Гибкое окно: {fl.get('subject')} {f.duration_min} мин ({fl.get('kind')}), "
        f"{f.day:%d.%m}, окно заявки {fl.get('start', '')[:5]}-{fl.get('end', '')[:5]}\n"
        f"   свободно: {blocks}; возможный старт: {', '.join(starts)}"
    ]


def _describe_slot_reject(se: SlotEvaluation) -> str:
    parts: list[str] = []
    for u in se.units:
        if u.status != "ok":
            parts.append(_describe_unit_reject(u))
    for f in se.flex:
        if f.status != "ok":
            parts.append(_describe_flex_reject(f))
    if parts:
        shown = "; ".join(parts[:3])
        if len(parts) > 3:
            shown += f" … и ещё {len(parts) - 3}"
        return shown
    if se.excluded_kinds:
        parts = [f"{k} ×{v}" for k, v in se.excluded_kinds.most_common()]
        return "фильтр типов: " + ", ".join(parts)
    return "нет подходящих заявок"


def _slot_heading(se: SlotEvaluation) -> str:
    title = se.title or "Слот"
    return f"«{title}» ({se.filter_text}; {se.source_text})"


def render_report(d: OfferDecision, original_text: str, *, this_chat_id: int, topic_id: int) -> str:
    link = make_message_link(this_chat_id, topic_id, d.message_id)
    head = f"#{d.message_id}"
    subjects_txt = _fmt_subjects(d.subjects)
    multi = len(d.slot_results) > 1
    timing = f"⏱ Обработка: {d.internal_ms:.1f} мс (разбор {d.parse_ms:.1f}, подбор {d.match_ms:.1f}"
    if d.reply_ms is not None:
        timing += f", ответ в группу {d.reply_ms:.0f}"
    timing += f", отчёт {d.render_ms:.1f})"
    if d.queue_ms is not None:
        timing += f"; в очереди {d.queue_ms:.1f} мс"
    if d.delivery_lag_ms is not None:
        timing += f"; от публикации до обработки ~{d.delivery_lag_ms:.0f} мс"

    lines: list[str] = []
    if d.status == "ok":
        lines.append(f"✅ ЗАЯВКА {head} — ПОДХОДИТ, МОЖНО БРАТЬ")
        lines.append(f"🔗 {link}")
        lines.append(f"📚 Предметы: {subjects_txt}")
        if not multi:
            for u in d.ok_units:
                lines.extend(_ok_unit_lines(u))
            for f in d.ok_flex:
                lines.extend(_ok_flex_lines(f))
        else:
            ok_slots = [se for se in d.slot_results if se.is_ok]
            bad_slots = [se for se in d.slot_results if not se.is_ok]
            lines.append(
                f"🎯 Подходящие слоты ({len(ok_slots)} из {len(d.slot_results)}):"
            )
            for se in ok_slots:
                lines.append(f"   ✅ {_slot_heading(se)}")
                for u in se.ok_units:
                    lines.extend("   " + part for part in _ok_unit_lines(u))
                for f in se.ok_flex:
                    lines.extend("   " + part for part in _ok_flex_lines(f))
        if d.reply_sent:
            lines.append(f"✅ ОТВЕТ ОТПРАВЛЕН В ГРУППУ: «{d.reply_text}»"
                         + (f" (id={d.reply_message_id})" if d.reply_message_id else ""))
        elif d.auto_reply:
            lines.append(f"⚠️ ОТВЕТ В ГРУППУ НЕ ОТПРАВЛЕН: {d.reply_error or 'причина неизвестна'}")
            if d.reply_text:
                lines.append(f"💬 Планируемый ответ: «{d.reply_text}»")
        else:
            lines.append(f"💬 Черновик ответа: «{d.draft_reply}»")
            lines.append("🚫 В группу НЕ отправлено (DRY-RUN)")
        if not multi:
            rejected = [u for u in d.units if u.status != "ok"]
            if rejected:
                lines.append("↪️ Другие слоты этого сообщения не подошли:")
                for u in rejected[:6]:
                    lines.append(f"   • {_describe_unit_reject(u)}")
        else:
            bad_slots = [se for se in d.slot_results if not se.is_ok]
            if bad_slots:
                lines.append("↪️ Другие слоты не подошли:")
                for se in bad_slots:
                    lines.append(
                        f"   • {_slot_heading(se)}: {_describe_slot_reject(se)}"
                    )
        lines.append(timing)
    elif d.status == "rejected":
        lines.append(f"❌ ЗАЯВКА {head} — НЕ ПОДХОДИТ")
        lines.append(f"🔗 {link}")
        lines.append(f"📚 Предметы: {subjects_txt}")
        if not multi:
            for u in d.units:
                if u.status != "ok":
                    lines.append(f"• {_describe_unit_reject(u)}")
            for f in d.flex:
                if f.status != "ok":
                    lines.append(f"• {_describe_flex_reject(f)}")
        else:
            for se in d.slot_results:
                lines.append(f"🔸 Слот {_slot_heading(se)}:")
                has_detail = False
                for u in se.units:
                    if u.status != "ok":
                        lines.append(f"   • {_describe_unit_reject(u)}")
                        has_detail = True
                for f in se.flex:
                    if f.status != "ok":
                        lines.append(f"   • {_describe_flex_reject(f)}")
                        has_detail = True
                if not has_detail:
                    if se.excluded_kinds:
                        parts = ", ".join(
                            f"{k} ×{v}" for k, v in se.excluded_kinds.most_common()
                        )
                        lines.append(f"   • фильтр типов: {parts}")
                    else:
                        lines.append("   • нет подходящих заявок")
        lines.append(timing)
    elif d.status == "excluded":
        lines.append(f"⏭ ЗАЯВКА {head} — ВНЕ ФИЛЬТРА (не обрабатываю)")
        lines.append(f"🔗 {link}")
        parts = ", ".join(f"{k} ×{v}" for k, v in d.excluded_subjects.most_common())
        filter_txt = (
            ", ".join(d.allowed_subjects) if d.allowed_subjects
            else "все предметы выключены"
        )
        lines.append(f"📚 Предметы: {parts or subjects_txt} (фильтр: {filter_txt})")
        if d.no_slots:
            lines.append(
                "⚙️ Слоты поиска замен не настроены — заявка не обрабатывается. "
                "Добавь слот в меню бота."
            )
        elif d.excluded_kinds:
            kind_parts = ", ".join(f"{k} ×{v}" for k, v in d.excluded_kinds.most_common())
            if not multi:
                lines.append(
                    f"🎯 Типы: {kind_parts} "
                    f"(фильтр: {format_kind_filter(d.allowed_kinds, d.increased_only)})"
                )
            else:
                lines.append(f"🎯 Типы: {kind_parts}")
                for se in d.slot_results:
                    ex = ", ".join(f"{k} ×{v}" for k, v in se.excluded_kinds.most_common())
                    lines.append(
                        f"   • {_slot_heading(se)}: {ex or '—'}"
                    )
        lines.append(timing)
    elif d.status == "unparsed":
        lines.append(f"⚠️ ЗАЯВКА {head} — НЕ РАЗОБРАНА")
        lines.append(f"🔗 {link}")
        lines.append(f"📚 Предметы: {subjects_txt}")
        lines.append("• не нашёл ни слотов, ни гибких окон; проверь вручную")
        if d.incomplete:
            lines.append(f"• incomplete: {d.incomplete[:2]}")
        snippet = " ".join(original_text.split())[:300]
        lines.append(f"Текст: {snippet}")
        lines.append(timing)
    else:
        lines.append(f"ℹ️ {head}: статус {d.status}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# SQLite-журнал обработанных заявок
# ---------------------------------------------------------------------------

class BotStore:
    def __init__(self, path: Path = BOT_DB_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS offer_events (
                    message_id INTEGER PRIMARY KEY,
                    message_date TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    sender_id INTEGER,
                    status TEXT NOT NULL,
                    reason TEXT,
                    report_sent INTEGER NOT NULL DEFAULT 0,
                    report_error TEXT,
                    timings_json TEXT,
                    slots_json TEXT,
                    text TEXT,
                    reply_sent INTEGER NOT NULL DEFAULT 0,
                    reply_message_id INTEGER,
                    reply_text TEXT,
                    reply_error TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id INTEGER NOT NULL,
                    start_at TEXT NOT NULL,
                    end_at TEXT NOT NULL,
                    subject TEXT,
                    group_label TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE INDEX IF NOT EXISTS idx_reservations_msg ON reservations(message_id);
                """
            )
            cols = {row[1] for row in self._conn.execute("PRAGMA table_info(offer_events)")}
            for col, ddl in (
                ("reply_sent", "reply_sent INTEGER NOT NULL DEFAULT 0"),
                ("reply_message_id", "reply_message_id INTEGER"),
                ("reply_text", "reply_text TEXT"),
                ("reply_error", "reply_error TEXT"),
            ):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE offer_events ADD COLUMN {ddl}")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def exists(self, message_id: int) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT 1 FROM offer_events WHERE message_id = ?", (message_id,)).fetchone()
            return row is not None

    def reservations(self) -> list[tuple[datetime, datetime]]:
        with self._lock:
            rows = self._conn.execute("SELECT start_at, end_at FROM reservations").fetchall()
        out: list[tuple[datetime, datetime]] = []
        for row in rows:
            try:
                start = datetime.fromisoformat(row["start_at"]).astimezone(MSK)
                end = datetime.fromisoformat(row["end_at"]).astimezone(MSK)
            except Exception:  # noqa: BLE001
                continue
            if end > start:
                out.append((start, end))
        return out

    def add_reservations(
        self,
        message_id: int,
        intervals: list[tuple[datetime, datetime]],
        subject: Optional[str],
        group_label: Optional[str],
    ) -> None:
        with self._lock:
            self._conn.executemany(
                "INSERT INTO reservations (message_id, start_at, end_at, subject, group_label) VALUES (?, ?, ?, ?, ?)",
                [
                    (message_id, start.astimezone(MSK).isoformat(), end.astimezone(MSK).isoformat(), subject, group_label)
                    for start, end in intervals
                ],
            )
            self._conn.commit()

    def save(self, d: OfferDecision, sender_id: Optional[int], text: str, report_sent: bool,
             report_error: Optional[str] = None, *, reply_sent: bool = False,
             reply_message_id: Optional[int] = None, reply_text: Optional[str] = None,
             reply_error: Optional[str] = None) -> None:
        timings = {
            "parse_ms": d.parse_ms,
            "match_ms": d.match_ms,
            "render_ms": d.render_ms,
            "internal_ms": d.internal_ms,
            "delivery_lag_ms": d.delivery_lag_ms,
            "queue_ms": d.queue_ms,
            "report_send_ms": d.report_send_ms,
            "reply_ms": d.reply_ms,
        }
        slots = [
            {
                "date": str(s.date) if s.date else None,
                "start": s.start.isoformat() if s.start else None,
                "end": s.end.isoformat() if s.end else None,
                "duration_min": s.duration_min,
                "subject": s.subject,
                "group_label": s.group_label,
                "kind": s.kind,
                "role": s.role,
            }
            for u in d.units for s in u.slots
        ]
        reason = d.status
        if d.status == "ok":
            reason = "ok: " + ", ".join(
                f"{u.window[0]:%d.%m %H:%M}-{u.window[1]:%H:%M}" for u in d.ok_units if u.window
            ) or "ok flex"
        elif d.units or d.flex:
            parts = []
            for u in d.units:
                if u.status != "ok":
                    parts.append(u.status)
            for f in d.flex:
                if f.status != "ok":
                    parts.append(f"flex_{f.status}")
            reason = "rejected: " + ",".join(parts)
        elif d.excluded_subjects:
            reason = "excluded: " + ",".join(f"{k}x{v}" for k, v in d.excluded_subjects.items())
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO offer_events
                    (message_id, message_date, received_at, sender_id, status, reason,
                     report_sent, report_error, timings_json, slots_json, text,
                     reply_sent, reply_message_id, reply_text, reply_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    d.message_id,
                    d.posted_at.isoformat(),
                    datetime.now(MSK).isoformat(),
                    sender_id,
                    d.status,
                    reason,
                    1 if report_sent else 0,
                    report_error,
                    json.dumps(timings, ensure_ascii=False),
                    json.dumps(slots, ensure_ascii=False),
                    text,
                    1 if reply_sent else 0,
                    reply_message_id,
                    reply_text,
                    reply_error,
                ),
            )
            self._conn.commit()


# ---------------------------------------------------------------------------
# Живой бот
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class IncomingJob:
    message_id: int
    chat_id: int
    topic_id: int
    sender_id: Optional[int]
    reply_to: Optional[int]
    text: str
    message_date: datetime  # UTC/aware из Telegram
    handler_wall: float
    handler_mono: float
    delivery_lag_ms: Optional[float]
    allow_reply: bool = True  # False для догона после рестарта: не отвечаем автоматически


def message_topic(message: Any) -> Optional[int]:
    """Тема (id корневого сообщения) для сообщения с reply_to или None."""
    rt = getattr(message, "reply_to", None)
    if rt is None:
        return None
    return getattr(rt, "reply_to_top_id", None) or getattr(rt, "reply_to_msg_id", None)


def message_reply_to(message: Any, topic: int) -> Optional[int]:
    """На какое сообщение ответит бот в теме topic (для reply_to заявки)."""
    rt = getattr(message, "reply_to", None)
    if rt is None:
        return None
    top = getattr(rt, "reply_to_top_id", None)
    mid = getattr(rt, "reply_to_msg_id", None)
    if top == topic and mid != topic:
        return mid
    return topic if mid == topic else mid


def make_incoming_job(
    event: Any,
    *,
    chat_id: int,
    topics: Iterable[int],
    indiv_topic_id: Optional[int] = None,
    staff_ids: Optional[Iterable[int]] = None,
) -> Optional[IncomingJob]:
    """Быстро проверяет событие Telegram и превращает его в IncomingJob.

    None — событие не относится к отслеживаемым темам замен (или исходящее,
    или пустое, или в основной теме пишет не сотрудник из staff_ids).
    """
    if getattr(event, "out", False):
        return None
    if getattr(event, "chat_id", None) != chat_id:
        return None
    message = getattr(event, "message", None)
    if message is None:
        return None
    topic = message_topic(message)
    topic_set = {int(t) for t in topics if t is not None}
    if topic is None or int(topic) not in topic_set:
        return None
    is_indiv_topic = (
        indiv_topic_id is not None and int(topic) == int(indiv_topic_id)
    )
    staff = tuple(STAFF_IDS if staff_ids is None else staff_ids)
    sender_id = getattr(event, "sender_id", None)
    if not is_indiv_topic and staff and sender_id not in staff:
        return None
    text = (getattr(event, "raw_text", None) or "").strip()
    if not text:
        return None
    handler_wall = time.time()
    handler_mono = time.perf_counter()
    msg_date = getattr(message, "date", None) or datetime.now(timezone.utc)
    if msg_date.tzinfo is None:
        msg_date = msg_date.replace(tzinfo=timezone.utc)
    delivery_lag_ms = max(0.0, (handler_wall - msg_date.timestamp()) * 1000)
    return IncomingJob(
        message_id=event.id,
        chat_id=chat_id,
        topic_id=int(topic),
        sender_id=sender_id,
        reply_to=message_reply_to(message, int(topic)),
        text=text,
        message_date=msg_date,
        handler_wall=handler_wall,
        handler_mono=handler_mono,
        delivery_lag_ms=delivery_lag_ms,
    )


class MultibotNotifier:
    """Outbox для мультибота: пишет уведомления о заявках в его SQLite-БД.

    Мультибот сам отправляет их в Telegram-чат пользователя (aiogram) и
    учитывает выбранные пользователем предметы (users.tracked_subjects) и
    режим доступности:
      * availability_mode='custom' — заявка сразу проверяется по своим
        промежуткам пользователя (custom_availability) и не ставится в
        очередь, если не подходит;
      * availability_mode='schedule' — заявка ставится в очередь, а при
        доставке мультибот сверяет её со свободными окнами из календаря
        Тетрики пользователя.
    """

    def __init__(self, path: Path, allowed_subjects: Optional[set[str]] = None) -> None:
        self.path = path
        self.allowed_subjects = set(allowed_subjects or ALLOWED_SUBJECTS)
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._has_indiv_col = False
        if not path.exists():
            log.info("Multibot DB %s ещё не создана — уведомления через мультибота выключены", path)
            return
        try:
            conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 5000")
            cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            self._has_indiv_col = "indiv_enabled" in cols
            if "tracked_subjects" not in cols:
                conn.close()
                log.warning(
                    "В Multibot DB %s нет колонки users.tracked_subjects — "
                    "уведомления выключены до первого запуска нового мультибота",
                    path,
                )
                return
            if not {"availability_mode", "custom_availability"} <= cols:
                log.warning(
                    "В Multibot DB %s ещё нет колонок доступности — "
                    "мультибот добавит их при следующем запуске; пока все считаются "
                    "режимом 'schedule'",
                    path,
                )
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tg_user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'offer',
                    subject TEXT,
                    body TEXT NOT NULL,
                    payload TEXT,
                    dedupe_key TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    sent_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_notifications_pending
                    ON notifications(status, next_attempt_at, id);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe
                    ON notifications(tg_user_id, dedupe_key) WHERE dedupe_key IS NOT NULL;
                """
            )
            conn.commit()
            self._conn = conn
            log.info("Multibot-уведомления включены: %s", path)
        except Exception:  # noqa: BLE001
            log.exception(
                "Не удалось открыть Multibot DB %s — уведомления через мультибота выключены",
                path,
            )

    def close(self) -> None:
        if self._conn is not None:
            with self._lock:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def _tracked_subjects(self, raw: Optional[str]) -> set[str]:
        if raw is None:
            return set(self.allowed_subjects)
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return set(self.allowed_subjects)
        if not isinstance(data, list):
            return set(self.allowed_subjects)
        out: set[str] = set()
        for item in data:
            name = str(item)
            if name in self.allowed_subjects:
                out.add(name)
            for alias in LEGACY_SUBJECT_ALIASES.get(name, ()):
                if alias in self.allowed_subjects:
                    out.add(alias)
        return out

    def tracked_subjects_for(self, tg_user_id: int) -> Optional[set[str]]:
        """Выбранные предметы пользователя мультибота (для фильтра рабочего бота).

        None — БД/пользователь недоступны (вызывающий берёт все предметы).
        NULL в users.tracked_subjects означает «все разрешённые предметы».
        """
        conn = self._conn
        if conn is None:
            return None
        with self._lock:
            try:
                row = conn.execute(
                    "SELECT tracked_subjects FROM users WHERE tg_user_id = ?",
                    (int(tg_user_id),),
                ).fetchone()
            except Exception:  # noqa: BLE001
                log.exception("Не удалось прочитать tracked_subjects для %s", tg_user_id)
                return None
        if row is None:
            return None
        return self._tracked_subjects(self._row_opt(row, "tracked_subjects"))

    @staticmethod
    def _row_opt(row: sqlite3.Row, key: str) -> Optional[str]:
        try:
            value = row[key]
        except (IndexError, KeyError):
            return None
        return None if value is None else str(value)

    @staticmethod
    def _availability_from_decision(d: OfferDecision) -> Optional[dict]:
        posted_at = getattr(d, "posted_at", None)
        if posted_at is None:
            return None
        unit_entries: list[dict[str, Any]] = []
        for u in getattr(d, "units", None) or []:
            intervals = getattr(u, "intervals", None)
            if not intervals:
                continue
            entry: dict[str, Any] = {"intervals": intervals}
            parts: list[dict[str, Any]] = []
            for s in getattr(u, "slots", None) or []:
                parts.append({
                    "kind": getattr(s, "kind", None),
                    "increased_rate": bool(getattr(s, "increased_rate", False)),
                })
            if parts:
                entry["parts"] = parts
            unit_entries.append(entry)
        flex_items: list[dict] = []
        for f in getattr(d, "flex", None) or []:
            day = getattr(f, "day", None)
            fl = getattr(f, "flex", None)
            if day is None or not isinstance(fl, dict):
                continue
            flex_items.append({
                "day": day.isoformat(),
                "duration_min": getattr(f, "duration_min", None) or fl.get("duration_min"),
                "flex": fl,
            })
        if not unit_entries and not flex_items:
            return None
        return build_availability_payload(posted_at, unit_entries, flex_items)

    @staticmethod
    def _slots_for_conn(
        conn: sqlite3.Connection, tg_user_id: int
    ) -> Optional[list[UserSlot]]:
        """Слоты пользователя из таблицы user_slots.

        None — таблицы ещё нет (старая БД до запуска нового мультибота).
        """
        try:
            rows = conn.execute(
                "SELECT * FROM user_slots WHERE tg_user_id = ? ORDER BY position, id",
                (int(tg_user_id),),
            ).fetchall()
        except sqlite3.Error:
            return None
        out: list[UserSlot] = []
        for row in rows:
            out.append(
                UserSlot(
                    id=int(row["id"]),
                    tg_user_id=int(row["tg_user_id"]),
                    position=int(row["position"] or 0),
                    title=row["title"] or "",
                    source=(
                        "custom"
                        if str(row["source"] or "").strip().lower() == "custom"
                        else "schedule"
                    ),
                    custom_availability=row["custom_availability"],
                    offer_kinds=row["offer_kinds"],
                    offer_increased_only=int(row["offer_increased_only"] or 0),
                )
            )
        return out

    def enqueue_offer(self, d: OfferDecision) -> int:
        """Ставит уведомление о заявке подходящим пользователям."""
        conn = self._conn
        if conn is None:
            return 0
        if d.status not in {"ok", "rejected", "unparsed", "excluded"}:
            return 0
        offer_subjects = sorted({s for s in d.subjects if s in self.allowed_subjects})
        if not offer_subjects:
            return 0
        always_ids = always_notify_user_ids()
        availability_payload = self._availability_from_decision(d)
        offer_kinds, has_increased_rate = decision_offer_kind_info(d)
        excluded_kinds = getattr(d, "excluded_kinds", None) or {}
        is_indiv = bool(getattr(d, "is_indiv", False))
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        dedupe_key = f"offer:{d.message_id}:{d.status}"
        inserted = 0
        indiv_col = "indiv_enabled" if self._has_indiv_col else "1 AS indiv_enabled"
        with self._lock:
            try:
                rows = conn.execute(
                    f"""
                    SELECT tg_user_id, tracked_subjects, availability_mode,
                           custom_availability, {indiv_col}
                    FROM users
                    WHERE tg_session_enc IS NOT NULL AND tetrika_cookie_enc IS NOT NULL
                    """
                ).fetchall()
                for row in rows:
                    user_id = int(row["tg_user_id"])
                    if is_indiv and self._has_indiv_col and not int(row["indiv_enabled"] or 0):
                        continue
                    user_slots = self._slots_for_conn(conn, user_id)
                    if user_slots is not None and not user_slots:
                        # Слоты не настроены — заявки пользователю не подходят.
                        continue
                    # Получатели «всех заявок» (Ксения) получают каждую заявку как отчёт:
                    # без отсева по предметам и доступности.
                    always = user_id in always_ids
                    if always:
                        # Заявка, полностью отсеянная фильтром типов замен,
                        # не уходит даже получателю «всех заявок».
                        if d.status == "excluded" and excluded_kinds:
                            continue
                        matched = list(offer_subjects)
                    else:
                        if d.status == "excluded":
                            continue
                        tracked = self._tracked_subjects(self._row_opt(row, "tracked_subjects"))
                        matched = [s for s in offer_subjects if s in tracked]
                        if not matched:
                            continue
                    if (
                        availability_payload is not None
                        and not always
                        and user_slots
                        and all(s.source_value == "custom" for s in user_slots)
                    ):
                        if not any(
                            slot_accepts_offer(
                                s,
                                None,
                                availability_payload,
                                CustomFreeDays(s.custom_windows),
                            )
                            for s in user_slots
                        ):
                            continue
                    elif user_slots is None:
                        # Старая БД без user_slots: legacy-проверка custom-режима.
                        mode = (
                            self._row_opt(row, "availability_mode") or MODE_SCHEDULE
                        ).strip().lower()
                        if availability_payload is not None and mode == MODE_CUSTOM and not always:
                            windows = parse_custom_availability(
                                self._row_opt(row, "custom_availability")
                            )
                            if windows and not offer_matches_availability(
                                availability_payload, CustomFreeDays(windows)
                            ):
                                continue
                    body: dict[str, Any] = {
                        "message_id": d.message_id,
                        "status": d.status,
                        "subjects": offer_subjects,
                        "matched": matched,
                        "is_indiv": is_indiv,
                    }
                    if availability_payload is not None:
                        body["availability"] = availability_payload
                    if offer_kinds:
                        body["offer_kinds"] = offer_kinds
                        body["increased_rate"] = has_increased_rate
                    payload = json.dumps(body, ensure_ascii=False)
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO notifications
                            (tg_user_id, kind, subject, body, payload, dedupe_key, created_at)
                        VALUES (?, 'offer', ?, ?, ?, ?, ?)
                        """,
                        (
                            user_id,
                            ", ".join(matched),
                            d.report_text,
                            payload,
                            dedupe_key,
                            now,
                        ),
                    )
                    inserted += cur.rowcount
                conn.commit()
            except Exception:  # noqa: BLE001
                log.exception("Ошибка записи уведомления мультибота по заявке #%s", d.message_id)
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
                return 0
        return inserted


class ZamenyBot:
    def __init__(
        self,
        client: TelegramClient,
        schedule: ScheduleCache,
        store: BotStore,
        *,
        chat_id: int,
        topic_id: int,
        indiv_topic_id: Optional[int] = None,
        report_target: int | str | list[int | str],
        reply_text: str,
        report_all_offers: bool,
        send_reports: bool = True,
        auto_reply: bool = False,
        reply_with_details: bool = True,
        multibot_notifier: Optional[MultibotNotifier] = None,
        availability_mode: str = MODE_SCHEDULE,
        custom_windows: Optional[dict[int, list[tuple[int, int]]]] = None,
        subject_provider: Optional[Callable[[], Optional[set[str]]]] = None,
        allowed_kinds: Optional[Iterable[str]] = None,
        increased_only: bool = False,
        user_slots: Optional[Iterable[UserSlot]] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.client = client
        self.schedule = schedule
        self.store = store
        self.subject_provider = subject_provider
        self.allowed_kinds: set[str] = (
            set(normalize_offer_kinds(allowed_kinds))
            if allowed_kinds is not None
            else set(FILTER_KINDS)
        )
        self.increased_only = bool(increased_only)
        # None — legacy-режим одного слота из availability_mode/custom_windows;
        # список (возможно пустой) — независимые слоты пользователя.
        self.user_slots: Optional[list[UserSlot]] = (
            list(user_slots) if user_slots is not None else None
        )
        self.now_provider: Callable[[], datetime] = now_provider or (lambda: datetime.now(MSK))
        self.chat_id = chat_id
        self.topic_id = topic_id
        self.worker_indiv_topic_id: Optional[int] = (
            indiv_topic_id if indiv_topic_id and indiv_topic_id != topic_id else None
        )
        self.indiv_topic_id: Optional[int] = self.worker_indiv_topic_id
        self.topics: tuple[int, ...] = tuple(
            t for t in dict.fromkeys((topic_id, self.indiv_topic_id)) if t
        )
        self.report_targets: list[int | str] = (
            list(report_target) if isinstance(report_target, (list, tuple, set)) else [report_target]
        ) or ["me"]
        self.report_target = self.report_targets[0]
        self.reply_text = reply_text
        self.reply_with_details = reply_with_details
        self.report_all_offers = report_all_offers
        self.send_reports = send_reports
        self.auto_reply = auto_reply
        self.multibot_notifier = multibot_notifier
        self.availability_mode = (
            MODE_CUSTOM if availability_mode == MODE_CUSTOM and custom_windows else MODE_SCHEDULE
        )
        self.custom_windows = dict(custom_windows or {})
        self.queue: asyncio.Queue[IncomingJob] = asyncio.Queue()
        self.processed = 0
        self.reported = 0
        self.replies_sent = 0
        self.reply_errors = 0
        self.started_at = datetime.now(MSK)
        self._hb_processed = 0
        self._hb_replies = 0
        self._hb_errors = 0

    def allowed_subjects_now(self) -> set[str]:
        """Текущий фильтр предметов педагога (fallback — все 10 канонических)."""
        if self.subject_provider is not None:
            try:
                selected = self.subject_provider()
            except Exception:  # noqa: BLE001
                log.exception("Не удалось получить выбранные предметы педагога")
                selected = None
            if selected is not None:
                normalized = normalize_subject_set(selected)
                return {s for s in normalized if s in ALLOWED_SUBJECTS}
        return set(ALLOWED_SUBJECTS)

    def set_indiv_enabled(self, enabled: bool) -> None:
        """Включает/выключает мониторинг темы индивидуальных занятий на лету."""
        self.indiv_topic_id = self.worker_indiv_topic_id if enabled else None
        self.topics = tuple(
            t for t in dict.fromkeys((self.topic_id, self.indiv_topic_id)) if t
        )

    def topic_of(self, event: events.NewMessage.Event) -> Optional[int]:
        message = getattr(event, "message", None)
        return message_topic(message) if message is not None else None

    def reply_to_id(
        self, event: events.NewMessage.Event, topic: Optional[int] = None
    ) -> Optional[int]:
        message = getattr(event, "message", None)
        if message is None:
            return None
        return message_reply_to(message, self.topic_id if topic is None else topic)

    def build_job(self, event: events.NewMessage.Event) -> Optional[IncomingJob]:
        """Проверяет событие по темам/отправителю и собирает IncomingJob."""
        return make_incoming_job(
            event,
            chat_id=self.chat_id,
            topics=self.topics,
            indiv_topic_id=self.indiv_topic_id,
        )

    async def on_new_message(self, event: events.NewMessage.Event) -> None:
        # Обработчик должен быть максимально быстрым: только дешёвые проверки и постановка в очередь.
        try:
            job = self.build_job(event)
            if job is None:
                return
            self.queue.put_nowait(job)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка в on_new_message")

    async def worker(self) -> None:
        while True:
            job = await self.queue.get()
            try:
                await self.process_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка обработки сообщения %s", job.message_id)
            finally:
                self.queue.task_done()

    async def _begin_reply(self, job: IncomingJob, d: OfferDecision) -> Optional[str]:
        """Проверка перед отправкой ответа в группу. None — можно отвечать,
        иначе строка-причина запрета. В мультиботе переопределяется очередью ответов."""
        return None

    async def _finish_reply(
        self,
        job: IncomingJob,
        d: OfferDecision,
        *,
        reply_message_id: Optional[int] = None,
        error: Optional[str] = None,
    ) -> None:
        """Вызывается после попытки отправки ответа (успех или ошибка)."""
        return None

    async def process_job(self, job: IncomingJob) -> Optional[OfferDecision]:
        if await asyncio.to_thread(self.store.exists, job.message_id):
            return None
        worker_start = time.perf_counter()
        queue_ms = (worker_start - job.handler_mono) * 1000
        posted_msk = job.message_date.astimezone(MSK)
        base_free = self.schedule.snapshot()
        reserved = await asyncio.to_thread(self.store.reservations)
        if self.user_slots is not None:
            slot_specs = build_slot_specs(
                self.user_slots, base_free=base_free, reserved=reserved
            )
            d = evaluate_message(
                text=job.text,
                posted_at=posted_msk,
                message_id=job.message_id,
                sender_id=job.sender_id,
                reply_to=job.reply_to,
                free_by_day=None,
                reply_text=self.reply_text,
                this_chat_id=self.chat_id,
                topic_id=job.topic_id,
                allowed_subjects=self.allowed_subjects_now(),
                slots=slot_specs,
            )
        else:
            if self.availability_mode == MODE_CUSTOM:
                # свои промежутки по дням недели минус уже взятые ботом уроки
                free = CustomFreeDays(self.custom_windows, reserved=reserved)
            else:
                free = apply_reservations(base_free, reserved)
            d = evaluate_message(
                text=job.text,
                posted_at=posted_msk,
                message_id=job.message_id,
                sender_id=job.sender_id,
                reply_to=job.reply_to,
                free_by_day=free,
                reply_text=self.reply_text,
                this_chat_id=self.chat_id,
                topic_id=job.topic_id,
                allowed_subjects=self.allowed_subjects_now(),
                allowed_kinds=self.allowed_kinds,
                increased_only=self.increased_only,
            )
        d.auto_reply = self.auto_reply

        if d.status == "ok" and self.auto_reply:
            candidate = pick_reply_candidate(d)
            if candidate is None:
                d.reply_error = "не найден подходящий слот для ответа"
            elif not job.allow_reply:
                d.reply_error = "догон после рестарта — автоответ пропущен"
            elif in_quiet_hours(self.now_provider()):
                d.reply_error = (
                    f"тихие часы {quiet_hours_text()} — автоответ в группу пропущен"
                )
                log.info("Тихие часы %s: автоответ по #%s не отправлен",
                         quiet_hours_text(), job.message_id)
            else:
                chosen = f"{self.reply_text}: {candidate.details}" if self.reply_with_details else self.reply_text
                d.reply_text = chosen
                d.draft_reply = chosen
                deny_reason = await self._begin_reply(job, d)
                if deny_reason:
                    d.reply_error = deny_reason
                    log.info(
                        "Автоответ по #%s не отправлен: %s",
                        job.message_id, deny_reason,
                    )
                else:
                    d.reply_attempted = True
                    t_reply0 = time.perf_counter()
                    try:
                        reply_msg_id = await self._send_group_reply(job, chosen)
                        d.reply_sent = True
                        d.reply_message_id = reply_msg_id
                        await asyncio.to_thread(
                            self.store.add_reservations, job.message_id, candidate.intervals,
                            candidate.subject, candidate.group_label,
                        )
                        self.replies_sent += 1
                        log.info(
                            "ОТВЕТ В ГРУППУ #%s: %s (reply_msg_id=%s, интервалов=%s)",
                            job.message_id, chosen, reply_msg_id, len(candidate.intervals),
                        )
                        try:
                            await self._finish_reply(job, d, reply_message_id=reply_msg_id)
                        except Exception:  # noqa: BLE001
                            log.exception("Не удалось зафиксировать ответ по #%s", job.message_id)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        d.reply_error = f"{type(exc).__name__}: {exc}"
                        self.reply_errors += 1
                        log.exception("Не удалось отправить ответ в группу по #%s", job.message_id)
                        try:
                            await self._finish_reply(job, d, error=d.reply_error)
                        except Exception:  # noqa: BLE001
                            log.exception("Не удалось зафиксировать ошибку ответа по #%s", job.message_id)
                    d.reply_ms = (time.perf_counter() - t_reply0) * 1000
        d.delivery_lag_ms = job.delivery_lag_ms
        d.queue_ms = queue_ms
        # перерисовываем отчёт с учётом таймингов очереди/доставки и результата ответа
        t_render0 = time.perf_counter()
        d.report_text = render_report(d, job.text, this_chat_id=self.chat_id, topic_id=job.topic_id)
        d.render_ms = (time.perf_counter() - t_render0) * 1000
        d.internal_ms = d.parse_ms + d.match_ms + (d.reply_ms or 0.0) + d.render_ms
        if d.status == "ignored":
            return d
        if d.status == "excluded" and not self.report_all_offers:
            await asyncio.to_thread(
                self.store.save, d, job.sender_id, job.text, False, None,
                reply_sent=False, reply_message_id=None, reply_text=d.reply_text,
                reply_error=d.reply_error,
            )
            self.processed += 1
            return d

        report_sent = False
        report_error = None
        if self.send_reports:
            if in_quiet_hours(self.now_provider()):
                report_error = f"тихие часы {quiet_hours_text()} — отчёт не отправлен"
                log.info("Тихие часы %s: отчёт по #%s не отправлен",
                         quiet_hours_text(), job.message_id)
            else:
                t0 = time.perf_counter()
                try:
                    await self._send_report(d.report_text)
                    report_sent = True
                    self.reported += 1
                except Exception as exc:  # noqa: BLE001
                    report_error = str(exc)
                    log.exception("Не удалось отправить отчёт по #%s", job.message_id)
                d.report_send_ms = (time.perf_counter() - t0) * 1000
        if self.multibot_notifier is not None:
            try:
                queued = await asyncio.to_thread(self.multibot_notifier.enqueue_offer, d)
                if queued:
                    log.info(
                        "Multibot: уведомлений поставлено в очередь по #%s: %s",
                        job.message_id, queued,
                    )
            except Exception:  # noqa: BLE001
                log.exception(
                    "Не удалось поставить уведомления мультибота по #%s", job.message_id
                )
        log.info(
            "msg=%s status=%s parse=%.1fms match=%.1fms reply=%.1fms render=%.1fms report=%.1fms lag=%.0fms report_sent=%s reply_sent=%s%s",
            job.message_id, d.status, d.parse_ms, d.match_ms, d.reply_ms or 0.0, d.render_ms,
            d.report_send_ms or 0.0, d.delivery_lag_ms or 0.0, report_sent, d.reply_sent,
            f" reply_err={d.reply_error}" if d.reply_error else "",
        )
        log.debug("REPORT #%s:\n%s", job.message_id, d.report_text)
        await asyncio.to_thread(
            self.store.save, d, job.sender_id, job.text, report_sent, report_error,
            reply_sent=d.reply_sent, reply_message_id=d.reply_message_id,
            reply_text=d.reply_text, reply_error=d.reply_error,
        )
        self.processed += 1
        return d

    async def _send_group_reply(self, job: IncomingJob, text: str) -> Optional[int]:
        """Отправляет ответ в тему замен реплаем на сообщение-заявку."""
        peer = await self.client.get_input_entity(self.chat_id)
        request = functions.messages.SendMessageRequest(
            peer=peer,
            message=text,
            reply_to=types.InputReplyToMessage(reply_to_msg_id=job.message_id, top_msg_id=job.topic_id),
        )
        try:
            result = await self.client(request)
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 1)) + 1
            log.warning("FloodWait при ответе в группу: ждём %s сек", wait)
            await asyncio.sleep(wait)
            result = await self.client(request)
        msg_id = getattr(result, "id", None)
        if msg_id is None:
            for upd in getattr(result, "updates", []) or []:
                if isinstance(upd, types.UpdateMessageID):
                    msg_id = upd.id
                    break
                message = getattr(upd, "message", None)
                if message is not None and getattr(message, "out", False):
                    msg_id = getattr(message, "id", None)
                    break
        return msg_id

    async def _send_report_one(self, target: int | str, text: str) -> None:
        try:
            await self.client.send_message(target, text)
        except FloodWaitError as exc:
            wait = int(getattr(exc, "seconds", 1)) + 1
            log.warning("FloodWait при отправке отчёта в %r: ждём %s сек", target, wait)
            await asyncio.sleep(wait)
            await self.client.send_message(target, text)

    async def _send_report(self, text: str) -> None:
        errors: list[str] = []
        for target in self.report_targets:
            try:
                await self._send_report_one(target, text)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{target}: {exc}")
                log.exception("Не удалось отправить отчёт в %r", target)
        if errors:
            raise RuntimeError("; ".join(errors))

    async def send_heartbeat(self) -> str:
        """Проверяет Telegram, cookie/расписание Тетрики и шлёт ежечасный статус."""
        if in_quiet_hours(self.now_provider()):
            log.info("Тихие часы %s: heartbeat не отправлен", quiet_hours_text())
            return ""
        now = datetime.now(MSK)
        health = self.schedule.health()
        problems: list[str] = []
        me = None
        try:
            me = await asyncio.wait_for(self.client.get_me(), timeout=15)
        except Exception as exc:  # noqa: BLE001
            problems.append(f"Telegram недоступен: {type(exc).__name__}: {exc}")
        updated = health.get("updated_at")
        refresh_error = health.get("refresh_error")
        age_min = (now - updated).total_seconds() / 60 if updated else None
        if refresh_error:
            problems.append(f"Тетрика: {refresh_error}")
        elif updated is None or age_min is None or age_min > 15:
            age_txt = f"{age_min:.0f} мин" if age_min is not None else "никогда"
            problems.append(f"Тетрика: расписание давно не обновлялось ({age_txt} назад)")

        hour_processed = self.processed - self._hb_processed
        hour_replies = self.replies_sent - self._hb_replies
        hour_errors = self.reply_errors - self._hb_errors
        self._hb_processed, self._hb_replies, self._hb_errors = (
            self.processed, self.replies_sent, self.reply_errors,
        )

        if problems:
            lines = ["⚠️ Бот замен: есть проблемы", f"🕒 {now:%d.%m %H:%M} МСК", "❗ " + "; ".join(problems)]
            if me is not None:
                lines.append(f"• Telegram: на связи (@{getattr(me, 'username', '') or '?'})")
        else:
            lines = [
                "💚 Бот замен работает штатно",
                f"🕒 {now:%d.%m %H:%M} МСК",
                f"• Telegram: на связи, сессия @{getattr(me, 'username', '') or '?'} активна",
                f"• Тетрика: cookie в порядке, расписание обновлено {age_min:.0f} мин назад "
                f"(дней с окнами: {health.get('days', 0)})",
            ]
        lines.append(
            f"• За последний час: заявок {hour_processed}, ответов в группу {hour_replies}, "
            f"ошибок ответа {hour_errors}"
        )
        allowed_now = self.allowed_subjects_now()
        if allowed_now == set(ALLOWED_SUBJECTS):
            lines.append("• Предметы: все 10 направлений")
        else:
            lines.append(
                "• Предметы: " + format_subject_filter(allowed_now)
            )
        lines.append(
            "• Типы замен: " + format_kind_filter(self.allowed_kinds, self.increased_only)
        )
        hours_up = (now - self.started_at).total_seconds() / 3600
        lines.append(
            f"• Всего с запуска ({hours_up:.1f} ч): заявок {self.processed}, "
            f"ответов {self.replies_sent}, ошибок {self.reply_errors}"
        )
        lines.append("• Режим: автоответ в группе включён" if self.auto_reply else "• Режим: DRY-RUN (в группу не пишет)")
        if self.worker_indiv_topic_id is not None:
            lines.append(
                "• Индивидуальные замены: "
                + (
                    f"✅ включены (тема {self.indiv_topic_id})"
                    if self.indiv_topic_id is not None
                    else "⬜ выключены"
                )
            )
        if self.availability_mode == MODE_CUSTOM:
            lines.append(
                "• Доступность: 🕓 свои промежутки — "
                + format_custom_availability(self.custom_windows)
            )
        else:
            lines.append("• Доступность: 📅 по свободным часам из расписания Тетрики")
        text = "\n".join(lines)
        try:
            await self._send_report(text)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось отправить heartbeat")
        return text

    async def heartbeat_loop(self, interval_sec: int) -> None:
        interval = max(60, int(interval_sec))
        while True:
            await asyncio.sleep(interval)
            try:
                await self.send_heartbeat()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка heartbeat")


# ---------------------------------------------------------------------------
# CLI: тесты и бенчмарк
# ---------------------------------------------------------------------------

def load_schedule_snapshot() -> ScheduleCache:
    return ScheduleCache()


def benchmark(data_path: Path, calendar_path: Path, limit: Optional[int] = None) -> None:
    messages = sorted(json.load(open(data_path, encoding="utf-8")), key=lambda m: m["id"])
    payload = json.load(open(calendar_path, encoding="utf-8-sig"))
    free = build_free_windows(payload.get("payload", payload))
    times: list[float] = []
    parse_times: list[float] = []
    match_times: list[float] = []
    statuses = Counter()
    for m in messages:
        posted = datetime.fromisoformat(m["date"]).astimezone(MSK)
        if not is_offer_message(m["text"], m["sender_id"], m.get("reply_to")):
            continue
        d = evaluate_message(
            text=m["text"],
            posted_at=posted,
            message_id=m["id"],
            sender_id=m["sender_id"],
            reply_to=m.get("reply_to"),
            free_by_day=free,
        )
        times.append(d.internal_ms)
        parse_times.append(d.parse_ms)
        match_times.append(d.match_ms)
        statuses[d.status] += 1
        if limit and len(times) >= limit:
            break

    def pct(vals: list[float], p: float) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        idx = min(len(s) - 1, max(0, int(round((p / 100) * (len(s) - 1)))))
        return s[idx]

    print(f"Обработано заявок: {len(times)}")
    print(f"Статусы: {dict(statuses)}")
    if times:
        print(f"parse+match+render, мс: min={min(times):.3f} p50={statistics.median(times):.3f} "
              f"p95={pct(times, 95):.3f} max={max(times):.3f}")
        print(f"parse, мс: p50={statistics.median(parse_times):.3f} p95={pct(parse_times, 95):.3f} max={max(parse_times):.3f}")
        print(f"match, мс: p50={statistics.median(match_times):.3f} p95={pct(match_times, 95):.3f} max={max(match_times):.3f}")


def replay_file(data_path: Path, calendar_path: Path, show: int = 10) -> None:
    messages = sorted(json.load(open(data_path, encoding="utf-8")), key=lambda m: m["id"])
    payload = json.load(open(calendar_path, encoding="utf-8-sig"))
    free = build_free_windows(payload.get("payload", payload))
    statuses = Counter()
    shown = 0
    # берём последние 30 дней от последнего сообщения
    last_dt = max(datetime.fromisoformat(m["date"]).astimezone(MSK) for m in messages)
    start = last_dt - timedelta(days=30)
    for m in messages:
        posted = datetime.fromisoformat(m["date"]).astimezone(MSK)
        if posted < start:
            continue
        if not is_offer_message(m["text"], m["sender_id"], m.get("reply_to")):
            continue
        d = evaluate_message(
            text=m["text"],
            posted_at=posted,
            message_id=m["id"],
            sender_id=m["sender_id"],
            reply_to=m.get("reply_to"),
            free_by_day=free,
        )
        statuses[d.status] += 1
        if d.status == "ok" and shown < show:
            shown += 1
            print("-" * 60)
            print(d.report_text)
    print("=" * 60)
    print(f"Период: {start:%d.%m.%Y} - {last_dt:%d.%m.%Y}; статусы: {dict(statuses)}")


def make_sample_decision(schedule: ScheduleCache) -> OfferDecision:
    """Берёт последнюю подходящую заявку из выгрузки для проверки формата отчёта."""
    data_path = ROOT / "data" / "topic_zameny_2m.json"
    messages = sorted(json.load(open(data_path, encoding="utf-8")), key=lambda m: m["id"])
    free = schedule.snapshot()
    for m in reversed(messages):
        posted = datetime.fromisoformat(m["date"]).astimezone(MSK)
        if not is_offer_message(m["text"], m["sender_id"], m.get("reply_to")):
            continue
        d = evaluate_message(
            text=m["text"], posted_at=posted, message_id=m["id"],
            sender_id=m["sender_id"], reply_to=m.get("reply_to"), free_by_day=free,
        )
        if d.status == "ok":
            return d
    return OfferDecision(message_id=0, posted_at=datetime.now(MSK), status="unparsed",
                         report_text="Нет подходящей заявки в выгрузке для примера.")


async def test_report(args: argparse.Namespace) -> None:
    if in_quiet_hours():
        print(f"Тихие часы {quiet_hours_text()}: тестовый отчёт не отправлен")
        return
    from config import load_config

    config = load_config()
    schedule = ScheduleCache()
    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("Сессия не авторизована — сначала выполните вход через login_flow.py")
        targets = parse_report_targets(os.getenv("REPORT_CHAT_ID", "me"))
        sample = make_sample_decision(schedule)
        text = (
            "🧪 ТЕСТ ОТЧЁТА бота замен (в группу ничего не отправлено)\n"
            f"Куда: REPORT_CHAT_ID={targets!r}; тема: {args.topic_id}; DRY-RUN\n\n"
            + sample.report_text
        )
        for target in targets:
            t0 = time.perf_counter()
            sent = await client.send_message(target, text)
            send_ms = (time.perf_counter() - t0) * 1000
            print(f"Отчёт отправлен в {target!r}: message_id={getattr(sent, 'id', '?')}, send={send_ms:.1f} мс")
    finally:
        await client.disconnect()


async def listen(args: argparse.Namespace) -> None:
    from config import load_config

    config = load_config()
    schedule = ScheduleCache()
    store = BotStore()
    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise SystemExit("Сессия не авторизована — сначала выполните вход через login_flow.py")
        me = await client.get_me()
        raw_chat = (os.getenv("ZAMENY_CHAT_ID") or os.getenv("MULTIBOT_TARGET_CHAT_ID") or "").strip()
        if not raw_chat:
            raise SystemExit("Не задан ZAMENY_CHAT_ID/MULTIBOT_TARGET_CHAT_ID в .env")
        chat_id = int(raw_chat)
        raw_topic = (os.getenv("ZAMENY_TOPIC_ID") or str(args.topic_id or "") or os.getenv("MULTIBOT_TARGET_TOPIC_ID") or "").strip()
        if not raw_topic:
            raise SystemExit("Не задан ZAMENY_TOPIC_ID/MULTIBOT_TARGET_TOPIC_ID в .env")
        topic_id = int(raw_topic)
        raw_indiv_topic = (
            os.getenv("MULTIBOT_INDIV_TOPIC_ID")
            or os.getenv("ZAMENY_INDIV_TOPIC_ID")
            or ""
        ).strip()
        indiv_topic_id: Optional[int] = None
        if raw_indiv_topic:
            try:
                indiv_topic_id = int(raw_indiv_topic)
            except ValueError as exc:
                raise SystemExit(
                    "MULTIBOT_INDIV_TOPIC_ID должен быть целым числом, "
                    f"получено: {raw_indiv_topic!r}"
                ) from exc
        report_targets = parse_report_targets(os.getenv("REPORT_CHAT_ID", "me"))
        reply_text = os.getenv("ZAMENY_REPLY_TEXT", "Могу взять").strip() or "Могу взять"
        report_all = env_bool("ZAMENY_REPORT_ALL_OFFERS", False)
        refresh_sec = int(os.getenv("ZAMENY_SCHEDULE_REFRESH_SEC", "300"))
        auto_reply = env_bool("ZAMENY_AUTO_REPLY", False)
        reply_with_details = env_bool("ZAMENY_REPLY_WITH_DETAILS", True)
        heartbeat_sec = int(os.getenv("ZAMENY_HEARTBEAT_SEC", "3600"))

        # Режим доступности Ксении: по свободным часам расписания (по умолчанию)
        # или по своим промежуткам по дням недели и часам.
        raw_avail_mode = (os.getenv("ZAMENY_AVAILABILITY_MODE") or MODE_SCHEDULE).strip().lower()
        custom_raw = (os.getenv("ZAMENY_CUSTOM_AVAILABILITY") or "").strip()
        custom_windows: Optional[dict[int, list[tuple[int, int]]]] = None
        availability_mode = MODE_SCHEDULE
        if raw_avail_mode == MODE_CUSTOM:
            if not custom_raw:
                raise SystemExit(
                    "ZAMENY_AVAILABILITY_MODE=custom, но не задан ZAMENY_CUSTOM_AVAILABILITY. "
                    "Пример: ZAMENY_CUSTOM_AVAILABILITY=\"пн 16:00-20:00; сб 10:00-15:00\""
                )
            try:
                custom_windows = parse_custom_text(custom_raw)
            except CustomAvailabilityError as exc:
                raise SystemExit(
                    f"Не удалось разобрать ZAMENY_CUSTOM_AVAILABILITY: {exc}. "
                    "Пример: \"пн 16:00-20:00; ср 16:00-20:00; сб 10:00-15:00\""
                ) from exc
            availability_mode = MODE_CUSTOM
        elif raw_avail_mode not in (MODE_SCHEDULE, "", "расписание"):
            raise SystemExit(
                "ZAMENY_AVAILABILITY_MODE должен быть 'schedule' или 'custom', "
                f"получено: {raw_avail_mode!r}"
            )

        raw_multibot_db = (
            os.getenv("MULTIBOT_DB_PATH") or "data/multibot.sqlite3"
        ).strip() or "data/multibot.sqlite3"
        multibot_db = Path(raw_multibot_db)
        if not multibot_db.is_absolute():
            multibot_db = ROOT / multibot_db
        multibot_notifier = MultibotNotifier(multibot_db)

        raw_subjects_env = (os.getenv("ZAMENY_SUBJECTS") or "").strip()
        env_subjects: Optional[set[str]] = None
        if raw_subjects_env:
            try:
                env_subjects = parse_subjects_env(raw_subjects_env)
            except ValueError as exc:
                raise SystemExit(
                    f"Не удалось разобрать ZAMENY_SUBJECTS: {exc}. "
                    "Укажи предметы через запятую, например: "
                    "ZAMENY_SUBJECTS=\"Scratch 1-2 класс, Python, Unity\""
                ) from exc
        raw_teacher_id = (os.getenv("ZAMENY_TEACHER_TG_ID") or "").strip()
        teacher_tg_id: Optional[int]
        if raw_teacher_id:
            try:
                teacher_tg_id = int(raw_teacher_id)
            except ValueError as exc:
                raise SystemExit(
                    "ZAMENY_TEACHER_TG_ID должен быть числовым Telegram ID, "
                    f"получено: {raw_teacher_id!r}"
                ) from exc
        else:
            teacher_tg_id = getattr(me, "id", None)

        if env_subjects is not None:
            subjects_source = "ZAMENY_SUBJECTS"
        elif (
            teacher_tg_id
            and multibot_notifier is not None
            and multibot_notifier._conn is not None
        ):
            subjects_source = f"multibot users.tracked_subjects[{teacher_tg_id}]"
        else:
            subjects_source = "все разрешённые предметы (БД/пользователь недоступны)"

        def subject_provider() -> Optional[set[str]]:
            if env_subjects is not None:
                return env_subjects
            if teacher_tg_id and multibot_notifier is not None:
                return multibot_notifier.tracked_subjects_for(int(teacher_tg_id))
            return None

        subjects_now = subject_provider()
        if subjects_now is None:
            subjects_now = set(ALLOWED_SUBJECTS)
        subjects_txt = format_subject_filter(subjects_now)

        def now_provider() -> datetime:
            return datetime.now(MSK)

        bot = ZamenyBot(
            client=client,
            schedule=schedule,
            store=store,
            chat_id=chat_id,
            topic_id=topic_id,
            indiv_topic_id=indiv_topic_id,
            report_target=report_targets,
            reply_text=reply_text,
            report_all_offers=report_all,
            auto_reply=auto_reply,
            reply_with_details=reply_with_details,
            multibot_notifier=multibot_notifier,
            availability_mode=availability_mode,
            custom_windows=custom_windows,
            subject_provider=subject_provider,
            now_provider=now_provider,
        )
        worker_task = asyncio.create_task(bot.worker())

        async def notify(text: str) -> None:
            if in_quiet_hours(now_provider()):
                log.info("Тихие часы %s: служебное уведомление не отправлено",
                         quiet_hours_text())
                return
            for target in report_targets:
                try:
                    await client.send_message(target, text)
                except Exception:  # noqa: BLE001
                    log.exception("Не удалось отправить служебное уведомление в %r", target)

        refresh_task = asyncio.create_task(schedule.refresh_loop(notify, refresh_sec))
        heartbeat_task = asyncio.create_task(bot.heartbeat_loop(heartbeat_sec)) if heartbeat_sec > 0 else None

        @client.on(events.NewMessage(chats=chat_id))
        async def _handler(event: events.NewMessage.Event) -> None:
            await bot.on_new_message(event)

        mode_txt = (
            "РАБОЧИЙ РЕЖИМ: автоответ в группу ВКЛЮЧЁН"
            if auto_reply else "DRY-RUN: в группу ничего не отправляется"
        )
        if availability_mode == MODE_CUSTOM and custom_windows:
            availability_txt = "🕓 свои промежутки: " + format_custom_availability(custom_windows)
        else:
            availability_txt = "📅 по свободным часам из расписания Тетрики"
        topics_log = str(topic_id)
        if indiv_topic_id is not None and indiv_topic_id != topic_id:
            topics_log += f" + {indiv_topic_id}"
        log.info(
            "Слушаю чат %s, темы %s. Аккаунт %s (@%s). Отчёты: %r. %s. Доступность: %s. "
            "Предметы: %s (источник: %s). Тихие часы: %s. Heartbeat: каждые %s сек.",
            chat_id, topics_log, getattr(me, "first_name", ""), getattr(me, "username", ""),
            report_targets, mode_txt, availability_txt, subjects_txt, subjects_source,
            quiet_hours_text(), heartbeat_sec,
        )
        if auto_reply:
            try:
                await notify(
                    "🚀 Бот замен: режим работы активирован\n"
                    f"• Отвечаю в группе на подходящие заявки ({subjects_txt})\n"
                    f"• Предметы: {subjects_source}\n"
                    f"• Доступность: {availability_txt}\n"
                    "• Учитываю запас ≥ 60 мин и бронирую взятые уроки\n"
                    f"• Тихие часы: {quiet_hours_text()} (ночью не пишу и не отвечаю)\n"
                    "• Отчёты по каждой заявке и heartbeat каждые "
                    f"{max(1, heartbeat_sec // 60)} мин\n"
                    f"• Отчёты приходят: {', '.join(str(t) for t in report_targets)}"
                )
            except Exception:  # noqa: BLE001
                log.exception("Не удалось отправить уведомление о запуске")

        # Догоняем сообщения, пришедшие пока бот был выключен (за последние 5 минут).
        if args.catch_up:
            try:
                cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
                catch_topics = [topic_id]
                if indiv_topic_id is not None and indiv_topic_id != topic_id:
                    catch_topics.append(indiv_topic_id)
                total_recent = 0
                for catch_topic in catch_topics:
                    recent = await client.get_messages(chat_id, limit=30, reply_to=catch_topic)
                    total_recent += len(recent)
                    for msg in reversed(recent):
                        if msg.date is None or msg.date < cutoff:
                            continue
                        if msg.out or not msg.text:
                            continue
                        rt = getattr(msg, "reply_to", None)
                        reply_to = None
                        if rt is not None:
                            top = getattr(rt, "reply_to_top_id", None)
                            mid = getattr(rt, "reply_to_msg_id", None)
                            reply_to = (
                                mid if (top == catch_topic and mid != catch_topic) else catch_topic
                            )
                        bot.queue.put_nowait(IncomingJob(
                            message_id=msg.id,
                            chat_id=chat_id,
                            topic_id=catch_topic,
                            sender_id=msg.sender_id,
                            reply_to=reply_to,
                            text=msg.text,
                            message_date=msg.date,
                            handler_wall=time.time(),
                            handler_mono=time.perf_counter(),
                            delivery_lag_ms=None,
                            allow_reply=False,
                        ))
                log.info("Догон: проверено последних сообщений: %s", total_recent)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось догнать пропущенные сообщения")

        if args.listen_seconds:
            await asyncio.sleep(args.listen_seconds)
        else:
            await client.run_until_disconnected()
        log.info("Итог сессии: обработано заявок %s, отправлено отчётов %s, ответов в группу %s, ошибок ответа %s, в очереди %s",
                 bot.processed, bot.reported, bot.replies_sent, bot.reply_errors, bot.queue.qsize())
    finally:
        for task in ("refresh_task", "worker_task", "heartbeat_task"):
            if task in locals() and locals()[task] is not None:
                locals()[task].cancel()
        await client.disconnect()
        if "multibot_notifier" in locals() and multibot_notifier is not None:
            multibot_notifier.close()
        store.close()


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(
        level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    ap = argparse.ArgumentParser(description="Бот замен Тетрики (автоответ в группу по ZAMENY_AUTO_REPLY=1)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--listen", action="store_true", help="слушать новые сообщения (режим задаётся ZAMENY_AUTO_REPLY)")
    g.add_argument("--test-report", action="store_true", help="отправить тестовый отчёт в REPORT_CHAT_ID и выйти")
    g.add_argument("--benchmark", action="store_true", help="замерить скорость разбора/подбора на выгрузке")
    g.add_argument("--replay-file", nargs="?", const=str(ROOT / "data" / "topic_zameny_2m.json"),
                   help="прогнать выгрузку локально и показать примеры отчётов")
    ap.add_argument("--topic-id", type=int, default=0)
    ap.add_argument("--listen-seconds", type=int, default=0, help="для теста: слушать N секунд и выйти")
    ap.add_argument("--no-catch-up", dest="catch_up", action="store_false", help="не догонять сообщения за последние 5 минут")
    ap.add_argument("--data", default=str(ROOT / "data" / "topic_zameny_2m.json"))
    ap.add_argument("--calendar", default=str(DEFAULT_SNAPSHOT))
    args = ap.parse_args()
    if args.benchmark:
        benchmark(Path(args.data), Path(args.calendar))
    elif args.replay_file:
        replay_file(Path(args.replay_file), Path(args.calendar))
    elif args.test_report:
        asyncio.run(test_report(args))
    elif args.listen:
        asyncio.run(listen(args))
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
