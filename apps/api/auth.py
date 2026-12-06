"""`/v1` 的管理者認證（specs/api.md §認證）。

一把管理者 token（`ZENTRA_ADMIN_TOKEN`，只放在 app 的環境變數裡）。兩種帶法：

- 程式（CI、CLI、外部 AI）：`Authorization: Bearer <token>`
- Console：`POST /v1/session` 用 token 換一個 HttpOnly cookie，之後同源請求自動帶上

cookie 裡放的不是 token 本身，是用 token 算出來的 HMAC：外洩的 cookie 換不回 token，
換掉 token 就讓所有 cookie 一起失效。

## 哪些路徑不需要

給「下游呼叫 Agent 的程式」用的路徑照舊（它們用的是 Agent 自己的 `zk_live_…` key，
放在同一個 `Authorization` header —— 所以這些路徑不能再要求管理者 token）：

- `POST /v1/agents/{id}/runs`、`POST /v1/agents/{id}/runs:invoke`
- `GET /v1/runs/{run_id}`、`GET /v1/runs/{run_id}/events`
- `GET /v1/agents/{id}/openapi.json`
- `/v1/session`（登入本身）

## 沒設 token

維持舊行為：`/v1` 全開，啟動時 log 警告。新加的路由**預設受保護**（middleware 是白名單制），
不需要每條路由記得加 dependency。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re

log = logging.getLogger(__name__)

SESSION_COOKIE = "zentra_session"
#: Console 登入維持多久（秒）。過期重新輸入 token。
SESSION_MAX_AGE = 7 * 24 * 3600

_PUBLIC_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"^/v1/agents/[^/]+/runs$")),
    ("POST", re.compile(r"^/v1/agents/[^/]+/runs:invoke$")),
    ("GET", re.compile(r"^/v1/runs/[^/]+$")),
    ("GET", re.compile(r"^/v1/runs/[^/]+/events$")),
    ("GET", re.compile(r"^/v1/agents/[^/]+/openapi\.json$")),
    ("*", re.compile(r"^/v1/session$")),
)

_UNAUTHENTICATED = json.dumps({"error": {
    "code": "UNAUTHENTICATED", "message": "this endpoint needs the admin token: "
    "send Authorization: Bearer <ZENTRA_ADMIN_TOKEN>, or sign in to the Console",
    "run_id": None, "retryable": False, "details": {},
}}).encode()


def is_public(method: str, path: str) -> bool:
    for allowed, pattern in _PUBLIC_ROUTES:
        if (allowed == "*" or allowed == method) and pattern.match(path):
            return True
    return False


def session_value(admin_token: str) -> str:
    return hmac.new(admin_token.encode(), b"zentra-console-session/v1", hashlib.sha256).hexdigest()


def _cookie(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    for key, value in headers:
        if key != b"cookie":
            continue
        for part in value.decode("latin-1").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
    return None


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> str:
    for key, value in headers:
        if key == name:
            return value.decode("latin-1")
    return ""


def authenticated(headers: list[tuple[bytes, bytes]], admin_token: str) -> bool:
    """這個請求有沒有帶對的管理者憑證。`admin_token` 空字串 = 沒啟用，一律 True。"""
    if not admin_token:
        return True
    scheme, _, presented = _header(headers, b"authorization").partition(" ")
    if scheme.lower() == "bearer" and presented and hmac.compare_digest(
            presented.encode(), admin_token.encode()):
        return True
    cookie = _cookie(headers, SESSION_COOKIE)
    return bool(cookie) and hmac.compare_digest(cookie.encode(), session_value(admin_token).encode())


def actor(headers: list[tuple[bytes, bytes]], admin_token: str) -> str:
    """寫進稽核欄位的「誰做的」。現在只有一把管理者 token，所以只分得出帶法。"""
    if not admin_token:
        return "anonymous"
    scheme, _, presented = _header(headers, b"authorization").partition(" ")
    if scheme.lower() == "bearer" and presented and hmac.compare_digest(
            presented.encode(), admin_token.encode()):
        return "admin-token"
    return "console"


class AdminAuthMiddleware:
    """`/v1/*` 除了上面白名單，都要管理者憑證。其他路徑（Console 靜態檔、`/mcp`、`/internal`）不經這裡。"""

    def __init__(self, app, *, admin_token: str) -> None:
        self.app = app
        self.admin_token = admin_token
        if not admin_token:
            log.warning("ZENTRA_ADMIN_TOKEN is not set: /v1 has no platform authentication. "
                        "Set it before exposing this host to anyone but yourself.")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not self.admin_token:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        if not (path == "/v1" or path.startswith("/v1/")) or is_public(scope.get("method", ""), path):
            await self.app(scope, receive, send)
            return
        if authenticated(scope.get("headers") or [], self.admin_token):
            await self.app(scope, receive, send)
            return
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(_UNAUTHENTICATED)).encode())]})
        await send({"type": "http.response.body", "body": _UNAUTHENTICATED})
