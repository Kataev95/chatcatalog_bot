"""Simulate Telegram responses, restarts and the full recovery window using a temporary DB."""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace as NS

from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from telethon import types, errors, functions

os.environ["BOT_TOKEN"] = "123456:testing"
import bot
import db
import cabinet
import discovery
import linkcheck as lc


def resolved(number=91):
    chat = types.Channel(number, "Чат", None, None, megagroup=True)
    return types.contacts.ResolvedPeer(types.PeerChannel(number), [chat], [])


class Recovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj in (patch.object(db, "DB_PATH", tmp.name + "/catalog.db"),
                    patch.object(lc, "is_admin", side_effect=lambda uid: uid == 999)):
            obj.start()
            self.addCleanup(obj.stop)
        db._lock = asyncio.Lock()
        await db.init()
        self.bot = NS(send_message=AsyncMock())
        self.cid = await db.add_chat(username="oldchat", tg_id=-1000000000091, kind="supergroup",
                                     status="approved", title="Тест <3", added_by=71, source="user",
                                     likes=34, views=81, cover_id="photo", pinned_until=123456789)
        self.client = AsyncMock(side_effect=errors.UsernameNotOccupiedError(None))
        self.now = 1800000000

    async def asyncTearDown(self):
        await db._db.close()

    async def run_checks(self, client=None):
        with patch("linkcheck.time.time", return_value=self.now), patch("linkcheck.asyncio.sleep", new=AsyncMock()):
            await lc.check_batch(self.bot, client or self.client)

    async def maintenance(self):
        with patch("linkcheck.time.time", return_value=self.now):
            await lc.maintain(self.bot)

    async def job(self):
        return await db.one("SELECT * FROM link_state WHERE cid=?", self.cid)

    async def hide(self):
        await self.run_checks()
        self.assertEqual((await db.chat(self.cid))["status"], "approved")
        self.now += 301
        await self.run_checks()
        self.assertEqual((await db.chat(self.cid))["status"], "relink")
        self.assertEqual((await discovery.browse(44, "all"))[1], 0)

    async def propose(self, address="@newchat", uid=71):
        with patch("linkcheck.time.time", return_value=self.now):
            await lc.submit(self.cid, uid, address)

    async def test_old_card_restores_in_place(self):
        await db.run("INSERT INTO reports VALUES(?,11)", self.cid)
        await self.hide()
        await self.maintenance()
        await self.maintenance()
        self.bot.send_message.assert_awaited_once()
        alert = self.bot.send_message.await_args
        self.assertEqual(alert.args[0], 71)
        self.assertIn("24 часов", alert.args[1])
        self.assertIn("&lt;3", alert.args[1])
        self.assertEqual(alert.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"relink:{self.cid}")
        self.assertIn("Нужна ссылка", str(await cabinet.mine(71)))
        with patch("linkcheck.time.time", return_value=self.now):
            self.assertIn("relink:", str(await cabinet.dashboard(await db.chat(self.cid), 71)))
        await self.propose("https://t.me/NewChat")
        await self.run_checks(AsyncMock(return_value=resolved()))
        ch = await db.chat(self.cid)
        self.assertEqual((ch["username"], ch["status"], ch["invite"]), ("newchat", "approved", None))
        self.assertEqual((ch["views"], ch["likes"], ch["cover_id"], ch["added_by"], ch["pinned_until"]),
                         (81, 34, "photo", 71, 123456789))
        self.assertFalse(await db.q("SELECT * FROM reports"))
        self.assertEqual((await discovery.browse(44, "all"))[1], 1)
        self.assertIsNone((await self.job())["deadline"])

    async def test_24h_restart_and_full_cleanup(self):
        await db.run("INSERT INTO votes(chat_id,user_id,v) VALUES(?,8,1)", self.cid)
        await db.run("INSERT INTO card_views VALUES(?,8,7)", self.cid)
        await db.run("INSERT INTO reports VALUES(?,8)", self.cid)
        await db.run("INSERT INTO invite_requests VALUES(?,8,7)", self.cid)
        await db.run("INSERT INTO payments(chat_id,charge_id) VALUES(?,'saved')", self.cid)
        await discovery.toggle(8, "fav", self.cid)
        await cabinet.submit(self.cid, 71, "title", "Новое название")
        await self.hide()
        await self.maintenance()
        self.assertEqual((await self.job())["deadline"], self.now + 86400)
        await db._db.close()
        await db.init()
        self.now += 86399
        await self.maintenance()
        self.assertIsNotNone(await db.chat(self.cid))
        self.now += 1
        with self.assertRaises(ValueError):
            await self.propose()
        await self.maintenance()
        for table in ("chats", "votes", "reports", "owner_requests", "card_views", "invite_requests", "marks", "link_state"):
            self.assertFalse(await db.q("SELECT * FROM " + table), table)
        self.assertIsNotNone(await db.one("SELECT * FROM payments WHERE charge_id='saved'"))

    async def test_ownerless_private_invite(self):
        await db.update_chat(self.cid, username=None, invite="https://t.me/joinchat/TokenABC", tg_id=None,
                             kind="private_link", source="@channel", added_by=0)
        client = AsyncMock(side_effect=errors.InviteHashExpiredError(None))
        await self.run_checks(client)
        self.assertIsNotNone(await db.chat(self.cid))
        self.now += 300
        await self.run_checks(client)
        self.assertIsInstance(client.await_args.args[0], functions.messages.CheckChatInviteRequest)
        self.assertIsNone(await db.chat(self.cid))
        await self.maintenance()
        self.bot.send_message.assert_not_awaited()

    async def test_channel_private_and_network_are_not_evidence(self):
        await self.run_checks()
        for exc in (errors.ChannelPrivateError(None), TimeoutError(), OSError()):
            self.now += 901
            await self.run_checks(AsyncMock(side_effect=exc))
            self.assertEqual((await db.chat(self.cid))["status"], "approved")
        self.now += 901
        with self.assertRaises(errors.FloodWaitError):
            await self.run_checks(AsyncMock(side_effect=errors.FloodWaitError(None, capture=900)))
        await self.run_checks(AsyncMock(return_value=resolved()))
        self.assertEqual((await self.job())["suspect"], 0)

    async def test_reassigned_username_and_stale_scan(self):
        self.client = AsyncMock(return_value=resolved(92))
        await self.run_checks()
        ch = await db.chat(self.cid)
        await db.update_chat(self.cid, username="corrected")
        with patch("linkcheck.time.time", return_value=self.now+500):
            await lc.check_card(self.client, ch)
        self.assertIsNone(await self.job())
        await self.hide()

    async def test_cannot_hijack_or_duplicate(self):
        await self.hide()
        await self.maintenance()
        for address, uid in (("@newname", 72), ("@oldchat", 71), ("@one @two", 71),
                             ("https://example.com/t.me/test", 71), ("t.me/+79999999999", 71)):
            with self.assertRaises(ValueError):
                await self.propose(address, uid)
        await self.propose()
        with self.assertRaises(ValueError):
            await self.propose("@another")
        await self.run_checks(AsyncMock(return_value=resolved(92)))
        self.assertIsNone((await self.job())["proposed"])
        self.assertEqual((await db.chat(self.cid))["status"], "relink")
        await db.add_chat(username="newchat", title="Занято", status="archived")
        await self.propose()
        await self.run_checks(AsyncMock(return_value=resolved()))
        self.assertEqual((await db.chat(self.cid))["status"], "relink")

    async def test_proposal_before_deadline_is_protected(self):
        await self.hide()
        await self.maintenance()
        self.now += 86399
        await self.propose()
        self.now += 2
        await self.maintenance()
        await self.run_checks(AsyncMock(side_effect=TimeoutError()))
        self.now += 901
        await self.maintenance()
        await self.run_checks(AsyncMock(return_value=resolved()))
        self.assertEqual((await db.chat(self.cid))["status"], "approved")

    async def test_bad_replacement_does_not_reset_deadline(self):
        await self.hide()
        await self.maintenance()
        self.now += 500
        await self.propose()
        await self.run_checks()
        self.now += 85900
        await self.maintenance()
        self.assertIsNone(await db.chat(self.cid))

    async def test_private_invite_without_visible_id(self):
        await db.update_chat(self.cid, username=None, invite="https://t.me/+OldToken", tg_id=None,
                             kind="private_link")
        self.client = AsyncMock(side_effect=errors.InviteHashInvalidError(None))
        await self.hide()
        await self.maintenance()
        await self.propose("t.me/joinchat/NewToken")
        await self.run_checks(AsyncMock(return_value=types.ChatInvite("Чат", None, 50, color=1, megagroup=True)))
        ch = await db.chat(self.cid)
        self.assertEqual((ch["invite"], ch["status"]), ("https://t.me/+NewToken", "approved"))

    async def test_notification_retries_and_block(self):
        await self.hide()
        method = SendMessage(chat_id=71, text="msg")
        self.bot.send_message.side_effect = [OSError(), TelegramRetryAfter(method, "slow", 120),
                                             TelegramForbiddenError(method, "blocked")]
        await self.maintenance()
        self.assertIsNone((await self.job())["deadline"])
        self.now += 301
        await self.maintenance()
        self.now += 100
        await self.maintenance()
        self.assertIsNone((await self.job())["deadline"])
        self.now += 22
        await self.maintenance()
        self.assertEqual((await self.job())["deadline"], self.now+86400)

    async def test_recovery_buttons_and_message(self):
        from aiogram.types import CallbackQuery, Message
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage
        await self.hide()
        await self.maintenance()
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=71, user_id=71))
        user = {"id": 71, "is_bot": False, "first_name": "Test"}
        message = {"message_id": 1, "date": 1700000000, "chat": {"id": 71, "type": "private"}, "from": user}
        event = CallbackQuery.model_validate({"id":"demo","from":user,"message":message,
            "chat_instance":"private","data":f"relink:{self.cid}"})
        with (patch.object(CallbackQuery, "answer", new_callable=AsyncMock),
              patch.object(Message, "answer", new_callable=AsyncMock),
              patch("linkcheck.time.time", return_value=self.now)):
            await bot.r.propagate_event("callback_query", event, state=state)
            self.assertEqual(await state.get_state(), bot.ReplaceLink.waiting.state)
            msg = Message.model_validate(dict(message, text="@UpdatedChat"))
            await bot.r.propagate_event("message", msg, state=state, bot=bot.bot, raw_state=await state.get_state())
            self.assertIsNone(await state.get_state())
            self.assertEqual((await self.job())["proposed"], "@updatedchat")
