from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _env_int(name: str, default: int = 0) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} должен быть целым числом, получено: {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise SystemExit(f"{name} должен быть числом, получено: {raw!r}") from exc


def _parse_ids(raw: str) -> tuple[int, ...]:
    ids: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return tuple(ids)


@dataclass(frozen=True)
class Settings:
    bot_token: str
    api_id: int
    api_hash: str
    encryption_key: str
    db_path: Path
    admin_ids: tuple[int, ...]
    calendar_url: str
    calendar_timeout: float
    flow_timeout_sec: int
    target_chat_id: int
    target_chat_title: str
    indiv_topic_id: Optional[int] = None


def load_settings() -> Settings:
    bot_token = (os.getenv("BOT_TOKEN") or "").strip()
    if not bot_token or ":" not in bot_token:
        raise SystemExit(
            "Не задан BOT_TOKEN. Добавьте токен от @BotFather в .env: BOT_TOKEN=123456:ABC..."
        )

    api_id = _env_int("MULTIBOT_API_ID") or _env_int("API_ID")
    api_hash = (os.getenv("MULTIBOT_API_HASH") or os.getenv("API_HASH") or "").strip()
    if not api_id or not api_hash:
        raise SystemExit(
            "Не заданы api_id/api_hash. Укажите MULTIBOT_API_ID/MULTIBOT_API_HASH "
            "или API_ID/API_HASH в .env (my.telegram.org -> API development tools)."
        )

    encryption_key = (os.getenv("MULTIBOT_ENCRYPTION_KEY") or "").strip()
    if not encryption_key:
        raise SystemExit(
            "Не задан MULTIBOT_ENCRYPTION_KEY. Сгенерируйте Fernet-ключ: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )

    raw_db = (os.getenv("MULTIBOT_DB_PATH") or "data/multibot.sqlite3").strip()
    db_path = Path(raw_db)
    if not db_path.is_absolute():
        db_path = ROOT / db_path

    raw_target_chat = (
        os.getenv("MULTIBOT_TARGET_CHAT_ID")
        or os.getenv("ZAMENY_CHAT_ID")
        or ""
    ).strip()
    if not raw_target_chat:
        raise SystemExit(
            "Не задан MULTIBOT_TARGET_CHAT_ID (id чата/группы замен) в .env"
        )
    try:
        target_chat_id = int(raw_target_chat)
    except ValueError as exc:
        raise SystemExit(
            f"MULTIBOT_TARGET_CHAT_ID должен быть целым числом, получено: {raw_target_chat!r}"
        ) from exc

    raw_indiv = (
        os.getenv("MULTIBOT_INDIV_TOPIC_ID")
        or os.getenv("ZAMENY_INDIV_TOPIC_ID")
        or ""
    ).strip()
    indiv_topic_id: Optional[int] = None
    if raw_indiv:
        try:
            indiv_topic_id = int(raw_indiv)
        except ValueError as exc:
            raise SystemExit(
                f"MULTIBOT_INDIV_TOPIC_ID должен быть целым числом, получено: {raw_indiv!r}"
            ) from exc

    return Settings(
        bot_token=bot_token,
        api_id=api_id,
        api_hash=api_hash,
        encryption_key=encryption_key,
        db_path=db_path,
        admin_ids=_parse_ids(os.getenv("MULTIBOT_ADMIN_IDS") or ""),
        calendar_url=(os.getenv("TETRIKA_CALENDAR_URL") or "https://tetrika-school.ru/api/calendar").strip(),
        calendar_timeout=_env_float("TETRIKA_TIMEOUT_SEC", 20.0),
        flow_timeout_sec=max(60, _env_int("MULTIBOT_FLOW_TIMEOUT_SEC", 300)),
        target_chat_id=target_chat_id,
        target_chat_title=(
            os.getenv("MULTIBOT_TARGET_CHAT_TITLE") or "Тетрика: чат преподавателей IT"
        ).strip(),
        indiv_topic_id=indiv_topic_id,
    )
