import asyncio
import hmac
import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, HTTPException, Path as PathParameter, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from tg_bot.config import ADMIN_PANEL_PATH
from tg_bot.repositories import access, users


INIT_DATA_MAX_AGE = 900
TELEGRAM_ID_MAX = (1 << 52) - 1
PAGE_SIZE = 20
ASSET_DIR = Path(__file__).resolve().parent / "admin_static"
PRIVATE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; "
        "connect-src 'self'; frame-ancestors 'self' https://web.telegram.org https://*.web.telegram.org; "
        "base-uri 'none'; form-action 'none'"
    ),
}


def verified_user_id(init_data: str, bot_token: str, *, now: int | None = None) -> int:
    if not 1 <= len(init_data) <= 8192 or not init_data.isascii():
        raise ValueError("invalid init data")
    pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, errors="strict", max_num_fields=40)
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(
        not re.fullmatch(r"[a-zA-Z0-9_]+", key) or "\r" in value or "\n" in value
        for key, value in pairs
    ):
        raise ValueError("invalid init fields")
    signature = fields.pop("hash", "")
    if not re.fullmatch(r"[0-9a-f]{64}", signature):
        raise ValueError("invalid init hash")
    check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret = hmac.digest(b"WebAppData", bot_token.encode(), "sha256")
    expected = hmac.digest(secret, check_string.encode(), "sha256").hex()
    if not hmac.compare_digest(signature, expected):
        raise ValueError("invalid init signature")
    auth_date = fields.get("auth_date", "")
    if not re.fullmatch(r"[0-9]{1,12}", auth_date):
        raise ValueError("invalid auth date")
    age = (int(time.time()) if now is None else now) - int(auth_date)
    if not -30 <= age <= INIT_DATA_MAX_AGE:
        raise ValueError("expired init data")
    user = json.loads(fields.get("user", "null"))
    user_id = user.get("id") if isinstance(user, dict) else None
    if type(user_id) is not int or not 1 <= user_id <= TELEGRAM_ID_MAX:
        raise ValueError("invalid user id")
    return user_id


def build_admin_panel(
    db_path: Callable[[], Path], panel_url: Callable[[], str],
    bot_token: Callable[[], str], is_admin: Callable[[int], bool],
) -> APIRouter:
    router = APIRouter(prefix=ADMIN_PANEL_PATH, include_in_schema=False)

    def require_enabled() -> None:
        if not panel_url():
            raise HTTPException(404, headers=PRIVATE_HEADERS)

    async def require_admin(request: Request) -> int:
        require_enabled()
        scheme, _, init_data = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "tma":
            raise HTTPException(401, headers=PRIVATE_HEADERS)
        try:
            user_id = verified_user_id(init_data, bot_token())
        except (ValueError, RecursionError):
            raise HTTPException(401, headers=PRIVATE_HEADERS) from None
        if not is_admin(user_id):
            raise HTTPException(403, headers=PRIVATE_HEADERS)
        return user_id

    @router.get("")
    async def page() -> FileResponse:
        require_enabled()
        # The shell never includes account credentials or contact data.
        return FileResponse(ASSET_DIR / "index.html", media_type="text/html", headers=PRIVATE_HEADERS)

    @router.get("/assets/{name}")
    async def asset(name: str) -> FileResponse:
        require_enabled()
        media_types = {"panel.css": "text/css", "panel.js": "text/javascript"}
        if name not in media_types:
            raise HTTPException(404, headers=PRIVATE_HEADERS)
        return FileResponse(ASSET_DIR / name, media_type=media_types[name], headers=PRIVATE_HEADERS)

    @router.get("/api/contacts")
    async def contacts(
        _: Annotated[int, Depends(require_admin)],
        tab: Annotated[str, Query(pattern="^(conversations|blocked)$")] = "conversations",
        page: Annotated[int, Query(ge=1, le=10000)] = 1,
        q: Annotated[str, Query(max_length=80)] = "",
    ) -> JSONResponse:
        rows = await asyncio.to_thread(
            access.list_managed_contacts,
            db_path(), blocked_only=tab == "blocked", search=q.strip().removeprefix("@"),
            limit=PAGE_SIZE + 1, offset=(page - 1) * PAGE_SIZE,
        )
        result = [{
            "id": str(row["chat_id"]),
            "name": " ".join(" ".join(str(row[key] or "").split()) for key in ("first_name", "last_name")).strip()[:140],
            "username": str(row["username"] or "")[:64],
            "unread": int(row["unread_count"]),
            "blocked": bool(row["blocked"]),
            "blocked_at": row["blocked_at"],
        } for row in rows[:PAGE_SIZE]]
        return JSONResponse({"contacts": result, "has_next": page < 10000 and len(rows) > PAGE_SIZE}, headers=PRIVATE_HEADERS)

    def set_blocked(admin_id: int, chat_id: int, blocked: bool) -> JSONResponse:
        if blocked:
            if is_admin(chat_id):
                raise HTTPException(409, headers=PRIVATE_HEADERS)
            if users.get(db_path(), chat_id) is None:
                raise HTTPException(404, headers=PRIVATE_HEADERS)
            changed = access.blacklist(db_path(), chat_id, admin_id, "管理後台確認")
        else:
            changed = access.unblacklist(db_path(), chat_id, admin_id)
        return JSONResponse({"blocked": blocked, "changed": changed}, headers=PRIVATE_HEADERS)

    @router.put("/api/blacklist/{chat_id}")
    async def block(
        admin_id: Annotated[int, Depends(require_admin)],
        chat_id: Annotated[int, PathParameter(ge=1, le=TELEGRAM_ID_MAX)],
    ) -> JSONResponse:
        return await asyncio.to_thread(set_blocked, admin_id, chat_id, True)

    @router.delete("/api/blacklist/{chat_id}")
    async def unblock(
        admin_id: Annotated[int, Depends(require_admin)],
        chat_id: Annotated[int, PathParameter(ge=1, le=TELEGRAM_ID_MAX)],
    ) -> JSONResponse:
        return await asyncio.to_thread(set_blocked, admin_id, chat_id, False)

    return router
