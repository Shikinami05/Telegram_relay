import asyncio
import json
import logging
import os
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

os.environ["TG_BOT_SKIP_DOTENV"] = "1"
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("ADMIN_IDS", "1,2")

import app

warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated.*",
    category=Warning,
)
from fastapi.testclient import TestClient


class BotDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        app.DB_PATH = Path(self.temp_dir.name) / "test.db"
        app.DB_BACKUP_DIR = Path(self.temp_dir.name) / "backups"
        app.MESSAGE_RETENTION_DAYS = 0
        app.USER_RATE_LIMIT_COUNT = 2
        app.USER_RATE_LIMIT_WINDOW_SECONDS = 60
        app.USER_RATE_LIMIT_COOLDOWN_SECONDS = 300
        app.init_db()
        patches = [
            patch.object(app, "SETTINGS", replace(app.SETTINGS, spam_rules_enabled=False,
                         bot_token="test-token", webhook_secret="test-secret",
                         admin_ids=frozenset({1, 2}), owner_ids=frozenset({1}))),
            patch.object(app, "ADMIN_IDS", {1, 2}),
            patch.object(app, "OWNER_IDS", {1}),
            patch.object(app, "WEBHOOK_SECRET", "test-secret"),
            patch.object(app, "BOT_TOKEN", "test-token"),
            patch.object(app, "API_BASE", "https://api.telegram.org/bottest-token"),
            patch.object(app, "send_admin_reply_status", AsyncMock()),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_failed_update_can_retry_but_done_update_cannot(self) -> None:
        self.assertEqual(app.claim_update(100), "claimed")
        self.assertEqual(app.claim_update(100), "processing")

        app.fail_update(100, "temporary failure")
        self.assertEqual(app.claim_update(100), "claimed")

        app.finish_update(100)
        self.assertEqual(app.claim_update(100), "done")

    def test_interrupted_update_and_deliveries_recover_without_blind_replay(
        self,
    ) -> None:
        self.assertEqual(app.claim_update(101), "claimed")
        app.db_execute(
            """
            INSERT INTO admin_reply_deliveries (
                admin_chat_id, admin_message_id, admin_id,
                user_chat_id, route, status
            ) VALUES (1, 10, 1, 20, 'reply', 'sending')
            """
        )

        app.recover_interrupted_work()

        self.assertEqual(app.claim_update(101), "claimed")
        reply = app.db_fetchone(
            "SELECT status FROM admin_reply_deliveries "
            "WHERE admin_chat_id = 1 AND admin_message_id = 10"
        )
        self.assertEqual(reply["status"], "unknown")

    def test_retention_removes_expired_prompts_and_only_stale_user_previews(self):
        for user in (41, 42):
            app.upsert_user({"id": user}, "private preview")
            app.add_message_log(user, "user", user, "preview")
        app.db_execute("UPDATE message_logs SET created_at='2000-01-01' WHERE chat_id=41")
        app.add_message_log(41, "admin", 1, "recent reply")
        for user in (1, 2):
            app.moderation_repository.begin_config_input(app.DB_PATH, user, 100, "key")
        app.db_execute("UPDATE admin_config_inputs SET expires_at=0 WHERE admin_id=1")
        app.purge_expired_data()
        self.assertEqual([r[0] for r in app.db_fetchall("SELECT admin_id FROM admin_config_inputs")], [2])
        self.assertEqual(app.db_fetchone("SELECT last_message FROM users WHERE chat_id=41")[0], "private preview")
        with patch.object(app, "MESSAGE_RETENTION_DAYS", 30):
            app.purge_expired_data()
        self.assertEqual([r[0] for r in app.db_fetchall("SELECT last_message FROM users ORDER BY chat_id")],
                         ["", "private preview"])

    def test_startup_snapshot_precedes_purge_and_failed_backup_skips_purge(self):
        app.add_message_log(41, "user", 41, "before cleanup")
        app.db_execute("UPDATE message_logs SET created_at='2000-01-01'")
        with patch.object(app, "DB_BACKUP_ENABLED", True), patch.object(app, "MESSAGE_RETENTION_DAYS", 30):
            with patch.object(app, "backup_database", side_effect=OSError("test")), \
                 self.assertLogs("tg_bot", level="ERROR"), TestClient(app.app):
                self.assertTrue(app.get_history(41))
            with TestClient(app.app) as client:
                self.assertEqual(client.get("/healthz").json()["backup_task"], "ok")
                self.assertFalse(app.get_history(41))
                with patch.object(app, "backup_task", None):
                    self.assertEqual(client.get("/healthz").status_code, 503)
            backup = next(app.DB_BACKUP_DIR.glob("bot-*.db"))
            self.assertEqual(app.database.fetchone(backup, "SELECT text FROM message_logs")[0], "before cleanup")
        with patch.object(app, "DB_BACKUP_ENABLED", False), TestClient(app.app) as client:
            self.assertEqual(client.get("/healthz").json()["backup_task"], "disabled")

    def test_runtime_backup_replace_failure_preserves_previous_snapshot(self):
        with patch.object(app, "DB_BACKUP_ENABLED", True), patch.object(app, "datetime") as clock:
            clock.now.return_value.strftime.return_value = "fixed"
            backup = app.backup_database()
            contents = backup.read_bytes()
            app.add_message_log(41, "user", 41, "next")
            with patch.object(Path, "replace", side_effect=OSError("replace failed")), self.assertRaises(OSError):
                app.backup_database()
            self.assertEqual(backup.read_bytes(), contents)
            self.assertFalse(list(app.DB_BACKUP_DIR.glob("*.tmp")))

    def test_retention_cleanup_keeps_active_delivery_work(self) -> None:
        old_timestamp = "2000-01-01 00:00:00"
        for update_id, status in ((301, "sent"), (302, "pending")):
            app.db_execute(
                """
                INSERT INTO inbound_events (
                    update_id, chat_id, message_id, event_type, created_at
                ) VALUES (?, ?, ?, 'message', ?)
                """,
                (update_id, update_id, update_id, old_timestamp),
            )
            app.db_execute(
                """
                INSERT INTO admin_deliveries (
                    update_id, user_chat_id, source_message_id,
                    admin_chat_id, delivery_kind, title, content_summary,
                    status, updated_at, created_at
                ) VALUES (?, ?, ?, 1, 'notification', 'title', 'content', ?, ?, ?)
                """,
                (
                    update_id,
                    update_id,
                    update_id,
                    status,
                    old_timestamp,
                    old_timestamp,
                ),
            )
        app.db_execute(
            """
            INSERT INTO admin_reply_deliveries (
                admin_chat_id, admin_message_id, admin_id,
                user_chat_id, route, status, updated_at, created_at
            ) VALUES (1, 401, 1, 301, 'reply', 'sent', ?, ?)
            """,
            (old_timestamp, old_timestamp),
        )

        with patch.object(app, "MESSAGE_RETENTION_DAYS", 180):
            app.purge_expired_data()

        self.assertIsNone(
            app.db_fetchone("SELECT 1 FROM inbound_events WHERE update_id = 301")
        )
        self.assertIsNone(
            app.db_fetchone(
                "SELECT 1 FROM admin_deliveries WHERE update_id = 301"
            )
        )
        self.assertIsNone(
            app.db_fetchone(
                "SELECT 1 FROM admin_reply_deliveries WHERE admin_message_id = 401"
            )
        )
        self.assertIsNotNone(
            app.db_fetchone("SELECT 1 FROM inbound_events WHERE update_id = 302")
        )
        self.assertIsNotNone(
            app.db_fetchone(
                "SELECT 1 FROM admin_deliveries WHERE update_id = 302"
            )
        )

    def test_legacy_schema_migrates_without_data_loss(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{app.DB_PATH}{suffix}").unlink(missing_ok=True)

        conn = sqlite3.connect(app.DB_PATH)
        try:
            conn.execute(
                """
                CREATE TABLE message_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    sender_type TEXT NOT NULL,
                    sender_id INTEGER NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE pending_broadcasts (
                    id TEXT PRIMARY KEY,
                    admin_id INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE processed_updates (
                    update_id INTEGER PRIMARY KEY,
                    processed_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                "INSERT INTO message_logs (chat_id, sender_type, sender_id, text) "
                "VALUES (1, 'user', 1, 'legacy message')"
            )
            conn.execute("INSERT INTO processed_updates (update_id) VALUES (99)")
            conn.commit()
        finally:
            conn.close()

        app.init_db()

        message = app.db_fetchone("SELECT text FROM message_logs WHERE chat_id = 1")
        update = app.db_fetchone(
            "SELECT status, updated_at FROM processed_updates WHERE update_id = 99"
        )
        broadcast_columns = {
            row["name"] for row in app.db_fetchall("PRAGMA table_info(pending_broadcasts)")
        }
        conversation_columns = {
            row["name"] for row in app.db_fetchall("PRAGMA table_info(conversations)")
        }
        self.assertEqual(message["text"], "legacy message")
        self.assertEqual(update["status"], "done")
        self.assertIsNotNone(update["updated_at"])
        self.assertIn("status", broadcast_columns)
        self.assertIn("last_inbound_seq", conversation_columns)
        self.assertIn("last_read_seq", conversation_columns)
        self.assertIn("unread_count", conversation_columns)
        self.assertIn("last_user_message_at", conversation_columns)
        self.assertIsNotNone(
            app.db_fetchone(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name = 'admin_audit_logs'"
            )
        )

    def test_rate_limit_only_notifies_when_cooldown_starts(self) -> None:
        self.assertEqual(app.check_user_rate_limit(10), (True, False, 0))
        self.assertEqual(app.check_user_rate_limit(10), (True, False, 0))

        allowed, should_notify, retry_after = app.check_user_rate_limit(10)
        self.assertFalse(allowed)
        self.assertTrue(should_notify)
        self.assertEqual(retry_after, 300)

        allowed, should_notify, retry_after = app.check_user_rate_limit(10)
        self.assertFalse(allowed)
        self.assertFalse(should_notify)
        self.assertGreater(retry_after, 0)

    def test_edited_message_updates_history_and_current_message_can_be_excluded(self) -> None:
        app.add_message_log(20, "user", 20, "first", telegram_message_id=1)
        app.add_message_log(20, "user", 20, "old text", telegram_message_id=2)

        self.assertTrue(app.update_user_message_log(20, 2, "new text"))
        previous_history = app.format_history(20, exclude_message_id=2)
        full_history = app.format_history(20)

        self.assertIn("first", previous_history)
        self.assertNotIn("new text", previous_history)
        self.assertIn("new text", full_history)
        self.assertIn("已編輯", full_history)


    def test_expired_persistent_reply_state_is_deleted_before_routing(self) -> None:
        app.set_admin_state(1, 31)
        app.db_execute(
            "UPDATE admin_states "
            "SET updated_at = datetime('now', '-2 minutes') "
            "WHERE admin_id = ?",
            (1,),
        )

        with patch.object(app, "ADMIN_REPLY_STATE_TTL_SECONDS", 60):
            self.assertIsNone(app.get_admin_state(1))

        self.assertIsNone(
            app.db_fetchone("SELECT 1 FROM admin_states WHERE admin_id = ?", (1,))
        )

    def test_message_links_survive_database_reinitialization(self) -> None:
        app.add_message_link(
            user_chat_id=200,
            user_message_id=15,
            admin_chat_id=1,
            admin_message_id=500,
            direction="user_to_admin",
            link_kind="notification",
        )

        app.init_db()

        link = app.get_message_link(1, 500)
        self.assertIsNotNone(link)
        self.assertEqual(int(link["user_chat_id"]), 200)
        self.assertEqual(int(link["user_message_id"]), 15)
        self.assertEqual(link["direction"], "user_to_admin")

    def test_existing_admin_message_link_cannot_be_remapped(self) -> None:
        app.add_message_link(
            user_chat_id=200,
            user_message_id=15,
            admin_chat_id=1,
            admin_message_id=501,
            direction="user_to_admin",
            link_kind="notification",
        )

        with self.assertRaises(RuntimeError):
            app.add_message_link(
                user_chat_id=999,
                user_message_id=99,
                admin_chat_id=1,
                admin_message_id=501,
                direction="user_to_admin",
                link_kind="notification",
            )

        link = app.get_message_link(1, 501)
        self.assertEqual(int(link["user_chat_id"]), 200)

    def test_notification_records_text_and_media_message_links(self) -> None:
        user = {"id": 201, "username": "mapped_user", "first_name": "Mapped"}
        source_message = {
            "from": user,
            "chat": {"id": 201, "type": "private"},
            "message_id": 16,
            "photo": [{"file_id": "photo"}],
            "caption": "mapped photo",
        }
        send = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=600)
        )
        copy = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=601)
        )

        with (
            patch.object(app, "ADMIN_IDS", {1}),
            patch.object(app, "send_message", send),
            patch.object(app, "copy_message", copy),
        ):
            self.assertTrue(
                app.persist_user_event(
                    2001,
                    user,
                    app.message_content(source_message),
                    source_message,
                    event_type="message",
                    title="收到用户消息",
                )
            )
            first_delivery = app.claim_next_admin_delivery()
            asyncio.run(app.process_admin_delivery(first_delivery))
            second_delivery = app.claim_next_admin_delivery()
            asyncio.run(app.process_admin_delivery(second_delivery))

        notification_link = app.get_message_link(1, 600)
        content_link = app.get_message_link(1, 601)
        self.assertEqual(int(notification_link["user_chat_id"]), 201)
        self.assertEqual(notification_link["link_kind"], "notification")
        self.assertEqual(int(content_link["user_chat_id"]), 201)
        self.assertEqual(content_link["link_kind"], "content")

    def test_native_reply_uses_mapping_instead_of_stale_reply_state(self) -> None:
        app.set_admin_state(1, 100)
        app.add_message_link(
            user_chat_id=202,
            user_message_id=20,
            admin_chat_id=1,
            admin_message_id=700,
            direction="user_to_admin",
            link_kind="notification",
        )
        message = {
            "from": {"id": 1},
            "chat": {"id": 1, "type": "private"},
            "message_id": 701,
            "text": "reply to mapped user",
            "reply_to_message": {"message_id": 700},
        }
        copy = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=21)
        )
        send = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=702)
        )

        with (
            patch.object(app, "copy_message", copy),
            patch.object(app, "send_message", send),
        ):
            asyncio.run(app.handle_admin_message(message, 2101))
            asyncio.run(app.handle_admin_message(message, 2101))

        self.assertEqual(copy.await_args.args[0], 202)
        self.assertEqual(copy.await_count, 1)
        self.assertIsNone(app.get_admin_state(1))
        reply_link = app.get_message_link(1, 701)
        self.assertEqual(int(reply_link["user_chat_id"]), 202)
        self.assertEqual(reply_link["direction"], "admin_to_user")
        delivery = app.db_fetchone(
            "SELECT status FROM admin_reply_deliveries "
            "WHERE admin_chat_id = ? AND admin_message_id = ?",
            (1, 701),
        )
        self.assertEqual(delivery["status"], "sent")

    def test_unmapped_native_reply_never_falls_back_to_stale_state(self) -> None:
        app.set_admin_state(1, 203)
        message = {
            "from": {"id": 1},
            "chat": {"id": 1, "type": "private"},
            "message_id": 801,
            "text": "must not be sent",
            "reply_to_message": {"message_id": 800},
        }
        copy = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=22)
        )
        send = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=802)
        )

        with (
            patch.object(app, "copy_message", copy),
            patch.object(app, "send_message", send),
        ):
            asyncio.run(app.handle_admin_message(message))

        copy.assert_not_awaited()
        self.assertIsNone(app.get_admin_state(1))
        self.assertIn("無法辨識回覆對象", send.await_args.args[1])

    def test_uncertain_admin_reply_is_not_automatically_replayed(self) -> None:
        app.add_message_link(
            user_chat_id=206,
            user_message_id=30,
            admin_chat_id=1,
            admin_message_id=810,
            direction="user_to_admin",
            link_kind="notification",
        )
        message = {
            "from": {"id": 1},
            "chat": {"id": 1, "type": "private"},
            "message_id": 811,
            "text": "do not replay blindly",
            "reply_to_message": {"message_id": 810},
        }
        copy = AsyncMock(
            return_value=app.TelegramSendResult(
                ok=False,
                description="network result unknown",
            )
        )
        send = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=812)
        )

        with (
            patch.object(app, "copy_message", copy),
            patch.object(app, "send_message", send),
        ):
            asyncio.run(app.handle_admin_message(message, 2102))
            asyncio.run(app.handle_admin_message(message, 2102))

        self.assertEqual(copy.await_count, 1)
        delivery = app.db_fetchone(
            "SELECT status, last_error FROM admin_reply_deliveries "
            "WHERE admin_chat_id = ? AND admin_message_id = ?",
            (1, 811),
        )
        self.assertEqual(delivery["status"], "unknown")
        self.assertIn("network result unknown", delivery["last_error"])
        self.assertIn("投遞結果不確定", send.await_args.args[1])

    def test_inbound_event_and_admin_outbox_are_idempotent(self) -> None:
        user = {"id": 207, "username": "once", "first_name": "Once"}
        source_message = {
            "from": user,
            "chat": {"id": 207, "type": "private"},
            "message_id": 40,
            "photo": [{"file_id": "photo"}],
            "caption": "persist once",
        }

        with patch.object(app, "ADMIN_IDS", {1, 2}):
            first = app.persist_user_event(
                2103,
                user,
                app.message_content(source_message),
                source_message,
                event_type="message",
                title="收到用户消息",
            )
            duplicate = app.persist_user_event(
                2103,
                user,
                app.message_content(source_message),
                source_message,
                event_type="message",
                title="收到用户消息",
            )

        self.assertTrue(first)
        self.assertFalse(duplicate)
        self.assertEqual(
            int(app.db_fetchone("SELECT COUNT(*) AS count FROM inbound_events")["count"]),
            1,
        )
        self.assertEqual(
            int(app.db_fetchone("SELECT COUNT(*) AS count FROM message_logs")["count"]),
            1,
        )
        self.assertEqual(
            int(app.db_fetchone("SELECT COUNT(*) AS count FROM admin_deliveries")["count"]),
            4,
        )
        conversation = app.get_conversation(207)
        self.assertEqual(int(conversation["unread_count"]), 1)

    def test_unknown_admin_outbox_delivery_requires_manual_retry(self) -> None:
        user = {"id": 208, "first_name": "Retry"}
        source_message = {
            "from": user,
            "chat": {"id": 208, "type": "private"},
            "message_id": 41,
            "text": "uncertain notification",
        }
        with patch.object(app, "ADMIN_IDS", {1}):
            self.assertTrue(
                app.persist_user_event(
                    2104,
                    user,
                    app.message_content(source_message),
                    source_message,
                    event_type="message",
                    title="收到用户消息",
                )
            )

        delivery = app.claim_next_admin_delivery()
        unknown_result = app.TelegramSendResult(
            ok=False,
            description="connection closed before response",
        )
        self.assertEqual(
            app.defer_or_fail_admin_delivery(delivery, unknown_result),
            "unknown",
        )
        failed_delivery = app.claim_unalerted_admin_delivery()
        self.assertEqual(int(failed_delivery["id"]), int(delivery["id"]))

        with (
            patch.object(app, "OWNER_IDS", {1}),
            patch.object(app, "send_message", new=AsyncMock(return_value=False)),
        ):
            alerted = asyncio.run(app.alert_admin_delivery_failure(failed_delivery))
        self.assertFalse(alerted)
        app.defer_admin_delivery_alert(failed_delivery)
        alert_state = app.db_fetchone(
            "SELECT alerted_at, alert_attempts, alert_next_attempt_at "
            "FROM admin_deliveries WHERE id = ?",
            (delivery["id"],),
        )
        self.assertIsNone(alert_state["alerted_at"])
        self.assertEqual(int(alert_state["alert_attempts"]), 1)
        self.assertGreater(int(alert_state["alert_next_attempt_at"]), int(time.time()))
        self.assertIsNone(app.claim_unalerted_admin_delivery())

        self.assertEqual(app.retry_admin_delivery(int(delivery["id"])), "pending")
        retried = app.claim_next_admin_delivery()
        self.assertEqual(int(retried["id"]), int(delivery["id"]))
        self.assertEqual(retried["status"], "sending")

    def test_server_errors_are_not_automatically_replayed(self) -> None:
        user = {"id": 209, "first_name": "Uncertain"}
        source_message = {
            "from": user,
            "chat": {"id": 209, "type": "private"},
            "message_id": 42,
            "text": "server error",
        }
        with patch.object(app, "ADMIN_IDS", {1}):
            self.assertTrue(
                app.persist_user_event(
                    2105,
                    user,
                    app.message_content(source_message),
                    source_message,
                    event_type="message",
                    title="收到用户消息",
                )
            )

        delivery = app.claim_next_admin_delivery()
        server_error = app.TelegramSendResult(
            ok=False,
            status_code=502,
            description="bad gateway",
        )
        self.assertEqual(
            app.defer_or_fail_admin_delivery(delivery, server_error),
            "unknown",
        )
        self.assertIsNone(app.claim_next_admin_delivery())

        self.assertEqual(
            app.prepare_admin_reply_delivery(2106, 1, 1, 99, 209, "reply"),
            "pending",
        )
        self.assertTrue(app.mark_admin_reply_sending(1, 99))
        app.fail_admin_reply_delivery(1, 99, server_error)
        reply = app.db_fetchone(
            "SELECT status FROM admin_reply_deliveries "
            "WHERE admin_chat_id = 1 AND admin_message_id = 99"
        )
        self.assertEqual(reply["status"], "unknown")


    def test_requested_media_types_have_explicit_summaries(self) -> None:
        cases = (
            ({"text": "hello"}, "text", "hello"),
            ({"photo": [{}], "caption": "photo"}, "photo", "[圖片] photo"),
            ({"video": {}, "caption": "video"}, "video", "[影片] video"),
            (
                {"document": {"file_name": "a.txt"}, "caption": "doc"},
                "document",
                "[檔案] a.txt doc",
            ),
            ({"audio": {}, "caption": "audio"}, "audio", "[音訊] audio"),
            ({"voice": {}, "caption": "voice"}, "voice", "[語音] voice"),
            (
                {"animation": {}, "caption": "animation"},
                "animation",
                "[動畫] animation",
            ),
            ({"sticker": {"emoji": "ok"}}, "sticker", "[貼圖] ok"),
            ({"location": {"latitude": 1, "longitude": 2}}, "location", "[位置]"),
            (
                {"contact": {"first_name": "Example", "last_name": "User"}},
                "contact",
                "[聯絡人] Example User",
            ),
        )

        for message, expected_kind, expected_content in cases:
            with self.subTest(expected_kind=expected_kind):
                self.assertEqual(app.message_kind(message), expected_kind)
                self.assertEqual(app.message_content(message), expected_content)

    def test_requested_admin_media_types_are_copied_to_the_selected_user(self) -> None:
        app.set_admin_state(1, 205)
        payloads = (
            {"text": "text"},
            {"photo": [{}], "caption": "photo"},
            {"video": {}, "caption": "video"},
            {"document": {"file_name": "file.txt"}, "caption": "document"},
            {"audio": {}, "caption": "audio"},
            {"voice": {}, "caption": "voice"},
            {"animation": {}, "caption": "animation"},
            {"sticker": {"emoji": "ok"}},
            {"location": {"latitude": 1, "longitude": 2}},
            {"contact": {"first_name": "Example"}},
        )
        copy = AsyncMock(
            side_effect=[
                app.TelegramSendResult(ok=True, message_id=1000 + index)
                for index in range(len(payloads))
            ]
        )
        send = AsyncMock(
            return_value=app.TelegramSendResult(ok=True, message_id=2000)
        )

        with (
            patch.object(app, "copy_message", copy),
            patch.object(app, "send_message", send),
        ):
            for index, payload in enumerate(payloads, start=1):
                message = {
                    "from": {"id": 1},
                    "chat": {"id": 1, "type": "private"},
                    "message_id": 900 + index,
                    **payload,
                }
                asyncio.run(app.handle_admin_message(message))

        self.assertEqual(copy.await_count, len(payloads))
        self.assertTrue(
            all(call.args[0] == 205 for call in copy.await_args_list)
        )
        for index in range(1, len(payloads) + 1):
            link = app.get_message_link(1, 900 + index)
            self.assertEqual(int(link["user_chat_id"]), 205)



    def test_display_timezone_converts_utc_and_rejects_invalid_names(self) -> None:
        previous_timezone = app.DISPLAY_TIMEZONE
        try:
            app.DISPLAY_TIMEZONE = app.load_display_timezone("Asia/Hong_Kong")
            self.assertEqual(
                app.compact_timestamp("2026-07-26 00:15:00"),
                "2026-07-26 08:15",
            )
            self.assertEqual(
                app.compact_timestamp(
                    datetime(2026, 7, 26, 0, 15, tzinfo=timezone.utc)
                ),
                "2026-07-26 08:15",
            )
        finally:
            app.DISPLAY_TIMEZONE = previous_timezone

        with self.assertRaises(RuntimeError):
            app.load_display_timezone("Invalid/Timezone")
        with self.assertRaises(RuntimeError):
            app.load_display_timezone("")


    def test_queue_callback_reuses_the_current_message(self) -> None:
        callback = {
            "id": "queue-callback",
            "from": {"id": 1},
            "data": "queue:inbox",
            "message": {
                "message_id": 50,
                "chat": {"id": 1, "type": "private"},
            },
        }
        answer = AsyncMock(return_value=True)
        edit = AsyncMock(return_value=True)
        send = AsyncMock(return_value=True)
        with (
            patch.object(app, "answer_callback_query", answer),
            patch.object(app, "edit_message_text", edit),
            patch.object(app, "send_message", send),
        ):
            asyncio.run(app.handle_callback(callback))

        answer.assert_awaited_once_with("queue-callback")
        edit.assert_awaited_once()
        self.assertIn("<b>聊天 · 未讀留言</b>", edit.await_args.args[2])
        send.assert_not_awaited()

    def test_paginated_callbacks_require_admin_and_validate_ascii_page(self) -> None:
        show_queue = AsyncMock()
        answer = AsyncMock(return_value=True)
        callback = {
            "id": "queue-page-denied",
            "from": {"id": 999},
            "data": "queue:inbox:2",
            "message": {"chat": {"id": 999, "type": "private"}},
        }
        with (
            patch.object(app, "answer_callback_query", answer),
            patch.object(app, "show_conversation_queue", show_queue),
        ):
            asyncio.run(app.handle_callback(callback))

        answer.assert_awaited_once_with("queue-page-denied", "無權限")
        show_queue.assert_not_awaited()

        answer.reset_mock()
        callback.update(
            {
                "id": "queue-page-invalid",
                "from": {"id": 1},
                "data": "queue:inbox:１２",
                "message": {"chat": {"id": 1, "type": "private"}},
            }
        )
        with (
            patch.object(app, "answer_callback_query", answer),
            patch.object(app, "show_conversation_queue", show_queue),
        ):
            asyncio.run(app.handle_callback(callback))

        answer.assert_awaited_once_with("queue-page-invalid", "頁碼無效")
        show_queue.assert_not_awaited()

    def test_admin_ui_views_fit_telegram_limits(self) -> None:
        for chat_id in range(70, 80):
            app.db_execute(
                """
                INSERT INTO users (
                    chat_id, username, last_message
                ) VALUES (?, ?, ?)
                """,
                (chat_id, f"user_{chat_id}", "<long>" * 1000),
            )
            app.record_user_activity(chat_id)

        rows = app.get_conversation_queue("inbox")
        queue_text = app.format_conversation_queue("inbox", rows)
        queue_keyboard = app.conversation_queue_keyboard(
            rows,
            "inbox",
            viewer_admin_id=1,
        )
        recent_text = app.format_conversation_queue("all", app.get_conversation_queue("all"))

        self.assertLessEqual(len(queue_text), app.TELEGRAM_TEXT_LIMIT)
        self.assertLessEqual(len(recent_text), app.TELEGRAM_TEXT_LIMIT)
        for keyboard_row in queue_keyboard["inline_keyboard"]:
            for button in keyboard_row:
                self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)

    def test_blacklist_button_requires_confirmation(self) -> None:
        app.upsert_user({"id": 55, "first_name": "Alice"}, "hello")
        edit_patcher = patch.object(app, "edit_message_text", AsyncMock(return_value=False))
        edit_patcher.start()
        self.addCleanup(edit_patcher.stop)
        callback = {
            "id": "blacklist-callback",
            "from": {"id": 1},
            "data": "blacklist:55",
            "message": {
                "message_id": 60,
                "chat": {"id": 1, "type": "private"},
            },
        }
        answer = AsyncMock(return_value=True)
        send = AsyncMock(return_value=True)
        with (
            patch.object(app, "answer_callback_query", answer),
            patch.object(app, "send_message", send),
        ):
            asyncio.run(app.handle_callback(callback))

        self.assertFalse(app.is_blacklisted(55))
        confirmation_markup = send.await_args.kwargs["reply_markup"]
        self.assertEqual(
            confirmation_markup["inline_keyboard"][0][0]["callback_data"],
            "blacklist_confirm:55:all:1",
        )
        self.assertEqual(
            confirmation_markup["inline_keyboard"][0][0]["style"],
            "danger",
        )

        callback["id"] = "blacklist-confirm"
        callback["data"] = "blacklist_confirm:55"
        with (
            patch.object(app, "answer_callback_query", answer),
            patch.object(app, "send_message", send),
        ):
            asyncio.run(app.handle_callback(callback))

        self.assertTrue(app.is_blacklisted(55))


    def test_html_escape_limit_never_exceeds_budget(self) -> None:
        escaped = app.escape_html_limited("&" * 500, 100)
        self.assertLessEqual(len(escaped), 100)

    def test_inline_button_styles_are_semantic_and_validated(self) -> None:
        welcome_buttons = app.welcome_keyboard()["inline_keyboard"][0]
        self.assertEqual(welcome_buttons[0]["style"], "primary")
        self.assertNotIn("style", welcome_buttons[1])

        app.set_admin_state(1, 123)
        detail, exit_button = app.admin_dashboard_keyboard(1)["inline_keyboard"][0]
        self.assertEqual(exit_button["text"], "退出回覆")
        self.assertEqual(exit_button["style"], "danger")
        self.assertEqual(exit_button["callback_data"], "cancel:123")
        self.assertEqual(detail["callback_data"], "detail:123")

        with self.assertRaises(ValueError):
            app.inline_keyboard([[("Invalid", "invalid:1", "neon")]])
        with self.assertRaises(ValueError):
            app.inline_keyboard([[("Too", "many", "primary", "parts")]])


    def test_unsupported_summaries_use_traditional_chinese(self):
        for field, label in zip(("poll", "dice", "game", "invoice", "paid_media", "story", "checklist", "giveaway"),
                                ("投票", "骰子", "遊戲", "帳單", "付費媒體", "動態", "清單", "抽獎"), strict=True):
            self.assertEqual(app.message_content({field: {}}), f"[非文字訊息：{label}]")

    def test_command_normalization_and_welcome_positioning(self) -> None:
        self.assertEqual(app.normalize_command_text("/START@ExampleBot"), "/start")
        self.assertEqual(
            app.normalize_command_text("/reply@ExampleBot 123 hello"),
            "/reply 123 hello",
        )
        self.assertTrue(app.WELCOME_TEXT.startswith("<b>統一留言聊天入口</b>\n\n"))
        self.assertIn("不必另行私聊", app.WELCOME_TEXT)
        self.assertNotIn("審核", app.WELCOME_TEXT)
        self.assertNotIn("模型", app.WELCOME_TEXT)

    def test_telegram_http_errors_do_not_expose_bot_token(self) -> None:
        response = httpx.Response(
            403,
            json={"ok": False, "description": "Forbidden: bot was blocked"},
            request=httpx.Request(
                "POST",
                "https://api.telegram.org/bottest-token/sendMessage",
            ),
        )
        client = AsyncMock()
        client.post.return_value = response
        previous_client = app.telegram_client
        app.telegram_client = client
        try:
            with self.assertRaises(RuntimeError) as context:
                asyncio.run(app.tg("sendMessage", {"chat_id": 1, "text": "hello"}))
        finally:
            app.telegram_client = previous_client

        error = str(context.exception)
        self.assertNotIn("test-token", error)
        self.assertNotIn("api.telegram.org", error)
        self.assertIn("Forbidden: bot was blocked", error)
        self.assertTrue(logging.getLogger("httpx").disabled)
        self.assertTrue(logging.getLogger("httpcore").disabled)

    def test_dynamic_retry_limit_affects_send_and_copy_without_reimport(self):
        for method, args in ((app.send_message, (1, "test")), (app.copy_message, (1, 2, 3))):
            error = app.TelegramAPIError("sendMessage", 429, "limited", retry_after=2)
            with patch.object(app, "TELEGRAM_INLINE_RETRY_MAX_SECONDS", 0), \
                 patch.object(app, "tg", AsyncMock(side_effect=error)) as tg, \
                 patch.object(app.asyncio, "sleep", AsyncMock()) as sleep:
                self.assertFalse(asyncio.run(method(*args)))
                tg.assert_awaited_once()
                sleep.assert_not_awaited()

    def test_telegram_rate_limit_uses_retry_after(self) -> None:
        rate_limit_error = app.TelegramAPIError(
            "sendMessage",
            429,
            "Too Many Requests",
            retry_after=2,
        )
        tg_mock = AsyncMock(side_effect=[rate_limit_error, {"ok": True}])
        sleep_mock = AsyncMock()
        with (
            patch.object(app, "TELEGRAM_INLINE_RETRY_MAX_SECONDS", 5),
            patch.object(app, "tg", tg_mock),
            patch.object(app.asyncio, "sleep", sleep_mock),
        ):
            sent = asyncio.run(app.send_message(1, "hello"))

        self.assertTrue(sent)
        self.assertEqual(tg_mock.await_count, 2)
        sleep_mock.assert_awaited_once_with(2)

    def test_send_results_preserve_message_ids_and_error_types(self) -> None:
        app.set_admin_state(1, 123)
        tg_mock = AsyncMock(
            side_effect=[
                {
                    "ok": True,
                    "result": {"message_id": 301, "message_thread_id": 9},
                },
                {"ok": True, "result": {"message_id": 302}},
                app.TelegramAPIError(
                    "sendMessage",
                    403,
                    "Forbidden: bot was blocked",
                ),
            ]
        )
        with patch.object(app, "tg", tg_mock):
            sent = asyncio.run(
                app.send_message(
                    1,
                    "hello",
                    reply_markup=app.admin_dashboard_keyboard(1),
                )
            )
            copied = asyncio.run(app.copy_message(1, 2, 3))
            rejected = asyncio.run(app.send_message(1, "blocked"))

        self.assertTrue(sent)
        self.assertEqual(sent.message_id, 301)
        self.assertEqual(sent.message_thread_id, 9)
        sent_markup = tg_mock.await_args_list[0].args[1]["reply_markup"]
        sent_exit_button = sent_markup["inline_keyboard"][0][1]
        self.assertEqual(sent_exit_button["style"], "danger")
        self.assertEqual(copied.message_id, 302)
        self.assertFalse(rejected)
        self.assertEqual(rejected.status_code, 403)
        self.assertIn("封鎖", app.delivery_failure_message(rejected))

    def test_refreshing_unchanged_admin_view_is_not_an_error(self) -> None:
        tg_mock = AsyncMock(
            side_effect=app.TelegramAPIError(
                "editMessageText",
                400,
                "Bad Request: message is not modified",
            )
        )
        with patch.object(app, "tg", tg_mock):
            edited = asyncio.run(
                app.edit_message_text(
                    1,
                    50,
                    "<b>留言工作台</b>",
                    reply_markup=app.inline_keyboard(
                        [[("刷新", "admin:dashboard")]]
                    ),
                )
            )

        self.assertTrue(edited)


    def test_non_admin_cannot_execute_management_actions(self) -> None:
        callback = {
            "id": "callback-1",
            "from": {"id": 999},
            "data": "blacklist:55",
            "message": {"chat": {"id": 999, "type": "private"}},
        }
        answer = AsyncMock(return_value=True)
        with patch.object(app, "answer_callback_query", answer):
            asyncio.run(app.handle_callback(callback))

        self.assertFalse(app.is_blacklisted(55))
        self.assertFalse(
            asyncio.run(app.handle_admin_command(999, "/blacklist 55 forged"))
        )
        answer.assert_awaited_once_with("callback-1", "無權限")

    @unittest.skipUnless(os.name == "posix", "POSIX permission modes required")
    def test_database_and_backups_are_private(self) -> None:
        previous_enabled = app.DB_BACKUP_ENABLED
        app.DB_BACKUP_ENABLED = True
        try:
            backup_path = app.backup_database()
        finally:
            app.DB_BACKUP_ENABLED = previous_enabled

        self.assertIsNotNone(backup_path)
        self.assertEqual(stat.S_IMODE(app.DB_PATH.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(app.DB_BACKUP_DIR.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(backup_path.stat().st_mode), 0o600)

    def test_webhook_secret_health_and_update_retry_state(self) -> None:
        headers = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}
        with TestClient(app.app) as client:
            denied = client.post("/tg/webhook", json={"update_id": 200})
            self.assertEqual(denied.status_code, 403)

            unsupported = client.post(
                "/tg/webhook",
                content=b"{}",
                headers={
                    **headers,
                    "Content-Type": "text/plain",
                },
            )
            self.assertEqual(unsupported.status_code, 415)

            malformed = client.post(
                "/tg/webhook",
                content=b"{",
                headers={
                    **headers,
                    "Content-Type": "application/json",
                },
            )
            self.assertEqual(malformed.status_code, 400)

            with patch.object(app, "WEBHOOK_MAX_BODY_BYTES", 16):
                oversized = client.post(
                    "/tg/webhook",
                    content=b'{"update_id": 200}',
                    headers={
                        **headers,
                        "Content-Type": "application/json",
                    },
                )
            self.assertEqual(oversized.status_code, 413)

            first = client.post(
                "/tg/webhook", json={"update_id": 201}, headers=headers
            )
            duplicate = client.post(
                "/tg/webhook", json={"update_id": 201}, headers=headers
            )
            health = client.get("/healthz")

            self.assertEqual(first.status_code, 200)
            self.assertEqual(duplicate.status_code, 200)
            self.assertEqual(health.status_code, 200)
            self.assertTrue(health.json()["ok"])
            self.assertEqual(health.json()["version"], app.APP_VERSION)

            self.assertEqual(app.claim_update(203), "claimed")
            in_progress = client.post(
                "/tg/webhook", json={"update_id": 203}, headers=headers
            )
            self.assertEqual(in_progress.status_code, 503)

            failed = client.post(
                "/tg/webhook",
                json={"update_id": 202, "callback_query": {}},
                headers=headers,
            )
            retried = client.post(
                "/tg/webhook",
                json={"update_id": 202, "callback_query": {}},
                headers=headers,
            )
            self.assertEqual(failed.status_code, 500)
            self.assertEqual(retried.status_code, 500)

        row = app.db_fetchone(
            "SELECT status, attempts FROM processed_updates WHERE update_id = 202"
        )
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(int(row["attempts"]), 2)


if __name__ == "__main__":
    unittest.main()
