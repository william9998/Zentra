"""hello-mcp：最小的 MCP Application（Streamable HTTP，`/mcp`）。見 README.md。"""

import os
import sys

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

if os.environ.get("CRASH_ON_START") == "1":
    sys.exit("CRASH_ON_START=1: exiting on purpose")

mcp = MCPServer("hello-mcp", version=os.environ.get("APP_VERSION", "1"))


@mcp.tool()
def greet(name: str) -> str:
    """Say hello to someone."""
    return f"{os.environ.get('GREETING', 'hello')}, {name}!"


@mcp.tool()
def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


# 預設 host 是 127.0.0.1，會開 DNS rebinding 防護、只認 Host: localhost。平台給的網址是 <name>.<domain>，
# 平台檢查時經過 k3s API server 連進來，Host 也不是 localhost；這裡關掉，改由入口與網路規則把關。
app = mcp.streamable_http_app(
    host="0.0.0.0",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)
