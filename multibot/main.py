from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from .config import load_settings
from .crypto import SecretBox
from .db import Database
from .handlers import router
from .notifier import notification_loop
from .zameny_worker import ZamenyManager


def bot_commands() -> list[BotCommand]:
    """В меню Telegram оставлена только команда /start — всё остальное кнопками."""
    return [BotCommand(command="start", description="Открыть меню бота")]


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log = logging.getLogger("multibot")

    settings = load_settings()
    db = Database(settings.db_path)
    box = SecretBox(settings.encryption_key)
    bot = Bot(
        settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dispatcher = Dispatcher(storage=MemoryStorage())
    dispatcher.include_router(router)

    notifier_task: asyncio.Task[None] | None = None
    zameny_task: asyncio.Task[None] | None = None
    zameny_manager: ZamenyManager | None = None
    try:
        me = await bot.get_me()
        await bot.set_my_commands(bot_commands())
        await bot.delete_webhook(drop_pending_updates=True)
        notifier_task = asyncio.create_task(
            notification_loop(bot, db, box=box, settings=settings)
        )
        zameny_manager = ZamenyManager(settings, db, box)
        if zameny_manager.enabled:
            zameny_task = asyncio.create_task(zameny_manager.run())
        log.info("Онбординг-бот @%s запущен", me.username)
        await dispatcher.start_polling(
            bot,
            settings=settings,
            db=db,
            box=box,
            zameny_manager=zameny_manager,
        )
    finally:
        if zameny_manager is not None:
            zameny_manager.stop()
        if zameny_task is not None:
            zameny_task.cancel()
            try:
                await zameny_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if notifier_task is not None:
            notifier_task.cancel()
            try:
                await notifier_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await bot.session.close()
        db.close()
        log.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
