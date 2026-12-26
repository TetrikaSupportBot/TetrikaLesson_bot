from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from availability import MODE_CUSTOM, MODE_SCHEDULE, parse_custom_availability
from offer_kinds import dump_offer_kinds, parse_offer_kinds
from offer_slots import (
    MAX_SLOTS,
    SOURCE_CUSTOM,
    SOURCE_SCHEDULE,
    UserSlot,
    normalize_slot_source,
)

from .subjects import dump_tracked_subjects, parse_tracked_subjects, normalize_subjects


SCHEMA = """
PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS users (
    tg_user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    tg_session_enc TEXT,
    tg_account_id INTEGER,
    tg_account_username TEXT,
    tg_account_name TEXT,
    tg_chat_ok INTEGER,
    tg_chat_status TEXT,
    tg_chat_checked_at TEXT,
    tetrika_cookie_enc TEXT,
    tetrika_status TEXT,
    tetrika_checked_at TEXT,
    auto_reply INTEGER NOT NULL DEFAULT 0,
    tracked_subjects TEXT,
    availability_mode TEXT NOT NULL DEFAULT 'schedule',
    custom_availability TEXT,
    notify_scope TEXT NOT NULL DEFAULT 'success',
    notify_heartbeat INTEGER NOT NULL DEFAULT 1,
    offer_kinds TEXT,
    offer_increased_only INTEGER NOT NULL DEFAULT 0,
    bot_enabled INTEGER NOT NULL DEFAULT 1,
    indiv_enabled INTEGER NOT NULL DEFAULT 1,
    slots_initialized INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'schedule',
    custom_availability TEXT,
    offer_kinds TEXT,
    offer_increased_only INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_slots_user
    ON user_slots(tg_user_id, position, id);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_user_id INTEGER,
    action TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(tg_user_id);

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

CREATE TABLE IF NOT EXISTS reply_queue (
    message_id INTEGER PRIMARY KEY,
    tg_user_id INTEGER NOT NULL,
    topic_id INTEGER,
    status TEXT NOT NULL DEFAULT 'claimed',
    reply_message_id INTEGER,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reply_queue_user ON reply_queue(tg_user_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class User:
    tg_user_id: int
    username: Optional[str]
    first_name: Optional[str]
    tg_session_enc: Optional[str]
    tg_account_id: Optional[int]
    tg_account_username: Optional[str]
    tg_account_name: Optional[str]
    tg_chat_ok: Optional[int]
    tg_chat_status: Optional[str]
    tg_chat_checked_at: Optional[str]
    tetrika_cookie_enc: Optional[str]
    tetrika_status: Optional[str]
    tetrika_checked_at: Optional[str]
    auto_reply: int
    tracked_subjects: Optional[str]
    created_at: str
    updated_at: str
    availability_mode: Optional[str] = None
    custom_availability: Optional[str] = None
    notify_scope: Optional[str] = None
    notify_heartbeat: Optional[int] = None
    offer_kinds: Optional[str] = None
    offer_increased_only: Optional[int] = None
    bot_enabled: Optional[int] = None
    indiv_enabled: Optional[int] = None
    slots: tuple[UserSlot, ...] = ()

    @property
    def has_telegram(self) -> bool:
        return bool(self.tg_session_enc)

    @property
    def has_tetrika(self) -> bool:
        return bool(self.tetrika_cookie_enc)

    @property
    def tracked_subjects_list(self) -> list[str]:
        return parse_tracked_subjects(self.tracked_subjects)

    @property
    def custom_windows(self) -> dict[int, list[tuple[int, int]]]:
        return parse_custom_availability(self.custom_availability)

    @property
    def notify_scope_value(self) -> str:
        """Какие уведомления о заявках получает пользователь: success | all."""
        scope = (self.notify_scope or "success").strip().lower()
        return scope if scope in {"success", "all"} else "success"

    @property
    def notify_heartbeat_enabled(self) -> bool:
        return bool(self.notify_heartbeat)

    @property
    def offer_kinds_list(self) -> list[str]:
        """Выбранные типы замен: NULL/битый JSON — включены оба типа."""
        return parse_offer_kinds(self.offer_kinds)

    @property
    def offer_increased_only_value(self) -> bool:
        """Оставлять только заявки с повышенной выплатой."""
        return bool(self.offer_increased_only)

    @property
    def bot_enabled_value(self) -> bool:
        """Главный переключатель пользователя: False — мониторинг и автоответ выключены."""
        return True if self.bot_enabled is None else bool(self.bot_enabled)

    @property
    def indiv_enabled_value(self) -> bool:
        """Отслеживать ли тему «Индивидуальные занятия» (по умолчанию включено)."""
        return True if self.indiv_enabled is None else bool(self.indiv_enabled)

    @property
    def availability_mode_value(self) -> str:
        """Эффективный режим: custom только если заданы промежутки, иначе schedule."""
        mode = (self.availability_mode or MODE_SCHEDULE).strip().lower()
        if mode == MODE_CUSTOM and self.custom_windows:
            return MODE_CUSTOM
        return MODE_SCHEDULE


def _row_to_slot(row: sqlite3.Row) -> UserSlot:
    return UserSlot(
        id=int(row["id"]),
        tg_user_id=int(row["tg_user_id"]),
        position=int(row["position"] or 0),
        title=row["title"] or "",
        source=normalize_slot_source(row["source"]),
        custom_availability=row["custom_availability"],
        offer_kinds=row["offer_kinds"],
        offer_increased_only=int(row["offer_increased_only"] or 0),
    )


def _row_to_user(row: sqlite3.Row, slots: Iterable[UserSlot] = ()) -> User:
    keys = set(row.keys())
    return User(
        tg_user_id=row["tg_user_id"],
        username=row["username"],
        first_name=row["first_name"],
        tg_session_enc=row["tg_session_enc"],
        tg_account_id=row["tg_account_id"],
        tg_account_username=row["tg_account_username"],
        tg_account_name=row["tg_account_name"],
        tg_chat_ok=row["tg_chat_ok"],
        tg_chat_status=row["tg_chat_status"],
        tg_chat_checked_at=row["tg_chat_checked_at"],
        tetrika_cookie_enc=row["tetrika_cookie_enc"],
        tetrika_status=row["tetrika_status"],
        tetrika_checked_at=row["tetrika_checked_at"],
        auto_reply=row["auto_reply"],
        tracked_subjects=row["tracked_subjects"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        availability_mode=row["availability_mode"] if "availability_mode" in keys else None,
        custom_availability=row["custom_availability"] if "custom_availability" in keys else None,
        notify_scope=row["notify_scope"] if "notify_scope" in keys else None,
        notify_heartbeat=row["notify_heartbeat"] if "notify_heartbeat" in keys else None,
        offer_kinds=row["offer_kinds"] if "offer_kinds" in keys else None,
        offer_increased_only=(
            row["offer_increased_only"] if "offer_increased_only" in keys else None
        ),
        bot_enabled=row["bot_enabled"] if "bot_enabled" in keys else None,
        indiv_enabled=row["indiv_enabled"] if "indiv_enabled" in keys else None,
        slots=tuple(slots),
    )


_UNSET = object()


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(users)").fetchall()
        }
        added = {
            "tg_chat_ok": "INTEGER",
            "tg_chat_status": "TEXT",
            "tg_chat_checked_at": "TEXT",
            "tracked_subjects": "TEXT",
            "availability_mode": "TEXT NOT NULL DEFAULT 'schedule'",
            "custom_availability": "TEXT",
            "notify_scope": "TEXT NOT NULL DEFAULT 'success'",
            "notify_heartbeat": "INTEGER NOT NULL DEFAULT 1",
            "offer_kinds": "TEXT",
            "offer_increased_only": "INTEGER NOT NULL DEFAULT 0",
            "bot_enabled": "INTEGER NOT NULL DEFAULT 1",
            "indiv_enabled": "INTEGER NOT NULL DEFAULT 1",
            "slots_initialized": "INTEGER NOT NULL DEFAULT 0",
        }
        for name, sql_type in added.items():
            if name not in columns:
                self._conn.execute(f"ALTER TABLE users ADD COLUMN {name} {sql_type}")
        # старые названия предметов (Scratch, Блоксели, ...) -> новые канонические
        rows = self._conn.execute(
            "SELECT tg_user_id, tracked_subjects FROM users WHERE tracked_subjects IS NOT NULL"
        ).fetchall()
        for row in rows:
            try:
                data = json.loads(row["tracked_subjects"])
            except (TypeError, ValueError):
                continue
            if not isinstance(data, list):
                continue
            normalized = normalize_subjects(data)
            if normalized != data:
                self._conn.execute(
                    "UPDATE users SET tracked_subjects = ? WHERE tg_user_id = ?",
                    (json.dumps(normalized, ensure_ascii=False), row["tg_user_id"]),
                )
        self._migrate_slots()

    # ---------------------- слоты поиска замен --------------------------

    def _slots_locked(self, tg_user_id: int) -> list[UserSlot]:
        rows = self._conn.execute(
            "SELECT * FROM user_slots WHERE tg_user_id = ? ORDER BY position, id",
            (int(tg_user_id),),
        ).fetchall()
        return [_row_to_slot(row) for row in rows]

    def _first_slot_row_locked(self, tg_user_id: int) -> Optional[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM user_slots WHERE tg_user_id = ? ORDER BY position, id LIMIT 1",
            (int(tg_user_id),),
        ).fetchone()

    def _legacy_defaults_locked(self, tg_user_id: int) -> dict[str, Any]:
        row = self._conn.execute(
            """
            SELECT availability_mode, custom_availability, offer_kinds, offer_increased_only
            FROM users WHERE tg_user_id = ?
            """,
            (int(tg_user_id),),
        ).fetchone()
        if row is None:
            return {
                "source": SOURCE_SCHEDULE,
                "custom_availability": None,
                "offer_kinds": None,
                "offer_increased_only": 0,
            }
        windows = parse_custom_availability(row["custom_availability"])
        mode = (row["availability_mode"] or MODE_SCHEDULE).strip().lower()
        source = SOURCE_CUSTOM if (mode == MODE_CUSTOM and windows) else SOURCE_SCHEDULE
        return {
            "source": source,
            "custom_availability": row["custom_availability"],
            "offer_kinds": row["offer_kinds"],
            "offer_increased_only": int(row["offer_increased_only"] or 0),
        }

    def _ensure_default_slot_locked(self, tg_user_id: int) -> sqlite3.Row:
        existing = self._first_slot_row_locked(tg_user_id)
        if existing is not None:
            return existing
        defaults = self._legacy_defaults_locked(tg_user_id)
        now = _now()
        cur = self._conn.execute(
            """
            INSERT INTO user_slots
                (tg_user_id, position, title, source, custom_availability,
                 offer_kinds, offer_increased_only, created_at, updated_at)
            VALUES (?, 0, '', ?, ?, ?, ?, ?, ?)
            """,
            (
                int(tg_user_id),
                defaults["source"],
                defaults["custom_availability"],
                defaults["offer_kinds"],
                defaults["offer_increased_only"],
                now,
                now,
            ),
        )
        self._conn.execute(
            "UPDATE users SET slots_initialized = 1 WHERE tg_user_id = ?",
            (int(tg_user_id),),
        )
        row = self._first_slot_row_locked(tg_user_id)
        assert row is not None
        return row

    def _sync_legacy_from_first_slot_locked(self, tg_user_id: int) -> None:
        slot = self._first_slot_row_locked(tg_user_id)
        if slot is None:
            self._conn.execute(
                """
                UPDATE users SET
                    availability_mode = 'schedule',
                    custom_availability = NULL,
                    offer_kinds = NULL,
                    offer_increased_only = 0
                WHERE tg_user_id = ?
                """,
                (int(tg_user_id),),
            )
            return
        self._conn.execute(
            """
            UPDATE users SET
                availability_mode = ?,
                custom_availability = ?,
                offer_kinds = ?,
                offer_increased_only = ?
            WHERE tg_user_id = ?
            """,
            (
                normalize_slot_source(slot["source"]),
                slot["custom_availability"],
                slot["offer_kinds"],
                int(slot["offer_increased_only"] or 0),
                int(tg_user_id),
            ),
        )

    def _migrate_slots(self) -> None:
        rows = self._conn.execute(
            """
            SELECT tg_user_id, slots_initialized
            FROM users ORDER BY tg_user_id
            """
        ).fetchall()
        for row in rows:
            uid = int(row["tg_user_id"])
            if int(row["slots_initialized"] or 0):
                continue
            has_slot = self._first_slot_row_locked(uid) is not None
            if not has_slot:
                # Старая единая настройка -> один слот с тем же поведением.
                self._ensure_default_slot_locked(uid)
            else:
                self._conn.execute(
                    "UPDATE users SET slots_initialized = 1 WHERE tg_user_id = ?", (uid,)
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_user(self, tg_user_id: int, username: Optional[str], first_name: Optional[str]) -> User:
        now = _now()
        with self._lock:
            existed = self._conn.execute(
                "SELECT 1 FROM users WHERE tg_user_id = ?", (tg_user_id,)
            ).fetchone() is not None
            self._conn.execute(
                """
                INSERT INTO users (tg_user_id, username, first_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tg_user_id) DO UPDATE SET
                    username = excluded.username,
                    first_name = excluded.first_name,
                    updated_at = excluded.updated_at
                """,
                (tg_user_id, username, first_name, now, now),
            )
            if not existed:
                self._ensure_default_slot_locked(tg_user_id)
            self._conn.commit()
        user = self.get_user(tg_user_id)
        assert user is not None
        return user

    def get_user(self, tg_user_id: int) -> Optional[User]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE tg_user_id = ?", (tg_user_id,)
            ).fetchone()
            if row is None:
                return None
            slots = self._slots_locked(tg_user_id)
        return _row_to_user(row, slots)

    def set_tg_session(
        self,
        tg_user_id: int,
        session_enc: str,
        account_id: int,
        account_username: Optional[str],
        account_name: Optional[str],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE users SET
                    tg_session_enc = ?,
                    tg_account_id = ?,
                    tg_account_username = ?,
                    tg_account_name = ?,
                    updated_at = ?
                WHERE tg_user_id = ?
                """,
                (session_enc, account_id, account_username, account_name, _now(), tg_user_id),
            )
            self._conn.commit()

    def clear_tg(self, tg_user_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE users SET
                    tg_session_enc = NULL,
                    tg_account_id = NULL,
                    tg_account_username = NULL,
                    tg_account_name = NULL,
                    tg_chat_ok = NULL,
                    tg_chat_status = NULL,
                    tg_chat_checked_at = NULL,
                    updated_at = ?
                WHERE tg_user_id = ?
                """,
                (_now(), tg_user_id),
            )
            self._conn.commit()

    def set_tg_chat(self, tg_user_id: int, found: bool, status: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE users SET
                    tg_chat_ok = ?,
                    tg_chat_status = ?,
                    tg_chat_checked_at = ?,
                    updated_at = ?
                WHERE tg_user_id = ?
                """,
                (1 if found else 0, status, _now(), _now(), tg_user_id),
            )
            self._conn.commit()

    def set_tetrika_cookie(self, tg_user_id: int, cookie_enc: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE users SET
                    tetrika_cookie_enc = ?,
                    tetrika_status = ?,
                    tetrika_checked_at = ?,
                    updated_at = ?
                WHERE tg_user_id = ?
                """,
                (cookie_enc, status, _now(), _now(), tg_user_id),
            )
            self._conn.commit()

    def clear_tetrika(self, tg_user_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE users SET
                    tetrika_cookie_enc = NULL,
                    tetrika_status = NULL,
                    tetrika_checked_at = NULL,
                    updated_at = ?
                WHERE tg_user_id = ?
                """,
                (_now(), tg_user_id),
            )
            self._conn.commit()

    def set_auto_reply(self, tg_user_id: int, enabled: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE users SET auto_reply = ?, updated_at = ? WHERE tg_user_id = ?",
                (1 if enabled else 0, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_tracked_subjects(self, tg_user_id: int, subjects: Iterable[Any]) -> None:
        raw = dump_tracked_subjects(subjects)
        with self._lock:
            self._conn.execute(
                "UPDATE users SET tracked_subjects = ?, updated_at = ? WHERE tg_user_id = ?",
                (raw, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_notify_scope(self, tg_user_id: int, scope: str) -> None:
        clean = "all" if (scope or "").strip().lower() == "all" else "success"
        with self._lock:
            self._conn.execute(
                "UPDATE users SET notify_scope = ?, updated_at = ? WHERE tg_user_id = ?",
                (clean, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_notify_heartbeat(self, tg_user_id: int, enabled: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE users SET notify_heartbeat = ?, updated_at = ? WHERE tg_user_id = ?",
                (1 if enabled else 0, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_offer_kinds(self, tg_user_id: int, kinds: Iterable[Any]) -> None:
        """Сохраняет выбранные группы типов замен (one_time / permanent) в слот 1."""
        raw = dump_offer_kinds(kinds)
        now = _now()
        with self._lock:
            slot = self._ensure_default_slot_locked(tg_user_id)
            self._conn.execute(
                "UPDATE user_slots SET offer_kinds = ?, updated_at = ? WHERE id = ?",
                (raw, now, slot["id"]),
            )
            self._conn.execute(
                "UPDATE users SET offer_kinds = ?, updated_at = ? WHERE tg_user_id = ?",
                (raw, now, tg_user_id),
            )
            self._conn.commit()

    def set_offer_increased_only(self, tg_user_id: int, enabled: bool) -> None:
        value = 1 if enabled else 0
        now = _now()
        with self._lock:
            slot = self._ensure_default_slot_locked(tg_user_id)
            self._conn.execute(
                "UPDATE user_slots SET offer_increased_only = ?, updated_at = ? WHERE id = ?",
                (value, now, slot["id"]),
            )
            self._conn.execute(
                "UPDATE users SET offer_increased_only = ?, updated_at = ? WHERE tg_user_id = ?",
                (value, now, tg_user_id),
            )
            self._conn.commit()

    def set_bot_enabled(self, tg_user_id: int, enabled: bool) -> None:
        """Главный выключатель бота для пользователя (мониторинг, автоответ, уведомления)."""
        with self._lock:
            self._conn.execute(
                "UPDATE users SET bot_enabled = ?, updated_at = ? WHERE tg_user_id = ?",
                (1 if enabled else 0, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_indiv_enabled(self, tg_user_id: int, enabled: bool) -> None:
        """Переключатель темы «Индивидуальные занятия» (мониторинг, уведомления, автоответ)."""
        with self._lock:
            self._conn.execute(
                "UPDATE users SET indiv_enabled = ?, updated_at = ? WHERE tg_user_id = ?",
                (1 if enabled else 0, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_availability_mode(self, tg_user_id: int, mode: str) -> None:
        clean = MODE_CUSTOM if (mode or "").strip().lower() == MODE_CUSTOM else MODE_SCHEDULE
        now = _now()
        with self._lock:
            slot = self._ensure_default_slot_locked(tg_user_id)
            windows = parse_custom_availability(slot["custom_availability"])
            source = SOURCE_CUSTOM if (clean == MODE_CUSTOM and windows) else SOURCE_SCHEDULE
            self._conn.execute(
                "UPDATE user_slots SET source = ?, updated_at = ? WHERE id = ?",
                (source, now, slot["id"]),
            )
            self._conn.execute(
                "UPDATE users SET availability_mode = ?, updated_at = ? WHERE tg_user_id = ?",
                (clean, now, tg_user_id),
            )
            self._conn.commit()

    def set_custom_availability(
        self, tg_user_id: int, raw: Optional[str], *, mode: Optional[str] = None
    ) -> None:
        """Сохраняет JSON промежутков в слот 1 (или None — очистить); mode меняет режим."""
        windows = parse_custom_availability(raw)
        now = _now()
        with self._lock:
            slot = self._ensure_default_slot_locked(tg_user_id)
            if mode is None:
                slot_source = normalize_slot_source(slot["source"])
                new_source = (
                    SOURCE_CUSTOM
                    if (slot_source == SOURCE_CUSTOM and windows)
                    else SOURCE_SCHEDULE
                )
                self._conn.execute(
                    "UPDATE user_slots SET custom_availability = ?, source = ?, updated_at = ? "
                    "WHERE id = ?",
                    (raw, new_source, now, slot["id"]),
                )
                self._conn.execute(
                    "UPDATE users SET custom_availability = ?, updated_at = ? WHERE tg_user_id = ?",
                    (raw, now, tg_user_id),
                )
            else:
                clean = MODE_CUSTOM if (mode or "").strip().lower() == MODE_CUSTOM else MODE_SCHEDULE
                new_source = (
                    SOURCE_CUSTOM if (clean == MODE_CUSTOM and windows) else SOURCE_SCHEDULE
                )
                self._conn.execute(
                    "UPDATE user_slots SET custom_availability = ?, source = ?, updated_at = ? "
                    "WHERE id = ?",
                    (raw, new_source, now, slot["id"]),
                )
                self._conn.execute(
                    "UPDATE users SET custom_availability = ?, availability_mode = ?, updated_at = ? "
                    "WHERE tg_user_id = ?",
                    (raw, clean, now, tg_user_id),
                )
            self._conn.commit()

    # ------------------------------------------------------------------
    # Несколько слотов поиска замен (новый интерфейс)
    # ------------------------------------------------------------------

    def slots_for_user(self, tg_user_id: int) -> list[UserSlot]:
        with self._lock:
            return self._slots_locked(tg_user_id)

    def get_slot(self, slot_id: int) -> Optional[UserSlot]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_slots WHERE id = ?", (int(slot_id),)
            ).fetchone()
        return _row_to_slot(row) if row is not None else None

    def get_user_slot(self, tg_user_id: int, slot_id: int) -> Optional[UserSlot]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_slots WHERE id = ? AND tg_user_id = ?",
                (int(slot_id), int(tg_user_id)),
            ).fetchone()
        return _row_to_slot(row) if row is not None else None

    def ensure_default_slot(self, tg_user_id: int) -> UserSlot:
        with self._lock:
            row = self._ensure_default_slot_locked(tg_user_id)
            self._conn.commit()
        return _row_to_slot(row)

    def create_slot(
        self,
        tg_user_id: int,
        *,
        title: str = "",
        source: str = SOURCE_SCHEDULE,
        custom_availability: Optional[str] = None,
        offer_kinds: Optional[Iterable[Any]] = None,
        offer_increased_only: bool = False,
        position: Optional[int] = None,
    ) -> Optional[UserSlot]:
        """Создаёт слот; None — если достигнут лимит MAX_SLOTS."""
        clean_source = normalize_slot_source(source)
        clean_title = (title or "").strip()[:40]
        custom_raw = custom_availability or None
        if clean_source == SOURCE_CUSTOM and not parse_custom_availability(custom_raw):
            # Слот «свои промежутки» без промежутков бессмысленен — расписание.
            clean_source = SOURCE_SCHEDULE
        if isinstance(offer_kinds, str):
            kinds_raw: Optional[str] = dump_offer_kinds(parse_offer_kinds(offer_kinds))
        elif offer_kinds is None:
            kinds_raw = None
        else:
            kinds_raw = dump_offer_kinds(offer_kinds)
        now = _now()
        with self._lock:
            count = self._conn.execute(
                "SELECT COUNT(*) FROM user_slots WHERE tg_user_id = ?", (int(tg_user_id),)
            ).fetchone()[0]
            if int(count) >= MAX_SLOTS:
                return None
            if position is None:
                max_pos = self._conn.execute(
                    "SELECT MAX(position) FROM user_slots WHERE tg_user_id = ?",
                    (int(tg_user_id),),
                ).fetchone()[0]
                position = int(max_pos) + 1 if max_pos is not None else 1
            cur = self._conn.execute(
                """
                INSERT INTO user_slots
                    (tg_user_id, position, title, source, custom_availability,
                     offer_kinds, offer_increased_only, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(tg_user_id),
                    int(position),
                    clean_title,
                    clean_source,
                    custom_raw,
                    kinds_raw,
                    1 if offer_increased_only else 0,
                    now,
                    now,
                ),
            )
            slot_id = int(cur.lastrowid)
            self._conn.execute(
                "UPDATE users SET slots_initialized = 1, updated_at = ? WHERE tg_user_id = ?",
                (now, tg_user_id),
            )
            if int(count) == 0:
                self._sync_legacy_from_first_slot_locked(tg_user_id)
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM user_slots WHERE id = ?", (slot_id,)
            ).fetchone()
        return _row_to_slot(row) if row is not None else None

    def update_slot(
        self,
        slot_id: int,
        *,
        tg_user_id: Optional[int] = None,
        title: Any = _UNSET,
        source: Any = _UNSET,
        custom_availability: Any = _UNSET,
        offer_kinds: Any = _UNSET,
        offer_increased_only: Any = _UNSET,
    ) -> Optional[UserSlot]:
        now = _now()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM user_slots WHERE id = ?", (int(slot_id),)
            ).fetchone()
            if row is None:
                return None
            owner_id = int(row["tg_user_id"])
            if tg_user_id is not None and owner_id != int(tg_user_id):
                return None
            new_title = row["title"] or ""
            new_source = normalize_slot_source(row["source"])
            new_custom = row["custom_availability"]
            new_kinds = row["offer_kinds"]
            new_inc = int(row["offer_increased_only"] or 0)
            if title is not _UNSET:
                new_title = (str(title or "")).strip()[:40]
            if custom_availability is not _UNSET:
                new_custom = custom_availability or None
            if source is not _UNSET:
                new_source = normalize_slot_source(source)
            if offer_kinds is not _UNSET:
                if offer_kinds is None:
                    new_kinds = None
                elif isinstance(offer_kinds, str):
                    new_kinds = dump_offer_kinds(parse_offer_kinds(offer_kinds))
                else:
                    new_kinds = dump_offer_kinds(offer_kinds)
            if offer_increased_only is not _UNSET:
                new_inc = 1 if offer_increased_only else 0
            if new_source == SOURCE_CUSTOM and not parse_custom_availability(new_custom):
                new_source = SOURCE_SCHEDULE
            self._conn.execute(
                """
                UPDATE user_slots SET
                    title = ?, source = ?, custom_availability = ?,
                    offer_kinds = ?, offer_increased_only = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_source, new_custom, new_kinds, new_inc, now, int(slot_id)),
            )
            self._conn.execute(
                "UPDATE users SET updated_at = ? WHERE tg_user_id = ?", (now, owner_id)
            )
            self._sync_legacy_from_first_slot_locked(owner_id)
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM user_slots WHERE id = ?", (int(slot_id),)
            ).fetchone()
        return _row_to_slot(row) if row is not None else None

    def set_slot_title(self, slot_id: int, tg_user_id: int, title: str) -> Optional[UserSlot]:
        return self.update_slot(slot_id, tg_user_id=tg_user_id, title=title)

    def set_slot_source(self, slot_id: int, tg_user_id: int, source: str) -> Optional[UserSlot]:
        return self.update_slot(slot_id, tg_user_id=tg_user_id, source=source)

    def set_slot_custom_availability(
        self,
        slot_id: int,
        tg_user_id: int,
        raw: Optional[str],
        *,
        source: Optional[str] = None,
    ) -> Optional[UserSlot]:
        kwargs: dict[str, Any] = {"custom_availability": raw}
        if source is not None:
            kwargs["source"] = source
        return self.update_slot(slot_id, tg_user_id=tg_user_id, **kwargs)

    def set_slot_offer_kinds(
        self, slot_id: int, tg_user_id: int, kinds: Iterable[Any]
    ) -> Optional[UserSlot]:
        return self.update_slot(slot_id, tg_user_id=tg_user_id, offer_kinds=kinds)

    def set_slot_increased_only(
        self, slot_id: int, tg_user_id: int, enabled: bool
    ) -> Optional[UserSlot]:
        return self.update_slot(
            slot_id, tg_user_id=tg_user_id, offer_increased_only=enabled
        )

    def delete_slot(self, slot_id: int, *, tg_user_id: Optional[int] = None) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT tg_user_id FROM user_slots WHERE id = ?", (int(slot_id),)
            ).fetchone()
            if row is None:
                return False
            owner_id = int(row["tg_user_id"])
            if tg_user_id is not None and owner_id != int(tg_user_id):
                return False
            self._conn.execute("DELETE FROM user_slots WHERE id = ?", (int(slot_id),))
            self._sync_legacy_from_first_slot_locked(owner_id)
            self._conn.commit()
        return True

    def delete_user(self, tg_user_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM users WHERE tg_user_id = ?", (tg_user_id,))
            self._conn.execute("DELETE FROM user_slots WHERE tg_user_id = ?", (tg_user_id,))
            self._conn.execute("DELETE FROM notifications WHERE tg_user_id = ?", (tg_user_id,))
            self._conn.commit()

    # ------------------------------------------------------------------
    # Очередь уведомлений (outbox): zameny_bot пишет, multibot отправляет
    # ------------------------------------------------------------------

    def enqueue_notification(
        self,
        tg_user_id: int,
        body: str,
        *,
        kind: str = "offer",
        subject: Optional[str] = None,
        payload: Optional[str] = None,
        dedupe_key: Optional[str] = None,
    ) -> bool:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO notifications
                    (tg_user_id, kind, subject, body, payload, dedupe_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (tg_user_id, kind, subject, body, payload, dedupe_key, _now()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def pending_notifications(self, limit: int = 20) -> list[dict[str, Any]]:
        now = _now()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM notifications
                WHERE status = 'pending'
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                ORDER BY id
                LIMIT ?
                """,
                (now, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_notification_sent(self, notification_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE notifications
                SET status = 'sent', sent_at = ?, error = NULL
                WHERE id = ?
                """,
                (_now(), notification_id),
            )
            self._conn.commit()

    def mark_notification_failed(self, notification_id: int, error: str) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE notifications
                SET status = 'failed', attempts = attempts + 1, error = ?
                WHERE id = ?
                """,
                (error[:500], notification_id),
            )
            self._conn.commit()

    def mark_notification_filtered(self, notification_id: int, reason: str = "") -> None:
        """Заявка не подошла под доступность получателя — не отправляем."""
        with self._lock:
            self._conn.execute(
                """
                UPDATE notifications
                SET status = 'filtered', error = ?
                WHERE id = ?
                """,
                ((reason or "не подходит по доступности")[:500], notification_id),
            )
            self._conn.commit()

    def cancel_pending_notifications(
        self,
        tg_user_id: int,
        *,
        kinds: Iterable[str] = ("offer", "heartbeat", "service"),
        reason: str = "бот выключен пользователем",
    ) -> int:
        """Помечает pending-уведомления пользователя отфильтрованными (например, при выключении бота)."""
        kinds_list = [str(k) for k in kinds]
        if not kinds_list:
            return 0
        placeholders = ",".join("?" for _ in kinds_list)
        with self._lock:
            cur = self._conn.execute(
                f"""
                UPDATE notifications
                SET status = 'filtered', error = ?
                WHERE tg_user_id = ? AND status = 'pending'
                  AND kind IN ({placeholders})
                """,
                [reason[:500], int(tg_user_id), *kinds_list],
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    # ------------------- очередь автоответов на заявки ------------------
    # Одна заявка — один ответ: первый подходящий педагог по очереди
    # приоритетов атомарно занимает её в таблице reply_queue.

    def claim_reply_slot(
        self, message_id: int, tg_user_id: int, topic_id: Optional[int] = None
    ) -> tuple[bool, Optional[int]]:
        """Атомарно резервирует ответ на заявку за пользователем.

        Возвращает (True, None), если резерв создан этим вызовом, иначе
        (False, tg_user_id уже занявшего ответ) — либо (False, None) при гонке.
        """
        now = _now()
        mid = int(message_id)
        uid = int(tg_user_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT tg_user_id FROM reply_queue WHERE message_id = ?", (mid,)
            ).fetchone()
            if row is not None:
                return False, int(row["tg_user_id"])
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO reply_queue
                    (message_id, tg_user_id, topic_id, status, created_at, updated_at)
                VALUES (?, ?, ?, 'claimed', ?, ?)
                """,
                (mid, uid, topic_id, now, now),
            )
            self._conn.commit()
            if cur.rowcount > 0:
                return True, None
            row = self._conn.execute(
                "SELECT tg_user_id FROM reply_queue WHERE message_id = ?", (mid,)
            ).fetchone()
        return False, (int(row["tg_user_id"]) if row is not None else None)

    def get_reply_slot(self, message_id: int) -> Optional[dict[str, Any]]:
        """Кто уже занял/получил автоответ по заявке (или None)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM reply_queue WHERE message_id = ?", (int(message_id),)
            ).fetchone()
        return dict(row) if row is not None else None

    def finish_reply_slot(
        self,
        message_id: int,
        tg_user_id: int,
        *,
        status: str,
        reply_message_id: Optional[int] = None,
        error: Optional[str] = None,
    ) -> None:
        """Фиксирует итог отправки ответа победителем очереди."""
        clean_status = str(status or "claimed")[:20]
        with self._lock:
            self._conn.execute(
                """
                UPDATE reply_queue
                SET status = ?, reply_message_id = ?, error = ?, updated_at = ?
                WHERE message_id = ? AND tg_user_id = ?
                """,
                (
                    clean_status,
                    reply_message_id,
                    (error[:500] if error else None),
                    _now(),
                    int(message_id),
                    int(tg_user_id),
                ),
            )
            self._conn.commit()

    def defer_notification(
        self,
        notification_id: int,
        error: str,
        delay_sec: float,
        *,
        max_attempts: int = 5,
    ) -> bool:
        """Повторяет отправку позже; после max_attempts помечает failed."""
        next_at = datetime.now(timezone.utc) + timedelta(seconds=max(1.0, delay_sec))
        with self._lock:
            self._conn.execute(
                """
                UPDATE notifications
                SET attempts = attempts + 1,
                    status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE 'pending' END,
                    next_attempt_at = ?,
                    error = ?
                WHERE id = ?
                """,
                (max_attempts, next_at.isoformat(timespec="seconds"), error[:500], notification_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT status FROM notifications WHERE id = ?", (notification_id,)
            ).fetchone()
        return bool(row and row["status"] == "pending")

    def audit(self, tg_user_id: Optional[int], action: str, details: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit_log (tg_user_id, action, details, created_at) VALUES (?, ?, ?, ?)",
                (tg_user_id, action, details, _now()),
            )
            self._conn.commit()

    def recent_audit(self, limit: int = 20) -> list[dict[str, Any]]:
        """Последние записи аудита (для кнопки «Журнал действий» в админ-панели)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, tg_user_id, action, details, created_at
                FROM audit_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def eligible_monitor_users(self) -> list[User]:
        """Пользователи, которых можно мониторить от их имени: есть и Telegram, и Тетрика."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users "
                "WHERE tg_session_enc IS NOT NULL AND tetrika_cookie_enc IS NOT NULL "
                "ORDER BY tg_user_id"
            ).fetchall()
        return [_row_to_user(row) for row in rows]

    def active_monitor_users(self) -> list[User]:
        """Пользователи с подключёнными аккаунтами и включённым ботом."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM users "
                "WHERE tg_session_enc IS NOT NULL AND tetrika_cookie_enc IS NOT NULL "
                "AND COALESCE(bot_enabled, 1) = 1 "
                "ORDER BY tg_user_id"
            ).fetchall()
        return [_row_to_user(row) for row in rows]

    def stats(self) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN tg_session_enc IS NOT NULL THEN 1 ELSE 0 END) AS tg_linked,
                    SUM(CASE WHEN tg_chat_ok = 1 THEN 1 ELSE 0 END) AS tg_chat_ok,
                    SUM(CASE WHEN tetrika_cookie_enc IS NOT NULL THEN 1 ELSE 0 END) AS tetrika_linked,
                    SUM(CASE WHEN auto_reply = 1 THEN 1 ELSE 0 END) AS auto_reply,
                    SUM(CASE WHEN availability_mode = 'custom' THEN 1 ELSE 0 END) AS availability_custom,
                    SUM(CASE WHEN notify_scope = 'all' THEN 1 ELSE 0 END) AS notify_all,
                    SUM(CASE WHEN notify_heartbeat = 1 THEN 1 ELSE 0 END) AS notify_heartbeat,
                    SUM(CASE WHEN COALESCE(bot_enabled, 1) = 1 THEN 1 ELSE 0 END) AS bot_enabled,
                    SUM(CASE WHEN COALESCE(bot_enabled, 1) = 0 THEN 1 ELSE 0 END) AS bot_disabled
                FROM users
                """
            ).fetchone()
            slots_total = int(
                self._conn.execute("SELECT COUNT(*) FROM user_slots").fetchone()[0] or 0
            )
            slots_custom = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM user_slots WHERE source = ?", (SOURCE_CUSTOM,)
                ).fetchone()[0]
                or 0
            )
            notif_rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM notifications GROUP BY status"
            ).fetchall()
        notif = {str(r["status"]): int(r["cnt"] or 0) for r in notif_rows}
        return {
            "total": int(row["total"] or 0),
            "tg_linked": int(row["tg_linked"] or 0),
            "tg_chat_ok": int(row["tg_chat_ok"] or 0),
            "tetrika_linked": int(row["tetrika_linked"] or 0),
            "auto_reply": int(row["auto_reply"] or 0),
            "availability_custom": int(row["availability_custom"] or 0),
            "slots_total": slots_total,
            "slots_custom": slots_custom,
            "notify_all": int(row["notify_all"] or 0),
            "notify_heartbeat": int(row["notify_heartbeat"] or 0),
            "bot_enabled": int(row["bot_enabled"] or 0),
            "bot_disabled": int(row["bot_disabled"] or 0),
            "notifications_pending": notif.get("pending", 0),
            "notifications_sent": notif.get("sent", 0),
            "notifications_failed": notif.get("failed", 0),
            "notifications_filtered": notif.get("filtered", 0),
        }
