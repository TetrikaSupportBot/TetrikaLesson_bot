from __future__ import annotations

import logging
import random

from openai import AsyncOpenAI

from config import Config

log = logging.getLogger(__name__)


class ReplyGenerator:
    """Генерация ответа через любой OpenAI-совместимый API."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._client: AsyncOpenAI | None = None
        self._bag: list[str] = []
        self._last_simple: str | None = None
        if config.llm_enabled:
            self._client = AsyncOpenAI(
                api_key=config.llm_api_key,
                base_url=config.llm_base_url,
                timeout=60.0,
                max_retries=2,
            )
        else:
            log.warning(
                "LLM_API_KEY или LLM_MODEL не заданы — включены простые ответы из списка SIMPLE_REPLIES."
            )

    @property
    def enabled(self) -> bool:
        return self._client is not None

    async def generate(self, *, chat_title: str | None, history: list[dict]) -> str | None:
        if self._client is None:
            return self._simple_reply()

        lines: list[str] = []
        for item in history:
            author = "Я" if item["is_outgoing"] else (item.get("sender_name") or "Участник")
            text = (item.get("text") or "").strip()
            if not text:
                continue
            lines.append(f"{author}: {text}")

        dialog = "\n".join(lines[-self._config.max_history :])
        user_prompt = (
            f"Чат: {chat_title or 'группа'}\n\n"
            f"Последние сообщения:\n{dialog}\n\n"
            "Напиши один короткий и уместный ответ на последнее сообщение. "
            "Верни только текст ответа, без кавычек и пояснений."
        )

        try:
            response = await self._client.chat.completions.create(
                model=self._config.llm_model,
                messages=[
                    {"role": "system", "content": self._config.system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            )
            content = (response.choices[0].message.content or "").strip()
            if not content:
                return None
            return content[: self._config.max_reply_chars]
        except Exception as exc:  # noqa: BLE001 — хотим логировать любые ошибки провайдера
            log.exception("Ошибка LLM: %s", exc)
            return None

    def _simple_reply(self) -> str:
        """Ответ без LLM: случайная фраза из списка, без повторов подряд."""
        phrases = list(self._config.simple_replies)
        if not phrases:
            return "Ок"
        if not self._bag:
            random.shuffle(phrases)
            self._bag = phrases
        if len(self._bag) > 1 and self._bag[-1] == self._last_simple:
            self._bag[-1], self._bag[0] = self._bag[0], self._bag[-1]
        phrase = self._bag.pop()
        self._last_simple = phrase
        return phrase

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
