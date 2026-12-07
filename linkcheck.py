"""Persistent schedule for public Telegram links. Never follow a reassigned username."""
import asyncio
import logging
import time

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
import db

DAY = 86400


async def check(bot, ch):
    now = int(time.time())
    fields = {"check_after": now + DAY, "checked_at": now}
    delay = 1
    try:
        info = await bot.get_chat("@" + ch["username"])
        if (ch["tg_id"] and info.id != ch["tg_id"]) or info.type not in ("group", "supergroup", "channel"):
            fields.update(status="stale", link_issue="другой Telegram ID")
        else:
            fields.update(status="approved", link_errors=0, link_issue=None, tg_id=info.id)
            avatar = info.photo.big_file_id if info.photo else None
            if avatar != ch["avatar_id"]:
                fields.update(avatar_id=avatar, photo_id=None)
            try:
                fields["members"] = await bot.get_chat_member_count(info.id)
            except TelegramRetryAfter as exc:
                delay = exc.retry_after + 1
            except Exception:
                logging.warning("Cannot refresh members for #%s", ch["id"])
    except TelegramBadRequest as exc:
        if "chat not found" in exc.message.lower() or "username not occupied" in exc.message.lower():
            errors = ch["link_errors"] + 1
            fields.update(link_errors=errors, link_issue="чат не найден")
            if errors >= 3:
                fields["status"] = "stale"
        else:
            fields = {"check_after": now + 3600}
            logging.warning("Telegram rejected check for #%s", ch["id"])
    except TelegramRetryAfter as exc:
        delay = exc.retry_after + 1
        fields = {"check_after": now + delay}
    except Exception:
        logging.exception("Link check failed for #%s", ch["id"])
        fields = {"check_after": now + 3600}
    sets = ", ".join(f"{k}=?" for k in fields)
    await db.run(f"""UPDATE chats SET {sets} WHERE id=? AND username=? AND status=?
                     AND check_after=?""", *fields.values(), ch["id"], ch["username"],
                 ch["status"], ch["check_after"])
    return delay


async def worker(bot):
    while True:
        try:
            ch = await db.one("""SELECT * FROM chats WHERE status IN ('approved','stale')
                                AND username IS NOT NULL AND check_after<=?
                                ORDER BY check_after,id LIMIT 1""", int(time.time()))
            await asyncio.sleep(await check(bot, ch) if ch else 60)
        except Exception:
            logging.exception("Link checker paused")
            await asyncio.sleep(60)
