"""Periodic Telegram link checks and durable 24-hour recovery for catalog cards."""
import asyncio
import logging
import re
import time

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup
from telethon import errors, functions, types, utils

import db
from config import is_admin
from views import btn, kb, esc, link

DAY = 86400
BATCH = 20
log = logging.getLogger(__name__)
ADDRESS = re.compile(r"(?:(?:https?://)?(?:www\.)?(?:t|telegram)\.me/|@)"
                     r"([a-z][a-z0-9_]{0,31}|(?:\+|joinchat/)[a-z0-9_-]{8,128})/?", re.I | re.ASCII)


async def install(conn):
    await conn.executescript("""
        CREATE TABLE IF NOT EXISTS link_state(
            cid INTEGER PRIMARY KEY, due INTEGER DEFAULT 0, suspect INTEGER DEFAULT 0,
            deadline INTEGER, notice_due INTEGER DEFAULT 0, proposed TEXT, sender INTEGER);
        CREATE INDEX IF NOT EXISTS link_due ON link_state(due);
        CREATE TRIGGER IF NOT EXISTS link_reset AFTER UPDATE OF username,invite,tg_id ON chats
        WHEN NEW.username IS NOT OLD.username OR NEW.invite IS NOT OLD.invite OR NEW.tg_id IS NOT OLD.tg_id
        BEGIN
            DELETE FROM link_state WHERE cid=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS link_cleanup AFTER DELETE ON chats BEGIN
            DELETE FROM link_state WHERE cid=OLD.id;
            DELETE FROM votes WHERE chat_id=OLD.id;
            DELETE FROM reports WHERE chat_id=OLD.id;
            DELETE FROM card_views WHERE chat_id=OLD.id;
        END;
    """)


def normalize(text):
    raw = text.strip()
    match = ADDRESS.fullmatch(raw)
    if not match:
        return None
    target = match[1]
    if target.startswith("+") or "/" in target:
        token = target.rsplit("/", 1)[-1].lstrip("+")
        if raw.startswith("@") or token.isdecimal():
            return None
        return "https://t.me/+" + token
    return "@" + target.lower()


class Uncertain(Exception):
    """No definitive Telegram answer. Never interpret this as an invalid link."""


async def inspect_link(client, address):
    """None means confirmed invalid. A valid invite preview need not provide a chat ID."""
    try:
        if address.startswith("@"):
            result = await client(functions.contacts.ResolveUsernameRequest(address[1:]))
            if isinstance(result.peer, types.PeerUser):
                return None
            target = utils.get_peer_id(result.peer)
            entity = next((x for x in result.chats if utils.get_peer_id(x) == target), None)
        else:
            result = await client(functions.messages.CheckChatInviteRequest(address.split("+", 1)[1]))
            entity = getattr(result, "chat", result)
    except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError,
            errors.InviteHashExpiredError, errors.InviteHashInvalidError):
        return None
    if isinstance(entity, types.ChatInvite):
        kind = "channel" if entity.broadcast or (entity.channel and not entity.megagroup) else "group"
        return kind, None
    if isinstance(entity, (types.Chat, types.Channel)):
        kind = "channel" if getattr(entity, "broadcast", False) else "group"
        return kind, utils.get_peer_id(entity)
    raise Uncertain()


def matches(ch, result):
    if not result:
        return False
    kind, peer = result
    if ch["tg_id"] and peer and ch["tg_id"] != peer:
        return False
    return (ch["kind"] == "channel") == (kind == "channel")


async def check_card(client, ch):
    address = normalize(link(ch))
    if not address:
        raise Uncertain()
    result = await inspect_link(client, address)
    valid = matches(ch, result)
    # A legacy private invite can belong to a live channel. Do not remove it for its type.
    if ch["kind"] == "private_link" and result and not (ch["tg_id"] and result[1] and ch["tg_id"] != result[1]):
        valid = True
    now = int(time.time())
    async with db.transaction() as conn:
        # Never act on stale results from before a manual repair, transfer or archive.
        current = await conn.execute_fetchall("""SELECT c.*,s.suspect FROM chats c
            LEFT JOIN link_state s ON s.cid=c.id WHERE c.id=? AND c.status='approved'
            AND c.username IS ? AND c.invite IS ? AND c.tg_id IS ? AND c.added_by IS ?""",
            (ch["id"], ch["username"], ch["invite"], ch["tg_id"], ch["added_by"]))
        if not current:
            return
        cid = ch["id"]
        first = current[0]["suspect"] or 0
        if valid or not first or now < first + 300:
            due = now + DAY if valid else (first or now) + 300
            await conn.execute("""INSERT INTO link_state(cid,due,suspect) VALUES(?,?,?)
                ON CONFLICT(cid) DO UPDATE SET due=excluded.due,suspect=excluded.suspect""",
                (cid, due, 0 if valid else first or now))
        elif (ch["added_by"] or 0) <= 0:
            await conn.execute("DELETE FROM chats WHERE id=?", (cid,))
        else:
            await conn.execute("UPDATE chats SET status='relink' WHERE id=?", (cid,))
            await conn.execute("UPDATE link_state SET suspect=0,notice_due=0 WHERE cid=?", (cid,))
            await conn.execute("UPDATE owner_requests SET status='conflict',resolved=? WHERE cid=? AND status='pending'",
                               (now, cid))


def deadline_text(ts):
    return time.strftime("%d.%m.%Y %H:%M МСК", time.gmtime(ts + 10800))


def repair_button(cid):
    return btn("🔗 Добавить новую ссылку", f"relink:{cid}", style="success")


async def waiting(cid, uid):
    row = await db.one("""SELECT c.*,s.deadline,s.proposed FROM chats c JOIN link_state s ON c.id=s.cid
        WHERE c.id=? AND c.status='relink' AND (s.deadline IS NULL OR s.deadline>?)""",
        cid, int(time.time()))
    if row and (row["added_by"] == uid or is_admin(uid)):
        return row


async def submit(cid, uid, text):
    address = normalize(text)
    if not address:
        raise ValueError("Пришли одну ссылку t.me/… или @имя чата.")
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("""SELECT c.*,s.deadline,s.proposed FROM chats c
            JOIN link_state s ON s.cid=c.id WHERE c.id=? AND c.status='relink'""", (cid,))
        if not rows or (rows[0]["added_by"] != uid and not is_admin(uid)):
            raise ValueError("Карточка недоступна.")
        ch = dict(rows[0])
        if ch["deadline"] is not None and ch["deadline"] <= time.time():
            raise ValueError("Срок замены истёк.")
        if normalize(link(ch)) == address:
            raise ValueError("Это прежняя ссылка. Пришли новую.")
        if ch["proposed"]:
            raise ValueError("Предыдущая ссылка уже проверяется.")
        await conn.execute("UPDATE link_state SET proposed=?,sender=?,due=0 WHERE cid=?", (address, uid, cid))


async def restore(ch, result):
    """Apply a verified replacement without creating a new card or overwriting manual edits."""
    cid, addr, uid = ch["id"], ch["proposed"], ch["sender"]
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("""SELECT c.* FROM chats c JOIN link_state s ON c.id=s.cid
            WHERE c.id=? AND c.status='relink' AND s.proposed=? AND s.sender=?""", (cid, addr, uid))
        if not rows:
            return None
        current = dict(rows[0])
        error = None
        if current["added_by"] != uid and not is_admin(uid):
            error = "Нет доступа к карточке."
        elif not matches(current, result):
            error = "Ссылка не действует или ведёт в другой чат."
        else:
            username = addr[1:] if addr.startswith("@") else None
            invite = None if username else addr
            legacy = invite.replace("t.me/+", "t.me/joinchat/") if invite else None
            peer = result[1] or current["tg_id"]
            if await conn.execute_fetchall("""SELECT 1 FROM chats WHERE id<>? AND
                    (username=? OR invite IN (?,?) OR tg_id=?)""", (cid, username, invite, legacy, peer)):
                error = "Этот адрес или чат уже занят другой карточкой."
        if error:
            await conn.execute("UPDATE link_state SET proposed=NULL,sender=NULL WHERE cid=?", (cid,))
            return error
        kind = "channel" if result[0] == "channel" else ("supergroup" if username else "private_link")
        await conn.execute("""UPDATE chats SET username=?,invite=?,tg_id=?,kind=?,status='approved'
            WHERE id=?""", (username, invite, peer, kind, cid))
        await conn.execute("DELETE FROM reports WHERE chat_id=?", (cid,))
        await conn.execute("INSERT OR REPLACE INTO link_state(cid,due) VALUES(?,?)", (cid, int(time.time()) + DAY))
        return ""


async def check_batch(bot, client):
    now = int(time.time())
    rows = await db.q("""SELECT c.*,s.proposed,s.sender,s.deadline FROM chats c
        LEFT JOIN link_state s ON s.cid=c.id
        WHERE (c.status='approved' OR (c.status='relink' AND s.proposed IS NOT NULL))
        AND COALESCE(s.due,0)<=?
        ORDER BY s.proposed IS NOT NULL DESC, COALESCE(s.suspect,0)>0 DESC,
                 COALESCE(s.due,0), c.id LIMIT ?""", now, BATCH)
    for ch in rows:
        try:
            await asyncio.sleep(1.2)
            if not ch["proposed"]:
                await check_card(client, ch)
                continue
            result = await inspect_link(client, ch["proposed"])
            error = await restore(ch, result)
        except (errors.FloodError, errors.UnauthorizedError, errors.AuthKeyError):
            raise
        except (errors.RPCError, Uncertain, OSError, asyncio.TimeoutError) as exc:
            log.info("Link verification deferred #%d (%s)", ch["id"], type(exc).__name__)
            await db.run("""INSERT INTO link_state(cid,due) SELECT id,? FROM chats WHERE id=?
                ON CONFLICT(cid) DO UPDATE SET due=excluded.due""", int(time.time())+900, ch["id"])
            continue
        if error is not None:
            cid = ch["id"]
            retry = not ch["deadline"] or ch["deadline"] > time.time()
            text = (error + (" Попробуй ещё раз." if retry else " Срок замены истёк.")
                    if error else f"✅ Ссылка обновлена. Карточка #{cid} снова в каталоге.")
            buttons = kb([repair_button(cid)]) if error and retry else kb([btn("Мои чаты", "mine:0")])
            try:
                await bot.send_message(ch["added_by"], text, reply_markup=InlineKeyboardMarkup.model_validate(buttons))
            except Exception as exc:
                log.warning("Repair result #%d: %s", cid, type(exc).__name__)


async def maintain(bot):
    now = int(time.time())
    # A link submitted before the deadline stays protected while Telegram is checking it.
    await db.run("""DELETE FROM chats WHERE status='relink' AND id IN (
        SELECT cid FROM link_state WHERE deadline<=? AND proposed IS NULL)""", now)
    rows = await db.q("""SELECT c.id,c.title,c.added_by FROM chats c JOIN link_state s ON s.cid=c.id
        WHERE c.status='relink' AND s.deadline IS NULL AND s.notice_due<=?
        ORDER BY s.notice_due,c.id LIMIT 30""", now)
    for ch in rows:
        cid = ch["id"]
        # A concurrent admin repair can finish while previous notices are being sent.
        if not await db.one("SELECT 1 FROM chats WHERE id=? AND status='relink' AND added_by=?",
                            cid, ch["added_by"]):
            continue
        body = (f"⚠️ Чат «{esc(ch['title'] or 'Без названия')}» снят с публикации. "
                "Старая ссылка больше не работает.\n\n"
                "В течение 24 часов пришли новую ссылку на тот же чат. После проверки вернём "
                "карточку с её статистикой. Без замены карточка будет удалена из каталога.")
        try:
            await bot.send_message(ch["added_by"], body,
                reply_markup=InlineKeyboardMarkup.model_validate(kb([repair_button(cid)])))
        except TelegramRetryAfter as exc:
            await db.run("""UPDATE link_state SET notice_due=? WHERE deadline IS NULL
                         AND cid IN (SELECT id FROM chats WHERE status='relink')""",
                         int(time.time()) + exc.retry_after + 1)
            break
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            # Blocked users can still recover via /mychats after unblocking.
            if not isinstance(exc, TelegramForbiddenError) and "chat not found" not in str(exc).lower():
                await db.run("UPDATE link_state SET notice_due=? WHERE cid=?", now+300, cid)
                continue
            log.warning("Owner unavailable for card #%d", cid)
        except Exception as exc:
            log.warning("Notice #%d deferred: %s", cid, type(exc).__name__)
            await db.run("UPDATE link_state SET notice_due=? WHERE cid=?", now+300, cid)
            continue
        await db.run("""UPDATE link_state SET deadline=? WHERE cid=? AND deadline IS NULL
            AND EXISTS(SELECT 1 FROM chats WHERE id=? AND status='relink')""",
            int(time.time())+DAY, cid, cid)


async def worker(bot):
    while True:
        try:
            await maintain(bot)
        except Exception:
            log.exception("Catalog link maintenance")
        await asyncio.sleep(30)


async def summary():
    row = await db.one("""SELECT
        COUNT(CASE WHEN c.status='approved' AND COALESCE(s.due,0)<=? THEN 1 END) AS ready,
        COUNT(CASE WHEN c.status='approved' AND s.suspect>0 THEN 1 END) AS suspect,
        COUNT(CASE WHEN c.status='relink' AND s.proposed IS NULL THEN 1 END) AS waiting,
        COUNT(CASE WHEN c.status='relink' AND s.proposed IS NOT NULL THEN 1 END) AS submitted
        FROM chats c LEFT JOIN link_state s ON s.cid=c.id""", int(time.time()))
    return (f"<p><b>Ссылки каталога</b> · в очереди {row['ready']} · перепроверка {row['suspect']}<br>"
            f"Ждём замену {row['waiting']} · новых ссылок на проверке {row['submitted']}</p>")
