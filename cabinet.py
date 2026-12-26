"""Owner access, durable moderation and aggregate metrics for catalogue cards."""
import time
import sqlite3

import db
import linkcheck
from config import is_admin
from linkparser import LINK_RE, extract
from views import btn, kb, esc, link, profile

FIELDS = {"title": "Название", "about": "Описание",
          "invite": "Приглашение", "cover_id": "Обложка", "age": "Возраст",
          "topic": "Категория", "archive": "Снятие с публикации"}
STATUS = {"pending": "⏳ На модерации", "approved": "🟢 Опубликован", "rejected": "❌ Отклонён",
          "relink": "🔗 Нужна ссылка", "archived": "📦 Снят с публикации"}
PAGE = 8


async def install(conn, cols):
    for name, typ in (("title_manual", "INTEGER DEFAULT 0"),
                      ("cover_id_manual", "INTEGER DEFAULT 0")):
        if name not in cols:
            await conn.execute(f"ALTER TABLE chats ADD COLUMN {name} {typ}")
    await conn.executescript("""
        CREATE TABLE IF NOT EXISTS owner_requests(
          id INTEGER PRIMARY KEY AUTOINCREMENT, cid INTEGER NOT NULL, uid INTEGER NOT NULL,
          field TEXT NOT NULL, value TEXT, original TEXT, address TEXT, created INTEGER NOT NULL,
          status TEXT NOT NULL, reviewer INTEGER, resolved INTEGER);
        CREATE UNIQUE INDEX IF NOT EXISTS ix_owner_pending ON owner_requests(cid,uid,field)
          WHERE status='pending';
        UPDATE owner_requests SET status='cancelled',value=NULL
          WHERE field='claim' AND status IN ('code','pending');
        CREATE INDEX IF NOT EXISTS ix_owner_queue ON owner_requests(status,id);
        CREATE INDEX IF NOT EXISTS ix_owner_uid ON owner_requests(uid,cid);
        CREATE INDEX IF NOT EXISTS ix_author_cards ON chats(added_by,status,id);
        CREATE INDEX IF NOT EXISTS ix_owner_views ON card_views(chat_id,ts,user_id);
        CREATE TABLE IF NOT EXISTS invite_requests(cid INTEGER, uid INTEGER, ts INTEGER);
        CREATE INDEX IF NOT EXISTS ix_invite_stats ON invite_requests(cid,ts,uid);
        CREATE TRIGGER IF NOT EXISTS owner_cleanup AFTER DELETE ON chats BEGIN
          DELETE FROM owner_requests WHERE cid=OLD.id;
          DELETE FROM invite_requests WHERE cid=OLD.id;
        END;
    """)


def invitation(text):
    raw = text.strip()
    if not LINK_RE.fullmatch(raw):
        return None
    found = extract(raw)
    return found[0].key if len(found) == 1 and found[0].kind == "invite" else None


async def owned(cid, uid):
    return await db.one("SELECT * FROM chats WHERE id=? AND added_by=? AND added_by>0 AND status='approved'", cid, uid)


def snapshot(ch, field):
    if field == "archive":
        return None
    return str(ch[field]) if ch[field] is not None else None


async def submit(cid, uid, field, value=None):
    if field not in FIELDS:
        raise ValueError("Неизвестное поле")
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("SELECT * FROM chats WHERE id=? AND status='approved'", (cid,))
        if not rows:
            raise ValueError("Карточка недоступна")
        ch = dict(rows[0])
        if uid <= 0 or ch["added_by"] != uid:
            raise ValueError("Нет доступа к управлению")
        if field == "invite":
            value = invitation(value or "")
            if not ch["invite"] or ch["username"] or not value:
                raise ValueError("Нужна приватная ссылка t.me/+… или t.me/joinchat/…")
            if await conn.execute_fetchall("SELECT 1 FROM chats WHERE invite=? AND id<>?", (value, cid)):
                raise ValueError("Ссылка уже есть в каталоге")
        if field == "archive" and (ch["pinned_until"] or 0) > time.time():
            raise ValueError("Сначала дождись окончания оплаченного закрепления")
        if field != "archive" and snapshot(ch, field) == value:
            raise ValueError("Значение не изменилось")
        cur = await conn.execute("""INSERT OR IGNORE INTO owner_requests
                  (cid,uid,field,value,original,address,created,status) VALUES(?,?,?,?,?,?,?,?)""",
                  (cid, uid, field, value, snapshot(ch, field), link(ch), int(time.time()), "pending"))
        if not cur.rowcount:
            raise ValueError("Эта правка уже на рассмотрении")
        return cur.lastrowid


async def request(rid):
    return await db.one("SELECT * FROM owner_requests WHERE id=?", rid)


async def decide(rid, reviewer, approve):
    """Validate the snapshot and apply one decision in the same write transaction."""
    async with db.transaction() as conn:
        rows = await conn.execute_fetchall("SELECT * FROM owner_requests WHERE id=? AND status='pending'", (rid,))
        if not rows:
            return None
        req = dict(rows[0])
        cid, uid, field, value = (req[k] for k in ("cid", "uid", "field", "value"))
        rows = await conn.execute_fetchall("SELECT * FROM chats WHERE id=? AND status='approved'", (cid,))
        ch = dict(rows[0]) if rows else None
        valid = bool(ch and link(ch) == req["address"] and field in FIELDS)
        valid = valid and ch["added_by"] == uid and snapshot(ch, field) == req["original"]
        if field == "topic":
            valid = valid and bool(await conn.execute_fetchall("SELECT 1 FROM topics WHERE id=?", (value,)))
        if field == "archive":
            valid = valid and (ch["pinned_until"] or 0) <= time.time()
        result = "rejected" if not approve else "accepted" if valid else "conflict"
        if result == "accepted":
            if field == "archive":
                await conn.execute("UPDATE chats SET status='archived' WHERE id=?", (cid,))
            elif field == "invite":
                try:
                    await conn.execute("UPDATE chats SET invite=? WHERE id=?", (value, cid))
                except sqlite3.IntegrityError:
                    result = "conflict"
                else:
                    await conn.execute("DELETE FROM reports WHERE chat_id=?", (cid,))
            else:
                await conn.execute(f"UPDATE chats SET {field}=?,{field}_manual=1 WHERE id=?", (value, cid))
        await conn.execute("UPDATE owner_requests SET status=?,reviewer=?,resolved=? WHERE id=?",
                           (result, reviewer, int(time.time()), rid))
        if result == "accepted" and field == "archive":
            await conn.execute("""UPDATE owner_requests SET status='conflict' WHERE cid=?
                                AND status='pending'""", (cid,))
        return result


async def can_view(cid, uid):
    if is_admin(uid):
        return await db.one("SELECT id FROM chats WHERE id=? AND status='approved'", cid)
    return await owned(cid, uid)


async def metrics(cid, uid, days):
    if days not in (1, 7, 30, 0) or not await can_view(cid, uid):
        return None
    now = int(time.time())
    since = now - days * 86400 if days else 0
    row = await db.one("""SELECT COUNT(*) views,COUNT(DISTINCT user_id) people,
        (SELECT COUNT(*) FROM invite_requests WHERE cid=?1 AND ts>=?2) requests,
        (SELECT COUNT(DISTINCT uid) FROM invite_requests WHERE cid=?1 AND ts>=?2) requesters,
        (SELECT COUNT(*) FROM marks WHERE cid=?1 AND kind='fav') favorites,
        (SELECT COUNT(*) FROM reports WHERE chat_id=?1) reports
        FROM card_views WHERE chat_id=?1 AND ts>=?2""", cid, since)
    row["previous"] = (await db.one("SELECT COUNT(*) n FROM card_views WHERE chat_id=? AND ts>=? AND ts<?",
                                    cid, since - days * 86400, since))["n"] if days else None
    rank = await db.one(f"""SELECT * FROM (SELECT id,ROW_NUMBER() OVER (ORDER BY {db.ORDER_TOP}) place,
                         COUNT(*) OVER () total FROM chats WHERE status='approved') WHERE id=?""", cid)
    if not rank or not await can_view(cid, uid):
        return None
    return {**row, **rank}


async def mine(uid, page=0):
    rows = await db.q("""SELECT * FROM chats WHERE added_by=? AND added_by>0 AND status!='draft'
                       ORDER BY id DESC LIMIT ? OFFSET ?""", uid, PAGE+1, page*PAGE)
    body = "<h2>👑 Мои чаты</h2><p>Выбери карточку для управления или посмотри статус заявки.</p>"
    buttons = []
    for ch in rows[:PAGE]:
        status = STATUS.get(ch["status"], "Заявка")
        if ch["status"] == "approved":
            status = "✅ Управление"
        buttons.append([btn(f"{status} · {(ch['title'] or 'Чат')[:35]}", f"desk:{ch['id']}")])
    if not rows:
        body += "<p>Здесь появятся твои карточки. Добавь чат, чтобы начать.</p>"
    nav = []
    if page:
        nav.append(btn("←", f"mine:{page-1}"))
    if len(rows) > PAGE:
        nav.append(btn("→", f"mine:{page+1}"))
    return body, kb(*buttons, nav, [btn("➕ Добавить", "add"), btn("🔍 Найти чат", "search")], [btn("Меню","home")])


async def dashboard(ch, uid):
    cid = ch["id"]
    body = f"<h2>👑 {esc(ch['title'] or 'Чат')}</h2><p>{STATUS.get(ch['status'], 'Заявка')} · #{cid}</p>"
    rows = []
    if ch["status"] == "relink" and ch["added_by"] == uid:
        pending = await db.one("SELECT deadline,proposed FROM link_state WHERE cid=?", cid)
        if pending and pending["proposed"]:
            body += "<p>Новая ссылка проверяется. До результата карточка сохранится.</p>"
        elif pending and (not pending["deadline"] or pending["deadline"] > time.time()):
            until = linkcheck.deadline_text(pending["deadline"]) if pending["deadline"] else None
            body += "<p>Старая ссылка не работает. Пришли новую" + (f" до {until}" if until else "") + ".</p>"
            rows.append([linkcheck.repair_button(cid)])
        else:
            body += "<p>Срок замены истёк.</p>"
    if ch["status"] == "approved" and ch["added_by"] == uid:
        body += f"<p>{esc(ch['topic_name'])} · {esc(ch['age'] or 'Без возраста')}</p>"
        if (ch["pinned_until"] or 0) > time.time():
            body += f"<p>📌 До {time.strftime('%d.%m.%Y %H:%M', time.gmtime(ch['pinned_until'] + 10800))} МСК</p>"
        pending = await db.q("SELECT * FROM owner_requests WHERE cid=? AND uid=? AND status='pending'", cid, uid)
        rows += [[btn("📊 Статистика", f"metrics:{cid}:7"), btn("🚀 Продвижение", f"pinm:{cid}")],
                 [btn("✏️ Редактировать", f"oedit:{cid}"), btn("Карточка", f"card:{cid}")]]
        for item in pending:
            rows.append([btn(f"Отозвать · {FIELDS[item['field']]}", f"withdraw:{item['id']}")])
        rows.append([btn("Снять с публикации", f"oarchive:{cid}")])
    return body, kb(*rows, [btn("⬅️ Мои чаты", "mine:0")])


async def stats_view(ch, uid, days):
    stats = await metrics(ch["id"], uid, days)
    if not stats:
        return None
    periods = {1:"24 ч", 7:"7 дней", 30:"30 дней", 0:"Всё время"}
    delta = ""
    if days:
        change = stats["views"] - stats["previous"]
        delta = f" ({change:+d} к прошлому периоду)"
    body = (f"<h2>📊 {esc(ch['title'])}</h2><p>{periods[days]}</p>"
            f"<p>Открытий карточки · <b>{stats['views']}</b>{delta}<br>Уникальных посетителей · <b>{stats['people']}</b>"
            f"<br>Запросов ссылки · {stats['requests']} от {stats['requesters']} чел.</p>"
            "<p>Сейчас в каталоге</p>"
            f"<p>🏆 Место в общем топе · {stats['place']} из {stats['total']}<br>❤️ В избранном · {stats['favorites']}"
            f"<br>👍 {ch['likes']} · 👎 {ch['dislikes']} · ⚠️ Жалоб на ссылку {stats['reports']}</p>"
            "<footer>Запросы считаются по кнопке «Получить ссылку». Прямые переходы и вступления не учитываются.</footer>")
    back = f"desk:{ch['id']}" if ch["added_by"] == uid else "adm"
    return body, kb([btn(label, f"metrics:{ch['id']}:{n}", style="primary" if n==days else None)
                     for n,label in periods.items()], [btn("⬅️ Назад", back)])


async def review(rid=None):
    item = (await request(rid) if rid else
            await db.one("SELECT * FROM owner_requests WHERE status='pending' ORDER BY id LIMIT 1"))
    if not item or item["status"] != "pending":
        return ("<p>Эта заявка уже закрыта.</p>" if rid else "<p>Нет правок на рассмотрении.</p>",
                kb([btn("К очереди", "oreview:0")] if rid else [], [btn("Админка", "adm")]))
    rid, cid, uid, field = (item[k] for k in ("id", "cid", "uid", "field"))
    ch = await db.chat(cid)
    if not ch:
        return "<p>Чат удалён.</p>", kb([btn("К очереди", "oreview:0")])
    value = item["value"]
    body = (f"<h3>#{rid} · {FIELDS[field]}</h3><p>{esc(ch['title'])} · #{cid}<br>"
            f"{profile(await db.user(uid), uid)}</p>"
            f'<p><a href="{esc(link(ch))}">Открыть исходный чат</a></p>')
    if field == "archive":
        body += "<p>После одобрения карточка исчезнет из выдачи. История платежей сохранится.</p>"
    elif field == "cover_id":
        body += "<p>Запрошена новая обложка. Посмотри фото перед решением.</p>" if value else "<p>Убрать обложку.</p>"
    else:
        old = item["original"]
        if field == "topic":
            from discovery import topics
            names = await topics()
            old, value = names.get(int(old or 0)), names.get(int(value))
        body += f"<p>Было</p><blockquote>{esc(old or '—')}</blockquote><p>Предложено</p><blockquote>{esc(value or '—')}</blockquote>"
    return body, kb([btn("🖼 Посмотреть фото", f"ophoto:{rid}")] if field=="cover_id" and value else [],
                    [btn("✅ Одобрить", f"oaccept:{rid}"), btn("Отклонить", f"oreject:{rid}")],
                    [btn("Админка", "adm")])


def editor(ch):
    cid = ch["id"]
    return ("<h3>✏️ Изменить карточку</h3><p>Каждая правка поступит модератору. До решения останется прежняя версия.</p>",
            kb([btn("Название", f"ofield:{cid}:title"), btn("Описание", f"ofield:{cid}:about")],
               [btn("Возраст", f"ofield:{cid}:age"), btn("Категория", f"ofield:{cid}:topic")],
               [btn("Обложка", f"ofield:{cid}:cover_id")],
               [btn("Заменить приглашение", f"ofield:{cid}:invite")] if ch["invite"] else [],
               [btn("⬅️ Управление", f"desk:{cid}")]))


async def registry(page):
    rows = await db.q("""SELECT c.id,c.title,c.added_by,c.status,u.name,u.username
                       FROM chats c LEFT JOIN users u ON u.id=c.added_by
                       WHERE c.status IN ('approved','archived','relink')
                       ORDER BY c.id DESC LIMIT ? OFFSET ?""", PAGE+1, PAGE*page)
    body = "<h3>👑 Владельцы карточек и архив</h3>"
    buttons = []
    if not rows:
        body += "<p>Здесь появятся опубликованные и архивные карточки.</p>"
    for item in rows[:PAGE]:
        cid = item["id"]
        manager = item["added_by"]
        row = []
        body += f"<p>#{cid} · {esc((item['title'] or 'Чат')[:50])} · {STATUS.get(item['status'], '')}"
        if manager:
            body += "<br>" + profile({"id": manager, "name": item["name"], "username": item["username"]})
        else:
            body += "<br>Автор не указан"
        body += "</p>"
        if item["status"] == "relink":
            row.append(btn(f"Заменить ссылку #{cid}", f"relink:{cid}"))
        elif item["status"] == "archived":
            row.append(btn(f"Вернуть #{cid}", f"orestore:{cid}"))
        else:
            row.append(btn(f"Карточка #{cid}", f"card:{cid}"))
        buttons.append(row)
    nav = []
    if page:
        nav.append(btn("←", f"oregistry:{page-1}"))
    if len(rows) > PAGE:
        nav.append(btn("→", f"oregistry:{page+1}"))
    return body, kb(*buttons, nav, [btn("Админка", "adm")])
