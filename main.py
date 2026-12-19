from __future__ import annotations

import argparse
import asyncio
import logging
import time
from dataclasses import dataclass

from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.tl.types import Channel, Chat

from config import Config, load_config
from db import Database
from llm import ReplyGenerator

log = logging.getLogger("tg-group-reader")


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


@dataclass(slots=True)
class Job:
    row_id: int
    chat_id: int
    chat_title: str | None
    message_id: int
    sender_id: int | None
    sender_name: str | None
    text: str
    date: str


async def list_chats(client: TelegramClient) -> None:
    me = await client.get_me()
    print(f"Аккаунт: {me.first_name or ''} {me.last_name or ''}".strip() + f" (id={me.id}, @{me.username})")
    print("\nГруппы и супергруппы, в которых состоит аккаунт:\n")
    found = 0
    async for dialog in client.iter_dialogs():
        entity = dialog.entity
        if isinstance(entity, (Chat, Channel)) and not getattr(entity, "broadcast", False):
            kind = "супергруппа" if getattr(entity, "megagroup", False) else "группа"
            username = f" @{entity.username}" if getattr(entity, "username", None) else ""
            print(f"{dialog.id}\t{kind}\t{dialog.name}{username}")
            found += 1
    if found == 0:
        print("(группы не найдены)")


async def resolve_targets(client: TelegramClient, refs: tuple[int | str, ...]) -> set[int]:
    """Преобразует ID/@username из TARGET_CHATS в множество размеченных chat_id."""
    target_ids: set[int] = set()
    for ref in refs:
        try:
            entity = await client.get_entity(ref)
            marked_id = utils.get_peer_id(entity)
            target_ids.add(marked_id)
            log.info("Целевой чат: %s (%s)", getattr(entity, "title", entity), marked_id)
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"Не удалось найти чат {ref!r} из TARGET_CHATS: {exc}. "
                "Проверьте ID/@username (команда: python main.py --list-chats)."
            ) from exc
    return target_ids


def display_name(entity: object, fallback: str = "Участник") -> str:
    if entity is None:
        return fallback
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    full = f"{first} {last}".strip()
    if full:
        return full
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    return fallback


class GroupResponder:
    def __init__(
        self,
        config: Config,
        client: TelegramClient,
        db: Database,
        generator: ReplyGenerator,
        target_ids: set[int],
        me_id: int,
        me_username: str | None,
    ) -> None:
        self._config = config
        self._client = client
        self._db = db
        self._generator = generator
        self._target_ids = target_ids
        self._me_id = me_id
        self._me_username = (me_username or "").lower()
        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._last_reply_at: dict[int, float] = {}

    async def on_new_message(self, event: events.NewMessage.Event) -> None:
        if not event.is_group:
            return
        if self._target_ids and event.chat_id not in self._target_ids:
            return

        text = (event.raw_text or "").strip()
        if not text:
            return

        chat = getattr(event, "chat", None) or await event.get_chat()
        chat_title = getattr(chat, "title", None) or "Группа"

        sender = None
        try:
            sender = await event.get_sender()
        except Exception:  # noqa: BLE001
            pass

        sender_id = getattr(sender, "id", None) or event.sender_id
        sender_name = display_name(sender, fallback=str(sender_id or "Участник"))
        is_outgoing = bool(event.out)
        is_bot = bool(getattr(sender, "bot", False)) if sender is not None else False

        if is_outgoing:
            status = "own"
        elif is_bot:
            status = "skipped"
        else:
            status = "new"

        row_id = await asyncio.to_thread(
            self._db.save_message,
            chat_id=event.chat_id,
            chat_title=chat_title,
            message_id=event.id,
            sender_id=sender_id,
            sender_name=sender_name,
            text=text,
            date=event.date.isoformat(),
            is_outgoing=is_outgoing,
            status=status,
        )
        if row_id is None:
            return

        if status != "new":
            return

        log.info("[%s] %s: %s", chat_title, sender_name, text[:160])
        self._queue.put_nowait(
            Job(
                row_id=row_id,
                chat_id=event.chat_id,
                chat_title=chat_title,
                message_id=event.id,
                sender_id=sender_id,
                sender_name=sender_name,
                text=text,
                date=event.date.isoformat(),
            )
        )

    def _should_reply(self, job: Job, reply: str) -> tuple[bool, str]:
        mode = self._config.reply_mode
        if mode == "off":
            return False, "analyzed"
        if mode == "mention":
            if not self._me_username or f"@{self._me_username}" not in job.text.lower():
                return False, "analyzed"
        now = time.monotonic()
        last = self._last_reply_at.get(job.chat_id)
        if last is not None and now - last < self._config.reply_cooldown:
            return False, "throttled"
        return True, "reply"

    async def worker(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                await self._process(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка обработки сообщения %s/%s", job.chat_id, job.message_id)
                await asyncio.to_thread(
                    self._db.set_result,
                    job.row_id,
                    status="error",
                    error="unexpected worker error",
                )
            finally:
                self._queue.task_done()

    async def _process(self, job: Job) -> None:
        history = await asyncio.to_thread(
            self._db.recent_messages,
            job.chat_id,
            self._config.max_history,
            job.row_id,
        )
        reply = await self._generator.generate(chat_title=job.chat_title, history=history)
        if not reply:
            await asyncio.to_thread(
                self._db.set_result,
                job.row_id,
                status="skipped" if not self._generator.enabled else "error",
                error=None if not self._generator.enabled else "LLM returned empty response",
            )
            return

        log.info("Предложенный ответ [%s]: %s", job.chat_title, reply)

        should_reply, status = self._should_reply(job, reply)
        if not should_reply:
            await asyncio.to_thread(
                self._db.set_result,
                job.row_id,
                status=status,
                suggested_reply=reply,
            )
            if status == "throttled":
                log.info("Ответ пропущен из-за кулдауна (%ss) в чате %s", self._config.reply_cooldown, job.chat_title)
            return

        try:
            await self._send(job, reply)
        except Exception as exc:  # noqa: BLE001
            log.exception("Не удалось отправить ответ в %s", job.chat_title)
            await asyncio.to_thread(
                self._db.set_result,
                job.row_id,
                status="error",
                suggested_reply=reply,
                error=f"send failed: {exc}",
            )
            return

        self._last_reply_at[job.chat_id] = time.monotonic()
        await asyncio.to_thread(
            self._db.set_result,
            job.row_id,
            status="replied",
            suggested_reply=reply,
        )
        log.info("Ответ отправлен в [%s]", job.chat_title)

    async def _send(self, job: Job, reply: str) -> None:
        try:
            await self._client.send_message(job.chat_id, reply, reply_to=job.message_id)
        except FloodWaitError as exc:
            wait = int(exc.seconds) + 1
            log.warning("Telegram просит подождать %s сек. (FloodWait), ждём и пробуем ещё раз", wait)
            await asyncio.sleep(wait)
            await self._client.send_message(job.chat_id, reply, reply_to=job.message_id)


async def run(args: argparse.Namespace) -> None:
    config = load_config()
    setup_logging(config.log_level)

    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        phone = config.phone or input("Please enter your phone (например +79991234567): ").strip()
        if not phone:
            raise SystemExit("Не указан номер телефона. Заполните PHONE в .env")
        await client.start(phone=phone)

    try:
        if args.list_chats:
            await list_chats(client)
            return

        me = await client.get_me()
        target_ids = await resolve_targets(client, config.target_chats) if config.target_chats else set()
        if not target_ids:
            log.info("TARGET_CHATS не задан — читаются все группы, в которых состоит аккаунт")
        else:
            log.info("Отслеживается чатов: %s", len(target_ids))

        if config.reply_mode == "mention" and not me.username:
            log.warning("REPLY_MODE=mention, но у аккаунта нет @username — отвечать на упоминания не получится")

        db = Database(config.db_path)
        generator = ReplyGenerator(config)
        responder = GroupResponder(
            config=config,
            client=client,
            db=db,
            generator=generator,
            target_ids=target_ids,
            me_id=me.id,
            me_username=me.username,
        )

        worker_task = asyncio.create_task(responder.worker())

        @client.on(events.NewMessage)
        async def _handler(event: events.NewMessage.Event) -> None:
            try:
                await responder.on_new_message(event)
            except Exception:  # noqa: BLE001
                log.exception("Ошибка в обработчике нового сообщения")

        log.info(
            "Запущено. Аккаунт: %s (id=%s). Режим ответов: %s. БД: %s",
            display_name(me, str(me.id)),
            me.id,
            config.reply_mode,
            config.db_path,
        )
        log.info("Ожидание сообщений... (Ctrl+C для остановки)")

        try:
            await client.run_until_disconnected()
        finally:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass
            await generator.close()
            db.close()
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Чтение групп Telegram от имени пользовательского аккаунта (MTProto/Telethon)")
    parser.add_argument("--list-chats", action="store_true", help="Показать группы аккаунта с их chat_id и выйти")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nОстановлено пользователем.")


if __name__ == "__main__":
    main()
