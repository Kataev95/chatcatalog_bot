"""Offline tests for the daily battle; uses a temporary SQLite database."""
import asyncio
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("BOT_TOKEN", "123456:testing")
import db
import battle


class BattleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(db, "DB_PATH", tmp.name + "/battle.db")
        p.start()
        self.addCleanup(p.stop)
        db._lock = asyncio.Lock()
        await db.init()
        self.addAsyncCleanup(self.shutdown)
        self.now = 21000*battle.DAY-battle.MSK+12*3600
        self.ids = [await db.add_chat(title=f"Chat {i}", status="approved") for i in range(4)]
        await db.add_chat(title="Pending", status="pending")
        await db.touch_user(1,"One")
        await db.touch_user(2,"Two")
        await db.set_user(2,notify=0)

    async def shutdown(self):
        await db._db.close()

    async def start(self):
        await battle.tick(self.now)
        return await battle.latest()

    async def test_daily_random_and_delivery(self):
        self.assertIsNone(await battle.latest())
        await battle.tick(self.now-1)
        self.assertIsNone(await battle.latest())
        row = await self.start()
        self.assertEqual(row["ends"]-row["starts"],battle.DAY)
        self.assertNotEqual(row["a"],row["b"])
        self.assertTrue({row["a"],row["b"]}<=set(self.ids))
        await asyncio.gather(battle.tick(self.now),battle.tick(self.now))
        self.assertEqual(len(await db.q("SELECT * FROM battles")),1)
        self.assertEqual([x["uid"] for x in await db.q("SELECT * FROM battle_delivery")],[1])
        await battle.tick(self.now+battle.DAY)
        nxt = await battle.latest()
        self.assertFalse({row["a"],row["b"]}&{nxt["a"],nxt["b"]})
        self.assertEqual((await battle.latest(row["id"]))["status"],"finished")

    async def test_vote_concurrent_reward_restart(self):
        row = await self.start()
        bid = row["id"]
        result = await asyncio.gather(battle.vote(bid,1,1,self.now),battle.vote(bid,1,2,self.now))
        self.assertEqual(sorted(result),["already","ok"])
        self.assertEqual(await battle.vote(bid,2,1,self.now),"ok")
        self.assertEqual(await battle.vote(bid,3,3,self.now),"invalid")
        # Give side 1 a decisive majority independent of the scheduling of concurrent votes.
        await battle.vote(bid,4,1,self.now)
        old_end = self.now+3*battle.DAY
        await db.update_chat(row["a"],pinned_until=old_end)
        await db._db.close()
        await db.init()
        self.assertEqual(await battle.vote(bid,1,2,self.now),"already")
        await battle.tick(self.now+battle.DAY)
        await battle.tick(self.now+battle.DAY)
        self.assertEqual((await db.chat(row["a"]))["pinned_until"],old_end+battle.DAY)
        self.assertEqual((await battle.latest(bid))["winner"],row["a"])
        self.assertEqual(await battle.vote(bid,5,1,self.now+battle.DAY),"closed")
        self.assertFalse(await battle.finish(bid,now=self.now+battle.DAY))
        self.assertEqual(await db.q("SELECT * FROM payments"),[])

    async def test_tie_cancel_and_disabled(self):
        row = await self.start()
        await battle.vote(row["id"],1,1,self.now)
        await battle.vote(row["id"],2,2,self.now)
        await battle.finish(row["id"],now=self.now+10)
        self.assertIsNone((await battle.latest())["winner"])
        await battle.tick(self.now+20)
        self.assertEqual((await battle.latest())["id"],row["id"])
        await battle.tick(self.now+battle.DAY)
        nxt = await battle.latest()
        await battle.vote(nxt["id"],1,1,self.now+battle.DAY)
        await battle.finish(nxt["id"],cancel=True,now=self.now+battle.DAY+1)
        self.assertIsNone((await battle.latest())["winner"])
        await battle.toggle_enabled()
        await battle.tick(self.now+2*battle.DAY)
        self.assertEqual((await battle.latest())["id"],nxt["id"])

    async def test_removed_chat_cancels(self):
        row = await self.start()
        await battle.vote(row["id"],1,1,self.now)
        await db.update_chat(row["b"],status="archived")
        self.assertEqual(await battle.vote(row["id"],3,1,self.now),"closed")
        await battle.tick(self.now+1)
        self.assertEqual((await battle.latest())["status"],"cancelled")
        self.assertEqual((await db.chat(row["a"]))["pinned_until"],0)

    async def test_participant_links_remain_after_vote_and_result(self):
        row = await self.start()
        public = "https://t.me/public_test_chat"
        invite = "https://t.me/+PrivateTestInvite"
        await db.update_chat(row["a"], username="public_test_chat")
        await db.update_chat(row["b"], invite=invite)

        async def urls():
            current = await battle.latest(row["id"])
            _, markup = await battle.render(current, uid=1, now=self.now)
            return [button["url"] for buttons in markup["inline_keyboard"]
                    for button in buttons if "url" in button]

        self.assertEqual(await urls(), [public, invite])
        await battle.vote(row["id"], 1, 1, self.now)
        self.assertEqual(await urls(), [public, invite])
        await battle.finish(row["id"], now=self.now+10)
        self.assertEqual(await urls(), [public, invite])
        await db.update_chat(row["b"], status="archived")
        self.assertEqual(await urls(), [public])
