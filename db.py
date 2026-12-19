from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any


class Database:
    """Небольшая обёртка над SQLite для сохранения сообщений и ответов."""

    def __init__(self, path: str) -> None:
        db_path = Path(path)
        if db_path.parent and str(db_path.parent) not in {"", "."}:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode = WAL;

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    chat_title TEXT,
                    message_id INTEGER NOT NULL,
                    sender_id INTEGER,
                    sender_name TEXT,
                    text TEXT NOT NULL,
                    date TEXT NOT NULL,
                    is_outgoing INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'new',
                    suggested_reply TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(chat_id, message_id)
                );

                CREATE INDEX IF NOT EXISTS idx_messages_chat
                    ON messages(chat_id, id);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def save_message(
        self,
        *,
        chat_id: int,
        chat_title: str | None,
        message_id: int,
        sender_id: int | None,
        sender_name: str | None,
        text: str,
        date: str,
        is_outgoing: bool,
        status: str = "new",
    ) -> int | None:
        """Сохраняет сообщение. Возвращает id строки или None, если оно уже было."""
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO messages
                    (chat_id, chat_title, message_id, sender_id, sender_name, text, date, is_outgoing, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    chat_title,
                    message_id,
                    sender_id,
                    sender_name,
                    text,
                    date,
                    1 if is_outgoing else 0,
                    status,
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            return int(cur.lastrowid)

    def set_result(self, row_id: int, *, status: str, suggested_reply: str | None = None, error: str | None = None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE messages SET status = ?, suggested_reply = COALESCE(?, suggested_reply), error = ? WHERE id = ?",
                (status, suggested_reply, error, row_id),
            )
            self._conn.commit()

    def recent_messages(self, chat_id: int, limit: int, up_to_row_id: int) -> list[dict[str, Any]]:
        """Последние `limit` сообщений чата (включая сообщение up_to_row_id), по возрастанию id."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, message_id, sender_id, sender_name, text, date, is_outgoing, status, suggested_reply
                FROM messages
                WHERE chat_id = ? AND id <= ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (chat_id, up_to_row_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]
