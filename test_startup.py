"""Simulate Bot API trouble without using real tokens or a live database."""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, call, patch

import httpx
from aiogram.exceptions import (TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter,
                                TelegramServerError, TelegramUnauthorizedError)
from aiogram.methods import GetMe, SetMyCommands

os.environ["BOT_TOKEN"] = "123456:testing"
import bot


class Startup(unittest.IsolatedAsyncioTestCase):
    async def test_rich_retries_only_connection_setup_once(self):
        ok = httpx.Response(200, json={"ok": True, "result": 123})
        for failure, files in ((httpx.ConnectError, None), (httpx.ConnectTimeout, {"img": b"data"})):
            with (patch.object(bot.rich.http, "post", side_effect=[failure("reset"), ok]) as post,
                  patch("tgrich.asyncio.sleep", new_callable=AsyncMock) as sleep):
                self.assertEqual(await bot.rich.call("sendRichMessage", files=files, chat_id=3), 123)
                self.assertEqual(post.await_count, 2)
                self.assertEqual(post.await_args_list[0], post.await_args_list[1])
                sleep.assert_awaited_once_with(1)
        for failure, attempts in ((httpx.ConnectError, 2), (httpx.ReadTimeout, 1), (httpx.WriteError, 1)):
            with (patch.object(bot.rich.http, "post", side_effect=failure("offline")) as post,
                  patch("tgrich.asyncio.sleep", new_callable=AsyncMock), self.assertRaises(failure)):
                await bot.rich.call("sendMessage", chat_id=3)
            self.assertEqual(post.await_count, attempts)

    async def test_transient_errors_backoff_and_retry_after(self):
        request = AsyncMock(side_effect=[
            TelegramNetworkError(GetMe(), "Connection reset by peer"),
            TelegramServerError(GetMe(), "Bad Gateway"),
            TelegramRetryAfter(GetMe(), "slow down", retry_after=72),
            *[TimeoutError() for _ in range(5)], "online",
        ])
        with patch("bot.asyncio.sleep", new_callable=AsyncMock) as sleep, self.assertLogs(level="WARNING"):
            self.assertEqual(await bot.startup_request("getMe", request), "online")
        self.assertEqual(sleep.await_args_list, [call(i) for i in [2, 4, 73, 8, 16, 32, 60, 60]])

    async def test_invalid_token_is_not_retried(self):
        request = AsyncMock(side_effect=TelegramUnauthorizedError(GetMe(), "Unauthorized"))
        with self.assertRaises(TelegramUnauthorizedError):
            await bot.startup_request("getMe", request)
        request.assert_awaited_once()

    async def test_menu_failure_does_not_block_polling(self):
        api, dispatcher = MagicMock(), MagicMock()
        api.me = AsyncMock(side_effect=[TelegramNetworkError(GetMe(), "temporary failure"), True])
        api.delete_webhook = AsyncMock(side_effect=[TimeoutError(), True])
        api.set_my_commands = AsyncMock(side_effect=TelegramNetworkError(
            SetMyCommands(commands=[]), "ClientConnectorError: Connection reset by peer"))
        api.set_chat_menu_button = AsyncMock(side_effect=TelegramBadRequest(GetMe(), "invalid menu"))
        api.session.close = AsyncMock()
        retrying_menu = asyncio.Event()
        stopped = asyncio.Event()

        async def sleep(delay):
            if api.set_my_commands.await_count:
                retrying_menu.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

        async def polling(*args, **kwargs):
            await asyncio.wait_for(retrying_menu.wait(), timeout=1)
            self.assertFalse(stopped.is_set())

        dispatcher.start_polling = AsyncMock(side_effect=polling)
        with (patch.object(bot, "bot", api), patch.object(bot, "dp", dispatcher),
              patch.object(bot, "ADMINS", set()), patch.object(bot.db, "init", new_callable=AsyncMock) as init,
              patch.object(bot.db, "close", new_callable=AsyncMock) as close,
              patch.object(bot.rich.http, "aclose", new_callable=AsyncMock),
              patch.object(bot.userbot.reader, "close", new_callable=AsyncMock),
              patch.object(bot.battle, "worker", new_callable=AsyncMock) as battles,
              patch.object(bot.linkcheck, "worker", new_callable=AsyncMock) as links,
              patch("bot.asyncio.sleep", side_effect=sleep), self.assertLogs(level="WARNING")):
            await asyncio.wait_for(bot.main(), timeout=3)
        init.assert_awaited_once()
        close.assert_awaited_once()
        api.session.close.assert_awaited_once()
        self.assertTrue(stopped.is_set())
        self.assertEqual(api.me.await_count, 2)
        self.assertEqual(api.delete_webhook.await_args_list, [call(drop_pending_updates=False)] * 2)
        api.set_chat_menu_button.assert_awaited_once()
        dispatcher.start_polling.assert_awaited_once()
        battles.assert_awaited_once()
        links.assert_awaited_once()

    async def test_optional_call_recovers(self):
        request = AsyncMock(side_effect=[TelegramNetworkError(GetMe(), "reset"), True])
        with patch("bot.asyncio.sleep", new_callable=AsyncMock), self.assertLogs(level="WARNING"):
            self.assertTrue(await bot.startup_request("setMyCommands", request, optional=True, commands=[]))
        self.assertEqual(request.await_args_list, [call(commands=[]), call(commands=[])])
