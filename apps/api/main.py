from contextlib import asynccontextmanager

from fastapi import FastAPI, Response
from fastapi.exceptions import RequestValidationError
from redis.asyncio import Redis

from apps.api import db
from apps.api.config import check_production, get_settings
from apps.api.errors import ZentraError, internal_error_handler, validation_error_handler, zentra_error_handler
from apps.api.auth import AdminAuthMiddleware
from apps.api.routers import (
    access_tokens, agents, app_delete_requests, audit, applications, internal, mcp_keys, projects, registries, runs,
    session, users,
)
from apps.api.services import work
from apps.api.mcp import mount_mcp
from apps.api.portsplit import PortSplitMiddleware
from apps.api.static import mount_console
from apps.api.version import version

settings = get_settings()


check_production(settings, "app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # redis-py 8 起預設 5 秒讀不到回應就丟 TimeoutError。取工作的長輪詢（BRPOP）
    # 要掛 25 秒，照預設每次都在第 5 秒變成 500，所以上限要比長輪詢長。
    app.state.redis = Redis.from_url(
        settings.redis_url, decode_responses=True,
        socket_timeout=work.LONG_POLL_SECONDS + 10,
    )
    await db.init_pool()
    try:
        yield
    finally:
        await db.close_pool()
        await app.state.redis.aclose()


app = FastAPI(
    title="Zentra API",
    version="0.3.1",
    lifespan=lifespan,
    description="Agent 平台。每個 Agent 天生有 REST 門面，並可被勾選進單一 MCP 接口 /mcp（P3）。",
)
# 兩個入口各自只服務該服務的路徑：容器只連得到 /internal/*（apps/api/portsplit.py）
# 先加的在內層：入口分流先擋，通過的 /v1 再驗管理者憑證（apps/api/auth.py）。
app.add_middleware(AdminAuthMiddleware, admin_token=settings.admin_token)
app.add_middleware(PortSplitMiddleware, gateway_port=settings.gateway_port,
                   sandbox_subnet=settings.sandbox_subnet)
app.add_exception_handler(ZentraError, zentra_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(Exception, internal_error_handler)
app.include_router(runs.router)
app.include_router(agents.router)
app.include_router(mcp_keys.router)
app.include_router(applications.router)
app.include_router(applications.deployments_router)
app.include_router(app_delete_requests.router)
app.include_router(access_tokens.router)
app.include_router(audit.router)
app.include_router(projects.router)
app.include_router(registries.router)
app.include_router(session.router)
app.include_router(users.users_router)
app.include_router(users.invites_router)
app.include_router(users.links_router)
app.include_router(internal.router)
# Console（ADR-0006）：UI 路由，include_in_schema=False，不進 OpenAPI。
mount_console(app)
# MCP 門面（P3）：與 REST 同源，協定端點不進 OpenAPI。
mount_mcp(app)


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict:
    return {"status": "ok", "version": version()}


@app.get("/tls-ask", include_in_schema=False)
async def tls_ask(domain: str = "") -> Response:
    """前面的 Caddy 申請 HTTPS 憑證前先問這裡（deploy/caddy/Caddyfile）：`<名稱>.<APPS_DOMAIN>` 是有網址的
    Application 才回 200，其他一律 404 —— 不然任何人連一個亂取的名字，這台就會去申請憑證，很快撞到申請上限。
    不用認證：名稱本來就能從網址試出來，這裡不多透露什麼。"""
    suffix = "." + settings.apps_domain.lower()
    host = domain.lower().rstrip(".")
    name = host[: -len(suffix)] if host.endswith(suffix) else ""
    if name and "." not in name:
        async with db.pool().acquire() as conn:
            found = await conn.fetchval(
                "SELECT 1 FROM applications WHERE name = $1 AND type IN ('api', 'mcp', 'agent') AND deleting_at IS NULL",
                name)
        if found:
            return Response(status_code=200)
    return Response(status_code=404)
