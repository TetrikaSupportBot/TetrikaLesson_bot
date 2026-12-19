from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from config import load_config

STATE = Path(__file__).with_name("login_state.json")


def save_state(data: dict) -> None:
    STATE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_state() -> dict:
    if not STATE.exists():
        raise SystemExit("Нет login_state.json — сначала выполните: python login.py --send-code +79991234567")
    return json.loads(STATE.read_text(encoding="utf-8"))


async def send_code(phone: str) -> None:
    config = load_config()
    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Сессия уже авторизована: {me.first_name or ''} (id={me.id})")
            return
        sent = await client.send_code_request(phone)
        save_state({"phone": phone, "phone_code_hash": sent.phone_code_hash})
        print("Код отправлен.")
        print("Он придёт в Telegram этого аккаунта (служебное сообщение), НЕ по SMS.")
        print("Дальше: python login.py --sign-in 12345")
    finally:
        await client.disconnect()


async def sign_in(code: str, password: str | None) -> None:
    state = load_state()
    config = load_config()
    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Сессия уже авторизована: {me.first_name or ''} (id={me.id})")
            return
        try:
            await client.sign_in(
                phone=state["phone"],
                code=code,
                phone_code_hash=state["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            if not password:
                print("Нужен облачный пароль (2FA). Запустите с --password.")
                raise SystemExit(2)
            await client.sign_in(password=password)
        me = await client.get_me()
        print(f"Готово. Вход выполнен: {me.first_name or ''} {me.last_name or ''} (id={me.id}, @{me.username})")
        STATE.unlink(missing_ok=True)
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Двухшаговый вход в Telegram для новой сессии")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--send-code", metavar="PHONE", help="Отправить код на номер, например +79991234567")
    group.add_argument("--sign-in", metavar="CODE", help="Войти по коду из Telegram")
    parser.add_argument("--password", help="Облачный пароль (2FA), если включён")
    args = parser.parse_args()

    if args.send_code:
        asyncio.run(send_code(args.send_code))
    else:
        asyncio.run(sign_in(args.sign_in, args.password))


if __name__ == "__main__":
    main()
