"""Read selected public channel feeds via an existing Telethon user session."""
import asyncio
import base64
import binascii
import logging
import os
import re
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path

from aiogram.exceptions import TelegramRetryAfter
from telethon import TelegramClient, errors, functions, types, utils
from telethon.crypto import AuthKey
from telethon.sessions import MemorySession, StringSession

import config
import linkcheck
import db
from importer import post_fields, resolve
from linkparser import Found, USERNAME, extract, parse_post

INTERVAL = 300
BATCH = 100
MAX_SOURCES = 10
MAX_COVER = 512 * 1024
log = logging.getLogger(__name__)


class SetupError(Exception):
    """Only locally defined, non-sensitive text is safe for the panel."""


def owner(uid):
    selected = os.getenv("USERBOT_OWNER_ID", "").strip()
    if not selected:
        return len(config.ADMINS) == 1 and uid in config.ADMINS
    return uid in config.ADMINS and str(uid) == selected


def _string_session(value):
    """Only accept a complete, canonical Telethon login. Never echo the input."""
    try:
        session = StringSession(value)
        if (session.auth_key and session.dc_id and session.port
                and session.save() == value):
            return session
    except (ValueError, struct.error):
        pass
    raise SetupError("Некорректная StringSession Telethon. Нужна полная строка без кавычек и переносов.")


def _read_session(path):
    """Use a read-only snapshot of an existing login. Never upgrade the uploaded file."""
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        prefix = stream.read(1025)
    if not prefix:
        raise SetupError("Файл .session пуст. Загрузите файл после завершения работы Telethon на ПК.")
    if not prefix.startswith(b"SQLite format 3\x00"):
        if prefix.startswith((b"PK\x03\x04", b"Rar!", b"7z\xbc\xaf", b"\x1f\x8b")):
            raise SetupError("Вместо .session загружен архив. Распакуй его на ПК и загрузи файл Telethon.")
        raw = prefix.removeprefix(b"\xef\xbb\xbf").strip()
        if raw.startswith(b"U1FMaXRlIGZvcm1hdCAzA"):
            raise SetupError("Файл похож на SQLite в Base64. Проверь USERBOT_SESSION. "
                             "Для новой сессии укажи /app/data/catalog_new.session.")
        if len(prefix) <= 1024:
            # Some upload tools wrap the entire text file in Base64. Accept
            # just one layer, still requiring an exact Telethon round trip.
            if not raw.startswith(b"1"):
                try:
                    raw = base64.b64decode(b"".join(raw.splitlines()), validate=True)
                except binascii.Error:
                    raw = b""
            if raw.startswith(b"1") and raw.isascii():
                return _string_session(raw.decode("ascii"))
        raise SetupError(f"Неизвестный формат .session ({size} байт). Проверь USERBOT_SESSION. "
                         "Нужен файл SQLite или StringSession Telethon.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        if "user_id" in cols and "server_address" not in cols:
            raise SetupError("Похоже на Pyrogram. Создай отдельную сессию Telethon.")
        if not {"dc_id", "server_address", "port", "auth_key"} <= cols:
            raise SetupError("В базе нет таблицы сессий Telethon нужного формата. Проверь выбранный файл.")
        # Select by name; optional columns vary between Telethon versions.
        rows = conn.execute("SELECT dc_id,server_address,port,auth_key FROM sessions LIMIT 2").fetchall()
    if not rows or not rows[0][3]:
        raise SetupError("Сессия без авторизации. Заверши вход в Telethon на ПК и загрузи файл заново.")
    if len(rows) != 1:
        raise SetupError("В файле несколько сессий. Нужен отдельный файл одного аккаунта Telethon.")
    dc, server, port, key = rows[0]
    if not isinstance(key, bytes) or len(key) != 256:
        raise SetupError("Неполные данные авторизации Telethon. Проверь исходный файл на ПК.")
    if not (isinstance(dc, int) and dc > 0 and isinstance(server, str) and server.strip()
            and isinstance(port, int) and 0 < port <= 65535):
        raise SetupError("Повреждены параметры подключения в .session. Проверь исходный файл на ПК.")
    session = MemorySession()
    session.set_dc(dc, server, port)
    session.auth_key = AuthKey(data=key)
    return session


def _storage_error(exc):
    # Display only known error categories. Never log the exception text or file contents.
    code = getattr(exc, "sqlite_errorcode", 0) & 255
    if code in (sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_BUSY):
        return "Файл сессии занят. Останови второй процесс с этой сессией и повтори запуск."
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return "Повреждён файл SQLite. Закрой Telethon на ПК и заново загрузи исходную сессию."
    if code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_PERM):
        return "SQLite не может открыть базу. Проверь доступ к файлу и загрузи сессию после закрытия Telethon на ПК."
    return "Ошибка чтения сессии: " + (getattr(exc, "sqlite_errorname", None) or type(exc).__name__)


def _configured_session():
    value = os.getenv("SESSION_STRING", "").strip()
    if value:
        try:
            return _string_session(value)
        except SetupError:
            raise SetupError("Проверь SESSION_STRING. Чтобы использовать файл, очисти эту переменную.") from None
    path = Path(os.getenv("USERBOT_SESSION", "").strip() or "catalog_user.session")
    if not path.is_absolute():
        path = Path(config.DATA_DIR or ".") / path
    if path.suffix.lower() != ".session":
        raise SetupError("USERBOT_SESSION должен указывать на файл с расширением .session.")
    try:
        return _read_session(path)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        raise SetupError("Файл .session не найден на хостинге. Проверь USERBOT_SESSION.") from None
    except PermissionError:
        raise SetupError("Нет права чтения файла .session. Проверь доступ для процесса бота на хостинге.") from None
    except (sqlite3.Error, OSError) as exc:
        raise SetupError(_storage_error(exc)) from None


def make_client():
    api_id = os.getenv("API_ID", "").strip()
    api_hash = os.getenv("API_HASH", "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,9}", api_id) or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise SetupError("Проверь API_ID и API_HASH на хостинге.")
    session = _configured_session()
    try:
        return TelegramClient(session, int(api_id), api_hash, receive_updates=False,
                              use_ipv6=":" in session.server_address, flood_sleep_threshold=0,
                              request_retries=1, connection_retries=1)
    except (ValueError, TypeError) as exc:
        raise SetupError("Не удалось создать клиент Telethon: " + type(exc).__name__) from None


async def install(conn):
    await conn.executescript("""
        CREATE TABLE IF NOT EXISTS feed_settings (
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER DEFAULT 0, retry_at INTEGER DEFAULT 0);
        INSERT OR IGNORE INTO feed_settings(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS feed_sources (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL,
            peer INTEGER, backlog INTEGER NOT NULL, cursor INTEGER,
            in_progress INTEGER, next_link INTEGER DEFAULT 0,
            posts INTEGER DEFAULT 0, published INTEGER DEFAULT 0,
            skipped INTEGER DEFAULT 0, checked INTEGER, issue TEXT);
        CREATE TABLE IF NOT EXISTS feed_covers(cid INTEGER PRIMARY KEY, jpeg BLOB NOT NULL);
    """)
    cols = {r[1] for r in await conn.execute_fetchall("PRAGMA table_info(chats)")}
    if "feed_cover" not in cols:
        await conn.execute("ALTER TABLE chats ADD COLUMN feed_cover INTEGER DEFAULT 0")
    cols = {r[1] for r in await conn.execute_fetchall("PRAGMA table_info(feed_sources)")}
    if "covers_checked" not in cols:
        await conn.execute("ALTER TABLE feed_sources ADD COLUMN covers_checked INTEGER DEFAULT 0")
    await conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS feed_cover_deleted AFTER DELETE ON chats BEGIN
            DELETE FROM feed_covers WHERE cid=OLD.id;
        END;
        CREATE TRIGGER IF NOT EXISTS feed_cover_cached AFTER UPDATE OF cover_id ON chats
        WHEN OLD.feed_cover=1 BEGIN
            UPDATE chats SET feed_cover=0 WHERE id=OLD.id;
            DELETE FROM feed_covers WHERE cid=OLD.id;
        END;
    """)


async def add_source(value):
    match = re.fullmatch(r"(?:(?:https?://)?t\.me/|@)?(" + USERNAME +
                         r")/?(?:\s+(all|[0-9]{1,3}))?", value.strip(), re.I)
    if not match:
        return "Формат: /source @channel 100"
    name, depth = match.groups()
    name = name.lower()
    depth = (depth or "100").lower()
    if name in config.SOURCE_CHANNELS:
        return "Этот канал уже указан в SOURCE_CHANNELS. Выбери один способ импорта."
    if depth != "all" and int(depth) > BATCH:
        return "Укажи от 0 до 100 или all."
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("SELECT name FROM feed_sources")
        if name in {r["name"] for r in rows}:
            return "Этот источник уже есть. Позиция чтения сохранена."
        if len(rows) >= MAX_SOURCES:
            return "Достигнут лимит источников. Удали ненужный."
        await conn.execute("INSERT INTO feed_sources(name,backlog) VALUES(?,?)",
                           (name, -1 if depth == "all" else int(depth)))
    return f"Добавлен @{name}. Проверка канала при следующем запуске импорта."


def links(message, source):
    text = message.message or ""
    entities = [dict(type="text_link", offset=e.offset, length=e.length, url=e.url)
                for e in message.entities or [] if isinstance(e, types.MessageEntityTextUrl)]
    for row in getattr(getattr(message, "reply_markup", None), "rows", []):
        for button in row.buttons:
            # New TL layers place URL fields on the inline button type.
            url = getattr(getattr(button, "type", button), "url", None)
            if url and re.match(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/", url, re.I):
                text += "\n" + url
    result = {}
    for link in extract(text, entities):
        if link.key == source:
            continue
        if link.kind == "invite":
            token = link.key.rsplit("/", 1)[-1].lstrip("+")
            if not re.fullmatch(r"[a-zA-Z0-9_-]{8,}", token) or token.isdecimal():
                continue
            link = Found("invite", "https://t.me/+" + token, link.label)
        result[link.key] = link
    return list(result.values()), post_fields(parse_post(text, entities)) if len(result) == 1 else {}


async def private_group(client, token):
    try:
        preview = await client(functions.messages.CheckChatInviteRequest(token))
    except (errors.InviteHashInvalidError, errors.InviteHashExpiredError, errors.InviteHashEmptyError):
        return None
    entity = getattr(preview, "chat", preview)
    if (getattr(entity, "broadcast", False) or getattr(entity, "scam", False)
            or getattr(entity, "fake", False)):
        return None
    if isinstance(entity, types.ChatInvite):
        if (entity.channel and not entity.megagroup) or entity.subscription_pricing:
            return None
    elif not (isinstance(entity, types.Chat) or
              (isinstance(entity, types.Channel) and entity.megagroup)):
        return None
    data = dict(kind="private_link", title=entity.title, members=entity.participants_count or 0)
    if not isinstance(entity, types.ChatInvite):
        data["tg_id"] = utils.get_peer_id(entity)
    if getattr(entity, "about", None):
        data["about"] = entity.about[:400]
    return data


async def candidate(bot, client, link, extra):
    if link.kind == "public":
        if await db.find_existing(username=link.key):
            return None
        await asyncio.sleep(0.5)
        data = await resolve(bot, link, propagate_retry=True)
        if not data or data["kind"] not in ("group", "supergroup"):
            return None
    else:
        token = link.key.split("+", 1)[1]
        if (await db.find_existing(invite=link.key) or
                await db.find_existing(invite="https://t.me/joinchat/" + token)):
            return None
        await asyncio.sleep(1.2)
        data = await private_group(client, token)
        if not data:
            return None
        data.update(invite=link.key)
    for key in ("age", "tags", "about"):
        if key in extra and not data.get(key):
            data[key] = extra[key][:400]
    return data


async def post_cover(client, msg):
    media = getattr(msg, "media", None)
    if (getattr(msg, "noforwards", False) or not isinstance(media, types.MessageMediaPhoto)
            or media.ttl_seconds or media.spoiler or not isinstance(media.photo, types.Photo)):
        return None
    sizes = []
    for size in media.photo.sizes:
        if isinstance(size, types.PhotoSizeProgressive):
            length = max(size.sizes, default=0)
        elif isinstance(size, types.PhotoSize):
            length = size.size
        else:
            continue
        if max(size.w, size.h) <= 1280 and 0 < length <= MAX_COVER:
            sizes.append(size)
    if not sizes:
        return None
    thumb = max(sizes, key=lambda s: s.w * s.h)
    try:
        await asyncio.sleep(1)
        data = await asyncio.wait_for(client.download_media(media, file=bytes, thumb=thumb.type), 20)
    except (errors.FloodError, errors.UnauthorizedError, errors.AuthKeyError):
        raise
    except Exception as exc:
        log.info("Post cover unavailable: %s", type(exc).__name__)
        return None
    if isinstance(data, bytes) and data.startswith(b"\xff\xd8\xff") and len(data) <= MAX_COVER:
        return data


async def store_cover(conn, cid, jpeg):
    await conn.execute("INSERT INTO feed_covers(cid,jpeg) VALUES(?,?)", (cid, jpeg))
    await conn.execute("UPDATE chats SET feed_cover=1 WHERE id=?", (cid,))


async def backfill_covers(client, channel, source):
    """Only revisit already processed posts. Never move the import cursor or create cards."""
    origin = "@" + source["name"]
    eligible = """source=? AND added_by=0 AND status='approved' AND cover_id IS NULL
                  AND feed_cover=0 AND COALESCE(cover_id_manual,0)=0"""
    rows = await db.q("SELECT id,username,invite FROM chats WHERE " + eligible, origin)
    missing = {(r["username"] or "").lower() or r["invite"]: r for r in rows}
    if missing and source["cursor"]:
        posts = await client.get_messages(channel, limit=BATCH, max_id=source["cursor"] + 1)
        for msg in posts:
            found, _ = links(msg, source["name"])
            if len(found) != 1 or found[0].key not in missing:
                continue
            jpeg = await post_cover(client, msg)
            if not jpeg:
                continue
            ch = missing.pop(found[0].key)
            async with db.transaction() as conn:
                if await conn.execute_fetchall("SELECT id FROM chats WHERE " + eligible + """
                        AND id=? AND username IS ? AND invite IS ?
                        AND EXISTS(SELECT 1 FROM feed_sources WHERE id=?)""",
                        (origin, ch["id"], ch["username"], ch["invite"], source["id"])):
                    await store_cover(conn, ch["id"], jpeg)
            if not missing:
                break
    await db.run("UPDATE feed_sources SET covers_checked=1 WHERE id=?", source["id"])


async def save_step(source, mid, index, total, card, jpeg=None):
    """Commit cards, counters and cursor together. A removed source cannot publish."""
    async with db.transaction() as conn:
        sid = source["id"]
        rows = await conn.execute_fetchall(
            "SELECT in_progress,next_link FROM feed_sources WHERE id=? AND cursor<?", (sid, mid))
        if not rows or (rows[0]["in_progress"] == mid and rows[0]["next_link"] > index):
            return False
        added = 0
        if card:
            cur = await conn.execute("""
                INSERT OR IGNORE INTO chats(tg_id,username,invite,title,kind,members,avatar_id,
                        age,tags,about,status,added_by,source,created_at)
                SELECT :tg_id,:username,:invite,:title,:kind,:members,:avatar_id,
                        :age,:tags,:about,'approved',0,:source,:created_at
                WHERE NOT EXISTS(SELECT 1 FROM chats WHERE tg_id=:tg_id)
                """, dict.fromkeys(("tg_id", "username", "invite", "avatar_id", "age", "tags", "about"))
                | card | {"source": "@" + source["name"], "created_at": int(time.time())})
            added = cur.rowcount
            if added and jpeg:
                await store_cover(conn, cur.lastrowid, jpeg)
        done = index + 1 >= total
        await conn.execute("""UPDATE feed_sources SET cursor=COALESCE(?,cursor),
            in_progress=?,next_link=?,posts=posts+?,published=published+?,
            skipped=skipped+?,issue=NULL WHERE id=?""",
            (mid if done else None, None if done else mid, 0 if done else index + 1,
             int(done), added, int(index < total) - added, sid))
    return True


async def scan(bot, client, source):
    if source["name"] in config.SOURCE_CHANNELS:
        raise SetupError("Уже есть в SOURCE_CHANNELS.")
    channel = await client.get_entity("@" + source["name"])
    if not isinstance(channel, types.Channel) or not channel.broadcast or not channel.username:
        raise SetupError("Нужен публичный канал-подборка.")
    if channel.noforwards:
        raise SetupError("В канале запрещено копирование.")
    if source["peer"] is not None and channel.id != source["peer"]:
        raise SetupError("Владелец адреса сменился. Проверь канал и добавь его заново.")
    cursor = source["cursor"]
    if cursor is None:
        depth = source["backlog"]
        cursor = 0
        if depth >= 0:
            recent = await client.get_messages(channel, limit=max(1, depth))
            if recent:
                cursor = recent[-1].id - 1 if depth else recent[0].id
        await db.run("UPDATE feed_sources SET peer=?,cursor=?,covers_checked=1 WHERE id=?", channel.id, cursor, source["id"])
    elif not source["covers_checked"]:
        await backfill_covers(client, channel, source)
    async for msg in client.iter_messages(channel, min_id=cursor, reverse=True, limit=BATCH):
        found, extra = links(msg, source["name"])
        # A long list can hit FloodWait midway. Resume from its first unfinished link.
        start = source["next_link"] if source["in_progress"] == msg.id else 0
        if start >= len(found):
            if not await save_step(source, msg.id, start, len(found), None):
                return
        for index in range(start, len(found)):
            card = await candidate(bot, client, found[index], extra)
            jpeg = await post_cover(client, msg) if card and len(found) == 1 else None
            if not await save_step(source, msg.id, index, len(found), card, jpeg):
                return
    await db.run("UPDATE feed_sources SET checked=?, issue=NULL WHERE id=?", int(time.time()), source["id"])


async def cycle(bot, client):
    for source in await db.q("SELECT * FROM feed_sources ORDER BY id"):
        try:
            await scan(bot, client, source)
        except (errors.FloodError, errors.UnauthorizedError, errors.AuthKeyError, TelegramRetryAfter):
            raise
        except Exception as exc:
            issue = str(exc) if isinstance(exc, SetupError) else "Ошибка: " + type(exc).__name__
            await db.run("UPDATE feed_sources SET issue=? WHERE id=?", issue, source["id"])


class Reader:
    def __init__(self):
        self.task = None
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.status = "Выключен"

    async def switch(self, bot, enabled):
        async with self.lock:
            if enabled and self.task and not self.task.done():
                self.wake.set()
                return
            await db.run("UPDATE feed_settings SET enabled=? WHERE id=1", int(enabled))
            if enabled:
                self.status = "Подключение…"
                self.task = asyncio.create_task(self.run(bot))
            else:
                await self.close()
                self.status = "Выключен"

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def run(self, bot):
        while True:
            self.wake.clear()
            settings = await db.one("SELECT * FROM feed_settings")
            delay = settings["retry_at"] - int(time.time())
            if delay > 0:
                self.status = f"Пауза Telegram до {time.strftime('%d.%m %H:%M:%S', time.gmtime(settings['retry_at']))} UTC"
                await asyncio.sleep(delay)
            client = None
            try:
                client = make_client()
                await client.connect()
                account = await client.get_me()
                if not account:
                    raise SetupError("Telegram не подтвердил авторизацию. Войди в Telethon на ПК и загрузи новую сессию.")
                if account.bot:
                    raise SetupError("Это сессия бота. Нужна сессия пользовательского аккаунта Telethon.")
                self.status = f"Читаю каналы · аккаунт …{str(account.id)[-4:]}"
                await linkcheck.check_batch(bot, client)
                await cycle(bot, client)
                self.status = f"Включён · аккаунт …{str(account.id)[-4:]} · интервал 5 мин"
            except (errors.FloodError, TelegramRetryAfter) as exc:
                wait = getattr(exc, "seconds", None) or getattr(exc, "retry_after", None) or INTERVAL
                await db.run("UPDATE feed_settings SET retry_at=?", int(time.time()) + wait + 2)
                continue
            except (SetupError, errors.UnauthorizedError, errors.AuthKeyError,
                    errors.ApiIdInvalidError) as exc:
                if isinstance(exc, SetupError):
                    self.status = str(exc)
                elif isinstance(exc, errors.ApiIdInvalidError):
                    self.status = "Telegram отклонил API_ID или API_HASH. Проверь пару значений на хостинге."
                elif isinstance(exc, errors.AuthKeyDuplicatedError):
                    self.status = "Telegram отклонил дублированную сессию. Создай отдельную сессию для хостинга."
                else:
                    self.status = "Telegram отклонил сессию. Проверь авторизацию на ПК."
                log.warning("Userbot stopped: %s", self.status)
                await db.run("UPDATE feed_settings SET enabled=0")
                return
            except Exception as exc:
                self.status = f"Повтор через 5 мин · {type(exc).__name__}"
                log.warning("Reader failure: %s", type(exc).__name__)
            finally:
                if client:
                    try:
                        await client.disconnect()
                    except Exception as exc:
                        log.warning("Reader disconnect: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), INTERVAL)
            except asyncio.TimeoutError:
                pass


reader = Reader()


async def panel():
    from views import kb, btn, esc
    sources = await db.q("""SELECT f.*, COALESCE(c.covers,0) covers FROM feed_sources f
        LEFT JOIN (SELECT source, COUNT(*) covers FROM chats WHERE added_by=0 AND status='approved'
                   AND (feed_cover=1 OR cover_id IS NOT NULL) GROUP BY source) c
        ON c.source='@'||f.name ORDER BY f.id""")
    enabled = (await db.one("SELECT enabled FROM feed_settings"))["enabled"]
    body = (f"<h2>📡 Юзербот</h2><p>{esc(reader.status)}</p>"
            "<p>Автопубликация открытых и закрытых групп после проверки в Telegram. Аккаунт в группы не вступает.</p>"
            "<p>Источники — публичные каналы. Не отправляй ключи и сессию в чат.</p>")
    rows = []
    body += await linkcheck.summary()
    if enabled:
        rows.append([btn("🔎 Проверить ссылки каталога", "feed:audit")])
        rows.append([btn("⏸ Остановить", "feed:off"), btn("▶ Проверить сейчас", "feed:scan")])
    else:
        rows.append([btn("🔌 Подключить и запустить", "feed:on", style="success")])
    rows.append([btn("➕ Добавить канал", "feed:add"), btn("🔄 Обновить", "feed:show")])
    for s in sources:
        detail = s["issue"] or ("Проверен " + time.strftime("%d.%m %H:%M UTC", time.gmtime(s["checked"]))
                                if s["checked"] else "Ожидает проверки")
        body += (f"<p><b>@{esc(s['name'])}</b> · {esc(detail)}<br/>"
                 f"Постов {s['posts']} · опубликовано {s['published']} · "
                 f"пропущено ссылок {s['skipped']}<br/>С обложкой в каталоге {s['covers']}</p>")
        rows.append([btn(f"Убрать @{s['name']}", f"feed:remove:{s['id']}")])
    rows.append([btn("⬅️ Админка", "adm")])
    return body, kb(*rows)
