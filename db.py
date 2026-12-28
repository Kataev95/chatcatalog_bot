import asyncio
import time
from contextlib import asynccontextmanager
import aiosqlite
from config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS chats(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tg_id INTEGER, username TEXT UNIQUE COLLATE NOCASE, invite TEXT UNIQUE,
  title TEXT, about TEXT, kind TEXT, members INTEGER DEFAULT 0,
  status TEXT DEFAULT 'pending', added_by INTEGER,
  source TEXT, views INTEGER DEFAULT 0, created_at INTEGER);
CREATE INDEX IF NOT EXISTS ix_chats_status ON chats(status);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, joined INTEGER);
CREATE TABLE IF NOT EXISTS votes(user_id INTEGER, chat_id INTEGER, v INTEGER, PRIMARY KEY(user_id, chat_id));
CREATE TABLE IF NOT EXISTS card_views(chat_id INTEGER, user_id INTEGER, ts INTEGER);
CREATE INDEX IF NOT EXISTS ix_views_ts ON card_views(ts);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, chat_id INTEGER,
  days INTEGER, stars INTEGER, charge_id TEXT, ts INTEGER, refunded INTEGER DEFAULT 0);
"""
NOW = "CAST(strftime('%s','now') AS INTEGER)"
PINNED = f"(COALESCE(pinned_until,0) > {NOW})"
ORDER_ALL = f"{PINNED} DESC, id DESC"
ORDER_TOP = f"{PINNED} DESC, (likes - dislikes) DESC, likes DESC, views DESC, id DESC"
_db: aiosqlite.Connection | None = None


async def init():
    global _db
    _db = await aiosqlite.connect(DB_PATH)
    _db.row_factory = aiosqlite.Row
    # SQLite LIKE не понимает регистр кириллицы — ищем через Python lower()
    await _db.create_function("pylower", 1, lambda v: v.lower() if isinstance(v, str) else v, deterministic=True)
    await _db.executescript(SCHEMA)
    # миграции: фото чата
    cols = {r[1] for r in await (await _db.execute("PRAGMA table_info(chats)")).fetchall()}
    for col in ("avatar_id", "photo_id", "cover_id", "age", "tags"):
        if col not in cols:
            await _db.execute(f"ALTER TABLE chats ADD COLUMN {col} TEXT")
    for col in ("likes", "dislikes", "pinned_until"):
        if col not in cols:
            await _db.execute(f"ALTER TABLE chats ADD COLUMN {col} INTEGER DEFAULT 0")
    ucols = {r[1] for r in await (await _db.execute("PRAGMA table_info(users)")).fetchall()}
    pcols = {r[1] for r in await (await _db.execute("PRAGMA table_info(payments)")).fetchall()}
    for col, typ in (("service", "TEXT"), ("qty", "INTEGER DEFAULT 1"), ("status", "TEXT"), ("brief", "TEXT")):
        if col not in pcols:
            await _db.execute(f"ALTER TABLE payments ADD COLUMN {col} {typ}")
    if "last_seen" not in ucols:
        await _db.execute("ALTER TABLE users ADD COLUMN last_seen INTEGER")
    for col, typ in (("username", "TEXT"), ("notify", "INTEGER DEFAULT 1"), ("blocked", "INTEGER DEFAULT 0")):
        if col not in ucols:
            await _db.execute(f"ALTER TABLE users ADD COLUMN {col} {typ}")
    if "broadcast_at" not in cols:
        await _db.execute("ALTER TABLE chats ADD COLUMN broadcast_at INTEGER")
    if "pin_end" not in pcols:
        await _db.execute("ALTER TABLE payments ADD COLUMN pin_end INTEGER")
    # Keep existing receipts, even if older versions recorded duplicates.
    await _db.executescript("""
        CREATE TABLE IF NOT EXISTS receipts(charge_id TEXT PRIMARY KEY);
        INSERT OR IGNORE INTO receipts SELECT charge_id FROM payments WHERE charge_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_tgid ON chats(tg_id);
        CREATE TABLE IF NOT EXISTS reports(chat_id INTEGER,user_id INTEGER,PRIMARY KEY(chat_id,user_id));
    """)
    from discovery import install
    await install(_db, cols)
    import cabinet
    await cabinet.install(_db, cols)
    import battle
    await battle.install(_db)
    import userbot
    await userbot.install(_db)
    import linkcheck
    await linkcheck.install(_db)
    await _db.commit()


async def close():
    global _db
    if _db is not None:
        await _db.close()
        _db = None


_lock = asyncio.Lock()


@asynccontextmanager
async def transaction():
    async with _lock:
        try:
            await _db.execute("BEGIN IMMEDIATE")
            yield _db
            await _db.commit()
        except BaseException:
            await _db.rollback()
            raise


async def q(sql, *a):
    async with _lock:
        return [dict(r) for r in await _db.execute_fetchall(sql, a)]


async def one(sql, *a):
    r = await q(sql, *a)
    return r[0] if r else None


async def run(sql, *a):
    async with transaction() as conn:
        cur = await conn.execute(sql, a)
    return cur.lastrowid, cur.rowcount


# ---------- users ----------
async def touch_user(uid, name, username=None):
    now = int(time.time())
    await run("""INSERT INTO users(id,name,username,joined,last_seen,blocked) VALUES(?,?,?,?,?,0)
                 ON CONFLICT(id) DO UPDATE SET name=excluded.name, username=excluded.username,
                 last_seen=excluded.last_seen, blocked=0""",
              uid, name, username, now, now)


async def user(uid):
    return await one("SELECT * FROM users WHERE id=?", uid) if uid else None


async def set_user(uid, **f):
    sets = ",".join(f"{k}=?" for k in f)
    await run(f"UPDATE users SET {sets} WHERE id=?", *f.values(), uid)


async def audience(exclude=()):
    rows = await q("SELECT id FROM users WHERE COALESCE(notify,1)=1 AND COALESCE(blocked,0)=0")
    return [r["id"] for r in rows if r["id"] not in exclude]


async def owners(offset=0, limit=10):
    """Чаты, добавленные пользователями (не импорт админа), с профилем владельца."""
    where = "c.source='user' AND c.status IN ('approved','pending')"
    total = (await one(f"SELECT COUNT(*) n FROM chats c WHERE {where}"))["n"]
    people = (await one(f"SELECT COUNT(DISTINCT c.added_by) n FROM chats c WHERE {where}"))["n"]
    rows = await q(f"""SELECT c.id, c.title, c.username chat_username, c.invite, c.status, c.added_by,
                              c.created_at, u.name, u.username, u.last_seen
                       FROM chats c LEFT JOIN users u ON u.id=c.added_by
                       WHERE {where} ORDER BY c.id DESC LIMIT ? OFFSET ?""", limit, offset)
    return rows, total, people


# ---------- chats ----------
async def find_existing(username=None, invite=None, tg_id=None):
    return await one("""SELECT * FROM chats WHERE (username IS NOT NULL AND username=? COLLATE NOCASE)
                        OR (invite IS NOT NULL AND invite=?) OR (tg_id IS NOT NULL AND tg_id=?)""",
                     username, invite, tg_id)


async def add_chat(**f):
    f.setdefault("created_at", int(time.time()))
    cols = ",".join(f)
    rid, n = await run(f"INSERT OR IGNORE INTO chats({cols}) VALUES({','.join('?' * len(f))})", *f.values())
    return rid if n else None


async def update_chat(cid, **f):
    sets = ",".join(f"{k}=?" for k in f)
    await run(f"UPDATE chats SET {sets} WHERE id=?", *f.values(), cid)


async def chat(cid):
    return await one("SELECT c.*, t.name topic_name FROM chats c LEFT JOIN topics t ON t.id=c.topic WHERE c.id=?", cid)


async def random_chat():
    return await one("SELECT * FROM chats WHERE status='approved' ORDER BY RANDOM() LIMIT 1")


async def delete_chat(cid):
    await run("DELETE FROM chats WHERE id=?", cid)
    await run("DELETE FROM votes WHERE chat_id=?", cid)
    await run("DELETE FROM reports WHERE chat_id=?", cid)


# ---------- лайки ----------
async def my_vote(uid, cid):
    r = await one("SELECT v FROM votes WHERE user_id=? AND chat_id=?", uid, cid)
    return r["v"] if r else 0


async def vote(uid, cid, v):
    """Повторное нажатие той же кнопки снимает голос. Возвращает новый голос пользователя."""
    new = 0 if await my_vote(uid, cid) == v else v
    if new:
        await run("INSERT OR REPLACE INTO votes(user_id,chat_id,v) VALUES(?,?,?)", uid, cid, new)
    else:
        await run("DELETE FROM votes WHERE user_id=? AND chat_id=?", uid, cid)
    await run("""UPDATE chats SET likes=(SELECT COUNT(*) FROM votes WHERE chat_id=? AND v=1),
                 dislikes=(SELECT COUNT(*) FROM votes WHERE chat_id=? AND v=-1) WHERE id=?""", cid, cid, cid)
    return new


# ---------- просмотры ----------
async def log_view(cid, uid):
    async with transaction() as conn:
        await conn.execute("INSERT INTO card_views(chat_id,user_id,ts) VALUES(?,?,?)", (cid, uid, int(time.time())))
        await conn.execute("UPDATE chats SET views=COALESCE(views,0)+1 WHERE id=?", (cid,))
        await conn.execute("INSERT OR REPLACE INTO marks(uid,kind,cid) VALUES(?,'hist',?)", (uid, cid))
        await conn.execute("""DELETE FROM marks WHERE seq IN (SELECT seq FROM marks
                           WHERE uid=? AND kind='hist' ORDER BY seq DESC LIMIT -1 OFFSET 30)""", (uid,))


# ---------- закрепление ----------
async def admin_pin(cid, days, expected_until):
    # Сравнение срока защищает от двойного нажатия и изменения закрепления после открытия меню.
    until = max(int(time.time()), expected_until) + days * 86400
    _, changed = await run("""UPDATE chats SET pinned_until=?
                             WHERE id=? AND status='approved' AND COALESCE(pinned_until,0)=?""",
                           until, cid, expected_until)
    return until if changed else None


async def claim(conn, charge_id):
    if not charge_id:
        raise ValueError("Missing charge ID")
    cur = await conn.execute("INSERT OR IGNORE INTO receipts VALUES(?)", (charge_id,))
    return cur.rowcount == 1


async def pin(cid, uid, days, stars, charge_id):
    """None = replay, 0 = paid but needs manual review."""
    async with transaction() as conn:
        if not await claim(conn, charge_id):
            return None
        now = int(time.time())
        rows = await conn.execute_fetchall(
            "SELECT pinned_until FROM chats WHERE id=? AND status='approved'", (cid,))
        until = 0
        if rows:
            until = max(now, rows[0][0] or 0) + days * 86400
            await conn.execute("UPDATE chats SET pinned_until=? WHERE id=?", (until, cid))
        await conn.execute("""INSERT INTO payments(user_id,chat_id,days,stars,charge_id,ts,status,pin_end)
                            VALUES(?,?,?,?,?,?,?,?)""",
                           (uid, cid, days, stars, charge_id, now, "paid" if until else "review", until))
        return until


async def payment(pid):
    return await one("SELECT * FROM payments WHERE id=?", pid)


async def mark_refunded(pid):
    async with transaction() as conn:
        rows = await conn.execute_fetchall("SELECT * FROM payments WHERE id=? AND refunded=0", (pid,))
        if not rows:
            return
        p = rows[0]
        await conn.execute("UPDATE payments SET refunded=1 WHERE id=? OR charge_id=?", (pid, p["charge_id"]))
        if not p["service"] and p["status"] != "review":
            now = int(time.time())
            duration = p["days"] * 86400
            end = p["pin_end"] if p["pin_end"] is not None else p["ts"] + duration
            unused = min(duration, max(0, end - now))
            if unused:
                await conn.execute("UPDATE chats SET pinned_until=MAX(?,pinned_until-?) WHERE id=? AND pinned_until>?",
                                   (now, unused, p["chat_id"], now))
                await conn.execute("""UPDATE payments SET pin_end=pin_end-?
                                    WHERE chat_id=? AND id>? AND refunded=0 AND pin_end>0""",
                                   (unused, p["chat_id"], pid))


async def add_order(uid, service, qty, stars, charge_id):
    async with transaction() as conn:
        if not await claim(conn, charge_id):
            return None
        cur = await conn.execute("""INSERT INTO payments(user_id,chat_id,days,stars,charge_id,ts,service,qty,status)
                          VALUES(?,NULL,0,?,?,?,?,?,'new')""",
                                 (uid, stars, charge_id, int(time.time()), service, qty))
        return cur.lastrowid


async def set_order(pid, **f):
    keys = ", ".join(f"{k}=?" for k in f)
    await run(f"UPDATE payments SET {keys} WHERE id=?", *f.values(), pid)


async def open_orders():
    return await q("""SELECT p.*, u.name FROM payments p LEFT JOIN users u ON u.id=p.user_id
                      WHERE p.service IS NOT NULL AND p.refunded=0 AND COALESCE(p.status,'new')!='done'
                      ORDER BY p.id DESC LIMIT 30""")


# ---------- статистика ----------
async def full_stats():
    now = int(time.time())
    d1, d7 = now - 86400, now - 7 * 86400
    s = await one(f"""SELECT
        (SELECT COUNT(*) FROM chats WHERE status='approved') approved,
        (SELECT COUNT(*) FROM chats WHERE status='pending') pending,
        (SELECT COUNT(*) FROM users) users,
        (SELECT COUNT(*) FROM users WHERE joined>=?) new1,
        (SELECT COUNT(*) FROM users WHERE joined>=?) new7,
        (SELECT COUNT(*) FROM users WHERE last_seen>=?) active1,
        (SELECT COUNT(*) FROM users WHERE last_seen>=?) active7,
        (SELECT COUNT(*) FROM card_views WHERE ts>=?) views1,
        (SELECT COUNT(*) FROM card_views WHERE ts>=?) views7,
        (SELECT COUNT(*) FROM card_views) views_all,
        (SELECT COUNT(*) FROM votes WHERE v=1) likes,
        (SELECT COUNT(*) FROM votes WHERE v=-1) dislikes,
        (SELECT COUNT(*) FROM chats WHERE {PINNED}) pinned,
        (SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded=0) stars,
        (SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded=0 AND ts>=?) stars7,
        (SELECT COALESCE(SUM(stars),0) FROM payments WHERE refunded=0 AND service IS NOT NULL) shop_stars,
        (SELECT COUNT(*) FROM payments WHERE refunded=0 AND service IS NOT NULL
            AND COALESCE(status,'new')!='done') orders_open""",
        d1, d7, d1, d7, d1, d7, d7)
    s["top_views"] = await q("""SELECT c.id, c.title, COUNT(*) n FROM card_views v JOIN chats c ON c.id=v.chat_id
                                WHERE v.ts>=? GROUP BY c.id ORDER BY n DESC LIMIT 5""", d7)
    s["top_likes"] = await q("""SELECT id, title, likes, dislikes FROM chats WHERE status='approved' AND likes>0
                                ORDER BY (likes-dislikes) DESC, likes DESC LIMIT 5""")
    s["last_pay"] = await q("""SELECT p.id, p.stars, p.days, p.user_id, p.refunded, p.service, p.qty, c.title FROM payments p
                               LEFT JOIN chats c ON c.id=p.chat_id ORDER BY p.id DESC LIMIT 5""")
    return s


async def list_chats(status="approved", offset=0, limit=10, order=ORDER_ALL):
    where, args = "status=?", [status]
    total = (await one(f"SELECT COUNT(*) n FROM chats WHERE {where}", *args))["n"]
    rows = await q(f"SELECT * FROM chats WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", *args, limit, offset)
    return rows, total


async def search(text, offset=0, limit=10):
    like = f"%{text.lower()}%"
    where = "status='approved' AND (pylower(title) LIKE ? OR pylower(about) LIKE ? OR pylower(username) LIKE ? OR pylower(tags) LIKE ?)"
    total = (await one(f"SELECT COUNT(*) n FROM chats WHERE {where}", like, like, like, like))["n"]
    rows = await q(f"SELECT * FROM chats WHERE {where} ORDER BY {ORDER_TOP} LIMIT ? OFFSET ?",
                   like, like, like, like, limit, offset)
    return rows, total


async def stats():
    r = await one("""SELECT
        (SELECT COUNT(*) FROM chats WHERE status='approved') approved,
        (SELECT COUNT(*) FROM chats WHERE status='pending') pending,
        (SELECT COUNT(*) FROM users) users,
        (SELECT COALESCE(SUM(members),0) FROM chats WHERE status='approved') reach""")
    return r


async def chats_without_avatar():
    return await q("SELECT * FROM chats WHERE username IS NOT NULL AND avatar_id IS NULL AND cover_id IS NULL")
