"""One-time interactive Telethon login on your own PC. Never run as the bot."""
import asyncio
from getpass import GetPassWarning, getpass
import os
from pathlib import Path
import re
import sys
import warnings

from telethon import TelegramClient
from telethon.sessions import StringSession


async def create(path):
    if path.exists():
        raise SystemExit(f"{path.name} уже существует. Выбери другую папку, чтобы сохранить старую сессию.")
    api_id = input("API_ID: ").strip()
    api_hash = getpass("API_HASH (ввод скрыт): ").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise SystemExit("Проверь API_ID и API_HASH.")
    phone = input("Номер второго аккаунта с кодом страны (+...): ").strip()
    if not re.fullmatch(r"\+[0-9]{5,15}", phone):
        raise SystemExit("Укажи номер с плюсом, без пробелов.")
    client = TelegramClient(StringSession(), int(api_id), api_hash,
                            device_model="ChatCatalog", receive_updates=False)
    try:
        await client.start(phone=phone, code_callback=lambda: getpass("Код Telegram (ввод скрыт): "))
        account = await client.get_me()
        if not account or account.bot:
            raise SystemExit("Нужен пользовательский аккаунт Telegram.")
        value = client.session.save()
        if not value:
            raise SystemExit("Telethon не создал сессию.")
    finally:
        await client.disconnect()
    # Exclusive creation also protects against a file appearing during sign-in.
    with open(path, "x", encoding="ascii", opener=lambda name, flags: os.open(name, flags, 0o600)) as stream:
        stream.write(value)
    print(f"Готово. Аккаунт …{str(account.id)[-4:]}. Файл {path.name} создан в текущей папке.")
    print("Загрузи его в закрытую папку /app/data на BotHost. Не отправляй файл в чат.")


if __name__ == "__main__":
    if not sys.stdin.isatty():
        sys.exit("Запусти скрипт вручную в терминале на своём ПК.")
    warnings.simplefilter("error", GetPassWarning)
    try:
        asyncio.run(create(Path("catalog_new.session")))
    except (KeyboardInterrupt, EOFError):
        sys.exit("Вход отменён.")
    except Exception as exc:
        sys.exit(f"Ошибка при создании сессии ({type(exc).__name__}).")
