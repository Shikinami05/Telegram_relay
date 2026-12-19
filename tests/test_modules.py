import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tg_bot import database, keyboards
from tg_bot.config import load_settings
from tg_bot.models import TelegramSendResult
from tg_bot.repositories import (
    access,
    conversations,
    deliveries,
    inbound,
    messages,
    users,
)
from tg_bot.repositories import updates
from tg_bot.telegram import TelegramAPIError, request
from tg_bot.text import (escape_html_limited, html_to_plain_text, needs_full_text,
                         notification_preview, truncate_text, utf16_length)


class SettingsTests(unittest.TestCase):
    def test_skip_dotenv_bypasses_file_and_keeps_explicit_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "VERSION").write_text("1.0.0", encoding="ascii")
            (root / ".env").write_text("TELEGRAM_INLINE_RETRY_MAX_SECONDS=bad\n", encoding="ascii")
            env = {"BOT_TOKEN": "test", "WEBHOOK_SECRET": "secret", "ADMIN_IDS": "1", "TG_BOT_SKIP_DOTENV": "1"}
            with patch.dict(os.environ, env, clear=True):
                with patch("tg_bot.config.load_dotenv") as loader:
                    self.assertEqual(load_settings(root).telegram_inline_retry_max_seconds, 5)
                    loader.assert_not_called()
                del os.environ["TG_BOT_SKIP_DOTENV"]
                with self.assertRaisesRegex(RuntimeError, "TELEGRAM_INLINE_RETRY_MAX_SECONDS"):
                    load_settings(root)

    def test_key_validation_matches_configuration_editor_for_both_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "VERSION").write_text("1.0.0", encoding="ascii")
            env = {"BOT_TOKEN": "test", "WEBHOOK_SECRET": "secret", "ADMIN_IDS": "1"}
            for name in ("AI_API_KEY", "DEEPSEEK_API_KEY"):
                for invalid in ("abc", "sk-abc def", "a" * 257, "test/key"):
                    with patch.dict(os.environ, {**env, name: invalid}, clear=True):
                        with self.assertRaisesRegex(RuntimeError, name) as error:
                            load_settings(root)
                        self.assertNotIn(invalid, str(error.exception))
                with patch.dict(os.environ, {**env, name: "  sk-test.key_1  "}, clear=True):
                    self.assertEqual(load_settings(root).moderation_key, "sk-test.key_1")
            for provider, key in (("siliconflow", ""), ("deepseek", "sk-active-key")):
                with patch.dict(os.environ, {**env, "AI_PROVIDER": provider, "AI_API_KEY": key,
                                             "DEEPSEEK_API_KEY": "unused placeholder"}, clear=True):
                    self.assertEqual(load_settings(root).moderation_key, key)

    def test_valid_settings_are_typed_and_owner_defaults_to_admins(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            (base_dir / "VERSION").write_text("1.4.0\n", encoding="ascii")
            environment = {
                "BOT_TOKEN": "test-token",
                "WEBHOOK_SECRET": "test-secret",
                "ADMIN_IDS": "1,2",
                "DISPLAY_TIMEZONE": "UTC",
            }
            with patch.dict(os.environ, environment, clear=True):
                settings = load_settings(base_dir)

        self.assertEqual(settings.admin_ids, frozenset({1, 2}))
        self.assertEqual(settings.owner_ids, frozenset({1, 2}))
        self.assertEqual(settings.display_timezone.key, "UTC")
        self.assertEqual(settings.app_version, "1.4.0")
        self.assertEqual(settings.db_path, base_dir / "bot.db")
        self.assertEqual(settings.admin_reply_state_ttl_seconds, 1800)

    def test_missing_security_settings_fail_startup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            (base_dir / "VERSION").write_text("1.4.0\n", encoding="ascii")
            with patch.dict(os.environ, {"BOT_TOKEN": "test-token"}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "WEBHOOK_SECRET"):
                    load_settings(base_dir)

    def test_invalid_owner_id_does_not_expand_owner_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            (base_dir / "VERSION").write_text("1.4.0\n", encoding="ascii")
            environment = {
                "BOT_TOKEN": "test-token",
                "WEBHOOK_SECRET": "test-secret",
                "ADMIN_IDS": "1,2",
                "OWNER_IDS": "1,not-an-id",
            }
            with patch.dict(os.environ, environment, clear=True):
                with self.assertRaisesRegex(RuntimeError, "OWNER_IDS"):
                    load_settings(base_dir)

    def test_invalid_boolean_fails_instead_of_silently_disabling_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            (base_dir / "VERSION").write_text("1.4.0\n", encoding="ascii")
            environment = {
                "BOT_TOKEN": "test-token",
                "WEBHOOK_SECRET": "test-secret",
                "ADMIN_IDS": "1",
                "DB_BACKUP_ENABLED": "sometimes",
            }
            with patch.dict(os.environ, environment, clear=True):
                with self.assertRaisesRegex(RuntimeError, "DB_BACKUP_ENABLED"):
                    load_settings(base_dir)


class DatabaseModuleTests(unittest.TestCase):
    def test_album_migration_timeout_interruption_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            with database.connect(db) as conn:
                conn.execute("CREATE TABLE user_rate_limits(chat_id INTEGER PRIMARY KEY, window_started_at INTEGER, "
                             "message_count INTEGER, blocked_until INTEGER, last_notified_at INTEGER)")
                conn.execute("INSERT INTO user_rate_limits VALUES(50,100,1,0,0)")
                conn.commit()
            database.initialize(db)
            def rate(group, now):
                return access.check_message_rate_limit(db, 50, 5, 60, 60, group, now=now)
            self.assertEqual(rate("first", 101), (True, False, 0, True))
            self.assertEqual(rate("first", 102), (True, False, 0, False))
            self.assertEqual(rate("first", 120), (True, False, 0, True))
            self.assertEqual(rate(None, 121), (True, False, 0, True))
            self.assertEqual(rate("first", 122), (True, False, 0, True))
            self.assertEqual(rate("other", 123), (False, True, 60, False))
            self.assertEqual(rate("first", 124), (False, False, 59, False))

    def test_message_lookup_and_unread_indexes_survive_reinitialization(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "test.db"
            database.initialize(db)
            database.initialize(db)
            for name, columns in (
                ("idx_admin_deliveries_admin_message", ["admin_chat_id", "admin_message_id"]),
                ("idx_conversations_archived_unread", ["archived_at", "unread_count", "last_user_message_at"]),
            ):
                self.assertEqual([r["name"] for r in database.fetchall(db, f"PRAGMA index_info({name})")], columns)

    def test_message_link_survives_reconnect_and_admin_message_is_unique(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "bot.db"
            database.initialize(db_path)
            database.execute(
                db_path,
                """
                INSERT INTO message_links (
                    user_chat_id, user_message_id,
                    admin_chat_id, admin_message_id,
                    direction, link_kind
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (1001, 41, 2001, 91, "user_to_admin", "notification"),
            )

            row = database.fetchone(
                db_path,
                "SELECT user_chat_id, user_message_id FROM message_links "
                "WHERE admin_chat_id = ? AND admin_message_id = ?",
                (2001, 91),
            )
            self.assertIsNotNone(row)
            self.assertEqual((row["user_chat_id"], row["user_message_id"]), (1001, 41))

            with self.assertRaises(sqlite3.IntegrityError):
                database.execute(
                    db_path,
                    """
                    INSERT INTO message_links (
                        user_chat_id, user_message_id,
                        admin_chat_id, admin_message_id,
                        direction, link_kind
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (1002, 42, 2001, 91, "user_to_admin", "notification"),
                )

    def test_initialize_creates_operational_tables_and_indexes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "bot.db"
            database.initialize(db_path)
            with database.connect(db_path) as conn:
                objects = {
                    (row["type"], row["name"])
                    for row in conn.execute(
                        "SELECT type, name FROM sqlite_master "
                        "WHERE type IN ('table', 'index')"
                    )
                }

        self.assertIn(("table", "users"), objects)
        self.assertIn(("table", "message_links"), objects)
        self.assertIn(("table", "processed_updates"), objects)
        self.assertNotIn(("table", "pending_broadcasts"), objects)
        self.assertIn(("table", "moderation_rules"), objects)
        self.assertIn(("table", "inbound_events"), objects)
        self.assertIn(("table", "admin_deliveries"), objects)
        self.assertIn(("table", "admin_reply_deliveries"), objects)
        self.assertIn(("index", "idx_message_links_user_message"), objects)
        self.assertIn(("index", "idx_admin_deliveries_pending"), objects)
        self.assertIn(("index", "idx_admin_deliveries_alerts"), objects)
        self.assertIn(("index", "idx_admin_reply_deliveries_status"), objects)


class RepositoryModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "bot.db"
        database.initialize(self.db_path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_update_claim_is_persistent_and_idempotent(self) -> None:
        self.assertEqual(updates.claim(self.db_path, 100, 30), "claimed")
        self.assertEqual(updates.claim(self.db_path, 100, 30), "processing")
        updates.finish(self.db_path, 100)
        self.assertEqual(updates.claim(self.db_path, 100, 30), "done")

    def test_inbound_delivery_records_message_links_in_order(self) -> None:
        persisted = inbound.persist_event(
            self.db_path,
            101,
            {"id": 10, "username": "user"},
            "photo caption",
            10,
            20,
            event_type="message",
            title="收到用户消息",
            edited=False,
            admin_ids={200},
            include_content_delivery=True,
        )
        self.assertTrue(persisted)
        self.assertFalse(
            inbound.persist_event(
                self.db_path,
                101,
                {"id": 10},
                "duplicate",
                10,
                20,
                event_type="message",
                title="收到用户消息",
                edited=False,
                admin_ids={200},
                include_content_delivery=True,
            )
        )

        notification = deliveries.claim_next_admin(self.db_path, now=100)
        self.assertEqual(notification["delivery_kind"], "notification")
        deliveries.complete_admin(
            self.db_path,
            notification,
            TelegramSendResult(True, message_id=301),
        )
        content = deliveries.claim_next_admin(self.db_path, now=100)
        self.assertEqual(content["delivery_kind"], "content")
        deliveries.complete_admin(
            self.db_path,
            content,
            TelegramSendResult(True, message_id=302),
        )

        self.assertEqual(
            int(messages.find_link(self.db_path, 200, 301)["user_chat_id"]),
            10,
        )
        self.assertEqual(
            int(messages.find_link(self.db_path, 200, 302)["user_message_id"]),
            20,
        )
        self.assertIsNone(deliveries.claim_next_admin(self.db_path, now=100))

    def test_reply_selection_and_clear_are_consistent(self) -> None:
        conversations.record_user_activity(self.db_path, 10)
        conversations.set_admin_state(self.db_path, 200, 10)
        conversations.set_admin_state(self.db_path, 201, 11)
        self.assertIsNone(conversations.clear_admin_state(self.db_path, 200, 1800, 11))
        self.assertEqual(conversations.get_admin_state(self.db_path, 200, 1800), 10)
        self.assertEqual(conversations.get_admin_state(self.db_path, 201, 1800), 11)
        self.assertEqual(conversations.clear_admin_state(self.db_path, 200, 1800, 10), 10)


    def test_user_history_and_access_state_are_persistent(self) -> None:
        users.upsert(
            self.db_path,
            {"id": 10, "username": "before", "first_name": "User"},
            "first",
        )
        users.upsert(
            self.db_path,
            {"id": 10, "username": "after", "first_name": "User"},
            "second",
        )
        users.add_message_log(self.db_path, 10, "user", 10, "hello", 20)
        self.assertEqual(users.get(self.db_path, 10)["username"], "after")
        self.assertEqual(users.get_history(self.db_path, 10, 5)[0]["text"], "hello")

        self.assertEqual(
            access.check_rate_limit(self.db_path, 10, 1, 60, 30, now=100),
            (True, False, 0),
        )
        self.assertEqual(
            access.check_rate_limit(self.db_path, 10, 1, 60, 30, now=101),
            (False, True, 30),
        )
        access.blacklist(self.db_path, 10, 200, "spam")
        self.assertTrue(access.is_blacklisted(self.db_path, 10))
        self.assertEqual(access.list_blacklist(self.db_path)[0]["reason"], "spam")
        access.unblacklist(self.db_path, 10)
        self.assertFalse(access.is_blacklisted(self.db_path, 10))


class KeyboardModuleTests(unittest.TestCase):


    def test_pagination_buttons_are_stable(self) -> None:
        navigation = keyboards.pagination_navigation_row("queue:inbox", 2, 3)
        self.assertEqual(
            navigation,
            [
                ("上一頁", "queue:inbox:1"),
                ("第 2/3 頁", "queue:inbox:2"),
                ("下一頁", "queue:inbox:3"),
            ],
        )
    def test_unknown_button_style_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "unsupported inline button style"):
            keyboards.inline_keyboard([[('测试', 'test:1', 'neon')]])

    def test_callback_data_enforces_telegram_utf8_limit(self):
        for value in ("", "x" * 65, "字" * 22):
            with self.assertRaisesRegex(ValueError, "64 UTF-8 bytes"):
                keyboards.inline_keyboard([[("test", value)]])
        self.assertEqual(keyboards.inline_keyboard([[("test", "x" * 64)]])["inline_keyboard"][0][0]["callback_data"], "x" * 64)


class TelegramTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_successful_request_returns_api_payload(self) -> None:
        def handler(request_message: httpx.Request) -> httpx.Response:
            self.assertEqual(request_message.url.path, "/bot-token/getMe")
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            result = await request(
                client,
                "https://api.telegram.org/bot-token",
                "getMe",
                {},
            )

        self.assertEqual(result["result"]["id"], 1)

    async def test_retry_after_is_exposed_without_leaking_request_url(self) -> None:
        def handler(_: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                json={
                    "ok": False,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 4},
                },
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as client:
            with self.assertRaises(TelegramAPIError) as raised:
                await request(
                    client,
                    "https://example.invalid/bot-secret",
                    "sendMessage",
                    {},
                )

        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.retry_after, 4)
        self.assertNotIn("bot-secret", str(raised.exception))


class TextModuleTests(unittest.TestCase):
    def test_only_lossy_entities_and_visible_utf16_overflow_need_extra_copy(self):
        for kind in ("url", "mention", "hashtag", "email", "phone_number", "bot_command"):
            self.assertFalse(needs_full_text({"text": "visible", "entities": [{"type": kind}]}), kind)
        for kind in ("text_link", "text_mention", "spoiler", "bold", "italic", "underline", "strikethrough",
                     "code", "pre", "blockquote", "expandable_blockquote", "custom_emoji"):
            self.assertTrue(needs_full_text({"text": "rich", "entities": [{"type": kind}]}), kind)
        for text in ("<&" * 850, "\U0001f600" * 850):
            self.assertFalse(needs_full_text({"text": text}))
            self.assertEqual(html_to_plain_text(notification_preview(text)), text)
            self.assertTrue(needs_full_text({"text": text + "x"}))
            self.assertLessEqual(utf16_length(html_to_plain_text(notification_preview(text + "x"))), 1700)

    def test_html_and_length_helpers_preserve_telegram_limits(self) -> None:
        self.assertEqual(html_to_plain_text("<b>A &amp; B</b>"), "A & B")
        self.assertEqual(truncate_text("abcdef", 4), "abc…")
        escaped = escape_html_limited("<&abcdef", 8)
        self.assertLessEqual(len(escaped), 8)
        self.assertTrue(escaped.endswith("…"))

    def test_html_truncation_budgets_utf16_without_cutting_emoji_or_entities(self):
        self.assertEqual(utf16_length("\U0001f600"), 2)
        for text in ("\U0001f600" * 300, "<&" * 300, "\U0001f600<&" * 300):
            for limit in (0, 1, 2, 3, 10, 70, 300):
                escaped = escape_html_limited(text, limit)
                self.assertLessEqual(utf16_length(escaped), limit)
                self.assertNotIn("<", escaped)
                self.assertNotIn("&", escaped.replace("&amp;", "").replace("&lt;", "").replace("&gt;", ""))


if __name__ == "__main__":
    unittest.main()
