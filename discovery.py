"""Personal catalogue data. Never contact Telegram to classify a chat."""
import re

import db

TOPICS = ("💬 Общение", "❤️ Знакомства", "😂 Юмор", "🎙 Голосовые", "🎮 Игровые",
          "🌙 Ночные", "🔞 Для взрослых", "🌍 Региональные", "🎭 Ролевые", "🌀 Другое")
RULES = [(9, r"ролев|ролевая|roleplay"), (5, r"игр(?:ы|а|ов|ок)|геймер|майнкрафт|minecraft|pubg"),
         (4, r"голосов|караоке|войс|гс\b"), (2, r"знакомств|знакомим|флирт|свидани"),
         (3, r"юмор|прикол|мем[ыа]?\b|анекдот"), (6, r"ночн|полуноч|совы\b"),
         (7, r"для взрослых|эротик|nsfw"), (8, r"регион|земляк|москв|грозн(?:ый|ого)|петербург|краснодар"),
         (1, r"общени|общать|болталк|бесед|флуд|разговор")]


def classify(title, about, tags):
    for part in (tags, title, about):
        for key, pattern in RULES:
            if re.search(r"(?<![а-яёa-z])(?:" + pattern + ")", (part or "").lower()):
                return key
    return 10


def age_key(value):
    text = (value or "").strip()
    if not text:
        return 0
    match = re.match(r"^(\d{1,2})\s*(?:\+|[-–—]|$)", text)
    return int(match[1]) if match else -1


async def install(conn, cols):
    await conn.create_function("topic_of", 3, classify, deterministic=True)
    await conn.create_function("age_key", 1, age_key, deterministic=True)
    for name, typ in (("topic", "INTEGER"), ("topic_manual", "INTEGER DEFAULT 0"),
                      ("age_manual", "INTEGER DEFAULT 0"), ("about_manual", "INTEGER DEFAULT 0")):
        if name not in cols:
            await conn.execute(f"ALTER TABLE chats ADD COLUMN {name} {typ}")
    await conn.executescript("""
        CREATE TABLE IF NOT EXISTS discovery_migrations(name TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS topics(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL);
        CREATE TABLE IF NOT EXISTS filters(uid INTEGER, field TEXT, val INTEGER, PRIMARY KEY(uid,field,val));
        CREATE TABLE IF NOT EXISTS marks(seq INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER,
            kind TEXT, cid INTEGER, UNIQUE(uid,kind,cid));
        CREATE INDEX IF NOT EXISTS ix_marks_recent ON marks(uid,kind,seq);
        CREATE INDEX IF NOT EXISTS ix_marks_cid ON marks(cid);
        CREATE TRIGGER IF NOT EXISTS topic_new AFTER INSERT ON chats WHEN NEW.topic IS NULL BEGIN
            UPDATE chats SET topic=topic_of(NEW.title,NEW.about,NEW.tags) WHERE id=NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS topic_change AFTER UPDATE OF title,about,tags ON chats
        WHEN NEW.topic_manual=0 BEGIN
            UPDATE chats SET topic=topic_of(NEW.title,NEW.about,NEW.tags) WHERE id=NEW.id;
        END;
        CREATE TRIGGER IF NOT EXISTS remove_marks AFTER DELETE ON chats BEGIN
            DELETE FROM marks WHERE cid=OLD.id;
        END;
        UPDATE chats SET topic=topic_of(title,about,tags) WHERE topic IS NULL;
    """)
    # Seed history once. Never re-populate a history the user cleared.
    seeded = await conn.execute("INSERT OR IGNORE INTO discovery_migrations VALUES('history_v1')")
    if seeded.rowcount:
        await conn.execute("""INSERT OR IGNORE INTO marks(uid,kind,cid)
            WITH latest AS (
              SELECT v.user_id uid,v.chat_id cid,MAX(v.rowid) last_id
              FROM card_views v JOIN chats c ON c.id=v.chat_id
              WHERE c.status='approved' GROUP BY v.user_id,v.chat_id
            ), ranked AS (
              SELECT *,ROW_NUMBER() OVER(PARTITION BY uid ORDER BY last_id DESC) position FROM latest
            )
            SELECT uid,'hist',cid FROM ranked WHERE position<=30 ORDER BY last_id""")
    if not await conn.execute_fetchall("SELECT 1 FROM topics LIMIT 1"):
        await conn.executemany("INSERT INTO topics(id,name) VALUES(?,?)", enumerate(TOPICS, 1))


async def topics():
    return {r["id"]: r["name"] for r in await db.q("SELECT * FROM topics ORDER BY id")}


async def remove_topic(key):
    if key <= len(TOPICS):
        return
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM topics WHERE id=?", (key,))
        await conn.execute("DELETE FROM filters WHERE field='topic' AND val=?", (key,))
        await conn.execute("UPDATE chats SET topic_manual=0,topic=topic_of(title,about,tags) WHERE topic=?", (key,))


async def choices(uid, field):
    return {r["val"] for r in await db.q("SELECT val FROM filters WHERE uid=? AND field=?", uid, field)}


async def toggle_filter(uid, field, val):
    async with db.transaction() as conn:
        args = (uid, field, val)
        cur = await conn.execute("DELETE FROM filters WHERE uid=? AND field=? AND val=?", args)
        if not cur.rowcount:
            await conn.execute("INSERT INTO filters VALUES(?,?,?)", args)


async def toggle(uid, kind, cid):
    async with db.transaction() as conn:
        args = (uid, kind, cid)
        cur = await conn.execute("DELETE FROM marks WHERE uid=? AND kind=? AND cid=?", args)
        if cur.rowcount:
            return False
        cur = await conn.execute("""INSERT INTO marks(uid,kind,cid) SELECT ?,?,id FROM chats
                                  WHERE id=? AND status='approved'""", args)
        return bool(cur.rowcount)


async def decorate(ch, uid):
    marks = await db.q("SELECT kind FROM marks WHERE uid=? AND cid=?", uid, ch["id"])
    ch["marks"] = {r["kind"] for r in marks}
    return ch


def query(uid, mode, text=""):
    # Numbered parameters keep all private joins scoped to the caller.
    args = [uid]
    where = ["c.status='approved'"]
    joins = " LEFT JOIN marks h ON h.uid=?1 AND h.kind='hide' AND h.cid=c.id"
    where.append("h.cid IS NOT NULL" if mode == "hide" else "h.cid IS NULL")
    order = "COALESCE(c.pinned_until,0)>CAST(strftime('%s','now') AS INTEGER) DESC,c.id DESC"
    if mode in ("fav", "hist", "hide"):
        joins += " JOIN marks m ON m.uid=?1 AND m.kind=?2 AND m.cid=c.id"
        args.append(mode)
        order = "m.seq DESC"
    else:
        for field, expr in (("topic", "c.topic"), ("age", "age_key(c.age)")):
            subset = f"SELECT val FROM filters WHERE uid=?1 AND field='{field}'"
            where.append(f"(NOT EXISTS({subset}) OR {expr} IN ({subset}))")
    if text:
        args.append(text.lower())
        where.append("(" + " OR ".join(f"instr(pylower({col}),?{len(args)})>0" for col in
                                      ("c.title", "c.about", "c.username", "c.tags", "t.name")) + ")")
    if mode in ("top", "s", "rec"):
        order = "COALESCE(c.pinned_until,0)>CAST(strftime('%s','now') AS INTEGER) DESC,(c.likes-c.dislikes) DESC,c.likes DESC,c.views DESC,c.id DESC"
    if mode == "rec":
        joins += """ LEFT JOIN (
            SELECT x.topic, SUM(CASE WHEN f.cid IS NOT NULL THEN 3 ELSE 0 END + COALESCE(v.v,0)) score
            FROM chats x LEFT JOIN votes v ON v.chat_id=x.id AND v.user_id=?1
            LEFT JOIN marks f ON f.uid=?1 AND f.kind='fav' AND f.cid=x.id
            WHERE x.status='approved' AND (v.v IS NOT NULL OR f.cid IS NOT NULL) GROUP BY x.topic
        ) affinity ON affinity.topic=c.topic"""
        where.append("NOT EXISTS(SELECT 1 FROM votes WHERE user_id=?1 AND chat_id=c.id AND v=-1)")
        order = """COALESCE(affinity.score,0) DESC,
            EXISTS(SELECT 1 FROM marks WHERE uid=?1 AND kind='hist' AND cid=c.id),""" + order
    if mode == "rnd":
        where.append("NOT EXISTS(SELECT 1 FROM marks WHERE uid=?1 AND kind='seen' AND cid=c.id)")
        order = "EXISTS(SELECT 1 FROM marks WHERE uid=?1 AND kind='hist' AND cid=c.id), RANDOM()"
    source = " FROM chats c JOIN topics t ON t.id=c.topic" + joins + " WHERE " + " AND ".join(where)
    return source, order, args


async def browse(uid, mode, page=0, size=10, text=""):
    source, order, args = query(uid, mode, text)
    total = (await db.one("SELECT COUNT(*) n" + source, *args))["n"]
    page = min(max(page, 0), max(0, (total - 1) // size))
    rows = await db.q("SELECT c.*" + source + " ORDER BY " + order + " LIMIT ? OFFSET ?", *args, size, page * size)
    return rows, total, page


async def draw(uid):
    source, order, args = query(uid, "rnd")
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("SELECT c.*, t.name topic_name" + source + " ORDER BY " + order + " LIMIT 1", args)
        if not rows:
            return None
        ch = dict(rows[0])
        await conn.execute("INSERT INTO marks(uid,kind,cid) VALUES(?,'seen',?)", (uid, ch["id"]))
        return ch
