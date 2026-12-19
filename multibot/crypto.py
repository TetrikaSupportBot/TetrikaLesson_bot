from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken


class SecretBox:
    """Шифрует секреты (Telegram-сессии и cookie) перед записью в SQLite."""

    def __init__(self, key: str) -> None:
        key = (key or "").strip()
        if not key:
            raise ValueError("Пустой ключ шифрования")
        try:
            self._fernet = Fernet(key.encode("ascii"))
        except Exception as exc:  # noqa: BLE001
            raise ValueError("MULTIBOT_ENCRYPTION_KEY не похож на Fernet-ключ") from exc

    def encrypt(self, value: str | None) -> str | None:
        if not value:
            return None
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeError):
            return None
