"""Catalogue menus. Keep all Telegram callback data short and numeric."""
import db
import discovery as d
from config import PAGE_SIZE
from views import btn, kb, chat_table, esc

TITLES = {"all": "💬 Все чаты", "top": "🔥 Топ по рейтингу", "rec": "🎯 Для меня",
          "fav": "❤️ Избранное", "hist": "🕓 История", "hide": "🙈 Скрытые чаты"}
AGES = {16:"16+", 18:"18+", 21:"21+", 23:"23+", 25:"25+", 30:"30+", 35:"35+", 0:"Без возраста"}


def pairs(items):
    return [items[i:i+2] for i in range(0, len(items), 2)]


async def summary(uid):
    names = await d.topics()
    values = [names[k] for k in sorted(await d.choices(uid, "topic")) if k in names]
    values += [AGES[k] for k in sorted(await d.choices(uid, "age")) if k in AGES]
    return ", ".join(values)


async def listing(uid, mode, page=0, text=""):
    title = f"🔍 «{text}»" if mode == "s" else TITLES[mode]
    data, count, page = await d.browse(uid, mode, page, PAGE_SIZE, text)
    personal = mode in ("fav", "hist", "hide")
    if count:
        body, keyboard = chat_table(title, data, count, page, PAGE_SIZE, mode)
        rows = keyboard["inline_keyboard"][:-1]
    else:
        tip = {"fav": "Нажми «В избранное» в карточке чата.",
               "hist": "Здесь появятся последние 30 открытых карточек.",
               "hide": "Здесь можно вернуть скрытые чаты."}.get(mode, "Совпадений нет. Попробуй другие фильтры или запрос.")
        body, rows = f"<h2>{esc(title)}</h2><p>{tip}</p>", []
    if not personal:
        selected = await summary(uid)
        if selected:
            body += f"<p>Фильтры · {esc(selected)}</p>"
        if mode == "rec":
            body += "<p>Выше показываем темы из избранного и те, которым ты ставишь 👍.</p>"
        rows.append([btn("🎛 Фильтры", "filters"), btn("🔍 Поиск", "search")])
    if mode == "hist" and count:
        rows.append([btn("Очистить историю", "clearhist")])
    if mode == "fav":
        body += "<p>Скрытые чаты можно вернуть в разделе «Скрытые».</p>"
        rows.append([btn("🙈 Скрытые", "hide:0")])
    return body, kb(*rows, [btn("⬅️ Меню", "home")])


async def filters(uid):
    rows = []
    for field, options in (("topic", await d.topics()), ("age", AGES)):
        selected = await d.choices(uid, field)
        rows.extend(pairs([btn(("✓ " if k in selected else "") + label, f"pick:{field}:{k}",
                               style="success" if k in selected else None) for k, label in options.items()]))
    body = ("<h2>🎛 Темы и возраст</h2><p>Выбери одну или несколько тем и возрастных меток. "
            "Без выбора подходят все варианты. Применяется к каталогу, топу, поиску, рекомендациям и рандому.</p>")
    return body, kb(*rows, [btn("Показать чаты", "all:0", style="primary"), btn("Сбросить", "resetfilters")],
                    [btn("🙈 Скрытые", "hide:0"), btn("⬅️ Меню", "home")])


async def manage():
    topics = await d.topics()
    return ("<h2>📂 Категории</h2><p>Выбери категорию для изменения. Встроенные можно переименовать. "
            "Новые категории назначаются вручную в карточке.</p>",
            kb(*pairs([btn(label, f"manage:{k}") for k, label in topics.items()]),
               [btn("➕ Создать", "newtopic")], [btn("⬅️ Админка", "adm")]))


async def editor(ch):
    cid = ch["id"]
    body = (f"<h2>{esc(ch['title'] or 'Чат')}</h2><p>{esc(ch['topic_name'])} · "
            f"{esc(ch['age'] or 'Без возраста')}</p><p>{esc(ch['about'] or 'Без описания')}</p>")
    return body, kb([btn("📂 Категория", f"topics:{cid}"), btn("Возраст", f"ages:{cid}")],
                    [btn("✏️ Описание", f"about:{cid}")], [btn("Открыть карточку", f"preview:{cid}")])
