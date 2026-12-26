"""Мониторинг замен внутри мультибота (@TetrikaLesson_bot).

Для каждого пользователя, который прошёл онбординг и подключил и Telegram,
и Тетрику, мультибот поднимает персональный воркер:

* Telethon-клиент на зашифрованной сессии пользователя из БД;
* читает тему замен целевого чата от имени человека;
* разбирает заявки и проверяет доступность по настройкам пользователя
  (предметы `tracked_subjects`, режим `availability_mode`, свои промежутки);
* если заявка подходит и автоответ разрешён — отвечает в группу от имени
  пользователя и бронирует интервал в его персональной БД;
* все уведомления и отчёты кладёт в общую таблицу `notifications` мультибота:
  пользователю — `kind='offer'` (Ксении — все заявки без фильтра доступности),
  администраторам — `kind='report'` (дублирование отчётов), heartbeat — `kind='heartbeat'`.
  Дальше их отправляет штатный диспетчер мультибота (с тихими часами 22:00–08:00).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from telethon import events

import delivery_rules as rules
from match_ksenia import ALLOWED_SUBJECTS
from offer_kinds import decision_offer_kind_info, format_kind_filter
from offer_parser import MSK
from offer_slots import (
    UserSlot,
    format_slot_summary,
    format_slots_summary,
    slot_label,
    slot_source_title,
)

from .availability_service import FreeByDay, UserFreeWindowsCache
from .config import Settings
from .crypto import SecretBox
from .db import Database, User
from .telegram_auth import display_name, make_client
from zameny_bot import (  # корневой модуль рабочей логики
    BotStore,
    IncomingJob,
    MultibotNotifier,
    ZamenyBot,
    format_subject_filter,
    make_incoming_job,
)

log = logging.getLogger("multibot.zameny")


# ---------------------------------------------------------------------------
# Настройки воркера (из .env мультибота, со старыми именами для совместимости)
# ---------------------------------------------------------------------------


def _env_opt_bool(name: str) -> Optional[bool]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_bool(name: str, default: bool) -> bool:
    value = _env_opt_bool(name)
    return default if value is None else value


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        log.warning("%s должен быть числом, получено %r — беру %s", name, raw, default)
        return default


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        log.warning("%s должен быть числом, получено %r — беру %s", name, raw, default)
        return default


@dataclass(frozen=True)
class WorkerConfig:
    enabled: bool
    topic_id: int
    reply_text: str
    reply_with_details: bool
    auto_reply_override: Optional[bool]
    heartbeat_sec: int
    admin_digest_sec: int
    schedule_refresh_sec: int
    catch_up: bool
    scan_interval_sec: float
    store_dir: Path
    admin_ids: tuple[int, ...]
    indiv_topic_id: Optional[int] = None


def load_worker_config(settings: Settings) -> WorkerConfig:
    raw_topic = (
        os.getenv("MULTIBOT_TARGET_TOPIC_ID")
        or os.getenv("ZAMENY_TOPIC_ID")
        or ""
    ).strip()
    if not raw_topic:
        raise SystemExit("Не задан MULTIBOT_TARGET_TOPIC_ID (id темы замен) в .env")
    try:
        topic_id = int(raw_topic)
    except ValueError:
        raise SystemExit(
            f"MULTIBOT_TARGET_TOPIC_ID должен быть целым числом, получено {raw_topic!r}"
        )

    reply_text = (
        os.getenv("MULTIBOT_REPLY_TEXT")
        or os.getenv("ZAMENY_REPLY_TEXT")
        or "Могу взять"
    ).strip() or "Могу взять"

    details = _env_opt_bool("MULTIBOT_REPLY_WITH_DETAILS")
    if details is None:
        details = _env_opt_bool("ZAMENY_REPLY_WITH_DETAILS")
    if details is None:
        details = True

    auto_override = _env_opt_bool("MULTIBOT_ZAMENY_AUTO_REPLY")
    if auto_override is None:
        auto_override = _env_opt_bool("ZAMENY_AUTO_REPLY")

    heartbeat = _env_int(
        "MULTIBOT_HEARTBEAT_SEC",
        _env_int("ZAMENY_HEARTBEAT_SEC", 3600),
    )
    admin_digest = _env_int(
        "MULTIBOT_ADMIN_DIGEST_SEC",
        _env_int("MULTIBOT_ADMIN_HEARTBEAT_SEC", 3600),
    )
    refresh = _env_int(
        "MULTIBOT_SCHEDULE_REFRESH_SEC",
        _env_int("ZAMENY_SCHEDULE_REFRESH_SEC", 300),
    )
    indiv_topic_id = getattr(settings, "indiv_topic_id", None)
    if indiv_topic_id is None:
        raw_indiv = (
            os.getenv("MULTIBOT_INDIV_TOPIC_ID")
            or os.getenv("ZAMENY_INDIV_TOPIC_ID")
            or ""
        ).strip()
        if raw_indiv:
            try:
                indiv_topic_id = int(raw_indiv)
            except ValueError:
                log.warning(
                    "MULTIBOT_INDIV_TOPIC_ID должен быть числом, получено %r — отключаю тему",
                    raw_indiv,
                )
                indiv_topic_id = None
    return WorkerConfig(
        enabled=_env_bool("MULTIBOT_ZAMENY_ENABLED", True),
        topic_id=topic_id,
        reply_text=reply_text,
        reply_with_details=details,
        auto_reply_override=auto_override,
        heartbeat_sec=heartbeat,
        admin_digest_sec=max(60, admin_digest),
        schedule_refresh_sec=refresh,
        catch_up=_env_bool("MULTIBOT_ZAMENY_CATCH_UP", True),
        scan_interval_sec=max(10.0, _env_float("MULTIBOT_ZAMENY_SCAN_SEC", 60.0)),
        store_dir=settings.db_path.parent / "zameny",
        admin_ids=tuple(settings.admin_ids),
        indiv_topic_id=indiv_topic_id,
    )


# ---------------------------------------------------------------------------
# Расписание пользователя через общий кэш мультибота (сессия/токены из БД)
# ---------------------------------------------------------------------------


def _snapshot_to_json(free: FreeByDay) -> str:
    data = {
        day.isoformat(): [[start.isoformat(), end.isoformat()] for start, end in windows]
        for day, windows in sorted(free.items())
    }
    return json.dumps(data, ensure_ascii=False)


def _snapshot_from_json(raw: str) -> FreeByDay:
    data = json.loads(raw)
    out: FreeByDay = {}
    if not isinstance(data, dict):
        return out
    for day_txt, windows in data.items():
        try:
            day = date.fromisoformat(day_txt)
        except ValueError:
            continue
        parsed: list[tuple[datetime, datetime]] = []
        for item in windows or []:
            try:
                start = datetime.fromisoformat(item[0]).astimezone(MSK)
                end = datetime.fromisoformat(item[1]).astimezone(MSK)
            except (TypeError, ValueError, IndexError):
                continue
            if end > start:
                parsed.append((start, end))
        if parsed:
            out[day] = parsed
    return out


class UserScheduleAdapter:
    """Синхронный snapshot для ZamenyBot + фоновое обновление из Тетрики."""

    def __init__(
        self,
        cache: UserFreeWindowsCache,
        tg_user_id: int,
        snapshot_path: Path,
        *,
        min_interval_sec: float = 60.0,
    ) -> None:
        self.cache = cache
        self.tg_user_id = int(tg_user_id)
        self.snapshot_path = snapshot_path
        self.min_interval_sec = min_interval_sec
        self._free: FreeByDay = {}
        self._updated_at: Optional[datetime] = None
        self._error: Optional[str] = None
        self._last_attempt = 0.0
        self._lock = threading.Lock()
        self._load_snapshot()

    def _load_snapshot(self) -> None:
        try:
            if self.snapshot_path.exists():
                raw = self.snapshot_path.read_text(encoding="utf-8")
                loaded = _snapshot_from_json(raw)
                if loaded:
                    with self._lock:
                        self._free = loaded
                    log.info(
                        "Расписание пользователя %s загружено из кэша: дней %s",
                        self.tg_user_id,
                        len(loaded),
                    )
        except Exception:  # noqa: BLE001
            log.exception("Не удалось загрузить кэш расписания %s", self.snapshot_path)

    def _save_snapshot(self) -> None:
        try:
            self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = _snapshot_to_json(self._free)
            self.snapshot_path.write_text(payload, encoding="utf-8")
        except Exception:  # noqa: BLE001
            log.exception("Не удалось сохранить кэш расписания %s", self.snapshot_path)

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._free)

    def health(self) -> dict[str, Any]:
        with self._lock:
            return {
                "updated_at": self._updated_at,
                "refresh_error": self._error,
                "days": len(self._free),
            }

    async def ensure_fresh(
        self, *, force: bool = False, max_age: Optional[float] = None
    ) -> float:
        now = time.monotonic()
        limit = self.min_interval_sec if max_age is None else max_age
        with self._lock:
            if not force and (now - self._last_attempt) < limit:
                return 0.0
            self._last_attempt = now
        t0 = time.perf_counter()
        try:
            free, err = await self.cache.get(self.tg_user_id, force=True)
        except Exception as exc:  # noqa: BLE001
            free, err = None, f"{type(exc).__name__}: {exc}"
        elapsed_ms = (time.perf_counter() - t0) * 1000
        saved = False
        with self._lock:
            if free is not None:
                self._free = dict(free)
                self._updated_at = datetime.now(MSK)
                self._error = None
                saved = True
            else:
                self._error = err or "не удалось получить расписание Тетрики"
        if saved:
            await asyncio.to_thread(self._save_snapshot)
        return elapsed_ms


# ---------------------------------------------------------------------------
# Outbox-адаптер: пользователю — offer, админам — report
# ---------------------------------------------------------------------------


class OutboxNotifier:
    """Совместим с ZamenyBot.multibot_notifier, но пишет в БД мультибота напрямую."""

    def __init__(
        self,
        db: Database,
        *,
        user_id: int,
        admin_ids: Iterable[int] = (),
        allowed_subjects: Iterable[str] = ALLOWED_SUBJECTS,
    ) -> None:
        self.db = db
        self.user_id = int(user_id)
        self.admin_ids = tuple(dict.fromkeys(int(x) for x in admin_ids))
        self.allowed_subjects = tuple(allowed_subjects)

    def enqueue_offer(self, d: Any) -> int:
        if d.status not in {"ok", "rejected", "unparsed", "excluded"}:
            return 0
        inserted = 0
        try:
            offer_subjects = sorted(
                {
                    str(s)
                    for s in (getattr(d, "subjects", None) or {})
                    if str(s) in self.allowed_subjects
                }
            )
            availability = MultibotNotifier._availability_from_decision(d)
            offer_kinds, has_increased_rate = decision_offer_kind_info(d)
            is_indiv = bool(getattr(d, "is_indiv", False))
            payload_obj: dict[str, Any] = {
                "message_id": d.message_id,
                "status": d.status,
                "subjects": offer_subjects,
                "is_indiv": is_indiv,
            }
            if availability is not None:
                payload_obj["availability"] = availability
            if offer_kinds:
                # Для повторной проверки типа/выплаты при доставке, если
                # пользователь поменял фильтр, пока уведомление ждало очереди.
                payload_obj["offer_kinds"] = offer_kinds
                payload_obj["increased_rate"] = has_increased_rate
            payload = json.dumps(payload_obj, ensure_ascii=False)
            subject_txt = ", ".join(offer_subjects) or None

            user = self.db.get_user(self.user_id)
            if user is not None and not user.bot_enabled_value:
                # Пользователь выключил бота: ни заявок ему, ни отчётов админам.
                return 0
            always = rules.is_always_notified_user(self.user_id)
            excluded_kinds = getattr(d, "excluded_kinds", None) or {}
            user_got = False
            if user is not None:
                should_user = False
                if is_indiv and not user.indiv_enabled_value:
                    # Пользователь выключил тему индивидуальных занятий.
                    should_user = False
                elif not user.slots:
                    # Пустой список слотов — заявки пользователю не подходят.
                    should_user = False
                elif always:
                    # Ксения и другие получатели «всех заявок»: без фильтра
                    # по предметам и доступности, включая excluded/unparsed.
                    # Но если заявка отсеяна пользовательским фильтром типов
                    # замен, не присылаем её даже такому получателю.
                    should_user = not (d.status == "excluded" and bool(excluded_kinds))
                elif d.status != "excluded" and offer_subjects:
                    tracked = set(user.tracked_subjects_list)
                    matched = any(s in tracked for s in offer_subjects)
                    if matched and user.notify_scope_value == "success" and d.status != "ok":
                        matched = False
                    should_user = matched
                if should_user:
                    if self.db.enqueue_notification(
                        self.user_id,
                        d.report_text,
                        kind="offer",
                        subject=subject_txt,
                        payload=payload,
                        dedupe_key=f"offer:{d.message_id}:{d.status}",
                    ):
                        inserted += 1
                        user_got = True

            for admin_id in self.admin_ids:
                if admin_id == self.user_id and user_got:
                    continue
                if self.db.enqueue_notification(
                    admin_id,
                    d.report_text,
                    kind="report",
                    subject=subject_txt,
                    payload=None,
                    dedupe_key=f"report:{d.message_id}:{d.status}",
                ):
                    inserted += 1
        except Exception:  # noqa: BLE001
            log.exception("Ошибка постановки уведомления по заявке #%s", getattr(d, "message_id", "?"))
        return inserted


# ---------------------------------------------------------------------------
# Воркер пользователя
# ---------------------------------------------------------------------------


def _auto_reply_value(user: User, config: WorkerConfig) -> bool:
    if not user.bot_enabled_value:
        return False
    if config.auto_reply_override is not None:
        return bool(config.auto_reply_override)
    return bool(user.auto_reply)


class _WorkerZamenyBot(ZamenyBot):
    """ZamenyBot, который перед каждой заявкой обновляет настройки и расписание."""

    def __init__(
        self,
        *,
        adapter: UserScheduleAdapter,
        db: Database,
        user_id: int,
        config: WorkerConfig,
        **kwargs: Any,
    ) -> None:
        super().__init__(schedule=adapter, **kwargs)  # type: ignore[arg-type]
        self.adapter = adapter
        self.db = db
        self.user_id = int(user_id)
        self.worker_config = config

    def _refresh_settings(self) -> None:
        user = self.db.get_user(self.user_id)
        if user is None:
            return
        self.availability_mode = user.availability_mode_value
        self.custom_windows = user.custom_windows
        self.auto_reply = _auto_reply_value(user, self.worker_config)
        self.allowed_kinds = set(user.offer_kinds_list)
        self.increased_only = user.offer_increased_only_value
        self.user_slots = list(user.slots)
        self.set_indiv_enabled(
            bool(self.worker_config.indiv_topic_id) and user.indiv_enabled_value
        )

    async def on_new_message(self, event: events.NewMessage.Event) -> None:
        try:
            await asyncio.to_thread(self._refresh_settings)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось обновить настройки перед сообщением")
        await super().on_new_message(event)

    async def process_job(self, job: IncomingJob) -> Any:
        self._refresh_settings()
        current = await asyncio.to_thread(self.db.get_user, self.user_id)
        if current is None or not current.bot_enabled_value:
            # Пока шла обработка, пользователь выключил бота — ничего не отвечаем.
            return None
        indiv_topic = self.worker_indiv_topic_id
        if (
            indiv_topic is not None
            and indiv_topic != self.topic_id
            and job.topic_id == indiv_topic
            and not current.indiv_enabled_value
        ):
            # Тема индивидуальных занятий выключена пользователем.
            return None
        try:
            existing_winner = await asyncio.to_thread(
                self.db.get_reply_slot, job.message_id
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "Не удалось проверить очередь ответов по #%s", job.message_id
            )
            existing_winner = None
        if existing_winner is not None:
            log.info(
                "Заявка #%s уже обработана в очереди ответов (педагог %s, статус %s) — "
                "пользователь %s не обрабатывает",
                job.message_id,
                existing_winner.get("tg_user_id"),
                existing_winner.get("status"),
                self.user_id,
            )
            return None
        try:
            exists = await asyncio.to_thread(self.store.exists, job.message_id)
        except Exception:  # noqa: BLE001
            exists = False
        if not exists:
            try:
                await self.adapter.ensure_fresh()
            except Exception:  # noqa: BLE001
                log.exception("Не удалось обновить расписание перед заявкой #%s", job.message_id)
        return await super().process_job(job)

    async def _begin_reply(self, job: IncomingJob, d: Any) -> Optional[str]:
        """Атомарно занимает ответ на заявку за этим пользователем в БД мультибота."""
        try:
            won, existing_user = await asyncio.to_thread(
                self.db.claim_reply_slot, job.message_id, self.user_id, job.topic_id
            )
        except Exception as exc:  # noqa: BLE001
            log.exception(
                "Не удалось занять ответ по #%s в очереди (пользователь %s)",
                job.message_id, self.user_id,
            )
            return f"ошибка очереди ответов: {type(exc).__name__}: {exc}"
        if won:
            return None
        if existing_user == self.user_id:
            return "ответ по этой заявке уже был зарезервирован"
        if existing_user is not None:
            return f"заявку уже взял другой педагог в очереди (id {existing_user})"
        return "заявку уже взял другой педагог в очереди"

    async def _finish_reply(
        self,
        job: IncomingJob,
        d: Any,
        *,
        reply_message_id: Optional[int] = None,
        error: Optional[str] = None,
    ) -> None:
        try:
            await asyncio.to_thread(
                self.db.finish_reply_slot,
                job.message_id,
                self.user_id,
                status="failed" if error else "sent",
                reply_message_id=reply_message_id,
                error=error,
            )
        except Exception:  # noqa: BLE001
            log.exception(
                "Не удалось сохранить итог очереди ответов по #%s", job.message_id
            )


class UserZamenyWorker:
    """Один пользователь: Telethon-сессия → чтение темы → ответы → outbox."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        box: SecretBox,
        user_id: int,
        free_cache: UserFreeWindowsCache,
        config: WorkerConfig,
        *,
        event_sink: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.box = box
        self.user_id = int(user_id)
        self.free_cache = free_cache
        self.config = config
        self.event_sink = event_sink
        self.client: Any = None
        self.me: Any = None
        self.store: Optional[BotStore] = None
        self.adapter: Optional[UserScheduleAdapter] = None
        self.bot: Optional[_WorkerZamenyBot] = None
        self._hb_processed = 0
        self._hb_replies = 0
        self._hb_errors = 0

    # -- helpers -----------------------------------------------------------

    def _subjects(self) -> Optional[set[str]]:
        user = self.db.get_user(self.user_id)
        if user is None:
            return None
        return set(user.tracked_subjects_list)

    def _report_targets(self) -> list[int]:
        """Кому дублировать служебные сообщения и heartbeat: админы + «все заявки»."""
        targets: list[int] = []
        for admin_id in self.config.admin_ids:
            if admin_id not in targets:
                targets.append(admin_id)
        for uid in sorted(rules.always_notify_user_ids()):
            if uid not in targets:
                targets.append(uid)
        if not targets:
            targets.append(self.user_id)
        return targets

    def _service_targets(self) -> list[int]:
        targets = [self.user_id]
        for uid in self._report_targets():
            if uid not in targets:
                targets.append(uid)
        return targets

    def _enqueue_targets(
        self,
        body: str,
        *,
        kind: str,
        dedupe_key: Optional[str],
        targets: Optional[Iterable[int]] = None,
    ) -> int:
        added = 0
        for target in (targets if targets is not None else self._report_targets()):
            try:
                target_user = self.db.get_user(target)
                if target_user is not None and not target_user.bot_enabled_value:
                    continue
                if self.db.enqueue_notification(
                    target, body, kind=kind, dedupe_key=dedupe_key
                ):
                    added += 1
            except Exception:  # noqa: BLE001
                log.exception("Не удалось поставить %s для %s", kind, target)
        return added

    def _audit(self, action: str, details: str = "") -> None:
        try:
            self.db.audit(self.user_id, action, details)
        except Exception:  # noqa: BLE001
            log.exception("Не удалось записать аудит %s для %s", action, self.user_id)

    def _availability_text(self, bot: _WorkerZamenyBot) -> str:
        slots = getattr(bot, "user_slots", None)
        if slots is not None:
            if not slots:
                return "слоты не настроены (заявки не обрабатываются)"
            return format_slots_summary(slots)
        if bot.availability_mode == "custom" and bot.custom_windows:
            from availability import format_custom_availability

            return "🕓 свои промежутки: " + format_custom_availability(bot.custom_windows)
        return "📅 по свободным часам из расписания Тетрики"

    def _slots_lines(self, slots: Optional[list[UserSlot]]) -> Optional[list[str]]:
        if slots is None:
            return None
        if not slots:
            return ["• Слоты поиска замен: не настроены — заявки не обрабатываются"]
        lines = [f"• Слоты поиска замен ({len(slots)}):"]
        for idx, slot in enumerate(slots, 1):
            lines.append(f"   – {slot_label(slot, idx)}: {format_slot_summary(slot)}")
        return lines

    def _mode_text(self, bot: _WorkerZamenyBot) -> str:
        if bot.auto_reply:
            return "РАБОЧИЙ РЕЖИМ: автоответ в группу ВКЛЮЧЁН"
        return "DRY-RUN: в группу ничего не отправляется"

    def _service_start_text(self, bot: _WorkerZamenyBot) -> str:
        subjects_txt = format_subject_filter(bot.allowed_subjects_now())
        username = getattr(self.me, "username", "") or ""
        account_txt = display_name(self.me) + (f" (@{username})" if username else "")
        slots_lines = self._slots_lines(getattr(bot, "user_slots", None))
        topics_txt = f"тема {self.config.topic_id}"
        if bot.indiv_topic_id is not None:
            topics_txt += f" + тема {bot.indiv_topic_id} (индивидуальные)"
        elif self.config.indiv_topic_id is not None:
            topics_txt += " (индивидуальные выключены)"
        lines = [
            "🚀 Бот замен: мониторинг запущен",
            f"• Аккаунт: {account_txt}",
            f"• Чат: {self.settings.target_chat_id}, {topics_txt}",
            f"• {self._mode_text(bot)}",
            f"• Отвечаю в группе на подходящие заявки ({subjects_txt})",
        ]
        if slots_lines is not None:
            lines.extend(slots_lines)
        else:
            lines.append(
                f"• Типы замен: {format_kind_filter(bot.allowed_kinds, bot.increased_only)}"
            )
            lines.append(f"• Доступность: {self._availability_text(bot)}")
        lines.extend(
            [
                "• Учитываю запас ≥ 60 мин и бронирую взятые уроки",
                f"• Тихие часы: {rules.quiet_hours_text()} (ночью не пишу и не отвечаю)",
                f"• Отчёты по каждой заявке и heartbeat каждые "
                f"{max(1, self.config.heartbeat_sec // 60)} мин — в @TetrikaLesson_bot",
            ]
        )
        return "\n".join(lines)

    async def _heartbeat_text(self, bot: _WorkerZamenyBot) -> str:
        now = datetime.now(MSK)
        health = self.adapter.health() if self.adapter is not None else {}
        problems: list[str] = []
        if self.client is None or not getattr(self.client, "is_connected", lambda: False)():
            problems.append("Telegram: нет соединения")
        refresh_error = health.get("refresh_error")
        updated = health.get("updated_at")
        age_min = (now - updated).total_seconds() / 60 if updated else None
        user_slots = getattr(bot, "user_slots", None)
        if user_slots is not None:
            custom_mode = bool(user_slots) and all(
                s.source_value == "custom" for s in user_slots
            )
            if not user_slots:
                problems.append("слоты поиска замен не настроены — заявки не обрабатываются")
        else:
            custom_mode = bot.availability_mode == "custom" and bool(bot.custom_windows)
        if not custom_mode:
            if refresh_error:
                problems.append(f"Тетрика: {refresh_error}")
            elif updated is None or age_min is None or age_min > 15:
                age_txt = f"{age_min:.0f} мин" if age_min is not None else "никогда"
                problems.append(f"Тетрика: расписание давно не обновлялось ({age_txt} назад)")

        hour_processed = bot.processed - self._hb_processed
        hour_replies = bot.replies_sent - self._hb_replies
        hour_errors = bot.reply_errors - self._hb_errors
        self._hb_processed, self._hb_replies, self._hb_errors = (
            bot.processed, bot.replies_sent, bot.reply_errors,
        )
        username = getattr(self.me, "username", "") or "?"
        account_txt = display_name(self.me) + (f" (@{username})" if username else "")
        if problems:
            lines = [
                "⚠️ Бот замен: есть проблемы",
                f"🕒 {now:%d.%m %H:%M} МСК",
                f"• Аккаунт: {account_txt}",
                "❗ " + "; ".join(problems),
            ]
        else:
            lines = [
                "💚 Бот замен работает штатно",
                f"🕒 {now:%d.%m %H:%M} МСК",
                f"• Аккаунт: {account_txt}",
                f"• Telegram: на связи (@{username})",
            ]
            if custom_mode:
                lines.append("• Тетрика: используется режим «свои промежутки» (расписание не нужно)")
            else:
                lines.append(
                    f"• Тетрика: доступ в порядке, расписание обновлено "
                    f"{age_min:.0f} мин назад (дней с окнами: {health.get('days', 0)})"
                )
        lines.append(
            f"• За последний час: заявок {hour_processed}, ответов в группу {hour_replies}, "
            f"ошибок ответа {hour_errors}"
        )
        allowed_now = bot.allowed_subjects_now()
        if allowed_now == set(ALLOWED_SUBJECTS):
            lines.append("• Предметы: все 10 направлений")
        else:
            lines.append("• Предметы: " + format_subject_filter(allowed_now))
        slots_lines = self._slots_lines(user_slots)
        if slots_lines is not None:
            lines.extend(slots_lines)
        else:
            lines.append(
                f"• Типы замен: {format_kind_filter(bot.allowed_kinds, bot.increased_only)}"
            )
            lines.append(f"• Доступность: {self._availability_text(bot)}")
        hours_up = (now - bot.started_at).total_seconds() / 3600
        lines.append(
            f"• Всего с запуска ({hours_up:.1f} ч): заявок {bot.processed}, "
            f"ответов {bot.replies_sent}, ошибок {bot.reply_errors}"
        )
        lines.append(f"• Режим: {self._mode_text(bot)}")
        if self.config.indiv_topic_id is not None:
            if bot.indiv_topic_id is not None:
                lines.append(
                    f"• Индивидуальные замены: ✅ включены (тема {bot.indiv_topic_id})"
                )
            else:
                lines.append("• Индивидуальные замены: ⬜ выключены")
        lines.append(f"• Тихие часы: {rules.quiet_hours_text()}")
        return "\n".join(lines)

    def status_summary(self) -> str:
        """Короткая строка для админской сводки по всем пользователям."""
        user = self.db.get_user(self.user_id)
        if user is None:
            return f"• {self.user_id}: профиль не найден"
        username = getattr(self.me, "username", "") if self.me is not None else ""
        account = (
            display_name(self.me) + (f" (@{username})" if username else "")
            if self.me is not None
            else (user.tg_account_name or user.username or "аккаунт не подключён")
        )
        if self.bot is None or self.me is None:
            return f"• {account} · id {self.user_id}: воркер запускается/переподключается"
        bot = self.bot
        health = self.adapter.health() if self.adapter is not None else {}
        updated = health.get("updated_at")
        age_txt = (
            f"{(datetime.now(MSK) - updated).total_seconds() / 60:.0f} мин назад"
            if updated
            else "не обновлялось"
        )
        schedule = (
            f"ошибка: {health.get('refresh_error')}"
            if health.get("refresh_error")
            else f"ок, {age_txt}"
        )
        subjects = bot.allowed_subjects_now()
        subjects_txt = (
            "все 10" if subjects == set(ALLOWED_SUBJECTS) else str(len(subjects))
        )
        hours_up = (datetime.now(MSK) - bot.started_at).total_seconds() / 3600
        slots_txt = format_slots_summary(user.slots) if user.slots else "слоты не настроены"
        return (
            f"• {account} · id {self.user_id}\n"
            f"   режим: {'автоответ' if bot.auto_reply else 'dry-run'}; "
            f"предметы: {subjects_txt}; слоты: {slots_txt}\n"
            f"   заявок {bot.processed}, ответов {bot.replies_sent}, "
            f"ошибок {bot.reply_errors}; в работе {hours_up:.1f} ч; расписание: {schedule}\n"
            f"   уведомления: {'все сообщения' if user.notify_scope_value == 'all' else 'только успешные'}; "
            f"ежечасный отчёт: {'вкл' if user.notify_heartbeat_enabled else 'выкл'}; "
            f"индивидуальные: {'вкл' if user.indiv_enabled_value else 'выкл'}; "
            f"бот: {'вкл' if user.bot_enabled_value else 'выкл'}"
        )

    # -- loops -------------------------------------------------------------

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(max(30, self.config.schedule_refresh_sec))
            try:
                assert self.adapter is not None
                ms = await self.adapter.ensure_fresh(force=True)
                health = self.adapter.health()
                if health.get("refresh_error"):
                    log.warning(
                        "Расписание Тетрики пользователя %s: %s",
                        self.user_id, health.get("refresh_error"),
                    )
                else:
                    log.info(
                        "Расписание пользователя %s обновлено за %.0f мс (дней: %s)",
                        self.user_id, ms, health.get("days", 0),
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка обновления расписания пользователя %s", self.user_id)

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(max(60, self.config.heartbeat_sec))
            try:
                if rules.in_quiet_hours():
                    log.info(
                        "Тихие часы %s: heartbeat пользователя %s не отправлен",
                        rules.quiet_hours_text(), self.user_id,
                    )
                    continue
                if self.bot is None:
                    continue
                user = await asyncio.to_thread(self.db.get_user, self.user_id)
                if user is None or not user.bot_enabled_value:
                    log.info(
                        "Бот выключен пользователем %s — heartbeat пропускаю",
                        self.user_id,
                    )
                    continue
                if not user.notify_heartbeat_enabled:
                    log.info(
                        "Ежечасный отчёт для пользователя %s выключен — пропускаю",
                        self.user_id,
                    )
                    continue
                body = await self._heartbeat_text(self.bot)
                now = datetime.now(MSK)
                await asyncio.to_thread(
                    self._enqueue_targets, body,
                    kind="heartbeat",
                    dedupe_key=f"heartbeat:{self.user_id}:{now:%Y%m%d%H}",
                    targets=[self.user_id],
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка heartbeat пользователя %s", self.user_id)

    # -- main --------------------------------------------------------------

    async def run(self) -> bool:
        """Запускает мониторинг. False — сессия/доступ не готовы (нет смысла спешить с ретраем)."""
        user = await asyncio.to_thread(self.db.get_user, self.user_id)
        if user is None or not user.has_telegram:
            log.info("Мониторинг замен: у пользователя %s нет Telegram-сессии", self.user_id)
            return False
        if not user.bot_enabled_value:
            log.info("Мониторинг замен: бот выключен пользователем %s", self.user_id)
            return True
        session = self.box.decrypt(user.tg_session_enc or "")
        if not session:
            log.warning("Мониторинг замен: не удалось расшифровать сессию пользователя %s", self.user_id)
            return False

        client = make_client(self.settings, session)
        await client.connect()
        tasks: list[asyncio.Task] = []
        try:
            if not await client.is_user_authorized():
                log.warning(
                    "Мониторинг замен: сессия пользователя %s не авторизована", self.user_id
                )
                return False
            me = await client.get_me()
            self.client = client
            self.me = me

            store_dir = self.config.store_dir
            store_dir.mkdir(parents=True, exist_ok=True)
            store = await asyncio.to_thread(
                BotStore, store_dir / f"zameny_worker_{self.user_id}.sqlite3"
            )
            self.store = store
            adapter = UserScheduleAdapter(
                self.free_cache,
                self.user_id,
                store_dir / f"calendar_{self.user_id}.json",
            )
            self.adapter = adapter
            initial_ms = await adapter.ensure_fresh(force=True)
            health = adapter.health()
            if health.get("refresh_error"):
                log.warning(
                    "Мониторинг замен: расписание пользователя %s пока не получено: %s",
                    self.user_id, health.get("refresh_error"),
                )

            notifier = OutboxNotifier(
                self.db, user_id=self.user_id, admin_ids=self.config.admin_ids
            )
            bot = _WorkerZamenyBot(
                adapter=adapter,
                db=self.db,
                user_id=self.user_id,
                config=self.config,
                client=client,
                store=store,
                chat_id=self.settings.target_chat_id,
                topic_id=self.config.topic_id,
                indiv_topic_id=(
                    self.config.indiv_topic_id if user.indiv_enabled_value else None
                ),
                report_target=["me"],
                reply_text=self.config.reply_text,
                report_all_offers=True,
                send_reports=False,
                auto_reply=_auto_reply_value(user, self.config),
                reply_with_details=self.config.reply_with_details,
                multibot_notifier=notifier,
                availability_mode=user.availability_mode_value,
                custom_windows=user.custom_windows,
                subject_provider=self._subjects,
                user_slots=list(user.slots),
                now_provider=lambda: datetime.now(MSK),
            )
            self.bot = bot
            self._audit(
                "zameny_worker_started",
                f"chat={self.settings.target_chat_id} topic={self.config.topic_id} "
                f"indiv_topic={self.config.indiv_topic_id if user.indiv_enabled_value else 'off'} "
                f"mode={'auto' if bot.auto_reply else 'dry-run'} "
                f"availability={self._availability_text(bot)}",
            )
            tasks.append(asyncio.create_task(bot.worker(), name=f"worker-{self.user_id}"))
            tasks.append(asyncio.create_task(self._refresh_loop(), name=f"refresh-{self.user_id}"))
            if self.config.heartbeat_sec > 0:
                tasks.append(asyncio.create_task(self._heartbeat_loop(), name=f"hb-{self.user_id}"))

            @client.on(events.NewMessage(chats=self.settings.target_chat_id))
            async def _handler(event: events.NewMessage.Event) -> None:
                if self.event_sink is not None:
                    try:
                        self.event_sink(event)
                    except Exception:  # noqa: BLE001
                        log.exception("Ошибка передачи сообщения в общую очередь ответов")
                else:
                    await bot.on_new_message(event)

            topics_txt = str(self.config.topic_id)
            if bot.indiv_topic_id is not None:
                topics_txt += f" + {bot.indiv_topic_id}"
            log.info(
                "Мониторинг замен: пользователь %s (@%s), чат %s, темы %s. %s. Доступность: %s. "
                "Предметы: %s. Тихие часы: %s. Расписание: %.0f мс.",
                self.user_id,
                getattr(me, "username", ""),
                self.settings.target_chat_id,
                topics_txt,
                self._mode_text(bot),
                self._availability_text(bot),
                format_subject_filter(bot.allowed_subjects_now()),
                rules.quiet_hours_text(),
                initial_ms,
            )

            if not rules.in_quiet_hours():
                await asyncio.to_thread(
                    self._enqueue_targets,
                    self._service_start_text(bot),
                    kind="service",
                    dedupe_key=None,
                    targets=self._service_targets(),
                )
            else:
                log.info(
                    "Тихие часы %s: служебное сообщение о запуске не отправлено",
                    rules.quiet_hours_text(),
                )

            if self.config.catch_up:
                try:
                    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
                    catch_topics = [self.config.topic_id]
                    if (
                        self.config.indiv_topic_id is not None
                        and self.config.indiv_topic_id != self.config.topic_id
                        and user.indiv_enabled_value
                    ):
                        catch_topics.append(self.config.indiv_topic_id)
                    total_recent = 0
                    queued = 0
                    for topic_id in catch_topics:
                        recent = await client.get_messages(
                            self.settings.target_chat_id,
                            limit=30,
                            reply_to=topic_id,
                        )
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
                                    mid if (top == topic_id and mid != topic_id) else topic_id
                                )
                            bot.queue.put_nowait(
                                IncomingJob(
                                    message_id=msg.id,
                                    chat_id=self.settings.target_chat_id,
                                    topic_id=topic_id,
                                    sender_id=msg.sender_id,
                                    reply_to=reply_to,
                                    text=msg.text,
                                    message_date=msg.date,
                                    handler_wall=time.time(),
                                    handler_mono=time.perf_counter(),
                                    delivery_lag_ms=None,
                                    allow_reply=False,
                                )
                            )
                            queued += 1
                    log.info(
                        "Мониторинг замен: догон пользователя %s — проверено %s сообщений, поставлено %s",
                        self.user_id, total_recent, queued,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("Мониторинг замен: не удалось догнать сообщения пользователя %s", self.user_id)

            await client.run_until_disconnected()
            log.info("Мониторинг замен: сессия пользователя %s завершилась", self.user_id)
            return True
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            if self.store is not None:
                try:
                    self.store.close()
                except Exception:  # noqa: BLE001
                    pass
                self.store = None
            self.client = None
            self.bot = None
            self.adapter = None
            self._audit("zameny_worker_stopped")


# ---------------------------------------------------------------------------
# Менеджер: следит за пользователями и поднимает/останавливает воркеры
# ---------------------------------------------------------------------------


class ZamenyManager:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        box: SecretBox,
    ) -> None:
        self.settings = settings
        self.db = db
        self.box = box
        self.config = load_worker_config(settings)
        self.enabled = self.config.enabled
        self.free_cache = UserFreeWindowsCache(db, box, settings)
        self._tasks: dict[int, asyncio.Task] = {}
        self._session_enc: dict[int, str] = {}
        self._workers: dict[int, UserZamenyWorker] = {}
        self._stop = asyncio.Event()
        self._dispatch_queue: asyncio.Queue[IncomingJob] = asyncio.Queue()
        self._dispatch_task: Optional[asyncio.Task] = None
        self._dispatch_seen: dict[int, float] = {}

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------------
    # Общая очередь обработки сообщений: одна заявка — один ответ
    # ------------------------------------------------------------------

    def _prune_dispatch_seen(self) -> None:
        if len(self._dispatch_seen) <= 2000:
            return
        cutoff = time.monotonic() - 3600.0
        for mid in [m for m, ts in self._dispatch_seen.items() if ts < cutoff]:
            self._dispatch_seen.pop(mid, None)
        while len(self._dispatch_seen) > 2000:
            self._dispatch_seen.pop(next(iter(self._dispatch_seen)), None)

    def submit_event(self, event: Any) -> Optional[IncomingJob]:
        """Обработчик события любого воркера: строит job и ставит в общую очередь.

        Повторные события того же сообщения от других воркеров отбрасываются.
        """
        topics = [self.config.topic_id]
        if (
            self.config.indiv_topic_id is not None
            and self.config.indiv_topic_id != self.config.topic_id
        ):
            topics.append(self.config.indiv_topic_id)
        job = make_incoming_job(
            event,
            chat_id=self.settings.target_chat_id,
            topics=topics,
            indiv_topic_id=self.config.indiv_topic_id,
        )
        if job is None:
            return None
        if job.message_id in self._dispatch_seen:
            return None
        self._dispatch_seen[job.message_id] = time.monotonic()
        self._prune_dispatch_seen()
        self._dispatch_queue.put_nowait(job)
        self._ensure_dispatch_task()
        return job

    def _ensure_dispatch_task(self) -> None:
        if self._dispatch_task is None or self._dispatch_task.done():
            self._dispatch_task = asyncio.create_task(
                self._dispatch_loop(), name="zameny-reply-dispatch"
            )

    async def _dispatch_loop(self) -> None:
        while True:
            job = await self._dispatch_queue.get()
            try:
                await self.dispatch_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Очередь ответов: ошибка обработки #%s", job.message_id)
            finally:
                self._dispatch_queue.task_done()

    async def dispatch_job(self, job: IncomingJob) -> list[Any]:
        """Проводит заявку по очереди ответов, пока кто-то не ответит.

        Педагоги перебираются в порядке приоритета. Пользователь с выключенным
        автоответом (dry-run) обрабатывает заявку для отчёта/уведомлений, но
        не занимает её и не мешает следующему ответить. Как только первый
        подходящий педагог с включённым автоответом занимает ответ, остальные
        не обрабатывают заявку (ни автоответа, ни уведомлений).
        """
        try:
            existing = await asyncio.to_thread(self.db.get_reply_slot, job.message_id)
        except Exception:  # noqa: BLE001
            log.exception("Очередь ответов: не удалось прочитать состояние #%s", job.message_id)
            existing = None
        if existing is not None:
            log.info(
                "Очередь ответов #%s уже закрыта педагогом %s — пропускаю",
                job.message_id, existing.get("tg_user_id"),
            )
            return []

        snapshot = list(self._workers.items())
        active_ids = {
            int(uid) for uid, worker in snapshot if getattr(worker, "bot", None) is not None
        }
        order = rules.reply_queue_user_ids(active_ids)
        results: list[Any] = []
        for uid in order:
            if self._stop.is_set():
                log.info(
                    "Очередь ответов #%s: менеджер останавливается — оставшиеся пропущены",
                    job.message_id,
                )
                break
            worker = self._workers.get(uid)
            bot = getattr(worker, "bot", None) if worker is not None else None
            if bot is None:
                continue
            try:
                user = await asyncio.to_thread(self.db.get_user, uid)
            except Exception:  # noqa: BLE001
                log.exception("Очередь ответов: не удалось прочитать пользователя %s", uid)
                continue
            if user is None or not user.bot_enabled_value:
                continue
            if (
                self.config.indiv_topic_id is not None
                and job.topic_id == self.config.indiv_topic_id
                and not user.indiv_enabled_value
            ):
                continue
            try:
                existing = await asyncio.to_thread(self.db.get_reply_slot, job.message_id)
            except Exception:  # noqa: BLE001
                existing = None
            if existing is not None:
                break
            try:
                res = await bot.process_job(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception(
                    "Очередь ответов: ошибка обработки #%s пользователем %s",
                    job.message_id, uid,
                )
                res = None
            if res is not None:
                results.append(res)
            try:
                winner = await asyncio.to_thread(self.db.get_reply_slot, job.message_id)
            except Exception:  # noqa: BLE001
                log.exception("Очередь ответов: не удалось проверить победителя #%s", job.message_id)
                winner = None
            if winner is not None:
                log.info(
                    "Очередь ответов #%s: ответил педагог %s (статус %s, сообщение %s)",
                    job.message_id,
                    winner.get("tg_user_id"),
                    winner.get("status"),
                    winner.get("reply_message_id"),
                )
                break
        return results

    async def _run_worker(self, user_id: int) -> None:
        delay = 5.0
        try:
            while not self._stop.is_set():
                current = await asyncio.to_thread(self.db.get_user, user_id)
                if current is not None and not current.bot_enabled_value:
                    log.info(
                        "Мониторинг замен: бот выключен пользователем %s — воркер не запускаю",
                        user_id,
                    )
                    return
                worker = UserZamenyWorker(
                    self.settings, self.db, self.box, user_id, self.free_cache, self.config,
                    event_sink=self.submit_event,
                )
                self._workers[user_id] = worker
                try:
                    session_ok = await worker.run()
                    delay = 300.0 if not session_ok else 5.0
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("Мониторинг замен: ошибка воркера пользователя %s", user_id)
                    delay = min(300.0, delay * 2)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._workers.pop(user_id, None)

    async def _sync(self) -> None:
        eligible = await asyncio.to_thread(self.db.eligible_monitor_users)
        eligible_ids = {u.tg_user_id for u in eligible}
        users = await asyncio.to_thread(self.db.active_monitor_users)
        by_id = {u.tg_user_id: u for u in users}

        cancelled: list[asyncio.Task] = []
        for uid in list(self._tasks):
            task = self._tasks[uid]
            cur_session = by_id[uid].tg_session_enc if uid in by_id else None
            if uid not in by_id or cur_session != self._session_enc.get(uid) or task.done():
                task.cancel()
                cancelled.append(task)
                self._tasks.pop(uid, None)
                self._session_enc.pop(uid, None)
                if uid in eligible_ids and uid not in by_id:
                    reason = "бот выключен пользователем"
                else:
                    reason = "аккаунты отключены или сессия изменилась"
                log.info(
                    "Мониторинг замен: остановлен воркер пользователя %s (%s)",
                    uid, reason,
                )
        if cancelled:
            await asyncio.gather(*cancelled, return_exceptions=True)

        for uid, user in by_id.items():
            if uid not in self._tasks:
                self._tasks[uid] = asyncio.create_task(
                    self._run_worker(uid), name=f"zameny-worker-{uid}"
                )
                self._session_enc[uid] = user.tg_session_enc or ""
                log.info(
                    "Мониторинг замен: запущен воркер пользователя %s (@%s)",
                    uid, user.tg_account_username or user.username or "",
                )

    async def build_digest(self) -> str:
        """Сводка по всем активным пользователям для администратора."""
        users = await asyncio.to_thread(self.db.eligible_monitor_users)
        stats = await asyncio.to_thread(self.db.stats)
        now = datetime.now(MSK)
        active = len(self._workers)
        lines = [
            "📊 Отчёт о работе мультибота",
            f"🕒 {now:%d.%m %Y %H:%M} МСК",
            "",
            f"• Пользователей с Telegram + Тетрикой: {len(users)}",
            f"• Бот включён: {stats.get('bot_enabled', 0)}, "
            f"выключен пользователем: {stats.get('bot_disabled', 0)}",
            f"• Активных воркеров сейчас: {active}",
            f"• Уведомления: отправлено {stats['notifications_sent']}, "
            f"в очереди {stats['notifications_pending']}, "
            f"отфильтровано {stats.get('notifications_filtered', 0)}, "
            f"ошибок {stats['notifications_failed']}",
            "",
            "👥 <b>Пользователи</b>",
        ]
        if not users:
            lines.append("• Пока никто не подключил и Telegram, и Тетрику.")
        for user in users:
            worker = self._workers.get(user.tg_user_id)
            if worker is not None:
                lines.append(worker.status_summary())
            else:
                name = user.tg_account_name or user.username or str(user.tg_user_id)
                if not user.bot_enabled_value:
                    lines.append(f"• {name} · id {user.tg_user_id}: ⏸ бот выключен пользователем")
                else:
                    lines.append(
                        f"• {name} · id {user.tg_user_id}: воркер ещё не запущен "
                        "(подключение/перезапуск)"
                    )
        return "\n".join(lines)

    async def _send_digest(self) -> None:
        if not self.config.admin_ids:
            return
        body = await self.build_digest()
        now = datetime.now(MSK)
        dedupe = f"admin_digest:{now:%Y%m%d%H}"
        for admin_id in self.config.admin_ids:
            try:
                await asyncio.to_thread(
                    self.db.enqueue_notification,
                    admin_id,
                    body,
                    kind="report",
                    dedupe_key=dedupe,
                )
            except Exception:  # noqa: BLE001
                log.exception("Не удалось поставить админскую сводку для %s", admin_id)

    async def _digest_loop(self) -> None:
        # Первая сводка — через минуту после старта, дальше по интервалу.
        delay = 60.0
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass
            try:
                if rules.in_quiet_hours():
                    log.info(
                        "Тихие часы %s: админская сводка не отправлена",
                        rules.quiet_hours_text(),
                    )
                else:
                    await self._send_digest()
                    log.info("Админская сводка по активным пользователям отправлена в очередь")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка админской сводки")
            delay = float(self.config.admin_digest_sec)

    async def run(self) -> None:
        if not self.enabled:
            log.info("Мониторинг замен внутри мультибота отключён (MULTIBOT_ZAMENY_ENABLED=0)")
            return
        log.info(
            "Мониторинг замен запущен: чат %s, тема %s, админы отчётов %s, тихие часы %s, "
            "сводка админу каждые %s с",
            self.settings.target_chat_id,
            self.config.topic_id,
            list(self.config.admin_ids),
            rules.quiet_hours_text(),
            self.config.admin_digest_sec,
        )
        digest_task = asyncio.create_task(self._digest_loop(), name="zameny-digest")
        try:
            while not self._stop.is_set():
                try:
                    await self._sync()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    log.exception("Мониторинг замен: ошибка синхронизации воркеров")
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self.config.scan_interval_sec
                    )
                except asyncio.TimeoutError:
                    pass
        finally:
            digest_task.cancel()
            try:
                await digest_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            tasks = list(self._tasks.values())
            self._tasks.clear()
            self._session_enc.clear()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if self._dispatch_task is not None:
                self._dispatch_task.cancel()
                try:
                    await self._dispatch_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                self._dispatch_task = None
            self._workers.clear()
            log.info("Мониторинг замен остановлен")
