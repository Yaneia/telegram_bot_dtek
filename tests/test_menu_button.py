"""Tests for BotFather / MenuButtonWebApp helpers and Mini App botUsername config."""

import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from bot.handlers.keyboards import (
    BTN_TMA,
    MenuButtonWebApp,
    WebAppInfo,
    build_botfather_webapp_url,
    build_menu_button,
    build_reply_menu_keyboard,
    sync_chat_menu_button,
)


class TestMenuButton(unittest.IsolatedAsyncioTestCase):
    def test_build_botfather_webapp_url_appends_and_normalizes_username(self) -> None:
        self.assertEqual(
            build_botfather_webapp_url("https://yaneia.github.io/telegram_bot_dtek", "@my_bot"),
            "https://yaneia.github.io/telegram_bot_dtek?bot=my_bot",
        )
        self.assertEqual(
            build_botfather_webapp_url("https://example.com/app?v=1&bot=old", "new_bot"),
            "https://example.com/app?v=1&bot=new_bot",
        )
        self.assertEqual(
            build_botfather_webapp_url("https://example.com/app", None),
            "https://example.com/app",
        )

    def test_build_menu_button_constructs_webapp_menu_button(self) -> None:
        btn = build_menu_button("https://yaneia.github.io/telegram_bot_dtek")
        self.assertIsInstance(btn, MenuButtonWebApp)
        self.assertEqual(btn.text, "Open")
        self.assertIsInstance(btn.web_app, WebAppInfo)
        self.assertEqual(btn.web_app.url, "https://yaneia.github.io/telegram_bot_dtek")

    def test_reply_menu_keyboard_excludes_mini_app_button(self) -> None:
        kb = build_reply_menu_keyboard("https://yaneia.github.io/telegram_bot_dtek", is_group=False)
        self.assertIsNotNone(kb)
        button_texts = [btn.text for row in kb.keyboard for btn in row]
        self.assertNotIn(BTN_TMA, button_texts)

    async def test_sync_chat_menu_button_global_and_per_chat(self) -> None:
        bot = AsyncMock()
        bot.set_chat_menu_button = AsyncMock(return_value=True)

        ok_global = await sync_chat_menu_button(bot, "https://example.com/app")
        self.assertTrue(ok_global)
        self.assertEqual(bot.set_chat_menu_button.call_count, 1)
        self.assertNotIn("chat_id", bot.set_chat_menu_button.call_args.kwargs)

        ok_chat = await sync_chat_menu_button(bot, "https://example.com/app#p=abc", chat_id=42)
        self.assertTrue(ok_chat)
        self.assertEqual(bot.set_chat_menu_button.call_args.kwargs["chat_id"], 42)

    async def test_sync_chat_menu_button_handles_api_error(self) -> None:
        bot = AsyncMock()
        bot.set_chat_menu_button = AsyncMock(side_effect=RuntimeError("Telegram API error"))

        ok = await sync_chat_menu_button(bot, "https://example.com/app", chat_id=42)
        self.assertFalse(ok)

    def test_miniapp_html_supports_bot_query_param_and_default_username(self) -> None:
        html = Path("docs/index.html").read_text(encoding="utf-8")
        self.assertIn("botUsername: 'dtek_tracker_bot'", html)
        self.assertIn("searchParams.get('bot')", html)
