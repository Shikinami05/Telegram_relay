import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import httpx

os.environ["TG_BOT_SKIP_DOTENV"] = "1"
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("WEBHOOK_SECRET", "test-secret")
os.environ.setdefault("ADMIN_IDS", "1,2")

import app
from tg_bot import database
from tg_bot.admin_panel import INIT_DATA_MAX_AGE, verified_user_id
from tg_bot.config import ADMIN_PANEL_PATH, admin_panel_url
from tg_bot.repositories import access, inbound
from tg_bot.repositories import moderation


TEST_BOT_TOKEN = "synthetic-panel-token"


def signed_init_data(user_id, issued_at=None):
    fields = {
        "user": json.dumps({"id": user_id, "first_name": "測試 & 管理員"}, ensure_ascii=False),
        "auth_date": str(int(time.time()) if issued_at is None else issued_at),
        "query_id": "synthetic-query",
        "signature": "synthetic-signature-field",
    }
    data = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    key = hmac.new(b"WebAppData", TEST_BOT_TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, data.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class InitDataTests(unittest.TestCase):
    def test_fresh_signed_data_uses_numeric_id(self):
        self.assertEqual(verified_user_id(signed_init_data(2, 10000), TEST_BOT_TOKEN, now=10000), 2)

    def test_old_future_wrong_token_and_invalid_ids_are_rejected(self):
        now = 10000
        for raw, token in (
            (signed_init_data(1, now - INIT_DATA_MAX_AGE - 1), TEST_BOT_TOKEN),
            (signed_init_data(1, now + 31), TEST_BOT_TOKEN),
            (signed_init_data(1, now), "different-bot"),
            (signed_init_data(True, now), TEST_BOT_TOKEN),
            (signed_init_data("1", now), TEST_BOT_TOKEN),
            (signed_init_data(-1, now), TEST_BOT_TOKEN),
        ):
            with self.assertRaises(ValueError):
                verified_user_id(raw, token, now=now)

    def test_panel_url_reuses_only_valid_https_webhook_origin(self):
        self.assertEqual(admin_panel_url("https://bot.example.com:8443/tg/webhook"),
                         "https://bot.example.com:8443/tg/admin")
        for url in ("", "http://example.com/tg/webhook", "https://evil@example.com/tg/webhook",
                    "https://example.com:1234/tg/webhook", "https://example.com/tg/webhook?x=y",
                    "https://example.com/tg/admin", "https://exa\nmple.com/tg/webhook"):
            with self.subTest(url=url), self.assertRaises(RuntimeError):
                admin_panel_url(url)


class AdminPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.db"
        database.initialize(self.db)
        self.settings = replace(app.SETTINGS, admin_panel_url="https://bot.example.com:8443/tg/admin")
        for name, value in {
            "DB_PATH": self.db, "SETTINGS": self.settings, "BOT_TOKEN": TEST_BOT_TOKEN,
            "ADMIN_IDS": {1, 2}, "OWNER_IDS": {1},
        }.items():
            patcher = patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app), base_url="https://bot.example.com")
        self.addAsyncCleanup(self.client.aclose)

    def receive(self, chat_id=50):
        inbound.persist_event(self.db, 1000 + chat_id,
                              {"id": chat_id, "first_name": "測試聯絡人", "username": f"person{chat_id}"},
                              "private body not for the panel", chat_id, 10,
                              event_type="message", title="notification", edited=False,
                              admin_ids={1, 2}, include_content_delivery=False)

    def auth(self, user=2):
        return {"Authorization": "tma " + signed_init_data(user)}

    async def test_no_entry_or_routes_when_disabled(self):
        with patch.object(app, "SETTINGS", replace(self.settings, admin_panel_url="")), \
             patch.object(app, "present_admin_view", new_callable=AsyncMock) as render:
            await app.show_settings(1)
            keyboard = render.await_args.args[2]["inline_keyboard"]
            self.assertFalse(any("web_app" in button for row in keyboard for button in row))
            for suffix in ("", "/assets/panel.js", "/api/contacts", "/api/blacklist/50"):
                method = "PUT" if "blacklist" in suffix else "GET"
                self.assertEqual((await self.client.request(method, ADMIN_PANEL_PATH + suffix, headers=self.auth())).status_code, 404)

    async def test_assets_and_launcher_do_not_contain_credentials(self):
        with patch.object(app, "present_admin_view", new_callable=AsyncMock) as render:
            await app.show_settings(2)
            self.assertEqual(render.await_args.args[2]["inline_keyboard"][0][0]["web_app"]["url"],
                             self.settings.admin_panel_url)
            self.assertFalse(any("web_app" in b for row in app.welcome_keyboard()["inline_keyboard"] for b in row))
        for suffix in ("", "/assets/panel.js", "/assets/panel.css"):
            response = await self.client.get(ADMIN_PANEL_PATH + suffix)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertIn("default-src 'none'", response.headers["content-security-policy"])
            self.assertIn("https://web.telegram.org https://*.web.telegram.org;", response.headers["content-security-policy"])
            if suffix.endswith(".css"):
                for key in ("bg", "secondary-bg", "text", "hint", "button"):
                    self.assertIn(f"var(--tg-theme-{key}-color,", response.text)
            if suffix.endswith(".js"):
                for token in ("themeChanged", "app?.expand", "無法封鎖管理員帳號", "找不到該聯絡人"):
                    self.assertIn(token, response.text)
            self.assertNotIn(TEST_BOT_TOKEN, response.text)
        self.assertEqual((await self.client.get(ADMIN_PANEL_PATH + "/assets/unknown")).status_code, 404)

    async def test_each_data_and_mutation_request_rejects_untrusted_identity(self):
        self.receive()
        valid = signed_init_data(2)
        cases = (
            ({}, 401),
            ({"X-Telegram-User-Id": "2"}, 401),
            ({"Authorization": "tma " + valid[:-1] + ("a" if valid[-1] != "a" else "b")}, 401),
            ({"Authorization": "tma " + valid + "&auth_date=100"}, 401),
            ({"Authorization": "tma " + signed_init_data(2, 100)}, 401),
            (self.auth(99), 403),
        )
        for headers, status in cases:
            for method, path in (("GET", "contacts"), ("PUT", "blacklist/50"), ("DELETE", "blacklist/50")):
                with self.subTest(method=method, expected=status):
                    response = await self.client.request(method, ADMIN_PANEL_PATH + "/api/" + path, headers=headers)
                    self.assertEqual(response.status_code, status)
                    self.assertNotIn("private body", response.text)
        self.assertFalse(access.is_blacklisted(self.db, 50))
        with patch.object(app, "ADMIN_IDS", {1}):
            self.assertEqual((await self.client.get(ADMIN_PANEL_PATH + "/api/contacts", headers=self.auth(2))).status_code, 403)

    async def test_search_pagination_and_no_private_body_or_unread_changes(self):
        for chat_id in range(50, 72):
            self.receive(chat_id)
        url = ADMIN_PANEL_PATH + "/api/contacts"
        first = await self.client.get(url, headers=self.auth())
        self.assertEqual(len(first.json()["contacts"]), 20)
        self.assertTrue(first.json()["has_next"])
        self.assertNotIn("private body", first.text)
        self.assertEqual(first.headers["cache-control"], "no-store")
        second = await self.client.get(url, params={"page": 2}, headers=self.auth())
        self.assertEqual(len(second.json()["contacts"]), 2)
        self.assertFalse(second.json()["has_next"])
        for search in ("@person50", "50"):
            result = await self.client.get(url, params={"q": search}, headers=self.auth())
            self.assertEqual([r["id"] for r in result.json()["contacts"]], ["50"])
        self.assertEqual(app.get_conversation(50)["unread_count"], 1)
        self.assertEqual((await self.client.get(url, params={"q": "%"}, headers=self.auth())).json()["contacts"], [])

    async def test_block_and_unblock_share_bot_state_without_losing_history(self):
        self.receive()
        app.set_admin_state(1, 50)
        moderation.enqueue(self.db, 1051, 50, 11, {"from": {"id": 50}, "text": "queued"}, "queued", False)
        pending_before = database.fetchone(self.db, "SELECT count(*) FROM message_logs")[0]
        url = ADMIN_PANEL_PATH + "/api/blacklist/50"
        self.assertEqual((await self.client.put(url, headers=self.auth())).json(), {"blocked": True, "changed": True})
        self.assertEqual((await self.client.put(url, headers=self.auth())).json(), {"blocked": True, "changed": False})
        self.assertTrue(app.is_blacklisted(50))
        self.assertIsNone(app.get_admin_state(1))
        self.assertEqual(moderation.get(self.db, 1051)["status"], "blocked")
        self.assertEqual(database.fetchone(self.db, "SELECT count(*) FROM admin_deliveries WHERE status='pending'")[0], 0)
        listing = await self.client.get(ADMIN_PANEL_PATH + "/api/contacts", params={"tab": "blocked"}, headers=self.auth())
        self.assertEqual([r["id"] for r in listing.json()["contacts"]], ["50"])
        self.assertEqual((await self.client.delete(url, headers=self.auth())).json(), {"blocked": False, "changed": True})
        self.assertEqual((await self.client.delete(url, headers=self.auth())).json(), {"blocked": False, "changed": False})
        self.assertFalse(app.is_blacklisted(50))
        self.assertEqual(database.fetchone(self.db, "SELECT count(*) FROM message_logs")[0], pending_before)
        self.assertEqual(moderation.get(self.db, 1051)["status"], "blocked")
        audit = database.fetchall(self.db, "SELECT action, admin_id FROM admin_audit_logs ORDER BY id")
        self.assertEqual([tuple(row) for row in audit], [("blacklist_add", 2), ("blacklist_remove", 2)])

    async def test_unknown_and_administrator_targets_cannot_be_blocked(self):
        for target, status in ((1, 409), (99, 404), (True, 422), (-1, 422)):
            result = await self.client.put(ADMIN_PANEL_PATH + f"/api/blacklist/{target}", headers=self.auth())
            self.assertEqual(result.status_code, status)
        self.assertEqual(access.list_blacklist(self.db), [])
