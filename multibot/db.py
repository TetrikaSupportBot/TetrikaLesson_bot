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
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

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
    def availability_mode_value(self) -> str:
        """Эффективный режим: custom только если заданы промежутки, иначе schedule."""
        mode = (self.availability_mode or MODE_SCHEDULE).strip().lower()
        if mode == MODE_CUSTOM and self.custom_windows:
            return MODE_CUSTOM
        return MODE_SCHEDULE


def _row_to_user(row: sqlite3.Row) -> User:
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
    )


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

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def upsert_user(self, tg_user_id: int, username: Optional[str], first_name: Optional[str]) -> User:
        now = _now()
        with self._lock:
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
            self._conn.commit()
        user = self.get_user(tg_user_id)
        assert user is not None
        return user

    def get_user(self, tg_user_id: int) -> Optional[User]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE tg_user_id = ?", (tg_user_id,)
            ).fetchone()
        return _row_to_user(row) if row else None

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
        """Сохраняет выбранные группы типов замен (one_time / permanent)."""
        raw = dump_offer_kinds(kinds)
        with self._lock:
            self._conn.execute(
                "UPDATE users SET offer_kinds = ?, updated_at = ? WHERE tg_user_id = ?",
                (raw, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_offer_increased_only(self, tg_user_id: int, enabled: bool) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE users SET offer_increased_only = ?, updated_at = ? WHERE tg_user_id = ?",
                (1 if enabled else 0, _now(), tg_user_id),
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

    def set_availability_mode(self, tg_user_id: int, mode: str) -> None:
        clean = MODE_CUSTOM if (mode or "").strip().lower() == MODE_CUSTOM else MODE_SCHEDULE
        with self._lock:
            self._conn.execute(
                "UPDATE users SET availability_mode = ?, updated_at = ? WHERE tg_user_id = ?",
                (clean, _now(), tg_user_id),
            )
            self._conn.commit()

    def set_custom_availability(
        self, tg_user_id: int, raw: Optional[str], *, mode: Optional[str] = None
    ) -> None:
        """Сохраняет JSON промежутков (или None — очистить); mode меняет режим заодно."""
        with self._lock:
            if mode is None:
                self._conn.execute(
                    "UPDATE users SET custom_availability = ?, updated_at = ? WHERE tg_user_id = ?",
                    (raw, _now(), tg_user_id),
                )
            else:
                clean = MODE_CUSTOM if (mode or "").strip().lower() == MODE_CUSTOM else MODE_SCHEDULE
                self._conn.execute(
                    "UPDATE users SET custom_availability = ?, availability_mode = ?, updated_at = ? "
                    "WHERE tg_user_id = ?",
                    (raw, clean, _now(), tg_user_id),
                )
            self._conn.commit()

    def delete_user(self, tg_user_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM users WHERE tg_user_id = ?", (tg_user_id,))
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
        """Последние записи аудита (для /audit администратора)."""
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
            "notify_all": int(row["notify_all"] or 0),
            "notify_heartbeat": int(row["notify_heartbeat"] or 0),
            "bot_enabled": int(row["bot_enabled"] or 0),
            "bot_disabled": int(row["bot_disabled"] or 0),
            "notifications_pending": notif.get("pending", 0),
            "notifications_sent": notif.get("sent", 0),
            "notifications_failed": notif.get("failed", 0),
            "notifications_filtered": notif.get("filtered", 0),
        }
