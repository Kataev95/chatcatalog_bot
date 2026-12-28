"""Каталог чатов — Telegram-бот с Rich Messages (Bot API 10.3).

Запуск:  pip install -r requirements.txt  &&  cp .env.example .env  &&  python bot.py
"""
import asyncio
import logging
import time

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (LabeledPrice, PreCheckoutQuery, BotCommand, MenuButtonCommands, CallbackQuery, InlineQuery, InlineQueryResultArticle,
                           InputTextMessageContent, KeyboardButton, KeyboardButtonRequestChat,
                           Message, ReplyKeyboardMarkup, ReplyKeyboardRemove)

import db
import battle
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramNetworkError,
                               TelegramRetryAfter, TelegramServerError)
from aiogram.types import InlineKeyboardMarkup
import cabinet as cab
import discovery as d
import browse_ui as ui
import shop
import userbot
import linkcheck
import views
from config import ADMINS, ALLOW_CHANNELS, BOT_TOKEN, PAGE_SIZE, PIN_PLANS, SOURCE_CHANNELS, is_admin
from importer import post_fields, resolve, run_import
from linkparser import Found, Post, extract, parse_post
from tgrich import Rich, esc

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# HTTP client INFO logs include full Bot API URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
rich = Rich(BOT_TOKEN)
dp = Dispatcher()
r = Router()
r.message.filter(F.chat.type == "private")
ch_router = Router()  # посты каналов-источников
pay = Router()  # оплаты — подключается первым, чтобы FSM-состояния не перехватили successful_payment


@r.message.outer_middleware()
@r.callback_query.outer_middleware()
async def track_activity(handler, event, data):
    u = event.from_user
    chat = event.chat if isinstance(event, Message) else (event.message.chat if event.message else None)
    if u and not u.is_bot and chat and chat.type == "private":
        try:
            await db.touch_user(u.id, u.full_name, u.username)
        except Exception:
            logging.exception("touch_user")
    return await handler(event, data)


class Add(StatesGroup):
    link = State()
    about = State()
    photo = State()


class Pic(StatesGroup):
    waiting = State()


class Ren(StatesGroup):
    waiting = State()


class Imp(StatesGroup):
    waiting = State()


class Srch(StatesGroup):
    waiting = State()


class Order(StatesGroup):
    brief = State()


CANCEL = "❌ Отмена"


# ============================ фото ============================
async def media_resolver(mid: str):
    """tg://photo?id=chat15 -> file_id (обложка/кэш) или байты аватарки для загрузки."""
    if not mid.startswith(("chat", "feed")) or not mid[4:].isdigit():
        return None
    ch = await db.chat(int(mid[4:]))
    if not ch:
        return None
    if ch.get("cover_id"):
        return "file_id", ch["cover_id"]
    if mid.startswith("feed"):
        image = await db.one("SELECT jpeg FROM feed_covers WHERE cid=?", ch["id"])
        return ("bytes", image["jpeg"]) if image else None
    if ch.get("photo_id"):
        return "file_id", ch["photo_id"]
    for attempt in range(2):
        if ch.get("avatar_id"):
            try:
                buf = await bot.download(ch["avatar_id"])
                return "bytes", buf.read()
            except Exception as e:
                logging.info("avatar download %s: %s", mid, e)
        if attempt or not ch.get("username"):
            break
        try:  # file_id аватарки устарел — берём свежий
            info = await bot.get_chat("@" + ch["username"])
            new = info.photo.big_file_id if info.photo else None
            await db.update_chat(ch["id"], avatar_id=new)
            ch["avatar_id"] = new
        except Exception:
            break
    return None


async def media_uploaded(mid: str, file_id: str):
    if mid.startswith("feed"):
        await db.run("UPDATE chats SET cover_id=? WHERE id=? AND feed_cover=1 AND cover_id IS NULL",
                     file_id, int(mid[4:]))
        return
    await db.update_chat(int(mid[4:]), photo_id=file_id)


rich.resolver = media_resolver
rich.on_uploaded = media_uploaded


# ============================ helpers ============================
async def show(cq: CallbackQuery, view):
    body, kb = view
    await rich.edit(cq.message.chat.id, cq.message.message_id, body, kb)


async def home_view(uid):
    return views.home(await db.stats(), is_admin(uid))


async def with_owner(ch):
    if ch and ch.get("added_by"):
        ch["owner"] = await db.user(ch["added_by"])
    return ch


async def drop_draft(state: FSMContext):
    data = await state.get_data()
    if data.get("chat_id"):
        await db.run("DELETE FROM chats WHERE id=? AND status='draft' AND added_by=?",
                     data["chat_id"], state.key.user_id)


def add_keyboard():
    rows = [[KeyboardButton(text="📲 Выбрать мой чат", request_chat=KeyboardButtonRequestChat(
        request_id=1, chat_is_channel=False, request_title=True, request_username=True))]]
    if ALLOW_CHANNELS:
        rows.append([KeyboardButton(text="📢 Выбрать мой канал", request_chat=KeyboardButtonRequestChat(
            request_id=2, chat_is_channel=True, request_title=True, request_username=True))])
    rows.append([KeyboardButton(text=CANCEL)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, one_time_keyboard=True)


# ============================ общие команды ============================
@r.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext, command: CommandObject):
    await drop_draft(state)
    await state.clear()
    await db.touch_user(m.from_user.id, m.from_user.full_name, m.from_user.username)
    if command.args and command.args.startswith("battle_") and command.args[7:].isdigit():
        return await send_battle(m.chat.id, m.from_user.id, int(command.args[7:]))
    if command.args == "add":
        return await start_add(m.chat.id, state)
    await clear_old_keyboard(m.chat.id)
    await rich.send(m.chat.id, *await home_view(m.from_user.id))



# ============================ ежедневная битва ============================
async def send_battle(chat_id, uid, bid=None):
    row = await battle.latest(bid)
    body, markup = await battle.render(row, uid, (await bot.me()).username)
    await bot.send_message(chat_id, body, reply_markup=InlineKeyboardMarkup.model_validate(markup))


@r.message(Command("battle"))
async def cmd_battle(m: Message):
    await send_battle(m.chat.id, m.from_user.id)


@r.callback_query(F.data.regexp(r"^battle(?::|$)"))
async def battle_action(cq: CallbackQuery):
    if not cq.message or cq.message.chat.type != "private":
        return await cq.answer("Откройте бота в личных сообщениях.", show_alert=True)
    parts = cq.data.split(":")
    uid = cq.from_user.id
    if len(parts) >= 2 and parts[1] == "admin":
        if not is_admin(uid):
            return await cq.answer("Только для администраторов", show_alert=True)
        action = parts[2] if len(parts)>2 else ""
        if action in ("toggle","minus","plus"):
            if action=="toggle":
                await battle.toggle_enabled()
            else:
                await battle.shift_hour(-1 if action=="minus" else 1)
        elif action in ("askfinish","askcancel") and len(parts)==4 and parts[3].isdigit():
            target = "finish" if action=="askfinish" else "cancel"
            await cq.answer()
            return await show(cq, ("<b>Подтвердите действие</b>",
                views.kb([views.btn("Да",f"battle:admin:{target}:{parts[3]}")],
                         [views.btn("Назад","battle:admin")])))
        elif action in ("finish","cancel") and len(parts)==4 and parts[3].isdigit():
            await battle.finish(int(parts[3]),cancel=action=="cancel")
        await cq.answer()
        return await show(cq, await battle.admin_view())
    bid = None
    if len(parts)==4 and parts[1]=="vote" and parts[2].isdigit() and parts[3] in ("1","2"):
        bid = int(parts[2])
        result = await battle.vote(bid,uid,int(parts[3]))
        await cq.answer({"ok":"Голос принят!","already":"Вы уже голосовали.","closed":"Голосование завершено.",
                         "invalid":"Некорректный голос."}[result],show_alert=result!="ok")
    elif len(parts)==3 and parts[1]=="show" and parts[2].isdigit():
        bid = int(parts[2])
        await cq.answer()
    elif parts==["battle"]:
        await cq.answer()
    else:
        return await cq.answer("Неизвестное действие.")
    row = await battle.latest(bid)
    body, markup = await battle.render(row,uid,(await bot.me()).username)
    try:
        await cq.message.edit_text(body,reply_markup=InlineKeyboardMarkup.model_validate(markup))
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            await bot.send_message(cq.message.chat.id,body,reply_markup=InlineKeyboardMarkup.model_validate(markup))


async def clear_old_keyboard(chat_id: int):
    """Убирает нижнюю клавиатуру, оставшуюся от прежней версии бота."""
    try:
        tmp = await bot.send_message(chat_id, "⌛", reply_markup=ReplyKeyboardRemove())
        await tmp.delete()
    except Exception:
        pass


@r.message(Command("cancel"))
@r.message(F.text == CANCEL)
async def cmd_cancel(m: Message, state: FSMContext):
    await drop_draft(state)
    await state.clear()
    await m.answer("Отменено.", reply_markup=ReplyKeyboardRemove())
    await rich.send(m.chat.id, *await home_view(m.from_user.id))


# ============================ автоимпорт через аккаунт ============================
class FeedInput(StatesGroup):
    source = State()


@r.message(FeedInput.source, F.text, ~F.text.startswith("/"))
async def feed_input(m: Message, state: FSMContext):
    if not userbot.owner(m.from_user.id) or m.chat.type != "private":
        return
    await state.clear()
    await m.answer(await userbot.add_source(m.text))
    userbot.reader.wake.set()
    await rich.send(m.chat.id, *await userbot.panel())


@r.message(Command("userbot", "source"))
async def cmd_userbot(m: Message, state: FSMContext, command: CommandObject):
    if not userbot.owner(m.from_user.id) or m.chat.type != "private":
        return
    await drop_draft(state)
    await state.clear()
    if command.command.lower() == "source":
        result = await userbot.add_source(command.args or "")
        await m.answer(result)
        userbot.reader.wake.set()
    await rich.send(m.chat.id, *await userbot.panel())


@r.callback_query(F.data.startswith("feed:"))
async def cb_feed(cq: CallbackQuery, state: FSMContext):
    if not userbot.owner(cq.from_user.id) or not cq.message or cq.message.chat.type != "private":
        return await cq.answer("Доступ только владельцу. Проверь USERBOT_OWNER_ID и ADMINS.", show_alert=True)
    await drop_draft(state)
    await state.clear()
    action = cq.data.split(":")[1]
    if action == "add":
        await state.set_state(FeedInput.source)
        await cq.answer()
        return await show(cq, (
            "<h3>Добавить публичный канал</h3>"
            "<p>Пришли @имя или ссылку t.me на канал-подборку. Можно указать глубину импорта.</p>"
            "<p><code>@channel</code> — последние 100 постов и новые<br/>"
            "<code>@channel 0</code> — только новые с первой проверки<br/>"
            "<code>@channel all</code> — вся история порциями</p>"
            "<p>Если импорт включён, проверка начнётся автоматически.</p>",
            views.kb([views.btn("Назад", "feed:show")])))
    if action in ("remove", "confirm") and cq.data.split(":")[-1].isdigit():
        sid = int(cq.data.split(":")[-1])
        source = await db.one("SELECT name FROM feed_sources WHERE id=?", sid)
        if source and action == "remove":
            await cq.answer()
            return await show(cq, (
                f"<p>Убрать @{esc(source['name'])} и сбросить позицию? Карточки останутся в каталоге.</p>",
                views.kb([views.btn("Убрать", f"feed:confirm:{sid}", style="danger"),
                          views.btn("Назад", "feed:show")])))
        await db.run("DELETE FROM feed_sources WHERE id=?", sid)
    elif action in ("on", "off"):
        await userbot.reader.switch(bot, action == "on")
    elif action == "audit":
        if not (await db.one("SELECT enabled FROM feed_settings"))["enabled"]:
            return await cq.answer("Сначала подключи юзербота.", show_alert=True)
        await db.run("""UPDATE link_state SET due=0 WHERE suspect=0 AND
                     cid IN (SELECT id FROM chats WHERE status='approved')""")
        userbot.reader.wake.set()
    elif action == "scan":
        userbot.reader.wake.set()
    await cq.answer("Запрос принят" if action in ("scan", "on", "audit") else None)
    await show(cq, await userbot.panel())


class ReplaceLink(StatesGroup):
    waiting = State()


@r.callback_query(F.data.regexp(r"^relink:[0-9]{1,18}$"))
async def replace_link(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private":
        return await cq.answer("Открой личный чат с ботом")
    cid = int(cq.data.split(":")[1])
    ch = await linkcheck.waiting(cid, cq.from_user.id)
    if not ch:
        return await cq.answer("Карточка недоступна или срок замены истёк.", show_alert=True)
    if ch["proposed"]:
        return await cq.answer("Ссылка уже проверяется.", show_alert=True)
    await drop_draft(state)
    await state.clear()
    await state.set_state(ReplaceLink.waiting)
    await state.set_data({"replace_id": cid})
    await cq.answer()
    await cq.message.answer(f"Пришли новую ссылку на «{esc(ch['title'] or 'Чат')}» одним сообщением. "
                            "Подойдёт @имя, t.me/имя или t.me/+…\nОтмена /cancel")


@r.message(ReplaceLink.waiting, ~F.text.startswith("/") | ~F.text)
async def receive_link(m: Message, state: FSMContext):
    cid = (await state.get_data())["replace_id"]
    try:
        await linkcheck.submit(cid, m.from_user.id, m.text or "")
    except ValueError as exc:
        return await m.answer(esc(exc) + " Отмена /cancel")
    await state.clear()
    userbot.reader.wake.set()
    await m.answer("Ссылка принята на проверку. До результата карточка не удалится.")


class OwnerInput(StatesGroup):
    waiting = State()


@r.message(Command("mychats"))
async def my_chats(m: Message, state: FSMContext):
    await drop_draft(state)
    await state.clear()
    await rich.send(m.chat.id, *await cab.mine(m.from_user.id))


async def alert_review(rid):
    await notify_admins(f"<p>👑 Новая заявка #{rid} в разделе «Правки карточек».</p>",
                        views.kb([views.btn("Рассмотреть", f"oreview:{rid}")]))


@r.message(OwnerInput.waiting, ~F.text.startswith("/") | ~F.text)
async def owner_input(m: Message, state: FSMContext):
    data = await state.get_data()
    cid, field = data["owner_cid"], data["owner_field"]
    uid = m.from_user.id
    if not await cab.owned(cid, uid):
        await state.clear()
        return await m.answer("Доступ к карточке закрыт.")
    value = (m.text or "").strip()
    if field == "cover_id":
        if not m.photo and value != "-":
            return await m.answer("Нужно фото или «-» для удаления обложки. Отмена /cancel")
        value = m.photo[-1].file_id if m.photo else None
    elif field == "title" and (not 1 <= len(value) <= 80 or "\n" in value):
        return await m.answer("Название в одну строку, до 80 символов. Отмена /cancel")
    elif field == "about":
        if not 1 <= len(value) <= 400:
            return await m.answer("Введите до 400 символов или «-» для удаления. Отмена /cancel")
        value = None if value == "-" else value
    try:
        rid = await cab.submit(cid, uid, field, value)
    except ValueError as err:
        return await m.answer(f"{esc(err)}. Отмена /cancel")
    await state.clear()
    await alert_review(rid)
    await rich.send(m.chat.id, f"<p>Заявка #{rid} отправлена. До одобрения карточка не изменится.</p>",
                    views.kb([views.btn("Управление", f"desk:{cid}")]))


@r.callback_query(F.data.regexp(r"^(mine|desk|withdraw|metrics|oedit|ofield|oset|oarchive|oarchiveok|invitecopy):"))
async def owner_actions(cq: CallbackQuery, state: FSMContext):
    if not cq.message or cq.message.chat.type != "private":
        return await cq.answer("Открой бота в личных сообщениях")
    uid = cq.from_user.id
    action, raw, *args = cq.data.split(":")
    if not raw.isascii() or not raw.isdigit() or len(raw) > 18:
        return await cq.answer("Некорректная кнопка")
    key = int(raw)
    btn, kb = views.btn, views.kb
    if action == "invitecopy":
        ch = await db.chat(key)
        if not ch or ch["status"] != "approved":
            return await cq.answer("Чат недоступен")
        await cq.answer()
        await cq.message.answer(f"🔗 {esc(ch['title'])}\n<code>{esc(views.link(ch))}</code>",
                                disable_web_page_preview=True)
        await db.run("INSERT INTO invite_requests VALUES(?,?,?)", key, uid, int(time.time()))
        return
    if await state.get_state() == OwnerInput.waiting.state:
        await state.clear()
    if action == "mine":
        view = await cab.mine(uid, min(key, 1000000))
    elif action == "withdraw":
        _, changed = await db.run("""UPDATE owner_requests SET status='cancelled' WHERE id=? AND uid=?
                                     AND status='pending'""", key, uid)
        if not changed:
            return await cq.answer("Заявка уже закрыта или недоступна")
        view = await cab.mine(uid)
    else:
        ch = await db.chat(key)
        if not ch or (action != "metrics" and ch["added_by"] != uid):
            return await cq.answer("Карточка недоступна")
        if action == "desk":
            view = await cab.dashboard(ch, uid)
        elif action == "metrics":
            view = await cab.stats_view(ch, uid, int(args[0]))
            if not view:
                return await cq.answer("Статистика недоступна")
        elif ch["added_by"] != uid or ch["status"] != "approved":
            return await cq.answer("Нет доступа к управлению", show_alert=True)
        elif action == "oedit":
            view = cab.editor(ch)
        elif action == "oarchive":
            view = ("<p>Отправить заявку на снятие карточки с публикации? Сам чат в Telegram сохранится.</p>",
                    kb([btn("Да, отправить", f"oarchiveok:{key}", style="danger"), btn("Отмена", f"desk:{key}")]))
        elif action == "ofield":
            field = args[0]
            if field in ("topic", "age"):
                options = await d.topics() if field == "topic" else ui.AGES
                view = (f"<h3>{cab.FIELDS[field]}</h3>",
                        kb(*ui.pairs([btn(label, f"oset:{key}:{field}:{val}") for val,label in options.items()]),
                           [btn("Назад", f"oedit:{key}")]))
            else:
                prompts = {"title":"Пришли название до 80 символов.", "about":"Пришли описание до 400 символов или «-», чтобы убрать его.",
                           "invite":"Пришли новую приватную ссылку t.me/+…", "cover_id":"Пришли фото или «-» для удаления обложки."}
                if field not in prompts:
                    return await cq.answer("Поле недоступно")
                await state.set_state(OwnerInput.waiting)
                await state.set_data({"owner_cid":key, "owner_field":field})
                await cq.answer()
                return await cq.message.answer(prompts[field] + " Отмена /cancel")
        else:
            field, value = "archive", None
            if action == "oset":
                field, val = args[0], int(args[1])
                if field == "age" and val in ui.AGES:
                    value = ui.AGES[val] if val else None
                elif field == "topic" and val in await d.topics():
                    value = str(val)
                else:
                    return await cq.answer("Выбор недоступен")
            try:
                rid = await cab.submit(key, uid, field, value)
            except ValueError as err:
                return await cq.answer(str(err), show_alert=True)
            await alert_review(rid)
            view = await cab.dashboard(ch, uid)
    await show(cq, view)
    await cq.answer()


@r.callback_query(F.data.regexp(r"^(oreview|oaccept|oreject|ophoto|oregistry|orestore|orestoreok):"))
async def owner_review(cq: CallbackQuery):
    if not is_admin(cq.from_user.id) or not cq.message or cq.message.chat.type != "private":
        return await cq.answer("Только для администраторов")
    action, raw, *args = cq.data.split(":")
    key = int(raw)
    if action == "oreview":
        view = await cab.review(key)
    elif action == "oregistry":
        view = await cab.registry(key)
    elif action in ("orestore", "orestoreok"):
        ch = await db.chat(key)
        if not ch or ch["status"] != "archived":
            return await cq.answer("Карточка уже восстановлена или удалена")
        if action == "orestore":
            view = (f"<p>Вернуть «{esc(ch['title'])}» в каталог?</p><p>{esc(views.link(ch))}</p>",
                    views.kb([views.btn("Опубликовать", f"orestoreok:{key}"), views.btn("Отмена", "oregistry:0")]))
        else:
            _, changed = await db.run("UPDATE chats SET status='approved' WHERE id=? AND status='archived'", key)
            if changed and ch["added_by"]:
                await owner_notice(ch["added_by"], f"Карточка #{key} снова опубликована.")
            view = await cab.registry(0)
    elif action == "ophoto":
        req = await cab.request(key)
        if not req or req["field"] != "cover_id" or req["status"] != "pending" or not req["value"]:
            return await cq.answer("Фото недоступно")
        await cq.answer()
        return await cq.message.answer_photo(req["value"], caption=f"Новая обложка · заявка #{key}")
    else:
        req = await cab.request(key)
        try:
            result = await cab.decide(key, cq.from_user.id, action == "oaccept")
        except ValueError as err:
            return await cq.answer(str(err), show_alert=True)
        if not result:
            return await cq.answer("Заявка уже закрыта")
        label = {"accepted":"Одобрено", "rejected":"Отклонено", "conflict":"Данные изменились. Подай правку заново"}[result]
        await owner_notice(req["uid"], f"{cab.FIELDS[req['field']]} · чат #{req['cid']} · {label}.")
        body, keyboard = await cab.review()
        view = f"<p>Заявка #{key} · {label}</p>" + body, keyboard
    await show(cq, view)
    await cq.answer()


async def owner_notice(uid, text):
    try:
        await rich.send(uid, f"<p>{esc(text)}</p>", views.kb([views.btn("👑 Мои чаты", "mine:0")]))
    except Exception:
        logging.exception("Owner notification failed for %s", uid)


@r.message(Command("help"))
async def cmd_help(m: Message):
    await rich.send(m.chat.id,
                    "<h2>ℹ️ Как пользоваться</h2><ul>"
                    "<li>В разделе «Мои чаты» или /mychats видны твои заявки. После публикации можно редактировать карточку и смотреть статистику.</li>"
                    "<li>Напиши слово — найду подходящие чаты.</li>"
                    "<li>В фильтрах выбери темы и возраст. В карточке можно сохранить или скрыть чат.</li>"
                    "<li>Вернуть скрытые чаты можно через «Фильтры». История хранит 30 последних карточек.</li>"
                    "<li>Пришли ссылку t.me/… или @username — предложу добавить чат.</li>"
                    "<li>В любом чате набери <code>@" + esc((await bot.me()).username) + " запрос</code> — поиск инлайн.</li>"
                    "</ul>", views.kb([views.btn("⬅️ Меню", "home")]))


# ============================ добавление чата ============================
async def start_add(chat_id, state: FSMContext):
    await state.set_state(Add.link)
    await bot.send_message(chat_id, "<b>➕ Добавление чата</b>\n\nПришли ссылку (<code>t.me/…</code>, "
                                    "<code>@username</code> или инвайт <code>t.me/+…</code>) "
                                    "либо выбери свой чат кнопкой ниже.", reply_markup=add_keyboard())


async def process_add(m: Message, state: FSMContext, f: Found, tg_id=None, post: Post | None = None,
                      cover_id: str | None = None):
    existing = await db.find_existing(username=f.key if f.kind == "public" else None,
                                      invite=f.key if f.kind == "invite" else None, tg_id=tg_id)
    if (existing and existing["status"] == "draft" and existing["added_by"] != m.from_user.id
            and (existing["created_at"] or 0) > time.time() - 86400):
        return await m.answer("Другой пользователь уже оформляет заявку на этот чат.")
    if existing and existing["status"] == "relink":
        return await m.answer("Карточка скрыта из-за нерабочей ссылки. Автор может заменить её в /mychats.")
    if existing and existing["status"] == "archived":
        return await m.answer("Карточка снята с публикации. Для возврата обратись к администратору каталога.")
    if existing and existing["status"] in ("draft", "rejected"):
        _, removed = await db.run("DELETE FROM chats WHERE id=? AND status=?", existing["id"], existing["status"])
        if not removed:
            return await m.answer("Статус заявки изменился. Попробуй ещё раз.")
        existing = None
    if existing:
        await state.clear()
        await m.answer("Этот чат уже есть в каталоге 👇" if existing["status"] == "approved"
                       else "Этот чат уже ждёт модерации ⏳", reply_markup=ReplyKeyboardRemove())
        if existing["status"] == "approved":
            await rich.send(m.chat.id, *await personal_card(await db.chat(existing["id"]), m.from_user.id))
        return
    wait = await m.answer("Оформляю карточку…", reply_markup=ReplyKeyboardRemove())
    data = await resolve(bot, f)
    await wait.delete()
    if not data:
        await m.answer("Не нашёл такой публичный чат. Проверь ссылку и пришли ещё раз (или /cancel).",
                       reply_markup=add_keyboard())
        return
    extra = post_fields(post, cover_id)
    if data["kind"] == "private_link":
        data.update(extra)
    else:
        for k, v in extra.items():
            if k in ("cover_id", "age", "tags") or not data.get(k):
                data[k] = v
    cid = await db.add_chat(**data, status="draft", added_by=m.from_user.id, source="user")
    if not cid:
        return await m.answer("Заявка уже создана. Вернись в меню через /start.")
    await state.update_data(chat_id=cid)
    if post and post.title and (post.about or data.get("about")):
        # прислали готовый пост-карточку — описание уже есть
        return await (finish_add(m.from_user.id, m.chat.id, state) if cover_id or data.get("avatar_id")
                      else ask_photo(m.chat.id, state))
    await state.set_state(Add.about)
    if data["kind"] == "private_link" and not (post and post.title):
        hint = ("Это приватная ссылка, название я не вижу. Первой строкой напиши <b>название</b>, "
                "дальше — описание (о чём чат, возраст).")
    else:
        hint = f"Нашёл: <b>{esc(data['title'])}</b>. Напиши описание до 300 символов: о чём чат, возраст участников."
    hint += " Например, «Возраст 23+» и #юмор."
    await rich.send(m.chat.id, f"<h3>✍️ Описание</h3><p>{hint}</p>", views.kb([views.btn("Пропустить", "skip")]))


@r.message(Add.link, F.chat_shared)
async def add_shared(m: Message, state: FSMContext):
    sh = m.chat_shared
    if sh.username:
        return await process_add(m, state, Found("public", sh.username.lower(), sh.title or ""), tg_id=sh.chat_id)
    await m.answer(f"У «{esc(sh.title or 'чата')}» нет публичной ссылки. Пришли инвайт-ссылку "
                   "<code>t.me/+…</code> (Настройки чата → Пригласительные ссылки).")


@r.message(Add.link, F.text | F.caption)
async def add_link(m: Message, state: FSMContext):
    text, ents = message_text(m)
    found = extract(text, ents)
    if not found:
        return await m.answer("Не вижу ссылку. Пример: <code>https://t.me/durov_chat</code> или <code>@durov_chat</code>")
    await process_add(m, state, found[0], post=parse_post(text, ents), cover_id=photo_of(m))


@r.message(Add.about, F.text)
async def add_about(m: Message, state: FSMContext):
    cid = (await state.get_data())["chat_id"]
    ch = await db.chat(cid)
    if not ch or ch["status"] != "draft" or ch["added_by"] != m.from_user.id:
        await state.clear()
        return await m.answer("Черновик закрыт. Начни заново через /start.")
    text = m.text.strip()
    if ch["kind"] == "private_link" and ch["title"] in ("Чат", "Приватный чат", None, ""):
        title, _, rest = text.partition("\n")
        await db.update_chat(cid, title=title.strip()[:80], about=rest.strip()[:300] or None)
    else:
        await db.update_chat(cid, about=text[:300])
    p = parse_post(text + "\n" + (views.link(ch) or ""))
    if p and (p.age or p.tags):
        await db.update_chat(cid, age=p.age or ch.get("age"), tags=p.tags or ch.get("tags"))
    await ask_photo(m.chat.id, state)


@r.callback_query(Add.about, F.data == "skip")
async def add_skip(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await ask_photo(cq.message.chat.id, state)


async def ask_photo(chat_id, state: FSMContext):
    await state.set_state(Add.photo)
    ch = await db.chat((await state.get_data())["chat_id"])
    if not ch or ch["status"] != "draft" or ch["added_by"] != chat_id:
        await state.clear()
        return await bot.send_message(chat_id, "Черновик закрыт. Начни заново через /start.")
    if ch.get("cover_id"):
        return await finish_add(ch["added_by"], chat_id, state)
    if ch.get("avatar_id"):
        body = ("<h3>🖼 Обложка</h3><figure><img src=\"" + views.photo_ref(ch) + "\"/>"
                "<figcaption>Сейчас — аватарка чата</figcaption></figure>"
                "<p>Пришли своё фото (баннер, скриншот), если хочешь заменить.</p>")
        kb = views.kb([views.btn("✅ Оставить аватарку", "photo_keep", style="success")])
    else:
        body = "<h3>🖼 Обложка</h3><p>Пришли картинку для карточки чата — так она заметнее в каталоге.</p>"
        kb = views.kb([views.btn("Без фото", "photo_keep")])
    await rich.send(chat_id, body, kb)


@r.message(Add.photo, F.photo)
async def add_photo(m: Message, state: FSMContext):
    await db.update_chat((await state.get_data())["chat_id"], cover_id=m.photo[-1].file_id)
    await finish_add(m.from_user.id, m.chat.id, state)


@r.message(Add.photo)
async def add_photo_wrong(m: Message):
    await m.answer("Нужна именно фотография (не файлом). Или нажми кнопку выше.")


@r.callback_query(Add.photo, F.data == "photo_keep")
async def add_photo_keep(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await finish_add(cq.from_user.id, cq.message.chat.id, state)


# ---------- смена обложки админом ----------
@r.message(Pic.waiting, F.photo)
async def pic_set(m: Message, state: FSMContext):
    cid = (await state.get_data())["pic_chat"]
    await state.clear()
    await db.update_chat(cid, cover_id=m.photo[-1].file_id, cover_id_manual=1)
    await rich.send(m.chat.id, *views.card(await db.chat(cid), admin=True))


@r.message(Pic.waiting, F.text == "-")
async def pic_reset(m: Message, state: FSMContext):
    cid = (await state.get_data())["pic_chat"]
    await state.clear()
    await db.update_chat(cid, cover_id=None, cover_id_manual=1)
    await rich.send(m.chat.id, *views.card(await db.chat(cid), admin=True))


@r.message(Ren.waiting, F.text)
async def ren_set(m: Message, state: FSMContext):
    cid = (await state.get_data())["ren_chat"]
    await state.clear()
    await db.update_chat(cid, title=m.text.strip()[:80])
    ch = await db.chat(cid)
    await rich.send(m.chat.id, *views.card(ch, admin=True, moderation=ch["status"] == "pending"))


async def finish_add(uid, chat_id, state: FSMContext):
    cid = (await state.get_data())["chat_id"]
    await state.clear()
    _, changed = await db.run("UPDATE chats SET status=? WHERE id=? AND added_by=? AND status='draft'",
                              "approved" if is_admin(uid) else "pending", cid, uid)
    if not changed:
        return await bot.send_message(chat_id, "Черновик уже закрыт.")
    if is_admin(uid):
        await rich.send(chat_id, "<h3>✅ Добавлено в каталог</h3>")
        return await rich.send(chat_id, *await personal_card(await db.chat(cid), uid))
    await rich.send(chat_id, "<h3>⏳ Заявка отправлена</h3><p>Как только модератор её одобрит, я напишу.</p>",
                    views.kb([views.btn("⬅️ Меню", "home")]))
    ch = await with_owner(await db.chat(cid))
    for a in ADMINS:
        try:
            await rich.send(a, "<p>🆕 <b>Новая заявка</b></p>")
            await rich.send(a, *views.card(ch, moderation=True))
        except Exception as e:
            logging.warning("admin notify %s: %s", a, e)


# ============================ импорт (админ) ============================
async def start_import(chat_id, admin_id, found, source="import", extra=None):
    msg = await rich.send(chat_id, f"<p>⏳ Нашёл ссылок: <b>{len(found)}</b>. Добавляю…</p>")
    mid = msg["message_id"]

    async def progress(i, n):
        await rich.edit(chat_id, mid, f"<p>⏳ Проверено {i} из {n}…</p>")

    added, dup, failed, names = await run_import(bot, found, admin_id, source=source,
                                                 progress=progress, extra=extra)
    await rich.edit(chat_id, mid, views.import_report(added, dup, failed, names),
                    views.kb([views.btn("💬 Все чаты", "all:0"), views.btn("🛡 Админка", "adm")]))


async def import_single(chat_id, admin_id, post: Post, cover_id, source):
    """Пост про один чат -> сразу карточка в каталоге (или обновление уже добавленной)."""
    added, dup, failed, names = await run_import(bot, [post.link], admin_id, source=source,
                                                 extra=post_fields(post, cover_id))
    f = post.link
    ch = await db.find_existing(username=f.key if f.kind == "public" else None,
                                invite=f.key if f.kind == "invite" else None)
    if not ch:
        return await rich.send(chat_id, "<p>⚠️ Чат по ссылке не нашёлся (или это не группа).</p>")
    head = "✅ Добавлено" if added else ("♻️ Обновлено" if names else "Уже в каталоге")
    await rich.send(chat_id, f"<p><b>{head}</b></p>")
    await rich.send(chat_id, *await personal_card(await db.chat(ch["id"]), admin_id))


def message_text(m: Message):
    return (m.text or m.caption or ""), (m.entities or m.caption_entities or [])


def photo_of(m: Message):
    return m.photo[-1].file_id if m.photo else None


async def import_message(m: Message, admin_id: int, source: str):
    """Общая логика для пересылки/режима импорта: один чат — карточка, много — пакетный импорт."""
    text, ents = message_text(m)
    if m.document and (m.document.file_name or "").lower().endswith((".txt", ".csv")):
        buf = await bot.download(m.document)
        text, ents = buf.read().decode("utf-8", "ignore"), []
    post = parse_post(text, ents)
    if post:
        return asyncio.create_task(import_single(m.chat.id, admin_id, post, photo_of(m), source))
    found = extract(text, ents)
    if not found:
        return await m.answer("Ссылок на чаты не нашёл 🤷")
    asyncio.create_task(start_import(m.chat.id, admin_id, found, source=source))


@r.message(Command("import"))
async def cmd_import(m: Message, state: FSMContext, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    await state.set_state(Imp.waiting)
    await rich.send(m.chat.id, "<h3>📥 Режим импорта</h3>"
                               "<ul><li>Пересылай посты из каналов-подборок</li><li>Вставляй текст со ссылками</li>"
                               "<li>Или пришли .txt-файл</li></ul><footer>Выход — /cancel</footer>")


@r.message(Imp.waiting, lambda m: not (m.text or "").startswith("/"))
async def import_any(m: Message, state: FSMContext):
    await import_message(m, m.from_user.id, "import")


@r.message(F.forward_origin, F.from_user.id.in_(ADMINS))
async def admin_forward(m: Message):
    """Админ просто пересылает посты — бот сам разбирает карточку чата или список ссылок."""
    await import_message(m, m.from_user.id, "forward")


@r.message(F.forward_origin)
async def user_forward(m: Message, state: FSMContext):
    """Обычный пользователь переслал пост с чатом — оформляем как заявку."""
    text, ents = message_text(m)
    found = extract(text, ents)
    if not found:
        return await m.answer("В пересланном посте ссылок на чаты нет.")
    await drop_draft(state)
    await state.set_state(Add.link)
    await process_add(m, state, found[0], post=parse_post(text, ents), cover_id=photo_of(m))


@ch_router.channel_post()
async def source_channel_post(m: Message):
    if not m.chat.username or m.chat.username.lower() not in SOURCE_CHANNELS:
        return
    text, ents = message_text(m)
    post = parse_post(text, ents)
    found = [post.link] if post else extract(text, ents)
    if not found:
        return
    added, dup, failed, names = await run_import(bot, found, 0, source=f"@{m.chat.username}",
                                                 extra=post_fields(post, photo_of(m)) if post else None)
    if added:
        for a in ADMINS:
            await rich.send(a, views.import_report(added, dup, failed, names) +
                            f"<footer>Автоимпорт из @{esc(m.chat.username)}</footer>")


# ============================ админ-команды ============================
@r.message(Command("admin"))
async def cmd_admin(m: Message):
    if is_admin(m.from_user.id):
        await rich.send(m.chat.id, *views.admin_panel(await db.stats()))


@r.message(Command("del"))
async def cmd_del(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id) or not command.args:
        return
    arg = command.args.strip()
    ch = await db.chat(int(arg)) if arg.isdigit() else await db.find_existing(username=arg.lstrip("@").split("/")[-1])
    if not ch:
        return await m.answer("Не нашёл.")
    await db.delete_chat(ch["id"])
    await m.answer(f"🗑 Удалено: {esc(ch['title'])}")


@r.message(Command("avatars"))
async def cmd_avatars(m: Message):
    """Подтянуть аватарки чатам, добавленным до появления фото (или без них)."""
    if not is_admin(m.from_user.id):
        return
    rows = await db.chats_without_avatar()
    msg = await m.answer(f"🖼 Проверяю аватарки: {len(rows)} чатов…")
    got = 0
    for ch in rows:
        try:
            info = await bot.get_chat("@" + ch["username"])
            if info.photo:
                await db.update_chat(ch["id"], avatar_id=info.photo.big_file_id, photo_id=None)
                got += 1
        except Exception:
            pass
        await asyncio.sleep(0.4)
    await msg.edit_text(f"🖼 Готово: аватарки нашлись у {got} из {len(rows)}.")


class CatalogEdit(StatesGroup):
    text = State()


@r.message(CatalogEdit.text, F.text, ~F.text.startswith("/"))
async def edit_catalog_text(m: Message, state: FSMContext):
    if not is_admin(m.from_user.id):
        return await state.clear()
    data = await state.get_data()
    value = m.text.strip()
    cid = data.get("edit_about")
    if cid:
        if not 1 <= len(value) <= 400:
            return await m.answer("Нужно от 1 до 400 символов. Отмена /cancel")
        await state.clear()
        await db.run("""UPDATE chats SET about=?,about_manual=1 WHERE id=?
                        AND status IN ('approved','pending')""", None if value == "-" else value, cid)
        ch = await db.chat(cid)
        if not ch:
            return await m.answer("Карточка удалена.")
        return await rich.send(m.chat.id, *await ui.editor(ch))
    key = data["edit_topic"]
    topics = await d.topics()
    if not 1 <= len(value) <= 26 or "\n" in value:
        return await m.answer("Нужно название в одну строку до 26 символов. Отмена /cancel")
    if any(name.casefold() == value.casefold() and k != key for k, name in topics.items()):
        return await m.answer("Такая категория уже есть. Введи другое название или /cancel.")
    if key:
        await db.run("UPDATE OR IGNORE topics SET name=? WHERE id=?", value, key)
    elif len(topics) < 30:
        await db.run("INSERT OR IGNORE INTO topics(name) VALUES(?)", value)
    else:
        await state.clear()
        return await m.answer("Уже есть 30 категорий.")
    await state.clear()
    await rich.send(m.chat.id, *await ui.manage())


@r.callback_query(F.data.in_({"categories", "newtopic"}) |
                  F.data.regexp(r"^(manage|renamecat|dropcat|confirmcat|editinfo|preview|topics|ages|about|settopic|setage):"))
async def cb_catalog_admin(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        return await cq.answer("Только для администраторов", show_alert=True)
    action, *args = cq.data.split(":")
    key = int(args[0]) if args else 0
    topics = await d.topics()
    btn, kb = views.btn, views.kb
    if await state.get_state() == CatalogEdit.text.state:
        await state.clear()
    if action == "categories":
        view = await ui.manage()
    elif action in ("manage", "renamecat", "dropcat", "confirmcat", "newtopic"):
        if key and key not in topics:
            return await cq.answer("Категория удалена")
        if action in ("newtopic", "renamecat"):
            await state.set_state(CatalogEdit.text)
            await state.set_data({"edit_topic": key})
            await cq.answer()
            return await cq.message.answer("Пришли название категории до 26 символов. Отмена /cancel")
        if action == "manage":
            view = (f"<h3>{esc(topics[key])}</h3>", kb([btn("Переименовать", f"renamecat:{key}")],
                    [btn("Удалить", f"dropcat:{key}")] if key > len(d.TOPICS) else [],
                    [btn("Назад", "categories")]))
        elif action == "dropcat":
            view = ("<p>Удалить категорию? Чаты сохранятся, их темы определятся автоматически.</p>",
                    kb([btn("Удалить", f"confirmcat:{key}", style="danger"), btn("Назад", "categories")]))
        else:
            await d.remove_topic(key)
            view = await ui.manage()
    else:
        ch = await db.chat(key)
        if not ch or ch["status"] not in ("pending", "approved"):
            return await cq.answer("Карточка недоступна")
        if action == "about":
            await state.set_state(CatalogEdit.text)
            await state.set_data({"edit_about": key})
            await cq.answer()
            return await cq.message.answer("Пришли описание до 400 символов или «-», чтобы убрать. Отмена /cancel")
        if action == "preview":
            view = (views.card(await with_owner(ch), moderation=True) if ch["status"] == "pending"
                    else await personal_card(ch, cq.from_user.id))
        elif action in ("topics", "ages"):
            is_topic = action == "topics"
            options = {**topics, 0: "Авто по тексту"} if is_topic else ui.AGES
            prefix = "settopic" if is_topic else "setage"
            view = ("<h3>Выбери категорию</h3>" if is_topic else "<h3>Выбери возраст</h3>",
                    kb(*ui.pairs([btn(label, f"{prefix}:{key}:{val}") for val, label in options.items()]),
                       [btn("Назад", f"editinfo:{key}")]))
        else:
            if action == "settopic":
                val = int(args[1])
                if val and val not in topics:
                    return await cq.answer("Категория недоступна")
                await db.run("""UPDATE chats SET topic=COALESCE(NULLIF(?,0),topic_of(title,about,tags)),
                             topic_manual=? WHERE id=? AND (?=0 OR EXISTS(SELECT 1 FROM topics WHERE id=?))""",
                             val, int(bool(val)), key, val, val)
            elif action == "setage":
                val = int(args[1])
                if val not in ui.AGES:
                    return await cq.answer("Возраст недоступен")
                await db.update_chat(key, age=ui.AGES[val] if val else None, age_manual=1)
            view = await ui.editor(await db.chat(key))
    await show(cq, view)
    await cq.answer()


# ============================ поиск / ссылки в свободном тексте ============================
async def do_search(m: Message, state: FSMContext, query: str):
    await state.set_state(None)
    await state.update_data(q=query)
    await rich.send(m.chat.id, *await ui.listing(m.from_user.id, "s", text=query))


@r.message(Srch.waiting, F.text)
async def search_state(m: Message, state: FSMContext):
    await do_search(m, state, m.text.strip()[:64])


@r.message((F.text & ~F.text.startswith("/")) | (F.photo & F.caption))
async def free_text(m: Message, state: FSMContext):
    text, ents = message_text(m)
    found = extract(text, ents)
    if found:  # прислали ссылку или пост — сразу предлагаем добавить
        if is_admin(m.from_user.id) and m.photo:
            return await import_message(m, m.from_user.id, "admin")
        await state.set_state(Add.link)
        return await process_add(m, state, found[0], post=parse_post(text, ents), cover_id=photo_of(m))
    if not m.text:
        return
    await do_search(m, state, m.text.strip()[:64])


# ============================ callbacks ============================
@r.callback_query(F.data == "noop")
async def cb_noop(cq: CallbackQuery):
    await cq.answer()


@r.callback_query(F.data == "home")
async def cb_home(cq: CallbackQuery, state: FSMContext):
    await drop_draft(state)
    await state.clear()
    await show(cq, await home_view(cq.from_user.id))
    await cq.answer()


@r.callback_query(F.data.regexp(r"^(all|top|s|fav|hist|rec|hide):[0-9]+$"))
async def cb_listing(cq: CallbackQuery, state: FSMContext):
    mode, page = cq.data.split(":")
    query = (await state.get_data()).get("q", "") if mode == "s" else ""
    await show(cq, await ui.listing(cq.from_user.id, mode, int(page), query))
    await cq.answer()


@r.callback_query(F.data.in_({"filters", "resetfilters"}) | F.data.startswith("pick:"))
async def cb_filters(cq: CallbackQuery):
    uid = cq.from_user.id
    if cq.data == "resetfilters":
        await db.run("DELETE FROM filters WHERE uid=?", uid)
    elif cq.data.startswith("pick:"):
        _, field, val = cq.data.split(":")
        options = await d.topics() if field == "topic" else ui.AGES
        if field not in ("age", "topic") or int(val) not in options:
            return await cq.answer("Обнови список фильтров")
        await d.toggle_filter(uid, field, int(val))
    await show(cq, await ui.filters(uid))
    await cq.answer()


@r.callback_query(F.data.in_({"clearhist", "clearhistok"}))
async def cb_clear(cq: CallbackQuery):
    if cq.data == "clearhistok":
        await db.run("DELETE FROM marks WHERE uid=? AND kind='hist'", cq.from_user.id)
        await show(cq, await ui.listing(cq.from_user.id, "hist"))
    else:
        await show(cq, ("<p>Очистить историю просмотров? Избранное сохранится.</p>",
                        views.kb([views.btn("Очистить", "clearhistok", style="danger"),
                                  views.btn("Отмена", "hist:0")])))
    await cq.answer()


async def personal_card(ch, uid, random=False):
    await d.decorate(ch, uid)
    ch["can_manage"] = ch.get("added_by") == uid
    if is_admin(uid):
        await with_owner(ch)
    return views.card(ch, admin=is_admin(uid), random=random, my_vote=await db.my_vote(uid, ch["id"]))


@r.callback_query(F.data.in_({"rnd", "rndagain"}))
async def cb_random(cq: CallbackQuery):
    uid = cq.from_user.id
    if cq.data == "rndagain":
        await db.run("DELETE FROM marks WHERE uid=? AND kind='seen'", uid)
    ch = await d.draw(uid)
    if not ch:
        _, total, _ = await d.browse(uid, "all", size=1)
        msg = "Все подходящие чаты уже показаны." if total else "Подходящих чатов нет. Измени фильтры или верни скрытые чаты."
        await cq.answer()
        return await rich.send(cq.message.chat.id, f"<p>{msg}</p>", views.kb(
            [views.btn("🎲 Начать заново", "rndagain")] if total else [],
            [views.btn("🎛 Фильтры", "filters"), views.btn("Меню", "home")]))
    await rich.send(cq.message.chat.id, *await personal_card(ch, uid, random=True))
    await db.log_view(ch["id"], uid)
    await cq.answer("🎲")


@r.callback_query(F.data.startswith("card:"))
async def cb_card(cq: CallbackQuery):
    ch = await db.chat(int(cq.data.split(":")[1]))
    if not ch or ch["status"] != "approved":
        return await cq.answer("Карточка недоступна", show_alert=True)
    await rich.send(cq.message.chat.id, *await personal_card(ch, cq.from_user.id))
    await db.log_view(ch["id"], cq.from_user.id)
    await cq.answer()


@r.callback_query(F.data.regexp(r"^mark:(fav|hide):[0-9]+$"))
async def cb_mark(cq: CallbackQuery):
    _, kind, cid = cq.data.split(":")
    ch = await db.chat(int(cid))
    if not ch or ch["status"] != "approved":
        return await cq.answer("Карточка недоступна")
    active = await d.toggle(cq.from_user.id, kind, ch["id"])
    if kind == "fav":
        msg = "Добавлено в избранное" if active else "Убрано из избранного"
    else:
        msg = "Скрыто. Вернуть можно через «Фильтры»." if active else "Чат снова виден"
    await cq.answer(msg)
    await refresh_buttons(cq, ch)


async def refresh_buttons(cq, ch):
    mk = cq.message.reply_markup
    rnd = bool(mk) and any(x.callback_data == "rnd" for row in mk.inline_keyboard for x in row)
    _, kb = await personal_card(ch, cq.from_user.id, random=rnd)
    try:
        await rich.call("editMessageReplyMarkup", chat_id=cq.message.chat.id,
                        message_id=cq.message.message_id, reply_markup=kb)
    except Exception as e:
        if "not modified" not in str(e).lower():
            logging.warning("card edit: %s", e)


@r.callback_query(F.data.startswith("broken:"))
async def report_link(cq: CallbackQuery):
    cid = int(cq.data.split(":")[1])
    _, added = await db.run("""INSERT OR IGNORE INTO reports SELECT id,? FROM chats
                            WHERE id=? AND status='approved'""", cq.from_user.id, cid)
    await cq.answer("Жалоба передана администратору" if added else "Уже отправлено или чат недоступен")


@r.callback_query(F.data.startswith("links:"))
async def links_panel(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        return await cq.answer("Только для админов")
    page = int(cq.data.split(":")[1])
    rows = await db.q("""SELECT c.*, COUNT(r.user_id) n FROM chats c JOIN reports r ON r.chat_id=c.id
                       WHERE c.status='approved' GROUP BY c.id ORDER BY c.id LIMIT 9 OFFSET ?""", page * 8)
    body = "<h3>🔗 Жалобы на ссылки</h3><p>/fixlink 15 новая_ссылка · /clearreports 15 · /del 15</p>"
    if not rows:
        body += "<p>На этой странице жалоб нет.</p>"
    for ch in rows[:8]:
        body += (f"<p>#{ch['id']} · {esc((ch['title'] or '')[:50])} · жалоб {ch['n']}"
                 f"<br>{esc(views.link(ch))}</p>")
    nav = []
    if page:
        nav.append(views.btn("←", f"links:{page-1}"))
    if len(rows) > 8:
        nav.append(views.btn("→", f"links:{page+1}"))
    nav.append(views.btn("Админка", "adm"))
    body += await linkcheck.summary()
    await show(cq, (body, views.kb([views.btn("📡 Проверка ссылок", "feed:show")], nav)))
    await cq.answer()


@pay.message(Command("clearreports", "fixlink"), F.chat.type == "private")
async def fix_link(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    args = (command.args or "").split()
    if not args or not args[0].isascii() or not args[0].isdigit() or len(args[0]) > 18:
        return await m.answer("/fixlink 15 новая_ссылка или /clearreports 15")
    cid = int(args[0])
    ch = await db.chat(cid)
    if ch and ch["status"] == "relink" and command.command == "fixlink":
        try:
            await linkcheck.submit(cid, m.from_user.id, args[1] if len(args) == 2 else "")
        except ValueError as exc:
            return await m.answer(esc(exc))
        userbot.reader.wake.set()
        return await m.answer("Передал ссылку на проверку.")
    if not ch or ch["status"] != "approved":
        return await m.answer("Чат недоступен.")
    if command.command == "fixlink":
        found = extract(args[1]) if len(args) == 2 else []
        if len(found) != 1 or bool(ch["username"]) != (found[0].kind == "public"):
            return await m.answer("Нужна одна ссылка прежнего типа.")
        if found[0].kind == "invite":
            data = {"invite": found[0].key, "tg_id": ch["tg_id"]}
        else:
            data = await resolve(bot, found[0])
            if not data or (ch["tg_id"] and data.get("tg_id") != ch["tg_id"]):
                return await m.answer("Невозможно подтвердить тот же Telegram ID.")
        other = await db.find_existing(username=data.get("username"), invite=data.get("invite"))
        if other and other["id"] != cid:
            return await m.answer("Ссылка уже занята.")
        _, changed = await db.run("""UPDATE chats SET username=?,invite=?,tg_id=?
            WHERE id=? AND status='approved' AND username IS ? AND invite IS ?""",
            data.get("username"), data.get("invite"), data.get("tg_id"), cid, ch["username"], ch["invite"])
        if not changed:
            return await m.answer("Карточка изменилась. Повтори команду.")
    await db.run("DELETE FROM reports WHERE chat_id=?", cid)
    await m.answer("Ссылка обновлена, жалобы закрыты." if command.command == "fixlink" else "Жалобы закрыты.")


# ---------- лайки ----------
@r.callback_query(F.data.startswith("vote:"))
async def cb_vote(cq: CallbackQuery):
    _, v, cid = cq.data.split(":")
    ch = await db.chat(int(cid))
    if not ch or ch["status"] != "approved":
        return await cq.answer("Чат удалён", show_alert=True)
    new = await db.vote(cq.from_user.id, ch["id"], int(v))
    ch = await db.chat(ch["id"])
    await refresh_buttons(cq, ch)
    await cq.answer({1: "👍 Нравится", -1: "👎 Не нравится", 0: "Голос снят"}[new])


# ---------- бесплатное закрепление администратором ----------
ADMIN_PIN_DAYS = (1, 7, 30)


@r.callback_query(F.data.regexp(r"^apin:[1-9][0-9]{0,17}(?::back|:[0-9]{1,2}:[0-9]{1,12})?\Z"))
async def cb_admin_pin(cq: CallbackQuery):
    uid = cq.from_user.id
    if not is_admin(uid) or not cq.message or cq.message.chat.type != "private":
        return await cq.answer("Только для админов в личном чате с ботом", show_alert=True)
    _, cid, *args = cq.data.split(":")
    ch = await db.chat(int(cid))
    if not ch or ch["status"] != "approved":
        return await cq.answer("Карточка недоступна", show_alert=True)
    if not args:
        await cq.answer()
        return await show(cq, views.admin_pin_menu(ch, ADMIN_PIN_DAYS))
    if args[0] == "back":
        await cq.answer()
    else:
        days, expected = map(int, args)
        if days not in ADMIN_PIN_DAYS:
            return await cq.answer("Недоступный срок", show_alert=True)
        until = await db.admin_pin(ch["id"], days, expected)
        if not until:
            return await cq.answer("Закрепление изменилось или чат недоступен. Открой карточку заново.",
                                   show_alert=True)
        ch["pinned_until"] = until
        await cq.answer(f"✅ Бесплатно закреплено до {views.pin_deadline(ch)}", show_alert=True)
    await show(cq, await personal_card(ch, uid))


# ---------- закрепление за звёзды ----------
@r.callback_query(F.data.startswith("pinm:"))
async def cb_pin_menu(cq: CallbackQuery):
    ch = await db.chat(int(cq.data.split(":")[1]))
    if not ch or ch["status"] != "approved":
        return await cq.answer("Чат удалён", show_alert=True)
    if not PIN_PLANS:
        return await cq.answer("Закрепление сейчас недоступно", show_alert=True)
    await rich.send(cq.message.chat.id, *views.pin_menu(ch, PIN_PLANS))
    await cq.answer()


@r.callback_query(F.data.startswith("pinb:"))
async def cb_pin_buy(cq: CallbackQuery):
    _, cid, days = cq.data.split(":")
    plan = dict(PIN_PLANS).get(int(days))
    ch = await db.chat(int(cid))
    if not ch or ch["status"] != "approved" or not plan or int(days) <= 0:
        return await cq.answer("Тариф недоступен", show_alert=True)
    title = (ch["title"] or "чат")[:20]
    await bot.send_invoice(
        cq.message.chat.id,
        title=f"Закрепление в топе: {views.days_word(days)}",
        description=f"«{title}» будет в блоке закреплённых с отметкой 📌 на {views.days_word(days)}.",
        payload=f"pin:{ch['id']}:{days}",
        currency="XTR",
        prices=[LabeledPrice(label=f"📌 {views.days_word(days)}", amount=plan)],
    )
    await cq.answer()


@pay.pre_checkout_query()
async def pre_checkout(pq: PreCheckoutQuery):
    ok = False
    try:
        if pq.currency != "XTR" or pq.total_amount <= 0:
            raise ValueError("Invalid payment")
        kind, a, b = pq.invoice_payload.split(":")
        if kind == "pin":
            ch = await db.chat(int(a))
            ok = int(b) > 0 and ch and ch["status"] == "approved" and dict(PIN_PLANS).get(int(b)) == pq.total_amount
        elif kind == "svc":
            ok = shop.get(a) and int(b) in shop.get(a).get("qty", [1]) and shop.total(a, int(b)) == pq.total_amount
    except Exception:
        pass
    await pq.answer(ok=bool(ok), error_message=None if ok else "Услуга или тариф изменились. Звёзды не списаны.")


@pay.message(F.refunded_payment)
async def refund_event(m: Message):
    charge = m.refunded_payment.telegram_payment_charge_id
    row = await db.one("SELECT id FROM payments WHERE charge_id=? ORDER BY id LIMIT 1", charge)
    if row:
        await db.mark_refunded(row["id"])
    else:
        logging.warning("Refund without a local receipt, message %s", m.message_id)


@pay.message(F.successful_payment)
async def paid(m: Message, state: FSMContext):
    sp = m.successful_payment
    if sp.invoice_payload.startswith("svc:"):
        return await paid_service(m, state)
    _, cid, days = sp.invoice_payload.split(":")
    until = await db.pin(int(cid), m.from_user.id, int(days), sp.total_amount, sp.telegram_payment_charge_id)
    if until is None:
        return
    ch = await db.chat(int(cid))
    if not until or not ch:
        receipt = await db.one("SELECT id FROM payments WHERE charge_id=?", sp.telegram_payment_charge_id)
        pid = receipt["id"]
        await notify_admins(f"<p>⚠️ Платёж #{pid}, чат #{int(cid)} недоступен. Проверьте /refund {pid}</p>")
        return await m.answer(f"Платёж #{pid} получен, чат недоступен. Обратитесь в /paysupport.")
    date = time.strftime("%d.%m.%Y %H:%M", time.localtime(until))
    await rich.send(m.chat.id, f"<h3>📌 Готово! «{esc(ch['title'])}» в топе до {date}</h3>"
                               "<p>Спасибо за поддержку каталога ⭐</p>",
                    views.kb([views.btn("🔥 Открыть топ", "top:0", style="primary")]))
    for a in ADMINS:
        try:
            await rich.send(a, f"<p>⭐ Оплата {sp.total_amount} звёзд: закрепление «{esc(ch['title'])}» на "
                               f"{views.days_word(days)} от <a href=\"tg://user?id={m.from_user.id}\">"
                               f"{esc(m.from_user.full_name)}</a>.</p>")
        except Exception:
            pass


async def notify_admins(body, kb=None, copy_from: Message | None = None):
    for a in ADMINS:
        try:
            await rich.send(a, body, kb)
            if copy_from:
                await copy_from.copy_to(a)
        except Exception:
            logging.exception("notify admin %s", a)


async def paid_service(m: Message, state: FSMContext):
    sp = m.successful_payment
    _, key, qty = sp.invoice_payload.split(":")
    qty = int(qty)
    s = shop.get(key) or {}
    oid = await db.add_order(m.from_user.id, key, qty, sp.total_amount, sp.telegram_payment_charge_id)
    if oid is None:
        return
    name = esc(shop.title(key, qty))
    if s.get("brief"):
        await state.set_state(Order.brief)
        await state.update_data(order_id=oid)
        await rich.send(m.chat.id, f"<h3>✅ Оплачено! Заказ #{oid}: {name}</h3>"
                                   f"<p>Остался один шаг. {esc(s['brief'])}</p>"
                                   "<p>👇 Напишите ответ одним сообщением, я сразу передам его администратору.</p>")
    else:
        await rich.send(m.chat.id, f"<h3>✅ Оплачено! Заказ #{oid}: {name}</h3>"
                                   "<p>🍬 Ожидайте поступления ирисок. Администратор отправит их в ближайшее время.</p>",
                        views.kb([views.btn("🛍 Магазин услуг", "shop"), views.btn("⬅️ Меню", "home")]))
    await notify_admins(f"<p>🛍 <b>Новый заказ #{oid}</b>: {name} · {sp.total_amount} ⭐ от "
                        f"<a href=\"tg://user?id={m.from_user.id}\">{esc(m.from_user.full_name)}</a>"
                        f"{' (@' + esc(m.from_user.username) + ')' if m.from_user.username else ''} · ID "
                        f"<code>{m.from_user.id}</code></p>"
                        f"<p>{'Ждём анкету от покупателя.' if s.get('brief') else 'Отправьте ириски покупателю.'}</p>",
                        views.kb([views.btn("✅ Выполнено", f"ordok:{oid}", style="success")]))


@pay.message(Command("orders"), F.chat.type == "private")
async def my_orders(m: Message, state: FSMContext, command: CommandObject):
    arg = (command.args or "").strip()
    if not arg:
        rows = await db.q("""SELECT * FROM payments WHERE user_id=? AND refunded=0
                          AND status IN ('new','brief','review') ORDER BY id DESC LIMIT 20""", m.from_user.id)
        lines = []
        for p in rows:
            name = esc(shop.title(p["service"], p["qty"])) if p["service"] else "Закрепление"
            label = "на проверке" if p["status"] == "review" else "в работе"
            if p["status"] == "new" and (shop.get(p["service"]) or {}).get("brief"):
                label = f"заполнить анкету → /orders {p['id']}"
            lines.append(f"#{p['id']} · {name} · {label}")
        return await m.answer("\n".join(lines) or "Открытых заказов нет.")
    p = await db.payment(int(arg)) if arg.isascii() and arg.isdigit() and len(arg) < 19 else None
    if not p or p["user_id"] != m.from_user.id or p["refunded"] or p["status"] != "new":
        return await m.answer("Анкета недоступна.")
    brief = (shop.get(p["service"]) or {}).get("brief")
    if not brief:
        return await m.answer("Анкета не требуется.")
    await state.set_state(Order.brief)
    await state.update_data(order_id=p["id"])
    await m.answer(f"Заказ #{p['id']}. {esc(brief)} Ответьте одним сообщением.")


@pay.message(Command("paysupport"), F.chat.type == "private")
async def cmd_paysupport(m: Message, command: CommandObject):
    if not command.args:
        return await m.answer("Отправьте одним сообщением /paysupport номер заказа и описание проблемы. "
                              "Вернуться к анкете можно через /orders.")
    delivered = False
    for admin in ADMINS:
        try:
            await bot.send_message(admin, f"⭐ Поддержка · ID {m.from_user.id}\n{esc(command.args[:3500])}")
            delivered = True
        except Exception:
            logging.exception("Support delivery failed")
    await m.answer("Обращение передано администратору." if delivered else "Не удалось передать обращение. Повторите позже.")


@r.message(Command("refund"))
async def cmd_refund(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    if not (command.args or "").strip().lstrip("#").isdigit():
        return await m.answer("Использование: /refund номер_оплаты (номер есть в 📊 Статистике)")
    p = await db.payment(int(command.args.strip().lstrip("#")))
    if not p or p["refunded"]:
        return await m.answer("Оплата не найдена или уже возвращена.")
    try:
        await bot.refund_star_payment(user_id=p["user_id"], telegram_payment_charge_id=p["charge_id"])
    except Exception as e:
        return await m.answer(f"Не получилось: {esc(str(e))}")
    await db.mark_refunded(p["id"])
    if p.get("service"):
        await m.answer(f"↩️ Возвращено {p['stars']} ⭐ за заказ #{p['id']} ({shop.title(p['service'], p.get('qty') or 1)}).")
    else:
        await m.answer(f"↩️ Возвращено {p['stars']} ⭐, остаток закрепления пересчитан.")


@r.message(Command("done"))
async def cmd_done(m: Message, command: CommandObject):
    if not is_admin(m.from_user.id):
        return
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        return await m.answer("Использование: /done номер_заказа")
    await m.answer(await finish_order(int(arg)))


async def finish_order(oid: int) -> str:
    p = await db.payment(oid)
    if not p or not p.get("service"):
        return "Заказ не найден."
    if p["refunded"]:
        return f"Заказ #{oid} уже возвращён."
    if p.get("status") == "done":
        return f"Заказ #{oid} уже отмечен выполненным."
    _, changed = await db.run("UPDATE payments SET status='done' WHERE id=? AND refunded=0 AND status!='done'", oid)
    if not changed:
        return "Заказ уже обработан."
    msg = "🍬 Ириски отправлены!" if p["service"] == "iriski" else "Ваш заказ готов!"
    try:
        await rich.send(p["user_id"], f"<h3>🎉 Заказ #{oid} выполнен</h3><p>{esc(shop.title(p['service'], p['qty'] or 1))}. "
                                      f"{msg} Спасибо, что выбрали нас ⭐</p>",
                        views.kb([views.btn("🛍 Магазин услуг", "shop")]))
    except Exception:
        return f"✅ Заказ #{oid} закрыт, но покупатель не получил уведомление (бот заблокирован?)."
    return f"✅ Заказ #{oid} закрыт, покупатель уведомлён."


# ---------- магазин услуг ----------
@r.callback_query(F.data == "shop")
async def cb_shop(cq: CallbackQuery):
    await show(cq, views.shop_menu())
    await cq.answer()


@r.callback_query(F.data == "pinhelp")
async def cb_pinhelp(cq: CallbackQuery):
    await cq.answer("Открой карточку своего чата в «Все чаты» и нажми «🚀 Поднять в топ».", show_alert=True)


@r.callback_query(F.data.startswith("svc:"))
async def cb_service(cq: CallbackQuery):
    key = cq.data.split(":")[1]
    if not shop.get(key):
        return await cq.answer("Услуга недоступна", show_alert=True)
    await show(cq, views.service_card(key))
    await cq.answer()


@r.callback_query(F.data.startswith("svcb:"))
async def cb_service_buy(cq: CallbackQuery):
    _, key, qty = cq.data.split(":")
    s, qty = shop.get(key), int(qty)
    if not s or qty not in s.get("qty", [1]):
        return await cq.answer("Услуга недоступна", show_alert=True)
    await bot.send_invoice(
        cq.message.chat.id,
        title=shop.title(key, qty)[:32],
        description=s["about"][:255],
        payload=f"svc:{key}:{qty}",
        currency="XTR",
        prices=[LabeledPrice(label=shop.title(key, qty)[:32], amount=shop.total(key, qty))],
    )
    await cq.answer()


@r.callback_query(F.data.startswith("ordok:"))
async def cb_order_done(cq: CallbackQuery):
    if not is_admin(cq.from_user.id):
        return await cq.answer("Только для админов", show_alert=True)
    await cq.answer(await finish_order(int(cq.data.split(":")[1])), show_alert=True)


@pay.message(Order.brief, F.chat.type == "private", lambda m: not (m.text or "").startswith("/"))
async def order_brief(m: Message, state: FSMContext):
    oid = (await state.get_data()).get("order_id")
    await state.clear()
    text = m.text or m.caption or "(вложение)"
    _, changed = await db.run("""UPDATE payments SET brief=?,status='brief'
                              WHERE id=? AND user_id=? AND refunded=0 AND status='new'""",
                              text[:1000], oid, m.from_user.id)
    if not changed:
        return await m.answer("Анкета закрыта. Проверьте /orders.")
    await m.answer("🙏 Спасибо! Передал администратору, он свяжется с вами в ближайшее время. "
                   "Дополнения можно присылать через /paysupport.")
    await notify_admins(f"<p>📝 <b>Анкета к заказу #{oid}</b> от "
                        f"<a href=\"tg://user?id={m.from_user.id}\">{esc(m.from_user.full_name)}</a>:</p>",
                        views.kb([views.btn("✅ Выполнено", f"ordok:{oid}", style="success")]), copy_from=m)


@r.callback_query(F.data == "add")
async def cb_add(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    await start_add(cq.message.chat.id, state)


@r.callback_query(F.data == "search")
async def cb_search(cq: CallbackQuery, state: FSMContext):
    await state.set_state(Srch.waiting)
    await cq.answer()
    await cq.message.answer("🔍 Напиши, что ищешь: тему, город, язык…")


# ---------- админские callbacks ----------
async def next_pending(cq: CallbackQuery, prefix: str = ""):
    rows, total = await db.list_chats(status="pending", limit=1, order="id ASC")
    if not rows:
        return await show(cq, (prefix + "<p>🎉 Очередь модерации пуста.</p>",
                               views.kb([views.btn("🛡 Админка", "adm")])))
    body, kb = views.card(await with_owner(await db.chat(rows[0]["id"])), moderation=True)
    await show(cq, (prefix + f"<p>📝 В очереди: {total}</p>" + body, kb))


@r.callback_query(F.data.in_({"adm", "pend", "imp", "stats", "orders"}) | F.data.regexp(r"^(mod|del|delok|ren|pic|own|bc|bcok):"))
async def cb_admin(cq: CallbackQuery, state: FSMContext):
    if not is_admin(cq.from_user.id):
        return await cq.answer("Только для админов", show_alert=True)
    d = cq.data
    if d == "adm":
        if await state.get_state() == FeedInput.source.state:
            await state.clear()
        await show(cq, views.admin_panel(await db.stats()))
    elif d == "stats":
        await show(cq, views.stats_view(await db.full_stats()))
    elif d == "orders":
        await show(cq, views.orders_view(await db.open_orders()))
    elif d.startswith("own:"):
        page = int(d.split(":")[1])
        rows, total, people = await db.owners(page * PAGE_SIZE, PAGE_SIZE)
        await show(cq, views.owners_view(rows, total, people, page, PAGE_SIZE))
    elif d.startswith("bc:"):
        cid = d.split(":")[1]
        n = len(await db.audience())
        await rich.send(cq.message.chat.id, f"<h3>📣 Разослать этот чат всем?</h3><p>Получат примерно {n} "
                                            "пользователей (кроме отписавшихся).</p>",
                        views.kb([views.btn("📣 Да, разослать", f"bcok:{cid}", style="success"),
                                  views.btn("Отмена", f"card:{cid}")]))
    elif d.startswith("bcok:"):
        ch = await db.chat(int(d.split(":")[1]))
        if not ch or ch["status"] != "approved":
            return await cq.answer("Чат не найден", show_alert=True)
        start_broadcast(ch, cq.from_user.id)
        await show(cq, ("<p>📣 Рассылка запущена. Пришлю отчёт, когда закончу.</p>",
                        views.kb([views.btn("🛡 Админка", "adm")])))
    elif d == "pend":
        await next_pending(cq)
    elif d == "imp":
        await state.set_state(Imp.waiting)
        await cq.message.answer("📥 Режим импорта: пересылай посты, вставляй текст или пришли .txt. Выход — /cancel")
    elif d.startswith("mod:"):
        _, action, cid = d.split(":")
        ch = await db.chat(int(cid))
        if not ch or ch["status"] != "pending":
            await cq.answer("Уже обработано")
            return await next_pending(cq)
        ok = action in ("ok", "okb")
        _, changed = await db.run("UPDATE chats SET status=? WHERE id=? AND status='pending'",
                                  "approved" if ok else "rejected", ch["id"])
        if not changed:
            return await cq.answer("Уже обработано")
        try:
            if ok:
                await rich.send(ch["added_by"], "<h3>🎉 Ваш чат добавлен в каталог!</h3>")
                await rich.send(ch["added_by"], *await personal_card(await db.chat(ch["id"]), ch["added_by"]))
            else:
                await rich.send(ch["added_by"], f"<p>😔 Заявка «{esc(ch['title'])}» отклонена модератором.</p>")
        except Exception:
            pass
        if action == "okb":
            start_broadcast(await db.chat(ch["id"]), cq.from_user.id)
        await next_pending(cq, f"<p>{'✅ Одобрено' if ok else '❌ Отклонено'}: {esc(ch['title'])}"
                               f"{' · 📣 рассылка запущена' if action == 'okb' else ''}</p>")
    elif d.startswith("delok:"):
        ch = await db.chat(int(d.split(":")[1]))
        if ch:
            await db.delete_chat(ch["id"])
        await show(cq, (f"<p>🗑 Удалено: {esc(ch['title'] if ch else '')}</p>",
                        views.kb([views.btn("💬 Все чаты", "all:0")])))
    elif d.startswith("del:"):
        cid = d.split(":")[1]
        await rich.edit(cq.message.chat.id, cq.message.message_id, "<h3>Удалить чат из каталога?</h3>",
                        views.kb([views.btn("🗑 Да, удалить", f"delok:{cid}", style="danger"),
                                  views.btn("Отмена", f"card:{cid}")]))
    elif d.startswith("pic:"):
        await state.set_state(Pic.waiting)
        await state.update_data(pic_chat=int(d.split(":")[1]))
        await cq.message.answer("🖼 Пришли новое фото для карточки. Отправь «-», чтобы вернуть аватарку чата.")
    elif d.startswith("ren:"):
        await state.set_state(Ren.waiting)
        await state.update_data(ren_chat=int(d.split(":")[1]))
        await cq.message.answer("✏️ Пришли новое название чата.")
    await cq.answer()


# ============================ рассылка нового чата ============================
_broadcasts: set = set()


def start_broadcast(ch, admin_id):
    t = asyncio.create_task(broadcast_chat(ch, admin_id))
    _broadcasts.add(t)
    t.add_done_callback(_broadcasts.discard)


async def broadcast_chat(ch, admin_id):
    await db.update_chat(ch["id"], broadcast_at=int(time.time()))
    body, kb = views.new_chat_post(ch)
    hidden = await db.q("SELECT uid FROM marks WHERE kind='hide' AND cid=?", ch["id"])
    users = await db.audience(exclude={ch.get("added_by")} | {r["uid"] for r in hidden})
    sent = failed = 0
    for uid in users:
        for attempt in range(3):
            try:
                await rich.send(uid, body, kb)
                sent += 1
                break
            except Exception as e:
                err = str(e).lower()
                if "too many requests" in err or "retry after" in err:
                    await asyncio.sleep(5 * (attempt + 1))
                    continue
                failed += 1
                if any(x in err for x in ("blocked", "deactivated", "forbidden", "chat not found", "kicked")):
                    await db.set_user(uid, blocked=1)
                break
        await asyncio.sleep(0.07)  # ~14 сообщений в секунду, ниже лимита Telegram
    try:
        await rich.send(admin_id, f"<p>📣 Рассылка «{esc(ch['title'])}» завершена: доставлено <b>{sent}</b>, "
                                  f"не доставлено {failed} (заблокировали бота и т.п.).</p>")
    except Exception:
        pass


@r.callback_query(F.data == "unsub")
async def cb_unsub(cq: CallbackQuery):
    await db.set_user(cq.from_user.id, notify=0)
    await cq.message.edit_reply_markup(reply_markup=views.kb(
        [views.btn("🔔 Снова присылать новые чаты", "sub")]))
    await cq.answer("Больше не буду присылать новые чаты", show_alert=True)


@r.callback_query(F.data == "sub")
async def cb_sub(cq: CallbackQuery):
    await db.set_user(cq.from_user.id, notify=1)
    await cq.message.edit_reply_markup(reply_markup=views.kb([views.btn("🔕 Не присылать новые чаты", "unsub")]))
    await cq.answer("Готово, буду присылать новые чаты 🔔", show_alert=True)


@r.message(Command("notify"))
async def cmd_notify(m: Message):
    u = await db.user(m.from_user.id)
    on = not (u and u.get("notify") == 0)
    await db.set_user(m.from_user.id, notify=0 if on else 1)
    await m.answer("🔕 Уведомления о новых чатах выключены. Включить: /notify" if on
                   else "🔔 Уведомления о новых чатах включены. Выключить: /notify")


# ============================ inline-поиск ============================
@dp.inline_query()
async def inline(iq: InlineQuery):
    q = iq.query.strip()
    rows, _, _ = await d.browse(iq.from_user.id, "s" if q else "all", size=20, text=q)
    results = []
    for ch in rows:
        url = views.link(ch)
        desc = " · ".join(x for x in [views.KIND.get(ch["kind"], ""), f"👥 {views.num(ch['members'])}" if ch["members"] else "",
                                       (ch["about"] or "")[:60]] if x)
        results.append(InlineQueryResultArticle(
            id=str(ch["id"]), title=ch["title"] or url, description=desc, url=url,
            input_message_content=InputTextMessageContent(
                message_text=f"<b>{esc(ch['title'])}</b>\n{esc((ch['about'] or '')[:300])}\n\n👉 {esc(url)}",
                parse_mode="HTML")))
    await iq.answer(results, cache_time=0, is_personal=True)


# ============================ run ============================
async def startup_request(name, call, *, optional=False, **kwargs):
    """Retry only idempotent setup requests, never handlers, payments or broadcasts."""
    delay = 2
    while True:
        try:
            return await call(**kwargs)
        except TelegramRetryAfter as exc:
            pause = max(1, exc.retry_after + 1)
            reason = "лимит Telegram"
        except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError) as exc:
            pause = delay
            delay = min(delay * 2, 60)
            reason = type(exc).__name__
        except TelegramAPIError as exc:
            if not optional:
                raise
            logging.warning("Не удалось настроить %s (%s). Каталог продолжает работу.", name, type(exc).__name__)
            return
        logging.warning("Telegram API: %s (%s). Повтор через %s с.", name, reason, pause)
        await asyncio.sleep(pause)


async def run_catalog():
    dp.include_router(pay)
    dp.include_router(r)
    dp.include_router(ch_router)
    # aiogram uses the cached bot.me() when starting its polling loop.
    await startup_request("getMe", bot.me)
    await startup_request("deleteWebhook", bot.delete_webhook, drop_pending_updates=False)
    logging.info("Telegram API подключён. Запускаю приём сообщений.")
    commands = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="mychats", description="Мои чаты и статистика"),
        BotCommand(command="battle", description="Ежедневная битва чатов"),
        BotCommand(command="help", description="Как пользоваться"),
        BotCommand(command="cancel", description="Отменить действие"),
        BotCommand(command="notify", description="Вкл/выкл уведомления о новых чатах"),
        BotCommand(command="orders", description="Мои заказы и анкеты"),
        BotCommand(command="paysupport", description="Помощь с оплатой"),
    ]
    if any(userbot.owner(uid) for uid in ADMINS) and (await db.one("SELECT enabled FROM feed_settings"))["enabled"]:
        await userbot.reader.switch(bot, True)
    # Cosmetic changes run independently of receiving updates.
    tasks = [
        asyncio.create_task(startup_request("setMyCommands", bot.set_my_commands,
                                            optional=True, commands=commands)),
        asyncio.create_task(startup_request("setChatMenuButton", bot.set_chat_menu_button,
                                            optional=True, menu_button=MenuButtonCommands())),
        asyncio.create_task(linkcheck.worker(bot)),
        asyncio.create_task(battle.worker(bot)),
    ]
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), close_bot_session=False)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await userbot.reader.close()


async def main():
    try:
        await db.init()
        await run_catalog()
    finally:
        await asyncio.gather(bot.session.close(), rich.http.aclose(), db.close())


if __name__ == "__main__":
    asyncio.run(main())
