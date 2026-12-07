"""Offline regression tests. Never open the production database."""
import asyncio
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

os.environ["BOT_TOKEN"] = "123456:testing"
import bot
import db
import linkcheck
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter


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
        self.api = AsyncMock()
        self.api.get_chat.return_value = NS(id=-5, type="supergroup", photo=None)
        self.api.get_chat_member_count.return_value = 42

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

    async def check_link(self):
        await linkcheck.check(self.api, await db.chat(self.cid))
        return await db.chat(self.cid)

    async def test_missing_and_recovery(self):
        self.api.get_chat.side_effect = TelegramBadRequest(method=None, message="Bad Request: chat not found")
        for expected in ("approved", "approved", "stale"):
            self.assertEqual((await self.check_link())["status"], expected)
        self.assertIsNone(await db.random_chat())
        self.assertEqual((await db.search("Test"))[1], 0)
        self.api.get_chat.side_effect = None
        ch = await self.check_link()
        self.assertEqual((ch["status"], ch["members"], ch["link_errors"]), ("approved", 42, 0))

    async def test_reassigned(self):
        self.api.get_chat.return_value.id = -9
        ch = await self.check_link()
        self.assertEqual((ch["status"], ch["tg_id"]), ("stale", -5))

    async def test_retry(self):
        self.api.get_chat.side_effect = TelegramRetryAfter(method=None, message="wait", retry_after=20)
        self.assertEqual(await linkcheck.check(self.api, await db.chat(self.cid)), 21)
        self.assertEqual((await db.chat(self.cid))["link_errors"], 0)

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
        with patch.object(bot, "is_admin", return_value=True):
            await bot.fix_link(m, NS(command="fixlink", args=f"{cid} https://t.me/+new123456"))
        self.assertEqual((await db.chat(cid))["invite"], "https://t.me/+new123456")
        self.assertFalse(await db.q("SELECT * FROM reports"))

    async def test_refund_event(self):
        oid = await db.add_order(1, "avatar", 1, 30, "test")
        await bot.refund_event(NS(refunded_payment=NS(telegram_payment_charge_id="test")))
        self.assertEqual((await db.payment(oid))["refunded"], 1)
