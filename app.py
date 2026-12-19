import asyncio
import contextlib
import hmac
import html
import json
import logging
import os
import sqlite3
import time
from contextlib import AbstractContextManager, asynccontextmanager
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Literal
from weakref import WeakValueDictionary

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from scripts import manage_backup

from tg_bot.config import (
    Settings,
    load_display_timezone,
    load_settings,
)
from tg_bot import database, keyboards, ui
from tg_bot.admin_panel import build_admin_panel
from tg_bot.keyboards import ButtonSpec, inline_keyboard, pagination_navigation_row, welcome_keyboard
from tg_bot.models import TelegramSendResult
from tg_bot.repositories import access as access_repository
from tg_bot.repositories import conversations as conversation_repository
from tg_bot.repositories import deliveries as delivery_repository
from tg_bot.repositories import inbound as inbound_repository
from tg_bot.repositories import messages as message_repository
from tg_bot.repositories import moderation as moderation_repository
from tg_bot.repositories import updates as update_repository
from tg_bot.repositories import users as user_repository
from tg_bot.services import admin_delivery as admin_delivery_service
from tg_bot.services import moderation as moderation_service
from tg_bot.services.ai_settings import AISettingsController
from tg_bot.services.moderation_ui import ModerationInbox
from tg_bot.telegram import TelegramAPIError, request as telegram_request
from tg_bot.text import (admin_command, escape_html_limited, html_to_plain_text,
                         needs_full_text, notification_preview, truncate_text, utf16_length)

if os.name == "posix":
    os.umask(0o077)

BASE_DIR = Path(__file__).resolve().parent
SETTINGS = load_settings(BASE_DIR)

BOT_TOKEN = SETTINGS.bot_token
WEBHOOK_SECRET = SETTINGS.webhook_secret
ADMIN_IDS = set(SETTINGS.admin_ids)
OWNER_IDS = set(SETTINGS.owner_ids)
DB_BACKUP_ENABLED = SETTINGS.db_backup_enabled
DB_BACKUP_INTERVAL_SECONDS = SETTINGS.db_backup_interval_seconds
DB_BACKUP_KEEP = SETTINGS.db_backup_keep
USER_RATE_LIMIT_COUNT = SETTINGS.user_rate_limit_count
USER_RATE_LIMIT_WINDOW_SECONDS = SETTINGS.user_rate_limit_window_seconds
USER_RATE_LIMIT_COOLDOWN_SECONDS = SETTINGS.user_rate_limit_cooldown_seconds
MESSAGE_RETENTION_DAYS = SETTINGS.message_retention_days
UPDATE_PROCESSING_TIMEOUT_SECONDS = SETTINGS.update_processing_timeout_seconds
ADMIN_REPLY_STATE_TTL_SECONDS = SETTINGS.admin_reply_state_ttl_seconds
TELEGRAM_INLINE_RETRY_MAX_SECONDS = SETTINGS.telegram_inline_retry_max_seconds
CALLBACK_ACK_TIMEOUT_SECONDS = 1.5
ADMIN_VIEW_TIMEOUT_SECONDS = 6.0
WEBHOOK_MAX_BODY_BYTES = 1024 * 1024
AI_MODERATION_ENABLED = SETTINGS.ai_moderation_enabled
DISPLAY_TIMEZONE_NAME = SETTINGS.display_timezone_name
DISPLAY_TIMEZONE = SETTINGS.display_timezone
LOG_LEVEL = SETTINGS.log_level
DB_PATH = SETTINGS.db_path
DB_BACKUP_DIR = SETTINGS.db_backup_dir
API_BASE = SETTINGS.api_base
APP_VERSION = SETTINGS.app_version
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("tg_bot")
for dependency_logger_name in ("httpx", "httpcore"):
    dependency_logger = logging.getLogger(dependency_logger_name)
    dependency_logger.disabled = True
    dependency_logger.propagate = False

telegram_client: httpx.AsyncClient | None = None
backup_task: asyncio.Task[None] | None = None
admin_delivery_worker_task: asyncio.Task[None] | None = None
admin_delivery_wakeup: asyncio.Event | None = None
moderation_worker_task: asyncio.Task[None] | None = None
moderation_wakeup: asyncio.Event | None = None
ai_settings_controller: AISettingsController | None = None
admin_ui_locks: dict[int, asyncio.Lock] = {}
# Only active senders retain a lock; SQLite worker threads need not finish in submission order.
sender_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


@asynccontextmanager
async def lifespan(_: FastAPI):
    global telegram_client, backup_task
    global admin_delivery_worker_task, admin_delivery_wakeup
    global moderation_worker_task, moderation_wakeup, ai_settings_controller

    await asyncio.to_thread(init_db)
    admin_ui_locks.clear()
    ai_settings_controller = None
    await asyncio.to_thread(recover_interrupted_work)
    await asyncio.to_thread(moderation_repository.recover, DB_PATH)
    try:
        await asyncio.to_thread(backup_database)
    except Exception:
        logger.exception("Initial database backup failed; skipping retention cleanup")
    else:
        await asyncio.to_thread(purge_expired_data)

    telegram_client = httpx.AsyncClient(
        timeout=httpx.Timeout(20.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )
    admin_delivery_wakeup = asyncio.Event()
    moderation_wakeup = asyncio.Event()
    moderation_worker_task = asyncio.create_task(
        moderation_service.run_worker(
            DB_PATH, lambda: SETTINGS, ADMIN_IDS, moderation_wakeup,
            admin_delivery_wakeup, notify_moderation_pending, logger,
        ), name="moderation-worker",
    )
    backup_task = asyncio.create_task(periodic_db_backup(), name="database-backup")
    admin_delivery_worker_task = asyncio.create_task(
        periodic_admin_delivery_worker(), name="admin-delivery-worker"
    )

    try:
        yield
    finally:
        if ai_settings_controller:
            await ai_settings_controller.close()
        for task in (
            moderation_worker_task,
            admin_delivery_worker_task,
            backup_task,
        ):
            if task:
                task.cancel()
        for task in (
            moderation_worker_task,
            admin_delivery_worker_task,
            backup_task,
        ):
            if task:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if telegram_client:
            await telegram_client.aclose()
        telegram_client = None


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)

WELCOME_TEXT = ui.WELCOME_TEXT
QUEUE_LABELS = ui.QUEUE_LABELS
CONTACT_CONTEXTS = {*QUEUE_LABELS, "blocked"}
ADMIN_PAGE_SIZE = 10


# =========================
# 數據庫
# =========================

def enforce_private_mode(path: Path, mode: int) -> None:
    database.enforce_private_mode(path, mode)


def secure_database_files() -> None:
    database.secure_database_files(DB_PATH)


def init_db() -> None:
    database.initialize(DB_PATH)


def db_connect() -> AbstractContextManager[sqlite3.Connection]:
    return database.connect(DB_PATH)


def db_execute(sql: str, params: tuple[Any, ...] = ()) -> None:
    database.execute(DB_PATH, sql, params)


def db_fetchone(sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
    return database.fetchone(DB_PATH, sql, params)


def db_fetchall(sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    return database.fetchall(DB_PATH, sql, params)


def claim_update(update_id: int) -> str:
    return update_repository.claim(
        DB_PATH,
        update_id,
        UPDATE_PROCESSING_TIMEOUT_SECONDS,
    )


def recover_interrupted_work() -> None:
    update_repository.recover_interrupted(DB_PATH)


def finish_update(update_id: int) -> None:
    update_repository.finish(DB_PATH, update_id)


def fail_update(update_id: int, error: str) -> None:
    update_repository.fail(DB_PATH, update_id, error)


def purge_expired_data() -> None:
    with db_connect() as conn:
        if MESSAGE_RETENTION_DAYS > 0:
            conn.execute(
                "DELETE FROM message_logs WHERE created_at < datetime('now', ?)",
                (f"-{MESSAGE_RETENTION_DAYS} days",),
            )
            conn.execute(
                "UPDATE users SET last_message='' WHERE last_message<>'' AND NOT EXISTS "
                "(SELECT 1 FROM message_logs m WHERE m.chat_id=users.chat_id AND m.sender_type='user')"
            )
            conn.execute(
                "DELETE FROM message_links WHERE created_at < datetime('now', ?)",
                (f"-{MESSAGE_RETENTION_DAYS} days",),
            )
            conn.execute(
                """
                DELETE FROM admin_reply_deliveries
                WHERE status IN ('sent', 'failed', 'unknown', 'canceled')
                  AND updated_at < datetime('now', ?)
                """,
                (f"-{MESSAGE_RETENTION_DAYS} days",),
            )
            conn.execute(
                """
                DELETE FROM admin_deliveries
                WHERE status IN ('sent', 'failed', 'unknown', 'canceled')
                  AND updated_at < datetime('now', ?)
                """,
                (f"-{MESSAGE_RETENTION_DAYS} days",),
            )
            conn.execute(
                """
                DELETE FROM inbound_events
                WHERE created_at < datetime('now', ?)
                  AND NOT EXISTS (
                      SELECT 1 FROM admin_deliveries
                      WHERE admin_deliveries.update_id = inbound_events.update_id
                  )
                """,
                (f"-{MESSAGE_RETENTION_DAYS} days",),
            )
            conn.execute(
                "DELETE FROM moderation_jobs WHERE status IN ('approved','blocked','superseded','dismissed') "
                "AND updated_at < datetime('now', ?) "
                "AND NOT EXISTS (SELECT 1 FROM admin_deliveries d WHERE d.update_id=moderation_jobs.update_id)",
                (f"-{MESSAGE_RETENTION_DAYS} days",),
            )
        conn.execute(
            """
            DELETE FROM processed_updates
            WHERE status = 'done'
              AND processed_at < datetime('now', '-7 days')
            """
        )
        conn.execute(
            """
            DELETE FROM admin_audit_logs
            WHERE created_at < datetime('now', '-365 days')
            """
        )
        conn.execute(
            "DELETE FROM user_rate_limits WHERE window_started_at < ?",
            (int(time.time()) - 7 * 86400,),
        )
        conn.execute("DELETE FROM admin_config_inputs WHERE expires_at < ?", (int(time.time()),))
        conn.execute("DELETE FROM moderation_usage WHERE day < date('now', '-30 days')")
        conn.execute(
            "DELETE FROM moderation_jobs WHERE status IN ('blocked','superseded','dismissed') "
            "AND updated_at < datetime('now','-30 days') "
            "AND update_id NOT IN (SELECT update_id FROM admin_deliveries)"
        )
        conn.commit()


def backup_database() -> Path | None:
    if not DB_BACKUP_ENABLED or not DB_PATH.exists():
        return None

    backup_path = DB_BACKUP_DIR / f"bot-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    manage_backup.copy_database(DB_PATH, backup_path)
    secure_database_files()

    if DB_BACKUP_KEEP > 0:
        manage_backup.prune_backups(DB_BACKUP_DIR, DB_BACKUP_KEEP, kind="bot")
        for existing_backup in DB_BACKUP_DIR.glob("bot-*.db"):
            enforce_private_mode(existing_backup, 0o600)

    return backup_path


async def periodic_db_backup() -> None:
    if not DB_BACKUP_ENABLED:
        return

    while True:
        await asyncio.sleep(DB_BACKUP_INTERVAL_SECONDS)
        try:
            backup_path = await asyncio.to_thread(backup_database)
            await asyncio.to_thread(purge_expired_data)
            if backup_path:
                logger.info("Database backup created: %s", backup_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Periodic database backup failed")


# =========================
# Telegram API
# =========================

TELEGRAM_TEXT_LIMIT = 4096
ADMIN_DELIVERY_MAX_ATTEMPTS = 5


def telegram_send_result(data: dict[str, Any]) -> TelegramSendResult:
    result = data.get("result")
    if not isinstance(result, dict):
        return TelegramSendResult(ok=True)
    raw_message_id = result.get("message_id")
    raw_thread_id = result.get("message_thread_id")
    return TelegramSendResult(
        ok=True,
        message_id=(
            int(raw_message_id)
            if isinstance(raw_message_id, int) and not isinstance(raw_message_id, bool)
            else None
        ),
        message_thread_id=(
            int(raw_thread_id)
            if isinstance(raw_thread_id, int) and not isinstance(raw_thread_id, bool)
            else None
        ),
    )


def failed_send_result(exc: Exception) -> TelegramSendResult:
    if isinstance(exc, TelegramAPIError):
        return TelegramSendResult(
            ok=False,
            status_code=exc.status_code,
            description=exc.description,
            retry_after=exc.retry_after,
        )
    return TelegramSendResult(ok=False, description=type(exc).__name__)


def delivery_failure_message(result: Any) -> str:
    if isinstance(result, TelegramSendResult):
        if result.status_code == 403:
            return "傳送失敗：使用者可能已經封鎖 Bot。"
        if result.status_code == 400:
            return "傳送失敗：Telegram 無法找到該使用者或不接受這類訊息。"
        if result.retry_after is not None:
            return f"傳送受限：請等待約 {result.retry_after} 秒後重試。"
    return "傳送失敗：Telegram API 或網路暫時不可用，請稍後重試。"


async def tg(method: str, payload: dict[str, Any]) -> dict[str, Any]:
    return await telegram_request(telegram_client, API_BASE, method, payload)


async def send_message(
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = "HTML",
    rate_limit_retries: int = 1,
    rate_limit_max_wait_seconds: int | None | Literal["default"] = "default",
) -> TelegramSendResult:
    if rate_limit_max_wait_seconds == "default":
        rate_limit_max_wait_seconds = TELEGRAM_INLINE_RETRY_MAX_SECONDS
    if len(text) > TELEGRAM_TEXT_LIMIT:
        logger.warning(
            "Telegram message exceeded limit; falling back to truncated plain text chat_id=%s",
            chat_id,
        )
        text = html_to_plain_text(text) if parse_mode == "HTML" else text
        text = truncate_text(text, TELEGRAM_TEXT_LIMIT)
        parse_mode = None

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    rate_limit_attempt = 0
    while True:
        try:
            data = await tg("sendMessage", payload)
            return telegram_send_result(data)
        except TelegramAPIError as exc:
            can_retry = (
                exc.retry_after is not None
                and rate_limit_attempt < rate_limit_retries
                and (
                    rate_limit_max_wait_seconds is None
                    or exc.retry_after <= rate_limit_max_wait_seconds
                )
            )
            if can_retry:
                rate_limit_attempt += 1
                logger.warning(
                    "Telegram flood control chat_id=%s retry_after=%s attempt=%s",
                    chat_id,
                    exc.retry_after,
                    rate_limit_attempt,
                )
                await asyncio.sleep(exc.retry_after)
                continue
            logger.warning("sendMessage failed chat_id=%s error=%s", chat_id, exc)
            return failed_send_result(exc)
        except Exception as exc:
            logger.warning("sendMessage failed chat_id=%s error=%s", chat_id, exc)
            return failed_send_result(exc)


async def answer_callback_query(callback_query_id: str, text: str = "") -> bool:
    payload = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
    try:
        await asyncio.wait_for(tg("answerCallbackQuery", payload), timeout=CALLBACK_ACK_TIMEOUT_SECONDS)
    except Exception as exc:
        logger.warning("answerCallbackQuery failed error=%s", exc)
        return False
    return True


async def edit_message_text(
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> bool:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        await tg("editMessageText", payload)
    except TelegramAPIError as exc:
        if "message is not modified" in exc.description.lower():
            return True
        logger.warning(
            "editMessageText failed chat_id=%s message_id=%s error=%s",
            chat_id,
            message_id,
            exc,
        )
        return False
    except Exception as exc:
        logger.warning(
            "editMessageText failed chat_id=%s message_id=%s error=%s",
            chat_id,
            message_id,
            exc,
        )
        return False
    return True


async def edit_message_reply_markup(admin_id: int, message_id: int, markup: dict[str, Any]) -> bool:
    try:
        result = await tg("editMessageReplyMarkup", {
            "chat_id": admin_id, "message_id": message_id, "reply_markup": markup,
        })
        return bool(result.get("ok"))
    except TelegramAPIError as exc:
        if "message is not modified" in exc.description.lower():
            return True
        logger.warning("Read button refresh failed chat_id=%s message_id=%s", admin_id, message_id)
    except Exception:
        logger.warning("Read button refresh failed chat_id=%s message_id=%s", admin_id, message_id)
    return False


async def copy_message(
    to_chat_id: int,
    from_chat_id: int,
    message_id: int,
    rate_limit_retries: int = 1,
    rate_limit_max_wait_seconds: int | None | Literal["default"] = "default",
) -> TelegramSendResult:
    if rate_limit_max_wait_seconds == "default":
        rate_limit_max_wait_seconds = TELEGRAM_INLINE_RETRY_MAX_SECONDS
    rate_limit_attempt = 0
    while True:
        try:
            data = await tg(
                "copyMessage",
                {
                    "chat_id": to_chat_id,
                    "from_chat_id": from_chat_id,
                    "message_id": message_id,
                },
            )
            return telegram_send_result(data)
        except TelegramAPIError as exc:
            can_retry = (
                exc.retry_after is not None
                and rate_limit_attempt < rate_limit_retries
                and (
                    rate_limit_max_wait_seconds is None
                    or exc.retry_after <= rate_limit_max_wait_seconds
                )
            )
            if can_retry:
                rate_limit_attempt += 1
                logger.warning(
                    "Telegram copy flood control to_chat_id=%s retry_after=%s attempt=%s",
                    to_chat_id,
                    exc.retry_after,
                    rate_limit_attempt,
                )
                await asyncio.sleep(exc.retry_after)
                continue
            logger.warning(
                "copyMessage failed to_chat_id=%s from_chat_id=%s "
                "message_id=%s error=%s",
                to_chat_id,
                from_chat_id,
                message_id,
                exc,
            )
            return failed_send_result(exc)
        except Exception as exc:
            logger.warning(
                "copyMessage failed to_chat_id=%s from_chat_id=%s "
                "message_id=%s error=%s",
                to_chat_id,
                from_chat_id,
                message_id,
                exc,
            )
            return failed_send_result(exc)


# =========================
# 使用者、歷史、封鎖名單
# =========================

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def is_owner(user_id: int) -> bool:
    return user_id in OWNER_IDS


app.include_router(build_admin_panel(lambda: DB_PATH, lambda: SETTINGS.admin_panel_url,
                                     lambda: BOT_TOKEN, is_admin))


def add_admin_audit(
    admin_id: int,
    action: str,
    target_chat_id: int | None = None,
    details: str = "",
) -> None:
    user_repository.add_admin_audit(
        DB_PATH,
        admin_id,
        action,
        target_chat_id,
        details,
    )


def compact_timestamp(value: Any) -> str:
    if not value:
        return "-"
    if isinstance(value, datetime):
        parsed = value
    else:
        normalized = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return normalized.replace("T", " ")[:16]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(DISPLAY_TIMEZONE).strftime("%Y-%m-%d %H:%M")


def row_user_label(row: sqlite3.Row) -> str:
    if row["username"]:
        return f"@{row['username']}"
    name = " ".join(
        value for value in (row["first_name"], row["last_name"]) if value
    ).strip()
    return name or "未命名聯絡人"


UNSUPPORTED_LABELS = {
    "poll": "投票", "dice": "骰子", "game": "遊戲", "invoice": "帳單",
    "paid_media": "付費媒體", "story": "動態", "checklist": "清單", "giveaway": "抽獎",
}


def message_content(message: dict[str, Any]) -> str:
    if text := message.get("text"):
        return text
    caption = message.get("caption") or ""
    if "photo" in message:
        kind = "[圖片]"
        return f"{kind} {caption}".strip()
    if "animation" in message:
        return f"[動畫] {caption}".strip()
    if "document" in message:
        document = message["document"]
        filename = document.get("file_name") or "檔案"
        return f"[檔案] {filename} {caption}".strip()
    if "voice" in message:
        return f"[語音] {caption}".strip()
    if "video" in message:
        return f"[影片] {caption}".strip()
    if "audio" in message:
        return f"[音訊] {caption}".strip()
    if "video_note" in message:
        return "[影片訊息]"
    if "sticker" in message:
        emoji = str(message.get("sticker", {}).get("emoji") or "")
        return f"[貼圖] {emoji}".strip()
    if "venue" in message:
        return f"[場地] {message['venue'].get('title', '')}".strip()
    if "location" in message:
        return "[位置]"
    if "contact" in message:
        contact = message.get("contact") or {}
        name = " ".join(
            value
            for value in (contact.get("first_name"), contact.get("last_name"))
            if value
        ).strip()
        return f"[聯絡人] {name}".strip()
    for kind, label in UNSUPPORTED_LABELS.items():
        if kind in message:
            return f"[非文字訊息：{label}]"
    return "[非文字訊息]"


def message_kind(message: dict[str, Any]) -> str:
    for kind in (
        "text",
        "photo",
        "animation",
        "document",
        "voice",
        "video",
        "audio",
        "video_note",
        "sticker",
        "venue",
        "poll",
        "location",
        "contact",
    ):
        if kind in message:
            return kind
    return "other"


def can_copy_message(message: dict[str, Any]) -> bool:
    return "message_id" in message and "chat" in message


def is_private_chat_message(message: dict[str, Any]) -> bool:
    return message.get("chat", {}).get("type") == "private"


def is_private_callback(callback: dict[str, Any]) -> bool:
    message = callback.get("message") or {}
    chat = message.get("chat") or {}
    return chat.get("type") == "private" and chat.get("id") == callback.get("from", {}).get("id")


def upsert_user(user: dict[str, Any], text: str) -> None:
    user_repository.upsert(DB_PATH, user, text)


def add_message_log(
    chat_id: int,
    sender_type: str,
    sender_id: int,
    text: str,
    telegram_message_id: int | None = None,
) -> None:
    user_repository.add_message_log(
        DB_PATH,
        chat_id,
        sender_type,
        sender_id,
        text,
        telegram_message_id,
    )


def add_message_link(
    user_chat_id: int,
    user_message_id: int,
    admin_chat_id: int,
    admin_message_id: int,
    direction: str,
    link_kind: str,
    admin_message_thread_id: int | None = None,
) -> None:
    message_repository.add_link(
        DB_PATH,
        user_chat_id,
        user_message_id,
        admin_chat_id,
        admin_message_id,
        direction,
        link_kind,
        admin_message_thread_id,
    )


def get_message_link(
    admin_chat_id: int,
    admin_message_id: int,
) -> sqlite3.Row | None:
    return message_repository.find_link(DB_PATH, admin_chat_id, admin_message_id)


def resolve_admin_message_target(
    admin_id: int,
    message: dict[str, Any],
) -> tuple[int | None, str]:
    replied_message = message.get("reply_to_message")
    if isinstance(replied_message, dict):
        replied_message_id = replied_message.get("message_id")
        admin_chat_id = message.get("chat", {}).get("id")
        if (
            not isinstance(replied_message_id, int)
            or isinstance(replied_message_id, bool)
            or not isinstance(admin_chat_id, int)
            or isinstance(admin_chat_id, bool)
        ):
            return None, "unmapped_reply"
        link = get_message_link(admin_chat_id, replied_message_id)
        if not link:
            return None, "unmapped_reply"
        return int(link["user_chat_id"]), "reply"
    return get_admin_state(admin_id), "state"


def update_user_message_log(chat_id: int, message_id: int, text: str) -> bool:
    return user_repository.update_user_message_log(
        DB_PATH,
        chat_id,
        message_id,
        text,
    )


def get_history(
    chat_id: int,
    limit: int = 5,
    exclude_message_id: int | None = None,
) -> list[sqlite3.Row]:
    return user_repository.get_history(
        DB_PATH,
        chat_id,
        limit,
        exclude_message_id,
    )


def format_history(
    chat_id: int,
    limit: int = 5,
    exclude_message_id: int | None = None,
    max_chars: int = 1800,
) -> str:
    rows = get_history(chat_id, limit, exclude_message_id)
    if not rows:
        return "暫無歷史訊息"

    lines: list[str] = []
    used_chars = 0
    for row in rows:
        sender = "使用者" if row["sender_type"] == "user" else "管理員"
        edited = "（已編輯）" if row["edited_at"] else ""
        text = escape_html_limited(row["text"], 300)
        line = (
            f"<b>{sender}{edited}</b> · {compact_timestamp(row['created_at'])}\n"
            f"{text}"
        )
        line_length = utf16_length(line)
        if lines and used_chars + line_length + 2 > max_chars:
            break
        lines.append(line)
        used_chars += line_length + 2
    return "\n\n".join(lines)


def check_user_rate_limit(chat_id: int) -> tuple[bool, bool, int]:
    return access_repository.check_rate_limit(
        DB_PATH,
        chat_id,
        USER_RATE_LIMIT_COUNT,
        USER_RATE_LIMIT_WINDOW_SECONDS,
        USER_RATE_LIMIT_COOLDOWN_SECONDS,
    )


def is_blacklisted(chat_id: int) -> bool:
    return access_repository.is_blacklisted(DB_PATH, chat_id)


def blacklist_user(chat_id: int, admin_id: int, reason: str = "") -> None:
    access_repository.blacklist(DB_PATH, chat_id, admin_id, reason)


def unblacklist_user(chat_id: int, admin_id: int | None = None) -> None:
    access_repository.unblacklist(DB_PATH, chat_id, admin_id)


def set_admin_state(admin_id: int, target_chat_id: int) -> None:
    conversation_repository.set_admin_state(DB_PATH, admin_id, target_chat_id)


def get_admin_state(admin_id: int) -> int | None:
    return conversation_repository.get_admin_state(
        DB_PATH,
        admin_id,
        ADMIN_REPLY_STATE_TTL_SECONDS,
    )


def clear_admin_state(
    admin_id: int, expected_target_chat_id: int | None = None
) -> int | None:
    return conversation_repository.clear_admin_state(
        DB_PATH,
        admin_id,
        ADMIN_REPLY_STATE_TTL_SECONDS,
        expected_target_chat_id,
    )


def record_user_activity(chat_id: int, increment_unread: bool = True) -> None:
    conversation_repository.record_user_activity(
        DB_PATH,
        chat_id,
        increment_unread,
    )


def get_conversation(chat_id: int) -> sqlite3.Row | None:
    return conversation_repository.get(DB_PATH, chat_id)


def get_conversation_queue(
    queue_name: str,
    limit: int = ADMIN_PAGE_SIZE,
    offset: int = 0,
) -> list[sqlite3.Row]:
    return conversation_repository.list_queue(
        DB_PATH,
        queue_name,
        limit,
        offset,
    )


def paginate(
    page: int,
    total_count: int,
    page_size: int = ADMIN_PAGE_SIZE,
) -> tuple[int, int, int]:
    total_pages = max(1, (total_count + page_size - 1) // page_size)
    normalized_page = min(max(page, 1), total_pages)
    offset = (normalized_page - 1) * page_size
    return normalized_page, total_pages, offset


def parse_callback_page(raw_page: str | None) -> int | None:
    if raw_page is None:
        return 1
    if (
        not raw_page
        or len(raw_page) > 9
        or not raw_page.isascii()
        or not raw_page.isdigit()
    ):
        return None
    page = int(raw_page)
    return page if page >= 1 else None


def parse_contact_context(value: str) -> tuple[int, str, int] | None:
    parts = value.split(":")
    if (len(parts) not in {1, 3} or not parts[0].isascii() or not parts[0].isdigit()
            or len(parts[0]) > 18 or int(parts[0]) <= 0):
        return None
    if len(parts) == 1:
        return int(parts[0]), "all", 1
    page = parse_callback_page(parts[2])
    if parts[1] not in CONTACT_CONTEXTS or page is None:
        return None
    return int(parts[0]), parts[1], page


def get_queue_counts() -> dict[str, int]:
    return conversation_repository.queue_counts(
        DB_PATH,
    )


def chat_label_html(chat_id: int) -> str:
    user = user_repository.get(DB_PATH, chat_id)
    return escape_html_limited(row_user_label(user) if user else "未命名聯絡人", 90)


def format_admin_dashboard(admin_id: int, *, counts: dict[str, int] | None = None) -> str:
    counts = get_queue_counts() if counts is None else counts
    target = get_admin_state(admin_id)
    return ui.dashboard(counts, chat_label_html(target) if target is not None else None)


def format_conversation_queue(
    queue_name: str, rows: list[sqlite3.Row], page: int = 1,
    total_pages: int = 1, total_count: int | None = None,
    *, counts: dict[str, int] | None = None,
) -> str:
    total = len(rows) if total_count is None else total_count
    counts = get_queue_counts() if counts is None else counts
    lines = [ui.queue_heading(queue_name, total, page, total_pages, counts, DISPLAY_TIMEZONE_NAME)]
    if not rows:
        lines.append("沒有未讀訊息。" if queue_name == "inbox" else "還沒有聊天記錄。")
    for index, row in enumerate(rows, start=(page - 1) * ADMIN_PAGE_SIZE + 1):
        unread = int(row["unread_count"] or 0)
        blocked = bool(row["is_blocked"]) if "is_blocked" in row.keys() else is_blacklisted(int(row["chat_id"]))
        state = "已封鎖" if blocked else (f"未讀 {unread}" if unread else "已讀")
        lines.append(
            f"<b>{index}. {escape_html_limited(row_user_label(row), 70)}</b>\n"
            f"{state} · {compact_timestamp(row['last_user_message_at'])}\n"
            f"{escape_html_limited(row['last_message'] or '無文字內容', 150)}"
        )
    return "\n\n".join(lines)


def format_user_detail(chat_id: int, *, active_reply: bool = False, unread: int | None = None) -> str:
    user = user_repository.get(DB_PATH, chat_id)
    if not user:
        if is_blacklisted(chat_id):
            return f"<b>已封鎖聯絡人</b>\n\nID：<code>{chat_id}</code>\n尚無已接收的留言。"
        return "<b>使用者詳情</b>\n\n未找到該聯絡人。"
    username = f"@{escape_html_limited(str(user['username']), 80)}" if user["username"] else "未設定"
    conversation = get_conversation(chat_id)
    status = "已封鎖" if is_blacklisted(chat_id) else (
        "已從聊天列表移除" if conversation and conversation["archived_at"] else "正常接收留言"
    )
    return ui.contact(
        name=chat_label_html(chat_id), chat_id=chat_id, username=username, status=status,
        last_message_at=compact_timestamp(conversation['last_user_message_at']) if conversation else "暫無",
        unread=(int(conversation["unread_count"]) if conversation else 0) if unread is None else unread,
        active_reply=active_reply, history=format_history(chat_id, limit=10, max_chars=2200),
    )


def admin_user_keyboard(chat_id: int, viewer_admin_id: int | None = None, *, read_through_seq: int | None = None) -> dict[str, Any]:
    conversation = get_conversation(chat_id)
    return keyboards.admin_user_keyboard(
        chat_id, blacklisted=is_blacklisted(chat_id),
        active_reply=viewer_admin_id is not None and get_admin_state(viewer_admin_id) == chat_id,
        read_through_seq=(read_through_seq if read_through_seq is not None
                          else int(conversation["last_inbound_seq"]) if conversation else 0),
        read_done=bool(conversation and int(conversation["last_read_seq"]) >= (
            read_through_seq if read_through_seq is not None else int(conversation["last_inbound_seq"]))),
    )


def admin_dashboard_keyboard(admin_id: int | None = None, *, counts: dict[str, int] | None = None) -> dict[str, Any]:
    counts = get_queue_counts() if counts is None else counts
    return keyboards.admin_dashboard_keyboard(counts, active_chat_id=get_admin_state(admin_id) if admin_id is not None else None)


def conversation_queue_keyboard(
    rows: list[sqlite3.Row], queue_name: str, viewer_admin_id: int | None = None,
    page: int = 1, total_pages: int = 1,
    *, counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    return keyboards.conversation_queue_keyboard(
        rows, queue_name,
        page=page, total_pages=total_pages, page_size=ADMIN_PAGE_SIZE,
        counts=get_queue_counts() if counts is None else counts,
        can_cleanup=viewer_admin_id is not None and is_owner(viewer_admin_id),
    )


async def present_admin_view(
    admin_id: int, text: str, reply_markup: dict[str, Any],
    callback: dict[str, Any] | None = None,
) -> bool:
    async def render() -> bool:
        if callback:
            message = callback.get("message") or {}
            if (message.get("chat", {}).get("id") == admin_id and isinstance(message.get("message_id"), int)
                    and get_message_link(admin_id, message["message_id"]) is None):
                if (str(callback.get("data", "")).startswith("refresh:")
                        and message.get("text") == html_to_plain_text(text)
                        and message.get("reply_markup") == reply_markup):
                    return True
                if await edit_message_text(admin_id, message["message_id"], text, reply_markup=reply_markup):
                    return True
        return bool(await send_message(admin_id, text, reply_markup=reply_markup))

    try:
        return await asyncio.wait_for(render(), timeout=ADMIN_VIEW_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        # A timed-out edit may have arrived; do not blindly send another panel.
        logger.warning("Administrator view timed out admin_id=%s", admin_id)
        return False


async def show_admin_dashboard(admin_id: int, callback: dict[str, Any] | None = None,
                               *, preserve_reply: bool = False, notice: str = "") -> None:
    if not preserve_reply:
        clear_admin_state(admin_id)
    moderation_repository.cancel_config_input(DB_PATH, admin_id)
    counts = await asyncio.to_thread(get_queue_counts)
    await present_admin_view(admin_id, ui.notice(notice) + format_admin_dashboard(admin_id, counts=counts),
                             admin_dashboard_keyboard(admin_id, counts=counts), callback)


async def show_conversation_queue(
    admin_id: int, queue_name: str, page: int = 1, callback: dict[str, Any] | None = None,
    *, notice: str = "",
) -> None:
    clear_admin_state(admin_id)
    moderation_repository.cancel_config_input(DB_PATH, admin_id)
    counts = await asyncio.to_thread(get_queue_counts)
    total = counts[queue_name]
    page, pages, offset = paginate(page, total)
    rows = await asyncio.to_thread(get_conversation_queue, queue_name, limit=ADMIN_PAGE_SIZE, offset=offset)
    await present_admin_view(
        admin_id, ui.notice(notice) + format_conversation_queue(queue_name, rows, page, pages, total, counts=counts),
        conversation_queue_keyboard(rows, queue_name, admin_id, page, pages, counts=counts), callback,
    )


async def show_contact(
    admin_id: int, chat_id: int, callback: dict[str, Any] | None = None,
    *, queue_name: str = "all", page: int = 1, activate_reply: bool = False,
    mark_seen: bool = True,
) -> None:
    if not user_repository.get(DB_PATH, chat_id):
        if not is_blacklisted(chat_id):
            await send_message(admin_id, "未找到該聯絡人。")
            return
        clear_admin_state(admin_id)
        await present_admin_view(admin_id, format_user_detail(chat_id), inline_keyboard([
            [("解除封鎖", f"unblacklist:{chat_id}:blocked:{page}", "success")],
            [("返回封鎖名單", f"settings:blocked:{page}"), (ui.HOME, "admin:dashboard")],
        ]), callback)
        return
    previous_target = get_admin_state(admin_id)
    active = not is_blacklisted(chat_id) and (activate_reply or previous_target == chat_id)
    if previous_target not in {None, chat_id} or is_blacklisted(chat_id):
        clear_admin_state(admin_id)
    row = get_conversation(chat_id)
    through = int(row["last_inbound_seq"]) if row else 0
    markup = keyboards.contact_keyboard(
        chat_id, queue_name=queue_name, page=page, blacklisted=is_blacklisted(chat_id),
        active_reply=active, read_through_seq=through,
        read_done=mark_seen or bool(row and int(row["last_read_seq"]) >= through),
    )
    text = format_user_detail(chat_id, active_reply=active, unread=0 if mark_seen else None)
    if await present_admin_view(admin_id, text, markup, callback):
        if active:
            set_admin_state(admin_id, chat_id)
        if mark_seen:
            conversation_repository.mark_read(DB_PATH, chat_id, through)


async def show_settings(admin_id: int, callback: dict[str, Any] | None = None) -> None:
    clear_admin_state(admin_id)
    rows: list[list[ButtonSpec]] = [
        [("已封鎖聯絡人", "settings:blocked:1")], [("暫存留言", "moderation:1")],
    ]
    if is_owner(admin_id):
        rows.append([("防廣告", "ai:panel")])
    rows.append([(ui.HOME, "admin:dashboard"), (ui.REFRESH, "settings:panel")])
    markup = inline_keyboard(rows)
    if is_admin(admin_id) and SETTINGS.admin_panel_url:
        markup["inline_keyboard"].insert(0, [
            {"text": "管理後台", "web_app": {"url": SETTINGS.admin_panel_url}, "style": "primary"},
        ])
    blocked = db_fetchone("SELECT COUNT(*) AS count FROM blacklists")["count"]
    await present_admin_view(
        admin_id, "<b>聊天設定</b>\n\n"
        f"<b>介面與閱讀</b>\n介面語言：繁體中文\n顯示時區：{DISPLAY_TIMEZONE_NAME}\n"
        f"執行版本：{APP_VERSION}\n帳號角色：{'負責人' if is_owner(admin_id) else '管理員'}\n"
        "未讀狀態：管理員共用\n收件範圍：Bot 私聊\n\n"
        f"<b>聯絡人管理</b>\n已封鎖聯絡人：{blocked}\n"
        "刪除會話只整理列表；封鎖才會停止接收對方的留言。\n\n"
        f"<b>留言保護</b>\n目前模式：{SETTINGS.moderation_mode_label}\n"
        "已有暫存留言保留在暫存區，不會因切換模式而自動刪除。",
        markup, callback,
    )


async def show_blocked_contacts(admin_id: int, page: int, callback=None) -> None:
    total = int(db_fetchone("SELECT COUNT(*) AS n FROM blacklists")["n"])
    page, pages, offset = paginate(page, total)
    rows = db_fetchall(
        "SELECT b.chat_id, u.username, u.first_name, u.last_name FROM blacklists b "
        "LEFT JOIN users u ON u.chat_id=b.chat_id ORDER BY b.created_at DESC, b.chat_id LIMIT ? OFFSET ?",
        (ADMIN_PAGE_SIZE, offset),
    )
    lines = ["<b>已封鎖聯絡人</b>"]
    buttons: list[list[ButtonSpec]] = []
    for index, row in enumerate(rows, start=(page - 1) * ADMIN_PAGE_SIZE + 1):
        lines.append(f"{index}. {escape_html_limited(row_user_label(row), 80)}")
        buttons.append([(f"{index} 使用者詳情", f"detail:{row['chat_id']}:blocked:{page}")])
    if not rows:
        lines.append("沒有已封鎖聯絡人。")
    if pages > 1:
        buttons.append(pagination_navigation_row("settings:blocked", page, pages))
    buttons.append([("返回設定", "settings:panel")])
    await present_admin_view(admin_id, "\n\n".join(lines), inline_keyboard(buttons), callback)


# =========================
# 業務邏輯
# =========================

def persist_user_event(
    update_id: int,
    user: dict[str, Any],
    text: str,
    source_message: dict[str, Any],
    *,
    event_type: str,
    title: str,
    edited: bool = False,
) -> bool:
    chat_id = int(source_message["chat"]["id"])
    message_id = int(source_message["message_id"])
    return inbound_repository.persist_event(
        DB_PATH,
        update_id,
        user,
        text,
        chat_id,
        message_id,
        event_type=event_type,
        title=title,
        edited=edited,
        admin_ids=ADMIN_IDS,
        include_content_delivery=(needs_full_text(source_message) if source_message.get("text")
                                  else can_copy_message(source_message)),
    )


def format_admin_delivery_message(delivery: sqlite3.Row) -> str:
    chat_id = int(delivery["user_chat_id"])
    user = user_repository.get(DB_PATH, chat_id)
    if not user:
        raise RuntimeError("administrator delivery user record is missing")
    history = format_history(chat_id, limit=3, exclude_message_id=int(delivery["source_message_id"]), max_chars=1000)
    edited = "（已編輯）" if delivery["title"] == "使用者修改了訊息" else ""
    return (
        f"<b>{escape_html_limited(row_user_label(user), 100)}{edited}</b>\n\n"
        f"{notification_preview(str(delivery['content_summary']))}\n\n"
        f"<b>最近聊天</b>\n{history}"
    )


def claim_next_admin_delivery() -> sqlite3.Row | None:
    return delivery_repository.claim_next_admin(DB_PATH)


def complete_admin_delivery(
    delivery: sqlite3.Row,
    result: TelegramSendResult,
) -> None:
    delivery_repository.complete_admin(DB_PATH, delivery, result)


def mark_admin_delivery_unknown(delivery_id: int, error: str) -> None:
    delivery_repository.mark_admin_unknown(DB_PATH, delivery_id, error)


def defer_or_fail_admin_delivery(
    delivery: sqlite3.Row,
    result: TelegramSendResult,
) -> str:
    return delivery_repository.defer_or_fail_admin(
        DB_PATH,
        delivery,
        result,
        ADMIN_DELIVERY_MAX_ATTEMPTS,
    )


def claim_unalerted_admin_delivery() -> sqlite3.Row | None:
    return delivery_repository.claim_unalerted_admin(DB_PATH)


def mark_admin_delivery_alerted(delivery_id: int) -> None:
    delivery_repository.mark_admin_alerted(DB_PATH, delivery_id)


def defer_admin_delivery_alert(delivery: sqlite3.Row) -> None:
    delivery_repository.defer_admin_alert(DB_PATH, delivery)


def retry_admin_delivery(delivery_id: int) -> str:
    return delivery_repository.retry_admin(DB_PATH, delivery_id)


async def alert_admin_delivery_failure(delivery: sqlite3.Row) -> bool:
    return await admin_delivery_service.alert_failure(
        delivery,
        OWNER_IDS,
        send_message,
    )


def prepare_admin_delivery(delivery: sqlite3.Row) -> tuple[sqlite3.Row | None, str, dict[str, Any]] | None:
    if is_blacklisted(int(delivery["user_chat_id"])):
        db_execute("UPDATE admin_deliveries SET status='canceled', updated_at=CURRENT_TIMESTAMP "
                   "WHERE id=? AND status='sending'", (delivery["id"],))
        return None
    text, markup = "", {}
    if delivery["delivery_kind"] == "notification":
        event = db_fetchone("SELECT conversation_seq FROM inbound_events WHERE update_id=?", (delivery["update_id"],))
        text = format_admin_delivery_message(delivery)
        markup = admin_user_keyboard(int(delivery["user_chat_id"]), int(delivery["admin_chat_id"]),
                                     read_through_seq=int(event["conversation_seq"]) if event else 0)
    reviewed = moderation_repository.get(DB_PATH, int(delivery["update_id"]))
    if reviewed and not moderation_repository.is_current(DB_PATH, int(delivery["update_id"])):
        db_execute("UPDATE admin_deliveries SET status='canceled' WHERE id=? AND status='sending'", (delivery["id"],))
        return None
    if not db_fetchone("SELECT 1 FROM admin_deliveries WHERE id=? AND status='sending'", (delivery["id"],)):
        return None
    return reviewed, text, markup


async def process_admin_delivery(delivery: sqlite3.Row) -> None:
    prepared = await asyncio.to_thread(prepare_admin_delivery, delivery)
    if prepared is None:
        return
    reviewed, text, markup = prepared

    async def copy_reviewed(to_chat_id: int, from_chat_id: int, message_id: int) -> TelegramSendResult:
        if not reviewed:
            return await copy_message(to_chat_id, from_chat_id, message_id, rate_limit_retries=0)
        try:
            method, payload = moderation_service.delivery_payload(json.loads(reviewed["snapshot"]), to_chat_id)
            return telegram_send_result(await tg(method, payload))
        except Exception as exc:
            return failed_send_result(exc)

    await admin_delivery_service.process_delivery(
        delivery,
        partial(send_message, rate_limit_retries=0),
        copy_reviewed,
        text,
        markup,
        complete_admin_delivery,
        mark_admin_delivery_unknown,
        defer_or_fail_admin_delivery,
    )


async def periodic_admin_delivery_worker() -> None:
    await admin_delivery_service.run_worker(
        admin_delivery_wakeup,
        claim_unalerted_admin_delivery,
        alert_admin_delivery_failure,
        defer_admin_delivery_alert,
        mark_admin_delivery_alerted,
        claim_next_admin_delivery,
        process_admin_delivery,
        mark_admin_delivery_unknown,
        logger,
    )


async def send_welcome(chat_id: int) -> None:
    await send_message(
        chat_id,
        WELCOME_TEXT,
        reply_markup=welcome_keyboard(),
    )


def apply_ai_settings(settings: Settings) -> None:
    global SETTINGS, AI_MODERATION_ENABLED
    SETTINGS = settings
    AI_MODERATION_ENABLED = settings.ai_moderation_enabled
    if moderation_wakeup:
        moderation_wakeup.set()


def get_ai_settings_controller() -> AISettingsController:
    global ai_settings_controller
    if ai_settings_controller is None:
        ai_settings_controller = AISettingsController(
            lambda: DB_PATH, lambda: BASE_DIR / ".env", lambda: SETTINGS,
            apply_ai_settings, send_message, tg, is_owner, clear_admin_state, present_admin_view,
        )
    return ai_settings_controller


async def enqueue_moderation(message: dict[str, Any], update_id: int, text: str, *, edited: bool,
                             acknowledge: bool = True) -> None:
    chat_id = int(message["chat"]["id"])
    status = await asyncio.to_thread(
        moderation_repository.enqueue,
        DB_PATH, update_id, chat_id, int(message["message_id"]),
        moderation_service.snapshot(message), text, edited,
    )
    if status == "full":
        await send_message(chat_id, "留言隊列暫時已滿，這條訊息尚未接收，請稍後重新傳送。")
        return
    if status == "queued":
        if moderation_wakeup:
            moderation_wakeup.set()
        if not edited and acknowledge:
            await send_message(chat_id, "留言已收到，我看到後會通過 Bot 回覆你。")


async def notify_moderation_pending() -> None:
    if await asyncio.to_thread(moderation_repository.claim_error_notice, DB_PATH):
        for admin_id in sorted(ADMIN_IDS):
            await send_message(
                admin_id, "防廣告檢測出現故障，部分留言已暫存，請檢查設定。",
                reply_markup=inline_keyboard([[("查看暫存", "moderation:1:error")]]),
            )


def moderation_inbox() -> ModerationInbox:
    return ModerationInbox(DB_PATH, ADMIN_IDS, present_admin_view, send_message, tg,
                           answer_callback_query, admin_delivery_wakeup, moderation_wakeup,
                           AI_MODERATION_ENABLED or SETTINGS.spam_rules_enabled)


async def show_moderation_queue(admin_id: int, page: int = 1,
                                callback: dict[str, Any] | None = None) -> None:
    if not is_admin(admin_id):
        return
    clear_admin_state(admin_id)
    moderation_repository.cancel_config_input(DB_PATH, admin_id)
    await moderation_inbox().show(admin_id, page, callback)


async def handle_moderation_callback(callback: dict[str, Any], action: str, value: str) -> None:
    admin_id = int(callback["from"]["id"])
    if not is_admin(admin_id) or not is_private_callback(callback):
        await answer_callback_query(callback["id"], "無權限")
        return
    clear_admin_state(admin_id)
    await moderation_inbox().callback(callback, action, value)


def normalize_command_text(text: str) -> str:
    if not text.startswith("/"):
        return text
    first, separator, remainder = text.partition(" ")
    command = first.split("@", 1)[0].lower()
    return f"{command} {remainder}" if separator else command


async def handle_user_message(message: dict[str, Any], update_id: int) -> None:
    chat_id = int(message["chat"]["id"])
    if await asyncio.to_thread(is_blacklisted, chat_id):
        return

    acknowledge = True
    if group_id := message.get("media_group_id"):
        allowed, should_notify, retry_after, acknowledge = await asyncio.to_thread(
            access_repository.check_message_rate_limit, DB_PATH, chat_id, USER_RATE_LIMIT_COUNT,
            USER_RATE_LIMIT_WINDOW_SECONDS, USER_RATE_LIMIT_COOLDOWN_SECONDS, group_id,
        )
    else:
        allowed, should_notify, retry_after = await asyncio.to_thread(check_user_rate_limit, chat_id)
    if not allowed:
        if should_notify:
            await send_message(
                chat_id,
                f"傳送得太快了，請等待約 {retry_after} 秒後再試。",
                parse_mode=None,
            )
        return

    command_text = normalize_command_text(message.get("text") or "")
    if command_text.strip() == "/myid":
        await send_message(chat_id, f"你的 Telegram ID：<code>{chat_id}</code>")
        return
    if command_text == "/start" or command_text.startswith("/start "):
        await send_welcome(chat_id)
        return

    text = message_content(message)
    if AI_MODERATION_ENABLED or SETTINGS.spam_rules_enabled:
        await enqueue_moderation(message, update_id, text, edited=False, acknowledge=acknowledge)
        return

    saved = await asyncio.to_thread(
        persist_user_event,
        update_id,
        message["from"],
        text,
        message,
        event_type="message",
        title="收到使用者訊息",
    )
    if not saved:
        return
    if acknowledge:
        await send_message(chat_id, "留言已收到，我看到後會通過 Bot 回覆你。")
    if admin_delivery_wakeup:
        admin_delivery_wakeup.set()


async def handle_user_edited_message(message: dict[str, Any], update_id: int) -> None:
    user = message["from"]
    chat_id = int(message["chat"]["id"])
    command_text = normalize_command_text(message.get("text") or "")
    if command_text.strip() in {"/start", "/myid"} or command_text.startswith("/start "):
        return
    if await asyncio.to_thread(is_blacklisted, chat_id):
        return

    allowed, should_notify, retry_after = await asyncio.to_thread(check_user_rate_limit, chat_id)
    if not allowed:
        if should_notify:
            await send_message(
                chat_id,
                f"修改得太頻繁了，請等待約 {retry_after} 秒後再試。",
                parse_mode=None,
            )
        return

    text = message_content(message)
    if AI_MODERATION_ENABLED or SETTINGS.spam_rules_enabled:
        await enqueue_moderation(message, update_id, text, edited=True)
        return

    await asyncio.to_thread(
        persist_user_event,
        update_id,
        user,
        text,
        message,
        event_type="edited_message",
        title="使用者修改了訊息",
        edited=True,
    )
    if admin_delivery_wakeup:
        admin_delivery_wakeup.set()


def prepare_admin_reply_delivery(
    update_id: int | None,
    admin_id: int,
    admin_chat_id: int,
    admin_message_id: int,
    user_chat_id: int,
    route: str,
    read_through_seq: int = 0,
) -> str:
    return delivery_repository.prepare_reply(
        DB_PATH,
        update_id,
        admin_id,
        admin_chat_id,
        admin_message_id,
        user_chat_id,
        route,
        read_through_seq,
    )


def mark_admin_reply_sending(admin_chat_id: int, admin_message_id: int) -> bool:
    return delivery_repository.mark_reply_sending(
        DB_PATH,
        admin_chat_id,
        admin_message_id,
    )


def fail_admin_reply_delivery(
    admin_chat_id: int,
    admin_message_id: int,
    result: TelegramSendResult,
) -> None:
    delivery_repository.fail_reply(
        DB_PATH,
        admin_chat_id,
        admin_message_id,
        result,
    )


def mark_admin_reply_unknown(
    admin_chat_id: int,
    admin_message_id: int,
    error: str,
) -> None:
    delivery_repository.mark_reply_unknown(
        DB_PATH,
        admin_chat_id,
        admin_message_id,
        error,
    )


def complete_admin_reply_delivery(
    admin_chat_id: int,
    admin_message_id: int,
    user_chat_id: int,
    admin_id: int,
    route: str,
    content: str,
    kind: str,
    result: TelegramSendResult,
    admin_message_thread_id: int | None = None,
) -> None:
    delivery_repository.complete_reply(
        DB_PATH,
        admin_chat_id,
        admin_message_id,
        user_chat_id,
        admin_id,
        route,
        content,
        kind,
        result,
        admin_message_thread_id,
    )


async def send_admin_reply_status(
    admin_id: int, target_chat_id: int, route: str, *, duplicate: bool = False,
    message_id: int | None = None,
) -> None:
    if duplicate:
        return
    if message_id is not None:
        try:
            result = await tg("setMessageReaction", {
                "chat_id": admin_id, "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": "\U0001f44d"}],
            })
            if result.get("ok"):
                return
        except Exception:
            pass
    await send_message(admin_id, f"已傳送給 {chat_label_html(target_chat_id)}。")


async def send_admin_reply_uncertain(admin_id: int, target_chat_id: int) -> None:
    await send_message(
        admin_id,
        "<b>投遞結果不確定</b>\n\n"
        f"聯絡人：{chat_label_html(target_chat_id)}\n"
        "為避免重複傳送，Bot 沒有自動重放。請先確認使用者側，再重新傳送一條新訊息。",
        reply_markup=admin_user_keyboard(target_chat_id, viewer_admin_id=admin_id),
    )


async def handle_admin_command(admin_id: int, text: str) -> bool:
    if not is_admin(admin_id):
        return False
    command = text.split(maxsplit=1)[0] if text else ""
    if text == "/ai":
        await get_ai_settings_controller().panel(admin_id)
    elif command == "/start":
        await show_admin_dashboard(admin_id)
    elif text == "/myid":
        await send_message(admin_id, f"你的 Telegram ID：<code>{admin_id}</code>")
    elif text == "/cancel":
        target = clear_admin_state(admin_id)
        await send_message(
            admin_id, "已退出持續回覆。" if target is not None else "目前沒有正在回覆的聯絡人。",
            reply_markup=admin_dashboard_keyboard(admin_id),
        )
    elif text == "/settings":
        await show_settings(admin_id)
    elif text == "/moderation":
        await show_moderation_queue(admin_id)
    elif text == "/inbox":
        await show_conversation_queue(admin_id, "inbox")
    elif text == "/users":
        await show_conversation_queue(admin_id, "all")
    elif command in {
        "/broadcast", "/broadcast_status", "/broadcast_retry", "/audit", "/reply", "/send",
        "/takeover", "/close", "/pending", "/closed", "/blacklist", "/unblacklist", "/blacklist_list",
    }:
        await send_message(admin_id, "該舊指令已移除，請從聊天列表選擇聯絡人。", reply_markup=admin_dashboard_keyboard(admin_id))
    else:
        return False
    return True


async def handle_admin_edit(message: dict[str, Any]) -> None:
    admin_id = int(message["from"]["id"])
    if not is_admin(admin_id) or not is_private_chat_message(message) or message["chat"]["id"] != admin_id:
        return
    if await get_ai_settings_controller().message(message, edited=True):
        return
    link = await asyncio.to_thread(get_message_link, admin_id, message["message_id"])
    if link and link["direction"] == "admin_to_user":
        await send_message(admin_id, "目前不支援同步修改已傳送給對方的訊息，請重新傳送更正內容")


async def handle_admin_message(message: dict[str, Any], update_id: int | None = None) -> None:
    admin_id = int(message["from"]["id"])
    if not is_admin(admin_id):
        return

    controller = get_ai_settings_controller()
    command = admin_command(message)
    if command:
        controller.cancel_test(admin_id)
    if await controller.message(message):
        return

    if command:
        moderation_repository.cancel_config_input(DB_PATH, admin_id)
        text = normalize_command_text(message["text"])
        if await handle_admin_command(admin_id, text):
            return
        await send_message(
            admin_id,
            "<b>未知管理員指令</b>\n\n請從命令選單選擇，或返回首頁。",
            reply_markup=admin_dashboard_keyboard(admin_id),
        )
        return

    content = message_content(message)
    target_chat_id, target_source = resolve_admin_message_target(admin_id, message)
    if target_source == "unmapped_reply":
        clear_admin_state(admin_id)
        await send_message(
            admin_id,
            "<b>無法辨識回覆對象</b>\n\n"
            "這條被回覆的訊息沒有使用者映射。為防止發錯人，本次訊息沒有傳送。\n"
            "請 Reply 使用者通知，或點擊下方“持續回覆”後重試。",
            reply_markup=admin_dashboard_keyboard(admin_id),
        )
        return
    if not target_chat_id:
        await send_message(
            admin_id,
            "<b>尚未選擇回覆對象</b>\n\n"
            "請打開會話列表選擇使用者，或直接 Reply 該使用者的留言通知。",
            reply_markup=admin_dashboard_keyboard(admin_id),
        )
        return

    if target_source == "reply" and get_admin_state(admin_id) != target_chat_id:
        clear_admin_state(admin_id)

    if is_blacklisted(target_chat_id):
        await send_message(
            admin_id,
            "這位聯絡人已被封鎖，請先解除封鎖再回覆。",
            reply_markup=admin_user_keyboard(target_chat_id, viewer_admin_id=admin_id),
        )
        return

    admin_chat_id = int(message["chat"]["id"])
    admin_message_id = int(message["message_id"])
    conversation = get_conversation(target_chat_id)
    read_through = int(conversation["last_read_seq"]) if conversation else 0
    if target_source == "reply":
        source_id = message["reply_to_message"]["message_id"]
        event = db_fetchone(
            "SELECT e.conversation_seq FROM admin_deliveries d JOIN inbound_events e ON e.update_id=d.update_id "
            "WHERE d.admin_chat_id=? AND d.admin_message_id=? AND d.user_chat_id=?",
            (admin_chat_id, source_id, target_chat_id),
        )
        if event:
            read_through = int(event["conversation_seq"])
    delivery_status = prepare_admin_reply_delivery(
        update_id,
        admin_id,
        admin_chat_id,
        admin_message_id,
        target_chat_id,
        target_source,
        read_through,
    )
    if delivery_status == "sent":
        await send_admin_reply_status(
            admin_id, target_chat_id, target_source, duplicate=True
        )
        return
    if delivery_status == "unknown":
        await send_admin_reply_uncertain(admin_id, target_chat_id)
        return
    if delivery_status == "failed":
        await send_message(
            admin_id,
            "上一輪傳送已經明確失敗。請檢查原因後傳送一條新的回覆。",
        )
        return
    if not mark_admin_reply_sending(admin_chat_id, admin_message_id):
        await send_admin_reply_uncertain(admin_id, target_chat_id)
        return

    delivery_result = await copy_message(
        target_chat_id,
        admin_chat_id,
        admin_message_id,
    )
    if not delivery_result:
        fail_admin_reply_delivery(
            admin_chat_id, admin_message_id, delivery_result
        )
        await send_message(admin_id, delivery_failure_message(delivery_result))
        return
    try:
        complete_admin_reply_delivery(
            admin_chat_id,
            admin_message_id,
            target_chat_id,
            admin_id,
            target_source,
            content,
            message_kind(message),
            delivery_result,
            message.get("message_thread_id"),
        )
    except Exception as exc:
        with contextlib.suppress(Exception):
            mark_admin_reply_unknown(admin_chat_id, admin_message_id, str(exc))
        await send_admin_reply_uncertain(admin_id, target_chat_id)
        return
    await send_admin_reply_status(admin_id, target_chat_id, target_source, message_id=admin_message_id)


async def handle_callback(callback: dict[str, Any]) -> None:
    admin_id = int(callback.get("from", {}).get("id", 0))
    if is_admin(admin_id) and is_private_callback(callback):
        lock = admin_ui_locks.setdefault(admin_id, asyncio.Lock())
        if lock.locked() and str(callback.get("data", "")).startswith(("refresh:", "queue:", "contact:")):
            await answer_callback_query(callback["id"], "上一項操作仍在處理，請稍後再重新整理")
            return
        async with lock:
            await dispatch_callback(callback)
    else:
        await dispatch_callback(callback)


async def dispatch_callback(callback: dict[str, Any]) -> None:
    callback_id = callback["id"]
    admin_id = int(callback["from"]["id"])
    data = callback.get("data", "")
    if not is_private_callback(callback):
        await answer_callback_query(callback_id, "請在私聊中使用")
        return
    if data in {"user_help", "user_guide"}:
        chat_id = int(callback["message"]["chat"]["id"])
        if is_blacklisted(chat_id):
            await answer_callback_query(callback_id, "目前不可用")
            return
        await answer_callback_query(callback_id)
        text = ui.USER_HELP if data == "user_help" else ui.USER_GUIDE
        await send_message(chat_id, text)
        return
    if not is_admin(admin_id):
        await answer_callback_query(callback_id, "無權限")
        return
    if ":" not in data:
        await answer_callback_query(callback_id, "該按鈕已失效，請打開首頁")
        return
    action, value = data.split(":", 1)
    if action != "ai" and ai_settings_controller:
        ai_settings_controller.cancel_test(admin_id)
    if action == "ai":
        if not is_owner(admin_id):
            await answer_callback_query(callback_id, "僅負責人可管理防廣告")
            return
        if value.startswith("test_confirm:"):
            await answer_callback_query(callback_id, "正在背景測試，請稍候")
        else:
            clear_admin_state(admin_id)
            await answer_callback_query(callback_id)
        await get_ai_settings_controller().callback(admin_id, value, callback)
        return
    moderation_repository.cancel_config_input(DB_PATH, admin_id)
    if action == "cleanup":
        await _cleanup_callback(callback, admin_id, value)
        return
    if action.startswith("broadcast") or action in {"takeover", "close", "resolve", "reopen"}:
        await answer_callback_query(callback_id, "該功能已移除，請使用聊天列表")
        return
    if action.startswith("moderation"):
        await handle_moderation_callback(callback, action, value)
        return
    if action == "delivery_retry":
        if not is_owner(admin_id) or not value.isascii() or not value.isdigit() or len(value) > 18:
            await answer_callback_query(callback_id, "無權限或參數無效")
            return
        status = retry_admin_delivery(int(value))
        if status == "pending" and admin_delivery_wakeup:
            admin_delivery_wakeup.set()
        await answer_callback_query(callback_id, "已重新排隊" if status == "pending" else "目前不能重試")
        return
    if action in {"settings", "admin", "queue", "read_all", "refresh"}:
        await _navigation_callback(callback, admin_id, action, value)
    elif action == "read":
        await _read_callback(callback, admin_id, value)
    elif action == "delete_confirm":
        await _delete_confirmation_callback(callback, admin_id, value)
    else:
        await _contact_callback(callback, admin_id, action, value)


async def _cleanup_callback(callback: dict[str, Any], admin_id: int, value: str) -> None:
    callback_id = callback["id"]
    if not is_owner(admin_id):
        await answer_callback_query(callback_id, "僅負責人可刪除所有會話")
        return
    if value == "all":
        clear_admin_state(admin_id)
        try:
            token, count = await asyncio.to_thread(conversation_repository.prepare_cleanup, DB_PATH, admin_id)
        except ValueError as exc:
            await answer_callback_query(callback_id, str(exc))
            return
        if not count:
            await answer_callback_query(callback_id, "目前沒有可刪除的會話")
            await show_conversation_queue(admin_id, "all", callback=callback)
            return
        await answer_callback_query(callback_id)
        await present_admin_view(
            admin_id, f"<b>刪除所有會話？</b>\n\n目前列出的 {count} 個會話將從所有管理員的列表移除，"
            "並退出相應的持續回覆。\n\n<b>保留的內容</b>\n聊天記錄、原生 Reply 對應與 Telegram 訊息都會保留，"
            "不會解除封鎖或刪除暫存留言。\n\n<b>留言保護</b>\n確認期間新增、收到新留言或編輯的會話不會被刪除；"
            "已移除的會話在對方再次留言後會恢復。\n\n確認有效期為 3 分鐘。",
            inline_keyboard([[("確認刪除所有會話", f"cleanup:confirm:{token}", "danger")],
                             [("保留所有會話", f"cleanup:cancel:{token}")],
                             [("返回所有會話", "queue:all:1")]]), callback,
        )
        return
    operation, _, token = value.partition(":")
    if (operation not in {"confirm", "cancel"} or not token.isascii() or len(token) != 16
            or any(not (char.isalnum() or char in "-_") for char in token)):
        await answer_callback_query(callback_id, "確認資料無效")
        return
    result = await asyncio.to_thread(conversation_repository.finish_cleanup, DB_PATH, admin_id, token,
                                     cancel=operation == "cancel")
    if result.status == "archived":
        notice = f"已移除 {result.archived} 個會話；保留 {result.preserved} 個新增或更新的會話。聊天記錄未刪除。"
    elif result.status == "canceled":
        notice = "已取消，所有會話與未讀狀態都保留。"
    else:
        await answer_callback_query(callback_id, "確認已使用、過期或失效，未刪除任何會話")
        return
    await answer_callback_query(callback_id, "會話整理完成" if result.status == "archived" else "已取消")
    await show_conversation_queue(admin_id, "all", callback=callback, notice=notice)


async def _navigation_callback(callback: dict[str, Any], admin_id: int, action: str, value: str) -> None:
    callback_id = callback["id"]
    if action == "settings":
        parts = value.split(":")
        if parts == ["panel"]:
            clear_admin_state(admin_id)
            await answer_callback_query(callback_id)
            await show_settings(admin_id, callback)
        elif len(parts) == 2 and parts[0] == "blocked" and parse_callback_page(parts[1]) is not None:
            clear_admin_state(admin_id)
            await answer_callback_query(callback_id)
            await show_blocked_contacts(admin_id, int(parts[1]), callback)
        else:
            await answer_callback_query(callback_id, "頁面無效")
        return
    if action == "admin":
        if value == "dashboard":
            clear_admin_state(admin_id)
            await answer_callback_query(callback_id)
            await show_admin_dashboard(admin_id, callback)
        else:
            await answer_callback_query(callback_id, "頁面無效")
        return

    queue_name, _, raw_page = value.partition(":")
    page = parse_callback_page(raw_page or None)
    if page is None:
        await answer_callback_query(callback_id, "頁碼無效")
        return
    if queue_name not in QUEUE_LABELS and not (action in {"read_all", "refresh"} and queue_name == "dashboard" and page == 1):
        await answer_callback_query(callback_id, "該列表已更新，請返回首頁")
        return
    notice = ""
    if queue_name != "dashboard":
        clear_admin_state(admin_id)
    if action == "read_all":
        count = await asyncio.to_thread(conversation_repository.mark_all_read, DB_PATH)
        add_admin_audit(admin_id, "mark_all_read", details=f"conversations={count}")
        notice = ui.all_read_notice(count)
        await answer_callback_query(callback_id, notice)
    else:
        if action == "refresh":
            await answer_callback_query(callback_id, "正在重新整理；沒有新內容時畫面保持不變")
        else:
            await answer_callback_query(callback_id)
    if queue_name == "dashboard":
        await show_admin_dashboard(admin_id, callback, preserve_reply=True, notice=notice)
    else:
        await show_conversation_queue(admin_id, queue_name, page, callback, notice=notice)


async def _read_callback(callback: dict[str, Any], admin_id: int, value: str) -> None:
    callback_id = callback["id"]
    parts = value.split(":")
    if (len(parts) not in {2, 4}
            or any(not part.isascii() or not part.isdigit() or len(part) > 18 for part in parts[:2])
            or (len(parts) == 4 and (parts[2] not in CONTACT_CONTEXTS or parse_callback_page(parts[3]) is None))):
        await answer_callback_query(callback_id, "參數無效")
        return
    chat_id, through = int(parts[0]), int(parts[1])
    row = get_conversation(chat_id)
    message_id = callback["message"].get("message_id")
    link = get_message_link(admin_id, message_id) if isinstance(message_id, int) else None
    if (not row or through > int(row["last_inbound_seq"])
            or (link and int(link["user_chat_id"]) != chat_id)):
        await answer_callback_query(callback_id, "留言對應關係已變更，未更新閱讀狀態")
        return
    conversation_repository.mark_read(DB_PATH, chat_id, through)
    await answer_callback_query(callback_id, "已將這批留言標為已讀，之後的新留言不受影響")
    if link:
        updated = await edit_message_reply_markup(admin_id, message_id, admin_user_keyboard(chat_id, admin_id, read_through_seq=through))
        if not updated:
            await send_message(admin_id, "閱讀狀態已更新，但原按鈕暫時無法更新。可重新整理留言中心確認。",
                               reply_markup=admin_dashboard_keyboard(admin_id))
    else:
        queue_name, page = (parts[2], int(parts[3])) if len(parts) == 4 else ("all", 1)
        if get_admin_state(admin_id) not in {None, chat_id}:
            await show_admin_dashboard(admin_id, callback, preserve_reply=True,
                                       notice="已更新這批留言的閱讀狀態，目前的持續回覆對象未變更。")
        else:
            await show_contact(admin_id, chat_id, callback, queue_name=queue_name, page=page, mark_seen=False)


async def _delete_confirmation_callback(callback: dict[str, Any], admin_id: int, value: str) -> None:
    callback_id = callback["id"]
    raw_id, _, revision = value.partition(":")
    if revision.isascii() and revision.isdigit():
        await answer_callback_query(callback_id, "此確認已失效，請重新打開刪除確認")
        return
    parts = (raw_id, revision.removeprefix("r"))
    if not revision.startswith("r") or any(
        not part.isascii() or not part.isdigit() or len(part) > 18 for part in parts
    ):
        await answer_callback_query(callback_id, "參數無效")
        return
    chat_id, expected_revision = map(int, parts)
    result = conversation_repository.archive(DB_PATH, chat_id, expected_revision)
    if result == "changed":
        await answer_callback_query(callback_id, "有新留言或編輯，未刪除會話")
        await present_admin_view(
            admin_id, "<b>會話已更新</b>\n\n確認期間收到了新留言或編輯，本次未刪除，也未變更已讀狀態。",
            inline_keyboard([[("查看新留言", f"detail:{chat_id}")], [("返回聊天", "queue:all:1")]]), callback,
        )
    elif result == "archived":
        add_admin_audit(admin_id, "conversation_archive", chat_id)
        await answer_callback_query(callback_id, "會話已從列表移除")
        await show_conversation_queue(admin_id, "all", callback=callback)
    else:
        await answer_callback_query(callback_id, "會話不存在或已更新")


async def _contact_callback(callback: dict[str, Any], admin_id: int, action: str, value: str) -> None:
    callback_id = callback["id"]
    context = parse_contact_context(value)
    contextual = action in {"user", "contact", "reply_start", "reply_end"}
    if contextual and (context is None or len(value.split(":")) != 3):
        await answer_callback_query(callback_id, "頁面無效")
        return
    if context is None:
        await answer_callback_query(callback_id, "參數無效")
        return
    chat_id, queue_name, page = context
    suffix = f"{chat_id}:{queue_name}:{page}"
    if action in {"blacklist", "blacklist_confirm"} and is_admin(chat_id):
        await answer_callback_query(callback_id, "無法封鎖管理員或負責人")
        return
    if not user_repository.get(DB_PATH, chat_id) and not is_blacklisted(chat_id):
        await answer_callback_query(callback_id, "聯絡人不存在")
        return
    if contextual or action in {"reply", "detail"}:
        activate = action in {"reply", "reply_start"}
        if activate and is_blacklisted(chat_id):
            await answer_callback_query(callback_id, "請先解除封鎖")
            return
        if action == "reply_end" and clear_admin_state(admin_id, expected_target_chat_id=chat_id) is None:
            await answer_callback_query(callback_id, "這不是目前的回覆對象，未變更其他會話")
            return
        if get_admin_state(admin_id) not in {None, chat_id}:
            clear_admin_state(admin_id)
        await answer_callback_query(callback_id)
        await show_contact(admin_id, chat_id, callback, queue_name=queue_name, page=page,
                           activate_reply=activate, mark_seen=action != "reply_end")
        return
    if action == "cancel":
        cleared = clear_admin_state(admin_id, expected_target_chat_id=chat_id)
        await answer_callback_query(callback_id, "已退出回覆" if cleared is not None else "這不是目前回覆會話")
        if cleared is not None:
            await show_contact(admin_id, chat_id, callback, queue_name=queue_name, page=page, mark_seen=False)
    elif action == "more":
        clear_admin_state(admin_id)
        button: ButtonSpec = (("解除封鎖", f"unblacklist:{suffix}", "success") if is_blacklisted(chat_id)
                              else ("封鎖聯絡人", f"blacklist:{suffix}", "danger"))
        await answer_callback_query(callback_id)
        await present_admin_view(admin_id, f"<b>{chat_label_html(chat_id)} · 會話操作</b>\n\n"
                                 "<b>整理聊天</b>\n刪除會話只移出列表，保留歷史；對方再次留言時會重新出現。\n\n"
                                 "<b>阻止聯繫</b>\n封鎖後不再接收該聯絡人的留言，可在設定中解除。", inline_keyboard([
            [("刪除會話", f"delete:{suffix}", "danger")], [button],
            [("返回會話", f"contact:{suffix}")],
            [("返回封鎖名單" if queue_name == "blocked" else "返回會話列表", keyboards.contact_back_callback(queue_name, page))],
        ]), callback)
    elif action == "delete":
        row = get_conversation(chat_id)
        if not row:
            await answer_callback_query(callback_id, "會話不存在")
            return
        clear_admin_state(admin_id)
        await answer_callback_query(callback_id)
        await present_admin_view(
            admin_id, f"<b>刪除與 {chat_label_html(chat_id)} 的會話？</b>\n\n"
            "會從所有管理員的聊天列表移除，並退出針對該聯絡人的持續回覆。\n\n"
            "聊天記錄與原生 Reply 對應關係仍會保留；不會刪除 Telegram 訊息或封鎖對方。"
            "對方再次留言後，會話會自動重新出現。",
            inline_keyboard([[("確認刪除會話", f"delete_confirm:{chat_id}:r{row['inbound_revision']}", "danger")],
                             [("保留會話", f"more:{suffix}")]]), callback,
        )
    elif action == "blacklist":
        clear_admin_state(admin_id)
        await answer_callback_query(callback_id)
        await present_admin_view(
            admin_id, f"封鎖 {chat_label_html(chat_id)}？\n後續訊息將被攔截。",
            inline_keyboard([[("確認封鎖", f"blacklist_confirm:{suffix}", "danger"),
                              ("取消", f"blacklist_cancel:{suffix}")]]), callback,
        )
    elif action == "blacklist_cancel":
        await answer_callback_query(callback_id, "已取消")
        await show_contact(admin_id, chat_id, callback, queue_name=queue_name, page=page)
    elif action == "blacklist_confirm":
        blacklist_user(chat_id, admin_id, "管理員確認")
        await answer_callback_query(callback_id, "已封鎖")
        await show_contact(admin_id, chat_id, callback, queue_name=queue_name, page=page, mark_seen=False)
    elif action == "unblacklist":
        unblacklist_user(chat_id, admin_id)
        await answer_callback_query(callback_id, "已解除封鎖")
        if user_repository.get(DB_PATH, chat_id):
            await show_contact(admin_id, chat_id, callback, queue_name=queue_name, page=page)
        else:
            await show_blocked_contacts(admin_id, page, callback)
    else:
        await answer_callback_query(callback_id, "該按鈕已失效，請打開首頁")


async def read_limited_request_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            declared_length = int(content_length)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="invalid content length",
            ) from exc
        if declared_length < 0:
            raise HTTPException(status_code=400, detail="invalid content length")
        if declared_length > max_bytes:
            raise HTTPException(status_code=413, detail="request too large")

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise HTTPException(status_code=413, detail="request too large")
    return bytes(body)


@app.get("/healthz")
async def healthz() -> dict[str, str | bool]:
    try:
        await asyncio.to_thread(db_fetchone, "SELECT 1 AS ok")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="db unavailable") from exc
    if admin_delivery_worker_task is None or admin_delivery_worker_task.done():
        raise HTTPException(
            status_code=503,
            detail="administrator delivery worker unavailable",
        )
    if moderation_worker_task is None or moderation_worker_task.done():
        raise HTTPException(status_code=503, detail="moderation worker unavailable")
    if DB_BACKUP_ENABLED and (backup_task is None or backup_task.done()):
        raise HTTPException(status_code=503, detail="backup worker unavailable")
    return {
        "ok": True,
        "backup_task": "ok" if DB_BACKUP_ENABLED else "disabled",
        "version": APP_VERSION,
        "moderation_worker": "ok",
        "db": "ok",
        "admin_delivery_worker": "ok",
    }


@app.post("/tg/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
) -> dict[str, bool]:
    if (
        x_telegram_bot_api_secret_token is None
        or not hmac.compare_digest(x_telegram_bot_api_secret_token, WEBHOOK_SECRET)
    ):
        raise HTTPException(status_code=403, detail="invalid secret token")

    content_type = (
        request.headers.get("content-type", "")
        .partition(";")[0]
        .strip()
        .lower()
    )
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="JSON request required")
    body = await read_limited_request_body(request, WEBHOOK_MAX_BODY_BYTES)
    try:
        update = json.loads(body)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="invalid update JSON") from exc
    if not isinstance(update, dict):
        raise HTTPException(status_code=400, detail="invalid update")

    update_id = update.get("update_id")
    if not isinstance(update_id, int) or isinstance(update_id, bool):
        raise HTTPException(status_code=400, detail="invalid update ID")
    event = update.get("callback_query") or update.get("message") or update.get("edited_message")
    sender = event.get("from") if isinstance(event, dict) else None
    sender_id = sender.get("id") if isinstance(sender, dict) else None
    if isinstance(sender_id, int):
        # Let the existing busy-panel guard acknowledge repeated refresh taps immediately.
        ui_lock = admin_ui_locks.get(sender_id)
        if (update.get("callback_query") and ui_lock is not None and ui_lock.locked()
                and is_admin(sender_id) and is_private_callback(event)
                and str(event.get("data", "")).startswith(("refresh:", "queue:", "contact:"))):
            return await process_update(update_id, update, busy_refresh=True)
        async with sender_locks.setdefault(sender_id, asyncio.Lock()):
            return await process_update(update_id, update)
    return await process_update(update_id, update)


async def process_update(update_id: int, update: dict[str, Any], *, busy_refresh: bool = False) -> dict[str, bool]:
    claim_status = await asyncio.to_thread(claim_update, update_id)
    if claim_status == "done":
        return {"ok": True}
    if claim_status == "processing":
        raise HTTPException(status_code=503, detail="update is already processing")
    try:
        if busy_refresh:
            await answer_callback_query(update["callback_query"]["id"], "上一項操作仍在處理，請稍後再重新整理")
        elif "callback_query" in update:
            await handle_callback(update["callback_query"])
        else:
            edited = "edited_message" in update
            message = update.get("edited_message") if edited else update.get("message")
            if (message and "from" in message and not message["from"].get("is_bot")
                    and is_private_chat_message(message)):
                from_id = int(message["from"]["id"])
                if is_admin(from_id):
                    if edited:
                        await handle_admin_edit(message)
                    else:
                        await handle_admin_message(message, update_id)
                elif edited:
                    await handle_user_edited_message(message, update_id)
                else:
                    await handle_user_message(message, update_id)

        await asyncio.to_thread(finish_update, update_id)
        return {"ok": True}
    except Exception as exc:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(fail_update, update_id, str(exc))
        logger.exception("Webhook update processing failed update_id=%s", update_id)
        raise HTTPException(status_code=500, detail="update processing failed") from exc
