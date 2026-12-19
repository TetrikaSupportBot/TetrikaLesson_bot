from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Union

from dotenv import load_dotenv

load_dotenv()

ChatRef = Union[int, str]


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} должно быть целым числом, получено: {raw!r}") from exc


def _parse_chat_refs(raw: str) -> tuple[ChatRef, ...]:
    refs: list[ChatRef] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            refs.append(int(item))
        except ValueError:
            if not item.startswith("@"):
                item = "@" + item.lstrip("@")
            refs.append(item)
    return tuple(refs)


DEFAULT_SIMPLE_REPLIES: tuple[str, ...] = (
    "Ага, понял",
    "Ок",
    "Принято",
    "Хорошо",
    "Понял тебя",
    "Согласен",
    "Да, понял",
    "Ок, принял",
    "Спасибо, увидел",
    "Норм",
)


def _parse_simple_replies(raw: str) -> tuple[str, ...]:
    """Фразы для ответов без LLM, разделитель — `|`."""
    items = tuple(part.strip() for part in raw.split("|") if part.strip())
    return items or DEFAULT_SIMPLE_REPLIES


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    phone: str
    session_name: str
    db_path: str
    target_chats: tuple[ChatRef, ...]
    reply_mode: str
    reply_cooldown: float
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    max_history: int
    max_reply_chars: int
    system_prompt: str
    simple_replies: tuple[str, ...]
    log_level: str

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key and self.llm_model)


def load_config(*, require_telegram: bool = True) -> Config:
    api_id_raw = (os.getenv("API_ID") or "").strip()
    api_hash = (os.getenv("API_HASH") or "").strip()

    if require_telegram and (not api_id_raw or not api_hash):
        raise SystemExit(
            "Не заданы API_ID / API_HASH. Заполните их в .env "
            "(получить: https://my.telegram.org -> API development tools)."
        )

    try:
        api_id = int(api_id_raw) if api_id_raw else 0
    except ValueError as exc:
        raise SystemExit(f"API_ID должен быть числом, получено: {api_id_raw!r}") from exc

    reply_mode = (os.getenv("REPLY_MODE") or "off").strip().lower()
    if reply_mode not in {"off", "mention", "all"}:
        raise SystemExit("REPLY_MODE должен быть одним из: off, mention, all")

    return Config(
        api_id=api_id,
        api_hash=api_hash,
        phone=(os.getenv("PHONE") or "").strip(),
        session_name=(os.getenv("SESSION_NAME") or "reader").strip(),
        db_path=(os.getenv("DB_PATH") or "data/messages.sqlite3").strip(),
        target_chats=_parse_chat_refs(os.getenv("TARGET_CHATS") or ""),
        reply_mode=reply_mode,
        reply_cooldown=float(_env_int("REPLY_COOLDOWN_SECONDS", 20)),
        llm_api_key=(os.getenv("LLM_API_KEY") or "").strip(),
        llm_base_url=(os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1").strip(),
        llm_model=(os.getenv("LLM_MODEL") or "").strip(),
        max_history=max(2, _env_int("MAX_HISTORY_MESSAGES", 20)),
        max_reply_chars=max(100, min(4000, _env_int("MAX_REPLY_CHARS", 3500))),
        system_prompt=(
            os.getenv("SYSTEM_PROMPT")
            or "Ты — участник группового чата в Telegram. Пиши короткий и уместный ответ."
        ).strip(),
        simple_replies=_parse_simple_replies(os.getenv("SIMPLE_REPLIES") or ""),
        log_level=(os.getenv("LOG_LEVEL") or "INFO").strip().upper(),
    )
