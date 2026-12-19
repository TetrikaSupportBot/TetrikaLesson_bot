from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

from config import load_config

CODE_FILE = Path(__file__).with_name("tg_code.txt")
PWD_FILE = Path(__file__).with_name("tg_password.txt")


async def wait_for_file(path: Path, timeout: float) -> str | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            value = path.read_text(encoding="utf-8-sig").strip()
            path.unlink(missing_ok=True)
            if value:
                return value
        await asyncio.sleep(1)
    return None


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("phone")
    parser.add_argument("--wait", type=int, default=600)
    args = parser.parse_args()

    CODE_FILE.unlink(missing_ok=True)
    PWD_FILE.unlink(missing_ok=True)

    config = load_config()
    client = TelegramClient(config.session_name, config.api_id, config.api_hash)
    await client.connect()
    try:
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Уже авторизовано: {me.first_name} (id={me.id})", flush=True)
            return

        sent = await client.send_code_request(args.phone)
        print("CODE_SENT", flush=True)
        print("WAITING_CODE", flush=True)

        code = await wait_for_file(CODE_FILE, args.wait)
        if not code:
            print("NO_CODE_TIMEOUT", flush=True)
            return

        print(f"GOT_CODE len={len(code)}", flush=True)
        try:
            await client.sign_in(phone=args.phone, code=code, phone_code_hash=sent.phone_code_hash)
        except SessionPasswordNeededError:
            print("NEED_PASSWORD", flush=True)
            pwd = await wait_for_file(PWD_FILE, args.wait)
            if not pwd:
                print("NO_PASSWORD_TIMEOUT", flush=True)
                return
            await client.sign_in(password=pwd)

        me = await client.get_me()
        print(f"SUCCESS id={me.id} name={me.first_name or ''} username=@{me.username}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR {type(exc).__name__}: {exc}", flush=True)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
