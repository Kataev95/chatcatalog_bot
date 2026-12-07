"""Ежедневная битва двух карточек. Состояние, голоса и рассылка хранятся в SQLite."""
import asyncio
import logging
import time
from urllib.parse import urlencode

from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError, TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup

import db
import views
from tgrich import esc

DAY = 86400
MSK = 3 * 3600
log = logging.getLogger("battle")

SCHEMA = """
CREATE TABLE IF NOT EXISTS battle_settings(
    id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, hour INTEGER NOT NULL);
INSERT OR IGNORE INTO battle_settings VALUES(1,1,12);
CREATE TABLE IF NOT EXISTS battles(
    id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL UNIQUE,
    a INTEGER NOT NULL, b INTEGER NOT NULL, title_a TEXT NOT NULL, title_b TEXT NOT NULL,
    starts INTEGER NOT NULL, ends INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active',
    winner INTEGER, reward_until INTEGER, closed INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS ix_battle_active ON battles(status) WHERE status='active';
CREATE TABLE IF NOT EXISTS battle_votes(
    battle_id INTEGER NOT NULL, uid INTEGER NOT NULL, side INTEGER NOT NULL CHECK(side IN (1,2)),
    PRIMARY KEY(battle_id,uid));
CREATE TABLE IF NOT EXISTS battle_delivery(
    battle_id INTEGER NOT NULL, phase TEXT NOT NULL, uid INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
    retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(battle_id,phase,uid));
CREATE INDEX IF NOT EXISTS ix_battle_delivery ON battle_delivery(status,retry_at);
"""


async def install(conn):
    await conn.executescript(SCHEMA)


async def settings():
    return await db.one("SELECT * FROM battle_settings WHERE id=1")


async def toggle_enabled():
    await db.run("UPDATE battle_settings SET enabled=1-enabled WHERE id=1")


async def shift_hour(delta):
    await db.run("UPDATE battle_settings SET hour=(hour+?+24)%24 WHERE id=1", delta)


async def latest(bid=None):
    where = "WHERE x.id=?" if bid is not None else ""
    return await db.one(f"""SELECT x.*,
        (SELECT COUNT(*) FROM battle_votes WHERE battle_id=x.id AND side=1) votes_a,
        (SELECT COUNT(*) FROM battle_votes WHERE battle_id=x.id AND side=2) votes_b
        FROM battles x {where} ORDER BY x.id DESC LIMIT 1""", *((bid,) if bid is not None else ()))


async def enqueue(conn, bid, phase):
    await conn.execute("""INSERT OR IGNORE INTO battle_delivery(battle_id,phase,uid)
        SELECT ?,?,id FROM users WHERE COALESCE(notify,1)=1 AND COALESCE(blocked,0)=0""", (bid, phase))


async def close(conn, row, now, cancel=False):
    """Called under db.transaction; closing and reward are one atomic operation."""
    bid = row["id"]
    live = await conn.execute_fetchall(
        "SELECT id FROM chats WHERE status='approved' AND id IN (?,?)", (row["a"], row["b"]))
    cancel = cancel or len(live) != 2
    votes = await conn.execute_fetchall(
        "SELECT side,COUNT(*) n FROM battle_votes WHERE battle_id=? GROUP BY side", (bid,))
    counts = {v[0]: v[1] for v in votes}
    va, vb = counts.get(1, 0), counts.get(2, 0)
    winner = None
    until = None
    if not cancel and va != vb:
        winner = row["a"] if va > vb else row["b"]
        await conn.execute("UPDATE chats SET pinned_until=MAX(?,COALESCE(pinned_until,0))+? WHERE id=?",
                           (now, DAY, winner))
        until = (await conn.execute_fetchall("SELECT pinned_until FROM chats WHERE id=?", (winner,)))[0][0]
    await conn.execute("""UPDATE battles SET status=?,winner=?,reward_until=?,closed=?
        WHERE id=? AND status='active'""", ("cancelled" if cancel else "finished", winner, until, now, bid))
    await conn.execute("UPDATE battle_delivery SET status='skipped' WHERE battle_id=? AND phase='start' AND status='pending'", (bid,))
    await enqueue(conn, bid, "result")


async def finish(bid, cancel=False, now=None):
    now = int(time.time()) if now is None else int(now)
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("SELECT * FROM battles WHERE id=? AND status='active'", (bid,))
        if not rows:
            return False
        await close(conn, rows[0], now, cancel)
        return True


async def tick(now=None):
    """Close overdue rounds and create at most one round per Moscow calendar date."""
    now = int(time.time()) if now is None else int(now)
    day = (now + MSK) // DAY
    async with db.transaction() as conn:
        active = await conn.execute_fetchall("SELECT * FROM battles WHERE status='active'")
        if active:
            row = active[0]
            live = await conn.execute_fetchall("SELECT id FROM chats WHERE status='approved' AND id IN (?,?)",
                                               (row["a"], row["b"]))
            if now >= row["ends"] or len(live) != 2:
                await close(conn, row, now, len(live) != 2)
            else:
                return
        cfg = (await conn.execute_fetchall("SELECT * FROM battle_settings WHERE id=1"))[0]
        if not cfg["enabled"]:
            return
        start = day * DAY - MSK + cfg["hour"] * 3600
        if now < start:
            return
        previous = await conn.execute_fetchall("SELECT * FROM battles ORDER BY day DESC LIMIT 1")
        if previous and previous[0]["day"] >= day:
            return
        old = previous[0] if previous and previous[0]["day"] == day - 1 else None
        a, b = (old["a"], old["b"]) if old else (0, 0)
        rows = await conn.execute_fetchall("""SELECT id,title FROM chats WHERE status='approved'
            ORDER BY CASE WHEN id IN (?,?) THEN 1 ELSE 0 END, RANDOM() LIMIT 2""", (a,b))
        if len(rows) < 2:
            return
        first, second = rows
        # A late start is not backdated: it runs until the next scheduled time.
        cur = await conn.execute("""INSERT INTO battles(day,a,b,title_a,title_b,starts,ends)
            VALUES(?,?,?,?,?,?,?)""", (day, first["id"], second["id"], first["title"] or "Чат",
                                         second["title"] or "Чат", now, start + DAY))
        await enqueue(conn, cur.lastrowid, "start")


async def vote(bid, uid, side, now=None):
    if side not in (1, 2):
        return "invalid"
    now = int(time.time()) if now is None else int(now)
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("""SELECT * FROM battles WHERE id=? AND status='active'
            AND starts<=? AND ends>?""", (bid, now, now))
        if not rows:
            return "closed"
        row = rows[0]
        live = await conn.execute_fetchall("SELECT id FROM chats WHERE status='approved' AND id IN (?,?)",
                                           (row["a"], row["b"]))
        if len(live) != 2:
            return "closed"
        cur = await conn.execute("INSERT OR IGNORE INTO battle_votes VALUES(?,?,?)", (bid, uid, side))
        return "ok" if cur.rowcount else "already"


def duration(seconds):
    minutes = max(0, (int(seconds) + 59) // 60)
    return f"{minutes//60} ч. {minutes%60:02d} мин."


async def render(row, uid=None, username=None, notice=False, now=None):
    now = int(time.time()) if now is None else int(now)
    if not row:
        return ("<b>⚔️ Битва чатов</b>\n\nПока нет активной битвы. Следующая появится автоматически.",
                views.kb([views.btn("⬅️ Меню", "home")]))
    bid = row["id"]
    a, b = row["votes_a"], row["votes_b"]
    total = a+b
    pa = (100*a+total//2)//total if total else 0
    pb = 100-pa if total else 0
    def bar(p):
        n = (p+5)//10
        return "█"*n+"░"*(10-n)
    active = row["status"] == "active" and now < row["ends"]
    heading = "⚔️ БИТВА ЧАТОВ ДНЯ"
    if row["status"] == "cancelled":
        heading = "🚫 БИТВА ОТМЕНЕНА"
    elif row["status"] == "finished":
        heading = "🏆 РЕЗУЛЬТАТЫ БИТВЫ ДНЯ"
    elif not active:
        heading = "⏳ ГОЛОСОВАНИЕ ЗАВЕРШЕНО"
    body = (f"<b>{heading}</b>\n\n"
            f"🔴 <b>{esc(row['title_a'])}</b>\n{bar(pa)} {pa}% — {a}\n\n"
            f"🔵 <b>{esc(row['title_b'])}</b>\n{bar(pb)} {pb}% — {b}\n\n"
            f"👥 Всего голосов: {total}")
    # Ссылки берём из текущих карточек, в том числе приватные инвайты.
    # Кнопки остаются доступны после голосования и в итогах битвы.
    rows = []
    links = []
    for side, label in (("a", "🔴 Открыть чат 1"), ("b", "🔵 Открыть чат 2")):
        ch = await db.chat(row[side])
        url = views.link(ch) if ch and ch["status"] == "approved" else ""
        if url:
            links.append(views.btn(label, url=url))
    if links:
        rows.append(links)
    if active:
        body += f"\n⏳ Осталось: {duration(row['ends']-now)}\n🎁 Награда: закрепление на 24 часа."
        mine = await db.one("SELECT side FROM battle_votes WHERE battle_id=? AND uid=?", bid, uid) if uid else None
        if mine:
            body += "\n✅ Ваш голос учтён."
        else:
            rows += [[views.btn("🔴 "+row["title_a"][:45], f"battle:vote:{bid}:1")],
                     [views.btn("🔵 "+row["title_b"][:45], f"battle:vote:{bid}:2")]]
        if username:
            url = f"https://t.me/{username}?start=battle_{bid}"
            share = "https://t.me/share/url?" + urlencode({"url":url,"text":"⚔️ Голосуй в битве чатов дня!"})
            rows.append([views.btn("📣 Поделиться битвой", url=share)])
    elif row["status"] == "finished":
        if row["winner"]:
            name = row["title_a"] if row["winner"] == row["a"] else row["title_b"]
            body += f"\n\n👑 Победитель: <b>{esc(name)}</b>\n🎁 Получено 24 часа бесплатного закрепления!"
        else:
            body += "\n\n🤝 Ничья или нет голосов. Награда не выдана."
    elif row["status"] == "cancelled":
        body += "\n\nНаграда не выдана."
    rows.append([views.btn("🔄 Обновить результаты", f"battle:show:{bid}")])
    rows.append([views.btn("⚔️ Текущая битва", "battle"), views.btn("⬅️ Меню", "home")])
    if notice:
        rows.append([views.btn("🔕 Отключить уведомления", "unsub")])
    return body, views.kb(*rows)


async def admin_view():
    cfg = await settings()
    row = await latest()
    body = (f"<b>⚙️ Битвы чатов</b>\n\nАвтозапуск: {'включён' if cfg['enabled'] else 'выключен'}"
            f"\nВремя старта: {cfg['hour']:02d}:00 МСК\n"
            "Изменение времени действует для следующих битв. Выключение не отменяет текущую.")
    rows = [[views.btn("Выключить" if cfg["enabled"] else "Включить", "battle:admin:toggle")],
            [views.btn("−1 час", "battle:admin:minus"), views.btn("+1 час", "battle:admin:plus")]]
    if row:
        body += f"\n\nПоследняя битва #{row['id']}: {esc(row['title_a'])} — {esc(row['title_b'])}"
        body += f"\nГолоса: {row['votes_a']} : {row['votes_b']}"
        if row["status"] == "active":
            rows.append([views.btn("Завершить", f"battle:admin:askfinish:{row['id']}"),
                         views.btn("Отменить", f"battle:admin:askcancel:{row['id']}", style="danger")])
    rows.append([views.btn("⬅️ Админка", "adm")])
    return body, views.kb(*rows)


async def deliver(bot, username, limit=20):
    """Persistent outbox: at-least-once delivery on ambiguous transport failures."""
    pending = await db.q("""SELECT d.*, b.status battle_status,b.ends,u.notify,u.blocked
        FROM battle_delivery d JOIN battles b ON b.id=d.battle_id LEFT JOIN users u ON u.id=d.uid
        WHERE d.status='pending' AND d.retry_at<=? ORDER BY d.battle_id,
        CASE d.phase WHEN 'result' THEN 0 ELSE 1 END,d.uid LIMIT ?""", int(time.time()), limit)
    for p in pending:
        key = (p["battle_id"], p["phase"], p["uid"])
        # Recheck preferences and status immediately before sending.
        u = await db.user(p["uid"])
        row = await latest(p["battle_id"])
        if not u or u.get("notify")==0 or u.get("blocked") or not row or (
            p["phase"]=="start" and (row["status"]!="active" or row["ends"]<=time.time())):
            await db.run("UPDATE battle_delivery SET status='skipped' WHERE battle_id=? AND phase=? AND uid=?", *key)
            continue
        try:
            body, markup = await render(row, p["uid"], username, notice=True)
            await bot.send_message(p["uid"], body, reply_markup=InlineKeyboardMarkup.model_validate(markup))
        except TelegramRetryAfter as e:
            await db.run("UPDATE battle_delivery SET retry_at=? WHERE battle_id=? AND phase=? AND uid=?",
                         int(time.time())+int(e.retry_after)+1, *key)
            await asyncio.sleep(e.retry_after+1)
            return
        except TelegramForbiddenError:
            await db.set_user(p["uid"], blocked=1)
            await db.run("UPDATE battle_delivery SET status='failed' WHERE battle_id=? AND phase=? AND uid=?", *key)
        except TelegramBadRequest:
            log.warning("Battle message rejected for user %s", p["uid"])
            await db.run("UPDATE battle_delivery SET status='failed' WHERE battle_id=? AND phase=? AND uid=?", *key)
        except Exception:
            log.warning("Battle delivery failed for user %s", p["uid"])
            await db.run("""UPDATE battle_delivery SET attempts=attempts+1,retry_at=?,
                status=CASE WHEN attempts>=4 THEN 'failed' ELSE 'pending' END
                WHERE battle_id=? AND phase=? AND uid=?""", int(time.time())+60, *key)
        else:
            await db.run("UPDATE battle_delivery SET status='sent' WHERE battle_id=? AND phase=? AND uid=?", *key)
        await asyncio.sleep(0.08)


async def worker(bot):
    username = None
    while True:
        try:
            await tick()
            if username is None:
                username = (await bot.me()).username
            await deliver(bot, username)
        except Exception:
            log.exception("Daily battle worker")
        await asyncio.sleep(3)
