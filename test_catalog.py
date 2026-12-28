"""Offline regression tests. Never open the production database."""
import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

os.environ["BOT_TOKEN"] = "123456:testing"
import bot
import db


class Catalog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.patch = patch.object(db, "DB_PATH", tmp.name + "/test.db")
        self.patch.start()
        self.addCleanup(self.patch.stop)
        db._lock = asyncio.Lock()
        with sqlite3.connect(db.DB_PATH) as conn:
            conn.executescript(db.SCHEMA)
            conn.executemany("INSERT INTO payments(charge_id) VALUES(?)", [("old",), ("old",)])
        await db.init()
        self.cid = await db.add_chat(tg_id=-5, username="sample", title="Test", status="approved")

    async def asyncTearDown(self):
        await db._db.close()

    async def test_migration_and_restart(self):
        await db._db.close()
        await db.init()
        self.assertIsNone(await db.add_order(1, "avatar", 1, 30, "old"))
        self.assertEqual(len(await db.q("SELECT * FROM payments")), 2)

    async def test_parallel_payments(self):
        results = await asyncio.gather(*(db.pin(self.cid, 1, 1, 50, k) for k in ["a", "a", "b"]))
        self.assertEqual(results.count(None), 1)
        ends = sorted(x for x in results if x)
        self.assertEqual(ends[1] - ends[0], 86400)
        self.assertEqual((await db.chat(self.cid))["pinned_until"], ends[1])
        self.assertIsNone(await db.add_order(1, "avatar", 1, 30, "a"))

    async def test_free_admin_pin_from_card(self):
        await db.add_chat(title="Newer", likes=100, status="approved")
        cq = NS(from_user=NS(id=42), message=NS(chat=NS(type="private")), answer=AsyncMock())
        with patch.object(bot, "is_admin", side_effect=lambda uid: uid == 42), \
                patch.object(bot, "show", new_callable=AsyncMock) as show, \
                patch.object(bot, "start_broadcast") as broadcast, \
                patch.object(bot.bot, "send_invoice", new_callable=AsyncMock) as invoice:
            _, public = await bot.personal_card(await db.chat(self.cid), 7)
            self.assertNotIn("apin:", str(public))
            self.assertIn(f"pinm:{self.cid}", str(public))
            _, admin = await bot.personal_card(await db.chat(self.cid), 42)
            rows = admin["inline_keyboard"]
            idx = next(i for i, row in enumerate(rows) if row[0].get("callback_data") == f"bc:{self.cid}")
            cq.data = rows[idx + 1][0]["callback_data"]
            await bot.r.callback_query.trigger(cq)
            choices, back = show.await_args.args[1][1]["inline_keyboard"]
            self.assertEqual([b["text"] for b in choices], ["1 день", "7 дней", "30 дней"])
            cq.data = back[0]["callback_data"]
            await bot.r.callback_query.trigger(cq)
            self.assertEqual((await db.chat(self.cid))["pinned_until"], 0)
            cq.data = choices[1]["callback_data"]
            now = int(time.time())
            with patch.object(db.time, "time", return_value=now):
                await bot.r.callback_query.trigger(cq)
            self.assertIn("В топе до", show.await_args.args[1][0])
            self.assertEqual((await db.chat(self.cid))["pinned_until"], now + 7 * 86400)
            for mode in ("all", "top"):
                self.assertEqual((await bot.d.browse(7, mode))[0][0]["id"], self.cid)
            broadcast.assert_not_called()
            invoice.assert_not_awaited()
            self.assertEqual(len(await db.q("SELECT * FROM payments")), 2)  # legacy fixtures only
            self.assertFalse(await db.q("SELECT * FROM receipts WHERE charge_id!='old'"))

    async def test_admin_pin_access_and_status(self):
        cq = NS(from_user=NS(id=7), message=NS(chat=NS(type="private")), answer=AsyncMock(),
                data=f"apin:{self.cid}:1:0")
        with patch.object(bot, "is_admin", side_effect=lambda uid: uid == 42):
            await bot.cb_admin_pin(cq)
            cq.from_user.id = 42
            cq.message.chat.type = "group"
            await bot.cb_admin_pin(cq)
            cq.message.chat.type = "private"
            cq.data = f"apin:{self.cid}:99:0"
            await bot.cb_admin_pin(cq)
            await db.update_chat(self.cid, status="pending")
            self.assertNotIn("apin:", str(bot.views.card(await db.chat(self.cid), admin=True)))
            cq.data = f"apin:{self.cid}:1:0"
            await bot.cb_admin_pin(cq)
            self.assertIsNone(await db.admin_pin(self.cid, 1, 0))
            self.assertEqual((await db.chat(self.cid))["pinned_until"], 0)

    async def test_admin_pin_extends_paid_once(self):
        end = await db.pin(self.cid, 8, 1, 50, "paid")
        self.assertIsNone(await db.admin_pin(self.cid, 1, 0))  # menu opened before payment
        results = await asyncio.gather(*(db.admin_pin(self.cid, 30, end) for _ in range(2)))
        self.assertCountEqual(results, [end + 30 * 86400, None])
        self.assertEqual((await db.chat(self.cid))["pinned_until"], end + 30 * 86400)

    async def test_rollback(self):
        await db.run("CREATE TRIGGER fail BEFORE INSERT ON payments BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            await db.pin(self.cid, 1, 1, 50, "new")
        self.assertEqual((await db.chat(self.cid))["pinned_until"], 0)
        self.assertIsNone(await db.one("SELECT * FROM receipts WHERE charge_id='new'"))

    async def test_refund_once(self):
        end = await db.pin(self.cid, 1, 1, 50, "a")
        await db.pin(self.cid, 1, 1, 50, "b")
        pid = (await db.one("SELECT id FROM payments WHERE charge_id='b'"))["id"]
        await db.mark_refunded(pid)
        await db.mark_refunded(pid)
        self.assertEqual((await db.chat(self.cid))["pinned_until"], end)

    async def test_deleted_after_checkout(self):
        await db.delete_chat(self.cid)
        self.assertEqual(await db.pin(self.cid, 1, 1, 50, "a"), 0)
        self.assertEqual((await db.one("SELECT * FROM payments WHERE charge_id='a'"))["status"], "review")

    async def test_checkout(self):
        for currency, qty, ok in [("USD", 1, False), ("XTR", 2, False), ("XTR", 3, True)]:
            pq = NS(currency=currency, invoice_payload=f"svc:avatar:{qty}",
                    total_amount=bot.shop.total("avatar", qty), answer=AsyncMock())
            await bot.pre_checkout(pq)
            self.assertEqual(pq.answer.await_args.kwargs["ok"], ok)

    async def test_resume_only_own_order(self):
        oid = await db.add_order(1, "vestnik", 1, 399, "a")
        self.assertIsNone(await db.add_order(1, "vestnik", 1, 399, "a"))
        state = AsyncMock()
        for uid in (2, 1):
            await bot.my_orders(NS(from_user=NS(id=uid), answer=AsyncMock()), state, NS(args=str(oid)))
            self.assertEqual(state.set_state.await_count, int(uid == 1))

    async def test_private_invites_stay_visible(self):
        cid = await db.add_chat(invite="https://t.me/+old123456", status="approved", kind="private_link")
        for uid in range(5):
            await bot.report_link(NS(data=f"broken:{cid}", from_user=NS(id=uid), answer=AsyncMock()))
        await db._db.close()
        await db.init()
        self.assertEqual((await db.chat(cid))["status"], "approved")
        self.assertIn(cid, [row["id"] for row in (await db.list_chats())[0]])

    async def test_reports(self):
        cq = NS(data=f"broken:{self.cid}", from_user=NS(id=1), answer=AsyncMock())
        await bot.report_link(cq)
        await bot.report_link(cq)
        self.assertEqual(len(await db.q("SELECT * FROM reports")), 1)
        cq.data = "links:0"
        with patch.object(bot, "is_admin", return_value=True), patch.object(bot, "show", new_callable=AsyncMock) as show:
            await bot.links_panel(cq)
            self.assertIn("жалоб 1", show.await_args.args[1][0])

    async def test_foreign_draft(self):
        await db.update_chat(self.cid, status="draft", added_by=5)
        await bot.process_add(NS(from_user=NS(id=6), answer=AsyncMock()), AsyncMock(),
                              bot.Found("public", "sample", ""))
        self.assertEqual((await db.chat(self.cid))["added_by"], 5)

    async def test_private_repair(self):
        cid = await db.add_chat(invite="https://t.me/+old123456", status="approved", kind="private_link")
        await db.run("INSERT INTO reports VALUES(?,?)", cid, 1)
        m = NS(from_user=NS(id=1), answer=AsyncMock())
        with patch.object(bot, "is_admin", return_value=True), patch.object(bot, "resolve") as resolve:
            await bot.fix_link(m, NS(command="fixlink", args=f"{cid} https://t.me/+new123456"))
        resolve.assert_not_called()
        self.assertEqual((await db.chat(cid))["invite"], "https://t.me/+new123456")
        self.assertFalse(await db.q("SELECT * FROM reports"))

    async def test_refund_event(self):
        oid = await db.add_order(1, "avatar", 1, 30, "test")
        await bot.refund_event(NS(refunded_payment=NS(telegram_payment_charge_id="test")))
        self.assertEqual((await db.payment(oid))["refunded"], 1)

    async def test_history_limit_order_and_clear(self):
        import discovery as d
        for n in range(32):
            cid = await db.add_chat(title=str(n), status="approved")
            await db.log_view(cid, 1)
        await db.log_view(cid - 1, 1)
        await db.log_view(cid, 2)
        await d.toggle(1, "fav", cid)
        rows, total, _ = await d.browse(1, "hist", size=50)
        self.assertEqual(total, 30)
        self.assertEqual([r["id"] for r in rows[:2]], [cid-1, cid])
        with patch.object(bot, "show", new_callable=AsyncMock):
            await bot.cb_clear(NS(data="clearhistok", from_user=NS(id=1), answer=AsyncMock()))
        self.assertEqual((await d.browse(1, "hist"))[1], 0)
        self.assertEqual((await d.browse(2, "hist"))[1], 1)
        self.assertEqual((await d.browse(1, "fav"))[1], 1)
        self.assertEqual(len(await db.q("SELECT * FROM card_views")), 34)

    async def test_filters_and_search(self):
        import discovery as d
        await db.add_chat(title="Беседа", tags="#Игры", status="approved", age="23 +")
        await db.add_chat(title="Юмор", status="approved", age="18+")
        await db.add_chat(title="Юмор", status="pending", age="23+")
        for key in [3, 5]:
            await d.toggle_filter(1, "topic", key)
        await d.toggle_filter(1, "age", 23)
        for mode in ("top", "all", "rec"):
            rows, total, _ = await d.browse(1, mode)
            self.assertEqual(total, 1)
            self.assertEqual(rows[0]["topic"], 5)
        self.assertEqual((await d.browse(1, "s", text="ИГРОВЫЕ"))[1], 1)
        self.assertEqual((await d.browse(1, "s", text="%"))[1], 0)
        await d.toggle_filter(1, "age", 18)
        self.assertEqual((await d.browse(1, "all", page=1, size=1))[2], 1)
        self.assertEqual((await d.browse(2, "all"))[1], 3)
        await d.toggle_filter(2, "age", 0)
        self.assertEqual((await d.browse(2, "all"))[1], 1)

    async def test_draw_and_hidden(self):
        import discovery as d
        other = await db.add_chat(title="Беседа", status="approved")
        await db.add_chat(title="Секрет", status="draft")
        picks = await asyncio.gather(d.draw(1), d.draw(1), d.draw(1))
        self.assertEqual({p["id"] for p in picks if p}, {self.cid, other})
        self.assertEqual(picks.count(None), 1)
        await d.toggle(2, "hide", other)
        self.assertEqual((await d.draw(2))["id"], self.cid)
        self.assertIsNone(await d.draw(2))
        self.assertEqual((await d.browse(2, "hide"))[1], 1)
        for mode in ("all", "top", "rec", "s"):
            self.assertEqual((await d.browse(2, mode))[1], 1)
        self.assertEqual((await d.browse(1, "all"))[1], 2)
        await d.toggle(2, "hide", other)
        self.assertEqual((await d.draw(2))["id"], other)

    async def test_recommendations(self):
        import discovery as d
        a = await db.add_chat(title="Юмор", status="approved")
        b = await db.add_chat(title="Мемы", status="approved")
        c = await db.add_chat(title="Игры", status="approved")
        await db.vote(1, a, 1)
        await db.log_view(a, 1)
        self.assertEqual((await d.browse(1, "rec"))[0][0]["id"], b)
        await d.toggle(1, "fav", c)
        self.assertEqual((await d.browse(1, "rec"))[0][0]["id"], c)
        await db.vote(1, c, -1)
        self.assertNotIn(c, [r["id"] for r in (await d.browse(1, "rec"))[0]])

    async def test_admin_and_import(self):
        import discovery as d
        from importer import enrich, run_import
        api = AsyncMock()
        await run_import(api, [bot.Found("invite", "https://t.me/+invite123456", "chat")], 9,
                         extra={"tags": "#Знакомства", "about": "Привет"})
        api.get_chat.assert_not_called()
        ch = await db.find_existing(invite="https://t.me/+invite123456")
        self.assertEqual(ch["topic"], 2)
        cid = ch["id"]
        state = AsyncMock()
        cq = NS(data=f"settopic:{cid}:4", from_user=NS(id=9), answer=AsyncMock())
        with patch.object(bot, "is_admin", return_value=False):
            await bot.cb_catalog_admin(cq, state)
        self.assertEqual((await db.chat(cid))["topic"], 2)
        with patch.object(bot, "is_admin", return_value=True), patch.object(bot, "show", new_callable=AsyncMock), patch.object(bot.rich, "send", new_callable=AsyncMock):
            await bot.cb_catalog_admin(cq, state)
            cq.data = f"setage:{cid}:25"
            await bot.cb_catalog_admin(cq, state)
            state.get_data.return_value = {"edit_about": cid}
            await bot.edit_catalog_text(NS(from_user=NS(id=9), text="Пример", chat=NS(id=9)), state)
        await enrich(await db.chat(cid), {"tags":"#Игры", "age":"18+", "about":"Импорт"})
        ch = await db.chat(cid)
        self.assertEqual((ch["topic"], ch["age"], ch["about"]), (4, "25+", "Пример"))
        self.assertEqual(len(await d.topics()), 10)

    async def test_custom_topic_and_restart(self):
        import discovery as d
        key, _ = await db.run("INSERT INTO topics(name) VALUES(?)", "Музыка")
        await db.update_chat(self.cid, topic=key, topic_manual=1)
        await d.toggle_filter(1, "topic", key)
        await d.toggle(1, "fav", self.cid)
        await db._db.close()
        await db.init()
        self.assertEqual((await db.chat(self.cid))["topic_name"], "Музыка")
        self.assertEqual((await d.browse(1, "fav"))[1], 1)
        await d.remove_topic(key)
        self.assertFalse(await d.choices(1, "topic"))
        self.assertEqual((await db.chat(self.cid))["topic"], 10)
        await db.delete_chat(self.cid)
        self.assertFalse(await db.q("SELECT * FROM marks"))

    async def test_views_and_keyboard(self):
        import browse_ui as ui
        import discovery as d
        import views
        await d.toggle(1, "fav", self.cid)
        ch = await db.chat(self.cid)
        menus = [await ui.filters(1), await ui.manage(), await ui.editor(ch),
                 await bot.personal_card(ch, 1, random=True), views.card(ch, moderation=True)]
        self.assertIn("Убрать из избранного", str(menus[3]))
        self.assertIn("editinfo:", str(menus[4]))
        for mode in (*ui.TITLES, "s"):
            menus.append(await ui.listing(1, mode))
        for body, markup in menus:
            self.assertTrue(body)
            for row in markup["inline_keyboard"]:
                for button in row:
                    self.assertLessEqual(len(button.get("callback_data", "").encode()), 64)

    async def test_history_upgrade_only_once(self):
        import discovery as d
        await db.run("DELETE FROM discovery_migrations")
        await db.run("INSERT INTO card_views VALUES(?,?,?)", self.cid, 55, 10)
        await db._db.close()
        await db.init()
        self.assertEqual((await d.browse(55, "hist"))[1], 1)
        await db.run("DELETE FROM marks WHERE kind='hist' AND uid=55")
        await db._db.close()
        await db.init()
        self.assertEqual((await d.browse(55, "hist"))[1], 0)

    async def test_post_labels(self):
        from linkparser import parse_post
        link = "https://t.me/+ABCD123456789"
        self.assertEqual(parse_post(f"Ночные беседы 23+\n#юмор\n{link}").age, "23+")
        self.assertEqual(parse_post(f"Беседы\nВозраст: 25+\n{link}").age, "25+")

    async def test_aiogram_routes(self):
        from aiogram.types import CallbackQuery
        from aiogram.dispatcher.event.bases import UNHANDLED
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=8, user_id=8))
        user = {"id": 8, "is_bot": False, "first_name": "Tester"}
        message = {"message_id": 2, "date": 1700000000, "chat":{"id":8, "type":"private"}}
        with patch.object(bot, "is_admin", return_value=True), patch.object(bot.rich, "edit", new_callable=AsyncMock), \
                patch.object(bot.rich, "send", new_callable=AsyncMock), patch.object(bot.rich, "call", new_callable=AsyncMock), \
                patch.object(CallbackQuery, "answer", new_callable=AsyncMock):
            for data in ["filters", "pick:topic:10", "all:0", "rec:0", "top:0", f"card:{self.cid}",
                         f"mark:fav:{self.cid}", "fav:0", "hist:0", "rnd", "categories",
                         f"editinfo:{self.cid}", f"ages:{self.cid}", f"setage:{self.cid}:23"]:
                event = CallbackQuery.model_validate({"id":"demo","from":user,"message":message,
                                                      "chat_instance":"mock","data":data})
                result = await bot.r.propagate_event("callback_query", event, state=state)
                self.assertIsNot(result, UNHANDLED, data)
        self.assertEqual((await db.chat(self.cid))["age"], "23+")
