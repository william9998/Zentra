"""確認一個服務真的會講 MCP（Streamable HTTP）：`initialize` → `notifications/initialized` → `tools/list`。

只管協定，不管怎麼連到它：呼叫端給一個 `send(method, headers, body) -> Reply`。
k3s 那邊經過 API server 的 Pod proxy 打到「還沒接流量」的新 Pod（`drivers/k3s_apps.py`）。

判定規則（specs/application.md〈MCP 檢查〉）：
- `initialize` 要回 JSON-RPC 結果，帶 `protocolVersion`、`serverInfo.name`、`capabilities`。
- 有宣告 `capabilities.tools` 就要能 `tools/list`，每個工具要有 `name` 與 `inputSchema`；沒宣告就不打。
- 回 `401` 且帶 `WWW-Authenticate`：這是要登入的 MCP 服務（MCP 授權規格就是這樣回），算通過，記成 `auth_required`。
- 只支援 Streamable HTTP（回 JSON 或 SSE）。舊的 HTTP+SSE 傳輸（GET 開串流）不支援。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "zentra-platform-check", "version": "1"}
#: 一個回應最多讀多少（initialize / tools/list 都很小；工具很多時也夠）。
MAX_BODY = 1024 * 1024
#: 記錄下來的工具名稱最多幾個。
MAX_TOOL_NAMES = 100
_EXCERPT = 500


@dataclass
class Reply:
    status: int
    headers: dict[str, str]  # key 一律小寫
    chunks: Iterator[bytes]
    #: 用完一定呼叫。SSE 拿到回應就停、不讀完，所以要**關掉連線**，不能放回連線池重用。
    close: Callable[[], None] = field(default=lambda: None)


Send = Callable[[str, dict[str, str], bytes | None], Reply]


class McpCheckFailed(Exception):
    def __init__(self, message: str, *, step: str, **details: Any) -> None:
        super().__init__(message)
        self.step = step
        self.details = {"step": step, **{k: v for k, v in details.items() if v is not None}}


def check(send: Send, *, path: str) -> dict[str, Any]:
    """通過回傳摘要（存進部署紀錄），不通過拋 McpCheckFailed（連線中斷、逾時也是）。"""
    try:
        return _check(send, path)
    except McpCheckFailed:
        raise
    except Exception as exc:  # noqa: BLE001 —— 讀到一半斷線、逾時
        raise McpCheckFailed(f"connection problem: {type(exc).__name__}", step="connect") from exc


def _check(send: Send, path: str) -> dict[str, Any]:
    session: dict[str, str] = {}

    init = _call(send, session, "initialize", 1, {
        "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO,
    }, allow_auth=True)
    if init is None:  # 401 + WWW-Authenticate
        return _summary(path, auth_required=True)
    result = _result(init, "initialize")
    version = result.get("protocolVersion")
    info = result.get("serverInfo")
    capabilities = result.get("capabilities")
    if not isinstance(version, str) or not version:
        raise McpCheckFailed("initialize result has no protocolVersion", step="initialize", result=_excerpt(result))
    if not isinstance(info, dict) or not isinstance(info.get("name"), str):
        raise McpCheckFailed("initialize result has no serverInfo.name", step="initialize", result=_excerpt(result))
    if not isinstance(capabilities, dict):
        raise McpCheckFailed("initialize result has no capabilities", step="initialize", result=_excerpt(result))
    session["mcp-protocol-version"] = version

    reply = _post(send, session, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    try:
        if not 200 <= reply.status < 300:
            raise McpCheckFailed(f"notifications/initialized was answered with HTTP {reply.status}",
                                 step="initialized", http_status=reply.status, body=_read_text(reply))
    finally:
        reply.close()

    tools = None
    more = False
    if "tools" in capabilities:
        listed = _result(_call(send, session, "tools/list", 2, {}), "tools/list")
        items = listed.get("tools")
        if not isinstance(items, list):
            raise McpCheckFailed("tools/list result has no tools array", step="tools/list", result=_excerpt(listed))
        tools = []
        for index, tool in enumerate(items):
            if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
                raise McpCheckFailed(f"tools[{index}] has no name", step="tools/list", tool=_excerpt(tool))
            if not isinstance(tool.get("inputSchema"), dict):
                raise McpCheckFailed(f"tool {tool['name']!r} has no inputSchema object", step="tools/list",
                                     tool=_excerpt(tool))
            tools.append(tool["name"])
        more = bool(listed.get("nextCursor"))

    if "mcp-session-id" in session:  # 用完就收，不在對方那裡留一個 session
        try:
            send("DELETE", _headers(session), None).close()
        except Exception:  # noqa: BLE001 —— 收不掉不影響結果
            pass
    return _summary(path, version=version, server={"name": info["name"], "version": info.get("version")},
                    tools=tools, more=more)


def _summary(path: str, *, auth_required: bool = False, version: str | None = None,
             server: dict | None = None, tools: list[str] | None = None, more: bool = False) -> dict[str, Any]:
    return {
        "path": path,
        "auth_required": auth_required,
        "protocol_version": version,
        "server": server,
        "tool_count": None if tools is None else len(tools),
        "tools": None if tools is None else tools[:MAX_TOOL_NAMES],
        "more_tools": more,
        "checked_at": datetime.now(UTC).isoformat(),
    }


def _headers(session: dict[str, str]) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if "mcp-session-id" in session:
        headers["Mcp-Session-Id"] = session["mcp-session-id"]
    if "mcp-protocol-version" in session:
        headers["MCP-Protocol-Version"] = session["mcp-protocol-version"]
    return headers


def _post(send: Send, session: dict[str, str], message: dict) -> Reply:
    return send("POST", _headers(session), json.dumps(message).encode())


def _call(send: Send, session: dict[str, str], method: str, request_id: int, params: dict, *,
          allow_auth: bool = False) -> dict | None:
    reply = _post(send, session, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    try:
        if reply.status == 401 and allow_auth and reply.headers.get("www-authenticate"):
            return None
        if reply.status != 200:
            hint = (" — is spec.mcp_path right? (default /mcp)" if reply.status in (404, 405) else "")
            raise McpCheckFailed(f"{method} was answered with HTTP {reply.status}{hint}", step=method,
                                 http_status=reply.status, body=_read_text(reply))
        if "mcp-session-id" in reply.headers and "mcp-session-id" not in session:
            session["mcp-session-id"] = reply.headers["mcp-session-id"]
        kind = reply.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind == "application/json":
            return _match(_json(_read(reply), method), request_id, method)
        if kind == "text/event-stream":
            return _from_events(reply, request_id, method)
        raise McpCheckFailed(f"{method} returned content type {kind or '(none)'}; expected application/json "
                             "or text/event-stream (Streamable HTTP)", step=method, body=_read_text(reply))
    finally:
        reply.close()


def _result(message: dict, method: str) -> dict:
    if "error" in message:
        error = message["error"] if isinstance(message["error"], dict) else {}
        raise McpCheckFailed(f"{method} returned a JSON-RPC error: {str(error.get('message'))[:200]}",
                             step=method, error=_excerpt(message["error"]))
    result = message.get("result")
    if not isinstance(result, dict):
        raise McpCheckFailed(f"{method} response has no result object", step=method, body=_excerpt(message))
    return result


def _match(payload: Any, request_id: int, method: str) -> dict:
    """JSON 回應可以是一則或一批；找 id 對得上的那則。"""
    for item in payload if isinstance(payload, list) else [payload]:
        if isinstance(item, dict) and item.get("id") == request_id and ("result" in item or "error" in item):
            return item
    raise McpCheckFailed(f"{method} response is not a JSON-RPC response with id {request_id}", step=method,
                         body=_excerpt(payload))


def _from_events(reply: Reply, request_id: int, method: str) -> dict:
    """SSE：一則一則讀，拿到對應的回應就停（對方可能先送通知）。"""
    buffer = b""
    seen = 0
    for chunk in reply.chunks:
        seen += len(chunk)
        if seen > MAX_BODY:
            break
        buffer += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in buffer:
            event, buffer = buffer.split(b"\n\n", 1)
            data = b"\n".join(line[5:].lstrip(b" ") for line in event.split(b"\n") if line.startswith(b"data:"))
            if not data:
                continue
            try:
                payload = json.loads(data)
            except ValueError:
                continue
            for item in payload if isinstance(payload, list) else [payload]:
                if isinstance(item, dict) and item.get("id") == request_id and ("result" in item or "error" in item):
                    return item
    raise McpCheckFailed(f"the event stream for {method} ended without a response to it", step=method,
                         body=buffer.decode(errors="replace")[:_EXCERPT] or None)


def _read(reply: Reply) -> bytes:
    data = b""
    for chunk in reply.chunks:
        data += chunk
        if len(data) > MAX_BODY:
            raise McpCheckFailed(f"response is larger than {MAX_BODY} bytes", step="read")
    return data


def _read_text(reply: Reply) -> str | None:
    try:
        data = b""
        for chunk in reply.chunks:
            data += chunk
            if len(data) >= _EXCERPT:
                break
    except Exception:  # noqa: BLE001
        return None
    return data.decode(errors="replace")[:_EXCERPT] or None


def _json(data: bytes, method: str) -> Any:
    try:
        return json.loads(data)
    except ValueError:
        raise McpCheckFailed(f"{method} response is not JSON", step=method,
                             body=data.decode(errors="replace")[:_EXCERPT]) from None


def _excerpt(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:_EXCERPT]
