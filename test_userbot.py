"""Offline userbot tests. Use only a temporary database and synthetic Telegram responses."""
import asyncio
import base64
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telethon import errors, functions, types

os.environ["BOT_TOKEN"] = "123456:testing"
import bot
import create_session
import db
import userbot as ub


def message(mid, text):
    return NS(id=mid, message=text, entities=[], reply_markup=None)


def invite(**kw):
    return types.ChatInvite("Закрытая группа", None, 50, color=1, **kw)


def channel(**kw):
    return types.Channel(10, "Подборка", None, None, username="myfeed", **kw)


class Feed(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for obj in (patch.object(db, "DB_PATH", tmp.name + "/test.db"),
                    patch.object(ub.config, "SOURCE_CHANNELS", {"legacy"}),
                    patch.object(ub.config, "ADMINS", {11}),
                    patch.dict(os.environ, USERBOT_OWNER_ID="", API_ID="", API_HASH="", SESSION_STRING="")):
            obj.start()
            self.addCleanup(obj.stop)
        db._lock = asyncio.Lock()
        await db.init()
        self.chat = NS(id=-88, username="samplegroup", type="supergroup", title="Группа", photo=None)
        self.bot = NS(get_chat=AsyncMock(return_value=self.chat), get_chat_member_count=AsyncMock(return_value=44))
        self.client = AsyncMock(return_value=invite(channel=True, megagroup=True))
        self.client.get_entity.return_value = channel(broadcast=True)
        self.history = []

        async def messages(peer, min_id, reverse, limit):
            self.assertTrue(reverse)
            for msg in [x for x in self.history if x.id > min_id][:limit]:
                yield msg

        self.client.iter_messages = messages
        self.client.get_messages.side_effect = lambda peer, limit: self.history[::-1][:limit]

    async def asyncTearDown(self):
        await db._db.close()

    async def source(self):
        return await db.one("SELECT * FROM feed_sources")

    async def run_cycle(self):
        with patch("userbot.asyncio.sleep", new=AsyncMock()):
            await ub.cycle(self.bot, self.client)
        self.assertIsNone((await self.source())["issue"])

    async def test_owner_only(self):
        self.assertTrue(ub.owner(11))
        with patch.object(ub.config, "ADMINS", {11, 12}):
            self.assertFalse(ub.owner(11))
            os.environ["USERBOT_OWNER_ID"] = "12"
            self.assertTrue(ub.owner(12))
            self.assertFalse(ub.owner(11))
        cq = NS(from_user=NS(id=12), message=NS(chat=NS(type="private")), data="feed:on", answer=AsyncMock())
        await bot.cb_feed(cq, None)
        self.assertFalse((await db.one("SELECT enabled FROM feed_settings"))["enabled"])

    async def test_commands_and_duplicates(self):
        for s in ("t.me/+NotAFeed123", "@legacy", "https://example.com/myfeed", "testfeed 101"):
            await ub.add_source(s)
        self.assertIsNone(await self.source())
        await ub.add_source("https://t.me/MyFeed/ 5")
        await ub.add_source("@myfeed all")
        self.assertEqual((await self.source())["backlog"], 5)
        self.assertIn("@myfeed", (await ub.panel())[0])

    async def test_post_card_and_hidden_button(self):
        msg = message(3, "💬 Клуб\nВозраст: 18+\n#Общение")
        msg.entities = [types.MessageEntityTextUrl(3, 4, "https://t.me/samplegroup")]
        found, fields = ub.links(msg, "myfeed")
        self.assertEqual((found[0].label, fields["age"]), ("Клуб", "18+"))
        url = "https://t.me/joinchat/TokenABC"
        if hasattr(types, "InlineButtonTypeUrl"):
            row = types.KeyboardInlineButtonRow([types.KeyboardInlineButton("Чат", types.InlineButtonTypeUrl(url))])
        else:
            row = types.KeyboardButtonRow([types.KeyboardButtonUrl("Чат", url)])
        msg.reply_markup = types.ReplyInlineMarkup([row])
        msg.message += "\n@myfeed t.me/+TokenABC t.me/+79123456789"
        self.assertEqual([x.key for x in ub.links(msg, "myfeed")[0]], ["samplegroup", "https://t.me/+TokenABC"])

    def photo_post(self, mid, text):
        msg = message(mid, text)
        photo = types.Photo(1, 2, b"", None, [types.PhotoSize("x", 800, 800, 80000)], 2)
        msg.media = types.MessageMediaPhoto(photo=photo)
        return msg

    async def test_feed_covers_public_private_collage_and_cache(self):
        await ub.add_source("@myfeed")
        self.chat.photo = NS(big_file_id="avatar")
        self.history = [self.photo_post(1, "@samplegroup"),
                        self.photo_post(2, "Зазеркалье\nt.me/+TokenABC\nВозраст пользователей: 30+\n#Общение")]
        images = [b"\xff\xd8\xffpublic", b"\xff\xd8\xffprivate"]
        self.client.download_media.side_effect = images
        await self.run_cycle()
        self.assertEqual(self.client.download_media.await_count, 2)
        await db.close()
        await db.init()
        rows = await db.q("SELECT * FROM chats ORDER BY id")
        self.assertEqual(rows[1]["age"], "30+")
        self.assertIn("С обложкой в каталоге 2", (await ub.panel())[0])
        body = (await bot.ui.listing(25, "all"))[0]
        self.assertIn("<tg-collage>", body)
        for ch, img in zip(rows, images):
            mid = f"feed{ch['id']}"
            self.assertIn(mid, body)
            card = bot.views.card(ch)[0]
            self.assertIn(mid, card)
            _, _, files, uploaded = await bot.rich._media(card)
            self.assertEqual(files[mid][1], img)
            result = {"rich_message": {"blocks": [{"type":"photo", "photo":[{"file_id":mid+"-cache"}]}]}}
            await bot.rich._cache(result, card, uploaded)
            self.assertEqual(await bot.media_resolver(f"chat{ch['id']}"), ("file_id", mid+"-cache"))
        self.assertFalse(await db.q("SELECT * FROM feed_covers"))
        self.assertIn("С обложкой в каталоге 2", (await ub.panel())[0])
        await db.update_chat(rows[0]["id"], cover_id=None)
        self.assertFalse((await db.chat(rows[0]["id"]))["feed_cover"])

    async def test_backfill_only_matching_approved_source_and_no_reimport(self):
        await ub.add_source("@myfeed")
        await db.run("UPDATE feed_sources SET cursor=50,peer=10,posts=12,published=4")
        await db.run("ALTER TABLE feed_sources DROP COLUMN covers_checked")
        await db.run("DROP TRIGGER feed_cover_cached")
        await db.run("ALTER TABLE chats DROP COLUMN feed_cover")
        await db.close()
        await db.init()
        for idx in range(1, 6):
            await db.add_chat(invite=f"https://t.me/+TokenABC{idx}", source="@other" if idx==2 else "@myfeed",
                              added_by=11 if idx==3 else 0, status="approved", kind="private_link",
                              cover_id="manual" if idx==4 else None, cover_id_manual=int(idx==5))
        self.client.get_messages.side_effect = None
        self.client.get_messages.return_value = [self.photo_post(i, f"t.me/+TokenABC{i}") for i in range(1, 6)]
        self.client.download_media.return_value = b"\xff\xd8\xffpic"
        await self.run_cycle()
        await self.run_cycle()
        self.client.get_messages.assert_awaited_once()
        self.client.download_media.assert_awaited_once()
        self.client.assert_not_awaited()
        s = await self.source()
        self.assertEqual((s["cursor"], s["posts"], s["published"]), (50,12,4))
        rows = await db.q("SELECT * FROM chats ORDER BY id")
        self.assertEqual([x["feed_cover"] for x in rows], [1,0,0,0,0])
        self.assertEqual(rows[3]["cover_id"], "manual")
        await db.update_chat(rows[0]["id"], cover_id="edited")
        await bot.media_uploaded(f"feed{rows[0]['id']}", "late")
        self.assertEqual((await db.chat(rows[0]["id"]))["cover_id"], "edited")
        self.assertFalse(await db.q("SELECT * FROM feed_covers"))

    async def test_no_protected_ambiguous_or_failed_photos(self):
        await ub.add_source("myfeed")
        self.history = [self.photo_post(i, f"t.me/+TokenABC{i}") for i in range(1,5)]
        self.history[0].noforwards = True
        self.history[1].media.spoiler = True
        self.history[2].message += " @samplegroup"
        self.client.download_media.side_effect = TimeoutError()
        await self.run_cycle()
        self.client.download_media.assert_awaited_once()
        self.assertEqual((await self.source())["published"], 5)
        self.assertFalse(await db.q("SELECT * FROM feed_covers"))

    async def test_photo_flood_wait_resumes_then_cleans_up(self):
        await ub.add_source("myfeed all")
        self.history = [self.photo_post(10, "t.me/+TokenABC")]
        self.client.download_media.side_effect = [errors.FloodWaitError(None, capture=15), b"\xff\xd8\xffabc"]
        with self.assertRaises(errors.FloodWaitError):
            await self.run_cycle()
        self.assertEqual((await self.source())["cursor"], 0)
        await self.run_cycle()
        self.assertEqual(len(await db.q("SELECT * FROM feed_covers")), 1)
        await db.run("DELETE FROM chats")
        self.assertFalse(await db.q("SELECT * FROM feed_covers"))

    async def test_public_and_private_go_live_once(self):
        await ub.add_source("@myfeed")
        self.history = [message(4, "Клуб\nt.me/samplegroup\nВозраст: 18+\n#Общение"),
                        message(7, "t.me/+TokenABC"), message(9, "t.me/joinchat/TokenABC @samplegroup")]
        await self.run_cycle()
        rows = await db.q("SELECT * FROM chats ORDER BY id")
        self.assertEqual([(r["status"], r["kind"]) for r in rows],
                         [("approved", "supergroup"), ("approved", "private_link")])
        self.assertEqual((rows[0]["age"], rows[0]["topic"], rows[0]["members"]), ("18+", 1, 44))
        self.assertEqual(rows[1]["title"], "Закрытая группа")
        self.assertEqual(rows[1]["source"], "@myfeed")
        self.client.assert_awaited_once()
        self.assertIsInstance(self.client.await_args.args[0], functions.messages.CheckChatInviteRequest)
        await db._db.close()
        await db.init()
        await self.run_cycle()
        self.assertEqual((await self.source())["posts"], 3)
        self.assertEqual((await self.source())["published"], 2)
        self.assertEqual((await self.source())["skipped"], 2)
        self.bot.get_chat.assert_awaited_once()

    async def test_skip_invalid_private_and_channels(self):
        await ub.add_source("myfeed all")
        self.chat.type = "channel"
        self.client.side_effect = [invite(channel=True, broadcast=True), invite(channel=True), invite(fake=True),
                                   errors.InviteHashExpiredError(None), types.ChatInviteAlready(channel(broadcast=True))]
        self.history = [message(10, "@samplegroup " + " ".join(f"t.me/+TestCode{i}" for i in range(5)))]
        await self.run_cycle()
        self.assertEqual((await self.source())["skipped"], 6)
        self.assertFalse(await db.q("SELECT * FROM chats"))

    async def test_private_known_group_and_alias(self):
        await ub.add_source("myfeed")
        self.client.return_value = types.ChatInviteAlready(channel(megagroup=True))
        self.history = [message(1, "t.me/+TokenABC t.me/+OtherABC")]
        await self.run_cycle()
        rows = await db.q("SELECT * FROM chats")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tg_id"], -1000000000010)

    async def test_backlog(self):
        await ub.add_source("@myfeed 2")
        self.history = [message(i, "") for i in (3, 6, 12)]
        await self.run_cycle()
        self.assertEqual((await self.source())["posts"], 2)
        await db.run("DELETE FROM feed_sources")
        await ub.add_source("myfeed 0")
        await self.run_cycle()
        self.history.append(message(16, ""))
        await self.run_cycle()
        self.assertEqual((await self.source())["posts"], 1)

    async def test_wrong_channel_and_reassigned_username(self):
        await ub.add_source("@myfeed")
        self.client.get_entity.return_value = channel(megagroup=True)
        await ub.cycle(self.bot, self.client)
        self.assertIn("публичный", (await self.source())["issue"])
        self.client.get_entity.return_value = channel(broadcast=True)
        await self.run_cycle()
        self.client.get_entity.return_value.id = 42
        await ub.cycle(self.bot, self.client)
        self.assertIn("сменился", (await self.source())["issue"])

    async def test_restart_after_rate_limit_mid_post(self):
        await ub.add_source("myfeed all")
        self.history = [message(55, "t.me/+TokenABC t.me/+OtherABC")]
        self.client.side_effect = [invite(), errors.FloodWaitError(None, capture=15), invite()]
        with self.assertRaises(errors.FloodWaitError):
            await self.run_cycle()
        s = await self.source()
        self.assertEqual((s["cursor"], s["next_link"], s["published"]), (0, 1, 1))
        await self.run_cycle()
        s = await self.source()
        self.assertEqual((s["cursor"], s["next_link"], s["published"]), (55, 0, 2))

    async def test_removed_source_cannot_insert(self):
        await ub.add_source("myfeed")
        await self.run_cycle()
        source = await self.source()
        await db.run("DELETE FROM feed_sources")
        self.assertFalse(await ub.save_step(source, 1, 0, 1, {"title": "test"}))
        self.assertIsNone(await db.one("SELECT * FROM chats"))

    async def test_no_session_no_login(self):
        reader = ub.Reader()
        await reader.switch(self.bot, True)
        await asyncio.wait_for(reader.task, 2)
        self.assertIn("API_ID", reader.status)
        self.assertFalse((await db.one("SELECT enabled FROM feed_settings"))["enabled"])
        path = self.root / "user.session"
        with patch.dict(os.environ, API_ID="12345", API_HASH="a"*32, USERBOT_SESSION=str(path)):
            with self.assertRaises(ub.SetupError):
                ub.make_client()
            self.assertFalse(path.exists())
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE sessions(user_id INTEGER)")
            con.close()
            with self.assertRaisesRegex(ub.SetupError, "Pyrogram"):
                ub.make_client()

    async def test_worker_wait_and_stop(self):
        self.client.get_me.return_value = NS(id=12345, bot=False)
        await ub.add_source("myfeed")
        self.client.get_entity.side_effect = errors.FloodWaitError(None, capture=40)
        reader = ub.Reader()
        with patch.object(ub, "make_client", return_value=self.client):
            await reader.switch(self.bot, True)
            try:
                for _ in range(100):
                    if "Пауза" in reader.status:
                        break
                    await asyncio.sleep(.01)
                self.assertIn("Пауза", reader.status)
                self.assertGreater((await db.one("SELECT retry_at FROM feed_settings"))["retry_at"], time.time())
            finally:
                await reader.switch(self.bot, False)
            self.client.disconnect.assert_awaited_once()
            self.assertFalse((await db.one("SELECT enabled FROM feed_settings"))["enabled"])

    async def test_real_admin_buttons_and_input(self):
        from aiogram.types import CallbackQuery, Message
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage
        from aiogram.dispatcher.event.bases import UNHANDLED
        state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=11, user_id=11))
        user = {"id": 11, "is_bot": False, "first_name": "Test"}
        message = {"message_id": 1, "date": 1700000000, "chat": {"id": 11, "type": "private"}, "from": user}
        markup = bot.views.admin_panel(await db.stats())[1]["inline_keyboard"]
        self.assertIn("feed:show", [b.get("callback_data") for row in markup for b in row])

        async def click(data):
            event = CallbackQuery.model_validate({"id": "test", "from": user, "message": message,
                                                   "chat_instance": "offline", "data": data})
            result = await bot.r.propagate_event("callback_query", event, state=state)
            self.assertIsNot(result, UNHANDLED, data)

        with (patch.object(bot.rich, "edit", new_callable=AsyncMock),
              patch.object(bot.rich, "send", new_callable=AsyncMock),
              patch.object(CallbackQuery, "answer", new_callable=AsyncMock),
              patch.object(Message, "answer", new_callable=AsyncMock),
              patch.object(ub.reader, "switch", new_callable=AsyncMock) as switch):
            await click("feed:show")
            await click("feed:add")
            event = Message.model_validate(dict(message, text="https://t.me/myfeed all"))
            await bot.r.propagate_event("message", event, state=state, bot=bot.bot, raw_state=await state.get_state())
            self.assertEqual((await self.source())["backlog"], -1)
            self.assertIsNone(await state.get_state())
            await click("feed:on")
            switch.assert_awaited_once_with(bot.bot, True)
            await click("feed:off")
            switch.assert_awaited_with(bot.bot, False)
            await click("feed:remove:1")
            self.assertIsNotNone(await self.source())
            await click("feed:confirm:1")
            self.assertIsNone(await self.source())

    async def test_read_only_session_old_and_new(self):
        for version in (7, 8):
            path = self.root / f"demo {version}.session"
            dbfile = sqlite3.connect(path)
            dbfile.executescript("""
                CREATE TABLE version(version INTEGER PRIMARY KEY);
                CREATE TABLE sessions(dc_id INTEGER PRIMARY KEY, server_address TEXT,
                    port INTEGER, auth_key BLOB, takeout_id INTEGER);
                INSERT INTO sessions VALUES(2, '192.0.2.1', 443, zeroblob(256), NULL);
            """)
            if version == 8:
                dbfile.execute("ALTER TABLE sessions ADD COLUMN tmp_auth_key BLOB")
            dbfile.execute("INSERT INTO version VALUES(?)", (version,))
            dbfile.commit()
            dbfile.close()
            original = path.read_bytes()
            path.chmod(0o400)
            with (patch.dict(os.environ, API_ID="12345", API_HASH="a"*32, USERBOT_SESSION=path.name),
                  patch.object(ub.config, "DATA_DIR", str(self.root))):
                client = ub.make_client()
                try:
                    self.assertIsInstance(client.session, ub.MemorySession)
                    self.assertEqual(client.session.dc_id, 2)
                    self.assertEqual(client.session.server_address, "192.0.2.1")
                    self.assertIsNotNone(client.session.auth_key)
                finally:
                    await client.disconnect()
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(list(self.root.glob(path.name + "-*")))

    def synthetic_session(self, address="192.0.2.1"):
        session = ub.StringSession()
        session.set_dc(2, address, 443)
        session.auth_key = ub.AuthKey(data=b"x"*256)
        return session

    async def test_pc_login_writes_only_new_file_and_no_secrets_to_output(self):
        path = self.root / "catalog_new.session"
        self.client.session = self.synthetic_session()
        self.client.get_me.return_value = NS(bot=False, id=12345678)
        with (patch.object(create_session, "TelegramClient", return_value=self.client),
              patch("builtins.input", side_effect=["12345", "+1234567890"]),
              patch.object(create_session, "getpass", return_value="b"*32),
              patch("builtins.print") as output):
            await create_session.create(path)
            self.client.disconnect.assert_awaited_once()
            self.assertEqual(ub._read_session(path).save(), self.client.session.save())
            self.assertNotIn(self.client.session.save(), str(output.call_args_list))
            self.assertNotIn("b"*32, str(output.call_args_list))
            with self.assertRaises(SystemExit):
                await create_session.create(path)
            self.client.start.assert_awaited_once()

    async def test_pc_login_failure_leaves_no_file(self):
        path = self.root / "catalog_new.session"
        self.client.start.side_effect = TimeoutError()
        with (patch.object(create_session, "TelegramClient", return_value=self.client),
              patch("builtins.input", side_effect=["12345", "+1234567890"]),
              patch.object(create_session, "getpass", return_value="b"*32),
              self.assertRaises(TimeoutError)):
            await create_session.create(path)
        self.client.disconnect.assert_awaited_once()
        self.assertFalse(path.exists())

    async def test_string_session_files_and_host_setting(self):
        path = self.root / "new.session"
        with patch.dict(os.environ, API_ID="12345", API_HASH="a"*32, USERBOT_SESSION=str(path)):
            for address in ("192.0.2.1", "2001:db8::1"):
                value = self.synthetic_session(address).save()
                path.write_bytes(b"\xef\xbb\xbf" + value.encode() + b"\r\n")
                client = ub.make_client()
                self.assertEqual(client.session.save(), value)
                await client.disconnect()
                with patch.dict(os.environ, SESSION_STRING=value, USERBOT_SESSION="absent.session"):
                    client = ub.make_client()
                    self.assertEqual(client.session.server_address, address)
                    await client.disconnect()
            for bad in ("1secret", value[:-4], value+"!", "1" + "A"*352):
                with (patch.dict(os.environ, SESSION_STRING=bad),
                      self.assertRaisesRegex(ub.SetupError, "SESSION_STRING") as caught):
                    ub.make_client()
                self.assertNotIn(bad, str(caught.exception))

    async def test_base64_upload_preserves_login_and_file(self):
        path = self.root / "catalog_new.session"
        with patch.dict(os.environ, API_ID="12345", API_HASH="a"*32, USERBOT_SESSION=str(path)):
            for address in ("192.0.2.1", "2001:db8::1"):
                original = self.synthetic_session(address).save()
                encoded = base64.b64encode(original.encode())
                if address == "192.0.2.1":
                    self.assertEqual((len(original), len(encoded)), (353, 472))
                for content in (encoded, base64.encodebytes(original.encode())):
                    path.write_bytes(content)
                    client = ub.make_client()
                    try:
                        self.assertEqual(client.session.save(), original)
                        self.assertEqual(path.read_bytes(), content)
                    finally:
                        await client.disconnect()

    async def test_base64_upload_rejects_junk_and_nested_files(self):
        path = self.root / "catalog_new.session"
        encoded = base64.b64encode(self.synthetic_session().save().encode())
        for contents in (encoded[:-3], encoded+b"!", base64.b64encode(encoded),
                         base64.b64encode(b"1secret"), base64.b64encode(b"SQLite format 3\x00"+bytes(5000))):
            path.write_bytes(contents)
            with self.assertRaises(ub.SetupError) as caught:
                ub._read_session(path)
            self.assertNotIn("secret", str(caught.exception))
            self.assertNotIn(encoded[:12].decode(), str(caught.exception))
        self.assertIn("catalog_new.session", str(caught.exception))

    async def test_diagnostics_do_not_include_file_contents(self):
        path = self.root / "private_example.session"
        with patch.dict(os.environ, API_ID="12345", API_HASH="a"*32, USERBOT_SESSION=str(path)):
            for contents, hint in ((b"", "пуст"), (b"secret-test-value", "SQLite"),
                                   (b"PK\x03\x04secret-test-value", "архив"),
                                   (b"1secret-test-value", "StringSession"),
                                   (self.synthetic_session().save().encode()+b" "*800, "формат"),
                                   (b"SQLite format 3\x00" + b"bad"*80, "SQLite")):
                path.write_bytes(contents)
                with self.assertRaisesRegex(ub.SetupError, hint) as caught:
                    ub.make_client()
                self.assertNotIn("secret-test-value", str(caught.exception))
                self.assertNotIn(path.name, str(caught.exception))
            with patch.object(ub, "_read_session", side_effect=PermissionError("secret-test-value")):
                with self.assertRaisesRegex(ub.SetupError, "права чтения") as caught:
                    ub.make_client()
                self.assertNotIn("secret-test-value", str(caught.exception))

    async def test_busy_session_is_reported_separately(self):
        path = self.root / "busy.session"
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE sessions(dc_id INTEGER)")
            conn.execute("BEGIN EXCLUSIVE")
            with patch.dict(os.environ, API_ID="12345", API_HASH="a"*32, USERBOT_SESSION=str(path)):
                with self.assertRaisesRegex(ub.SetupError, "занят"):
                    ub.make_client()
        finally:
            conn.close()

    async def test_revoked_session_stops_before_checks(self):
        self.client.get_me.return_value = None
        reader = ub.Reader()
        with patch.object(ub, "make_client", return_value=self.client):
            await reader.switch(self.bot, True)
            await asyncio.wait_for(reader.task, 2)
        self.assertIn("авторизаци", reader.status)
        self.assertFalse((await db.one("SELECT enabled FROM feed_settings"))["enabled"])
        self.client.get_entity.assert_not_awaited()
        self.client.disconnect.assert_awaited_once()
