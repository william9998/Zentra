"""app 的兩個入口各自只服務該服務的路徑。

    public_port（8000）：`/v1`、`/mcp`、Console、`/healthz`。給人和外部程式。
    gateway_port（8001）：`/internal/*`、`/healthz`。給容器和 registry 的通知。

## 為什麼要分

`/v1` 是管理介面，沒設 `ZENTRA_ADMIN_TOKEN` 時沒有平台層認證（specs/api.md）；設了也不該讓容器碰到。容器的唯一對端是 app，以前跟 `/v1` 是同一個 port，
所以容器裡的程式不帶任何憑證就能列出所有 Agent、讀別人的 Run、啟停容器。
分開之後：

- k3s 模式：NetworkPolicy 只准 Pod 連 gateway_port，public_port 在網路層就連不到。
- Docker 模式：容器跟 app 在同一個沙盒網段，網路層擋不了 port，
  所以這裡再擋一次 —— 從 `SANDBOX_SUBNET` 連進 public_port 的請求一律拒絕。

判斷「從哪個入口進來」用 ASGI scope 的 `server`（這條連線落在本機哪個 port），
不看 Host header —— header 是對方寫的。
"""

from __future__ import annotations

import ipaddress
import json

_NOT_FOUND = json.dumps({"error": {
    "code": "NOT_FOUND", "message": "not found", "run_id": None, "retryable": False, "details": {},
}}).encode()


def _is_internal(path: str) -> bool:
    return path == "/internal" or path.startswith("/internal/")


class PortSplitMiddleware:
    def __init__(self, app, *, gateway_port: int, sandbox_subnet: str | None = None) -> None:
        self.app = app
        self.gateway_port = gateway_port
        self.sandbox_subnet = ipaddress.ip_network(sandbox_subnet) if sandbox_subnet else None

    def _allowed(self, scope) -> bool:
        path = scope.get("path", "")
        if path == "/healthz":
            return True
        server = scope.get("server") or (None, None)
        if server[1] == self.gateway_port:
            return _is_internal(path)
        # public_port：容器的路徑不走這裡，沙盒網段也不准進來
        if _is_internal(path):
            return False
        if self.sandbox_subnet is not None:
            client = scope.get("client") or (None, None)
            try:
                if client[0] and ipaddress.ip_address(client[0]) in self.sandbox_subnet:
                    return False
            except ValueError:
                return False
        return True

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] in ("http", "websocket") and not self._allowed(scope):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(_NOT_FOUND)).encode())]})
            await send({"type": "http.response.body", "body": _NOT_FOUND})
            return
        await self.app(scope, receive, send)
