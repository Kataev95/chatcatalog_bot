"""Owner cabinet regression tests, using a temporary SQLite database and mock Telegram."""
import asyncio
import os
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

os.environ["BOT_TOKEN"] = "123456:testing"
import bot
import cabinet as cab
import db
import discovery
import importer
import views


class OwnerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db._lock = asyncio.Lock()
        override = patch.object(db, "DB_PATH", tmp.name + "/test.db")
        override.start()
        self.addCleanup(override.stop)
        await db.init()
        self.addAsyncCleanup(db._db.close)
        self.cid = await db.add_chat(title="Группа <Моя>", invite="https://t.me/+Old12345678",
                                     status="approved", kind="private_link", added_by=7, source="user")
        self.admin, self.uid = 123, 42

    async def claim(self, uid=42):
        rid = await cab.submit(self.cid, uid, "claim")
        self.assertTrue(await cab.ready(rid, uid))
        return rid

    async def grant(self):
        rid = await self.claim()
        self.assertEqual(await cab.decide(rid, self.admin, True), "accepted")

    async def test_no_auto_access(self):
        self.assertIsNone(await cab.owned(self.cid, 7))
        self.assertIsNone(await cab.metrics(self.cid, 7, 7))
        with self.assertRaises(ValueError):
            await cab.submit(self.cid, 7, "title", "Mine")
        self.assertIn("Подтвердить права", str(await cab.mine(7)))
        self.assertNotIn("Группа", str(await cab.mine(88)))
        rid = await cab.submit(self.cid, self.uid, "claim")
        self.assertEqual(await cab.submit(self.cid, self.uid, "claim"), rid)
        self.assertFalse(await cab.ready(rid, 7))
        self.assertIsNone(await cab.decide(rid, self.admin, True))
        self.assertTrue(await cab.ready(rid, self.uid))
        with self.assertRaises(ValueError):
            await cab.decide(rid, self.uid, True)
        self.assertEqual(await cab.decide(rid, self.admin, False), "rejected")
        self.assertIsNone(await cab.owned(self.cid, self.uid))

    async def test_racing_claims_and_revocation(self):
        a, b = await self.claim(), await self.claim(8)
        results = await asyncio.gather(cab.decide(a, 1, True), cab.decide(b, 2, True))
        self.assertEqual(results.count("accepted"), 1)
        uid = (await db.chat(self.cid))["manager_id"]
        rid = await cab.submit(self.cid, uid, "about", "hello")
        self.assertFalse(await cab.revoke(self.cid, 999))
        self.assertTrue(await cab.revoke(self.cid, uid))
        self.assertIsNone(await cab.decide(rid, 1, True))
        self.assertIsNone(await cab.metrics(self.cid, uid, 7))
        self.assertIsNone((await db.chat(self.cid))["about"])

    async def test_expired_and_changed_link(self):
        rid = await self.claim()
        await db.run("UPDATE owner_requests SET created=0")
        self.assertEqual(await cab.decide(rid, 1, True), "conflict")
        rid = await self.claim()
        await db.update_chat(self.cid, invite="https://t.me/+changed123456")
        self.assertEqual(await cab.decide(rid, 1, True), "conflict")

    async def test_edits_and_reimport(self):
        await self.grant()
        for field, value in (("title","Hello"),("topic","4"),("about","Юмор"),("age","23+"),("cover_id","file")):
            old = (await db.chat(self.cid))[field]
            rid = await cab.submit(self.cid, self.uid, field, value)
            self.assertEqual((await db.chat(self.cid))[field], old)
            self.assertIn("Одобрить", str(await cab.review(rid)))
            results = await asyncio.gather(cab.decide(rid, 1, True), cab.decide(rid, 2, True))
            self.assertEqual(results.count("accepted"), 1)
            self.assertEqual(str((await db.chat(self.cid))[field]), value)
        await importer.enrich(await db.chat(self.cid), dict(title="x", about="x", age="18+", cover_id="x"))
        ch = await db.chat(self.cid)
        self.assertEqual((ch["title"],ch["about"],ch["age"],ch["cover_id"],ch["topic"]), ("Hello","Юмор","23+","file",4))

    async def test_old_edit(self):
        await self.grant()
        rid = await cab.submit(self.cid, self.uid, "title", "One")
        await db.update_chat(self.cid, title="Admin")
        self.assertEqual(await cab.decide(rid, 1, True), "conflict")
        self.assertEqual((await db.chat(self.cid))["title"], "Admin")

    async def test_invite_without_network(self):
        await self.grant()
        for value in ("@example", "https://bad.com/t.me/+ABCDE12345", "t.me/+ABCD12345 second"):
            with self.assertRaises(ValueError):
                await cab.submit(self.cid, self.uid, "invite", value)
        with patch.object(bot.bot, "get_chat", new_callable=AsyncMock) as api:
            rid = await cab.submit(self.cid, self.uid, "invite", "t.me/+Next12345678")
            await db.run("INSERT INTO reports VALUES(?,?)", self.cid, 1)
            self.assertEqual(await cab.decide(rid, 1, True), "accepted")
            api.assert_not_called()
        self.assertFalse(await db.q("SELECT * FROM reports"))
        self.assertEqual((await db.chat(self.cid))["invite"], "https://t.me/+Next12345678")
        rid = await cab.submit(self.cid, self.uid, "invite", "t.me/+Unique12345")
        await db.add_chat(invite="https://t.me/+Unique12345", status="approved")
        self.assertEqual(await cab.decide(rid, 1, True), "conflict")

    async def test_archive_and_pin(self):
        await self.grant()
        rid = await cab.submit(self.cid, self.uid, "archive")
        await db.pin(self.cid, 8, 1, 50, "charge")
        self.assertEqual(await cab.decide(rid, 1, True), "conflict")
        with self.assertRaises(ValueError):
            await cab.submit(self.cid, self.uid, "archive")
        await db.update_chat(self.cid, pinned_until=0)
        rid = await cab.submit(self.cid, self.uid, "archive")
        self.assertEqual(await cab.decide(rid, 1, True), "accepted")
        self.assertFalse((await discovery.browse(3, "all"))[1])
        self.assertIsNotNone(await db.one("SELECT * FROM payments WHERE charge_id='charge'"))

    async def test_metrics(self):
        await self.grant()
        for uid in (1, 1, 2):
            await db.log_view(self.cid, uid)
        await db.run("INSERT INTO card_views VALUES(?,?,?)", self.cid, 4, int(time.time())-90000)
        await db.run("INSERT INTO invite_requests VALUES(?,?,?)", self.cid, 4, int(time.time()))
        await discovery.toggle(1, "fav", self.cid)
        await db.add_chat(title="second", status="approved", likes=10)
        row = await cab.metrics(self.cid, self.uid, 1)
        self.assertEqual([row[k] for k in ("views","people","previous","requests","favorites","place","total")],
                         [3,2,1,1,1,2,2])
        self.assertEqual((await cab.metrics(self.cid, self.uid, 0))["people"], 3)
        self.assertIsNone(await cab.metrics(self.cid, 11, 0))
        body, _ = await cab.stats_view(await db.chat(self.cid), self.uid, 7)
        self.assertIn("&lt;Моя&gt;", body)

    async def test_owner_routes(self):
        from aiogram.types import CallbackQuery, Message
        from aiogram.dispatcher.event.bases import UNHANDLED
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1,chat_id=42,user_id=42))
        user = {"id":42, "is_bot":False, "first_name":"Owner"}
        message = {"message_id":2, "date":1700000000, "chat":{"id":42, "type":"private"}}
        async def tap(data):
            event = CallbackQuery.model_validate({"id":"demo","from":user,"message":message,"chat_instance":"mock","data":data})
            self.assertIsNot(await bot.r.propagate_event("callback_query", event, state=state), UNHANDLED, data)
        with patch.object(bot.rich, "edit", new_callable=AsyncMock), patch.object(bot.rich,"send",new_callable=AsyncMock), \
                patch.object(CallbackQuery,"answer",new_callable=AsyncMock), patch.object(Message,"answer",new_callable=AsyncMock):
            await tap("mine:0")
            await tap(f"claim:{self.cid}")
            rid = (await db.one("SELECT id FROM owner_requests"))["id"]
            await tap(f"oready:{rid}")
            await tap(f"oaccept:{rid}")
            self.assertIsNone(await cab.owned(self.cid, self.uid))
            await cab.decide(rid, self.admin, True)
            for action in ("desk:1","metrics:1:7","oedit:1","ofield:1:age","oset:1:age:23","ofield:1:title"):
                await tap(action)
            msg = Message.model_validate({**message, "from":user, "text":"Новый заголовок"})
            self.assertIsNot(await bot.r.propagate_event("message", msg, state=state, bot=bot.bot, raw_state=await state.get_state()), UNHANDLED)
            self.assertEqual((await db.one("SELECT COUNT(*) n FROM owner_requests WHERE status='pending'"))["n"], 2)
            await tap("ofield:1:cover_id")
            photo = Message.model_validate({**message, "from":user, "photo":[
                {"file_id":"photo123", "file_unique_id":"example", "width":100, "height":100}]})
            self.assertIsNot(await bot.r.propagate_event("message", photo, state=state, bot=bot.bot,
                                                       raw_state=await state.get_state()), UNHANDLED)
            self.assertIsNotNone(await db.one("SELECT * FROM owner_requests WHERE field='cover_id' AND value='photo123'"))
            await tap("invitecopy:1")
            self.assertEqual((await cab.metrics(self.cid, 42, 1))["requests"], 1)

    async def test_registry_and_restore(self):
        await self.grant()
        rid = await cab.submit(self.cid, self.uid, "archive")
        await cab.decide(rid, self.admin, True)
        self.assertIn("Вернуть", str(await cab.registry(0)))
        cq = NS(message=NS(chat=NS(type="private")), data=f"orestoreok:{self.cid}",
                from_user=NS(id=self.admin), answer=AsyncMock())
        with patch.object(bot, "is_admin", return_value=False):
            await bot.owner_review(cq)
        self.assertEqual((await db.chat(self.cid))["status"], "archived")
        with patch.object(bot, "is_admin", return_value=True), patch.object(bot, "show", new_callable=AsyncMock), \
                patch.object(bot, "owner_notice", new_callable=AsyncMock):
            await bot.owner_review(cq)
        self.assertEqual((await db.chat(self.cid))["status"], "approved")

    async def test_existing_database_and_restart(self):
        import aiosqlite
        with tempfile.TemporaryDirectory() as tmp, patch.object(db, "DB_PATH", tmp+"/upgrade.db"):
            saved = db._db
            try:
                async with aiosqlite.connect(db.DB_PATH) as conn:
                    await conn.executescript(db.SCHEMA)
                    await conn.execute("INSERT INTO chats(id,added_by,status,title) VALUES(1,42,'approved','Old')")
                    await conn.commit()
                await db.init()
                self.assertIsNone((await db.chat(1))["manager_id"])
                rid = await cab.submit(1, 42, "claim")
                await cab.ready(rid, 42)
                await db._db.close()
                await db.init()
                self.assertEqual(await cab.decide(rid, self.admin, True), "accepted")
                self.assertEqual((await db.chat(1))["title"], "Old")
            finally:
                if db._db is not saved:
                    await db._db.close()
                db._db = saved

    async def test_admin_stats_without_claim(self):
        with patch.object(cab, "is_admin", return_value=True):
            self.assertIsNotNone(await cab.metrics(self.cid, self.admin, 7))
        self.assertIsNone(await cab.owned(self.cid, self.admin))
