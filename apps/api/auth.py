"""`/v1` 的認證、權限與操作紀錄（specs/api.md〈認證〉〈操作紀錄〉）。

## 誰在呼叫（principal）

- 管理者 token（`ZENTRA_ADMIN_TOKEN`，只放在 app 的環境變數）：`Authorization: Bearer <token>` → `admin-token`。
- Console：`POST /v1/session` 用管理者 token 換一個 HttpOnly cookie → `console`。cookie 放的是 HMAC，
  外洩換不回 token，換掉 token 所有 cookie 一起失效。
- 使用者（`services/users.py`）：Console 用 email + 密碼登入，cookie 放伺服器端登入狀態（`zs_…`）→ `user:<email>`。
  管理者等於管理者 token；其他人照每個專案的 read / deploy，規則同限定權限的 token。權限每個請求重讀。
- 限定權限的 token（`zt_…`，`services/access_tokens.py`）：`Bearer zt_…` → `token:<名稱>`。
  權限 read / deploy 只碰得到 Application 的路由（`_ROUTES`），admin 等於管理者 token。可限定 Application 名單。
- 沒設管理者 token：`/v1` 全開（`anonymous`，啟動時 log 警告）。帶了 `zt_…` 照樣檢查，不會因為平台沒設 token 就放大權限。

新加的路由**預設只有 admin 能用**：沒列在 `_ROUTES` 的都要 admin，不需要每條路由記得加 dependency。

## 不需要認證的路徑

給「下游呼叫 Agent 的程式」用的路徑（它們用 Agent 自己的 `zk_live_…` key，放在同一個 `Authorization`
header —— 所以這些路徑不能再要求管理者 token）與登入本身，見 `_PUBLIC_ROUTES`。

## 操作紀錄

REST 的每個修改動作（非 GET）與被擋下（401 / 403）的請求，回應送出後寫一筆 `audit_events`。
沒帶任何憑證的 401 不記（掃描器會把紀錄灌爆）。MCP 管理工具的修改在 `mcp_app_tools.py` 記。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import uuid
from dataclasses import dataclass

from apps.api import db
from apps.api.enums import AccessTokenRole, AuditOutcome
from apps.api.rows import AccessToken
from apps.api.services import access_tokens, audit, users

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
    # 邀請 / 重設密碼的一次性連結：連結本身就是憑證（放在 body，不進網址與 log）。
    ("POST", re.compile(r"^/v1/user-links/(check|use)$")),
)

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_AUDIT_BODY_LIMIT = 64 * 1024

READ, DEPLOY, ADMIN = AccessTokenRole.READ, AccessTokenRole.DEPLOY, AccessTokenRole.ADMIN
_APP = r"/v1/applications/(?P<app>[^/]+)"


@dataclass(frozen=True)
class Route:
    level: AccessTokenRole
    action: str
    app_ref: str | None = None
    deployment_id: str | None = None


#: (method, path, 需要的權限, 操作紀錄的名稱)。read / deploy 能用的只有這些；其他一律 admin。
_ROUTES: tuple[tuple[str, re.Pattern[str], AccessTokenRole, str], ...] = tuple(
    (method, re.compile(f"^{path}$"), level, action) for method, path, level, action in (
        ("GET", r"/v1/applications", READ, "application.list"),
        ("POST", r"/v1/applications", ADMIN, "application.create"),
        ("GET", _APP, READ, "application.get"),
        ("PATCH", _APP, DEPLOY, "application.update"),
        ("DELETE", _APP, ADMIN, "application.delete"),
        ("GET", _APP + r"/deployments", READ, "application.deployments"),
        ("POST", _APP + r"/deployments", DEPLOY, "application.deploy"),
        ("GET", _APP + r"/revisions", READ, "application.revisions"),
        ("POST", _APP + r"/rollback", DEPLOY, "application.rollback"),
        ("GET", _APP + r"/runs", READ, "application.runs"),
        ("POST", _APP + r"/runs", DEPLOY, "application.run"),
        ("GET", _APP + r"/runs/[^/]+", READ, "application.run.get"),
        ("POST", _APP + r"/runs/[^/]+/rerun", DEPLOY, "application.rerun"),
        ("POST", _APP + r"/pause", DEPLOY, "application.pause"),
        ("POST", _APP + r"/resume", DEPLOY, "application.resume"),
        ("GET", _APP + r"/secrets", READ, "application.secrets"),
        ("PUT", _APP + r"/secrets/[^/]+", ADMIN, "application.secret.set"),
        ("DELETE", _APP + r"/secrets/[^/]+", ADMIN, "application.secret.delete"),
        ("GET", _APP + r"/status", READ, "application.status"),
        ("GET", _APP + r"/logs", READ, "application.logs"),
        ("GET", _APP + r"/metrics", READ, "application.metrics"),
        ("GET", r"/v1/deployments/(?P<deployment>[^/]+)", READ, "deployment.get"),
        ("POST", r"/v1/application-delete-requests/[^/]+/approve", ADMIN, "application.delete_request.approve"),
        ("POST", r"/v1/application-delete-requests/[^/]+/reject", ADMIN, "application.delete_request.reject"),
        ("POST", r"/v1/access-tokens", ADMIN, "access_token.create"),
        ("DELETE", r"/v1/access-tokens/[^/]+", ADMIN, "access_token.revoke"),
        ("POST", r"/v1/projects", ADMIN, "project.create"),
        ("PATCH", r"/v1/projects/[^/]+", ADMIN, "project.update"),
        ("DELETE", r"/v1/projects/[^/]+", ADMIN, "project.delete"),
        ("POST", r"/v1/session", ADMIN, "console.sign_in"),
        ("DELETE", r"/v1/session", ADMIN, "console.sign_out"),
        # 自己改密碼：任何登入的人都可以（handler 確認是「人」）。
        ("POST", r"/v1/session/password", READ, "user.change_password"),
        ("POST", r"/v1/user-links/use", ADMIN, "user.link.use"),
        ("POST", r"/v1/user-invites", ADMIN, "user.invite"),
        ("DELETE", r"/v1/user-invites/[^/]+", ADMIN, "user.invite.revoke"),
        ("PATCH", r"/v1/users/[^/]+", ADMIN, "user.update"),
        ("POST", r"/v1/users/[^/]+/reset-link", ADMIN, "user.reset_link"),
    )
)

_UUID_SEGMENT = re.compile(r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?=/|$)")


def match_route(method: str, path: str) -> Route:
    for allowed, pattern, level, action in _ROUTES:
        if allowed == method:
            found = pattern.match(path)
            if found:
                groups = found.groupdict()
                return Route(level, action, app_ref=groups.get("app"), deployment_id=groups.get("deployment"))
    # 沒列出的路由：只有 admin；紀錄名稱用「方法 + 路徑（id 換成 {id}）」。
    return Route(ADMIN, f"{method} {_UUID_SEGMENT.sub('/{id}', path)}")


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


def _bearer(headers: list[tuple[bytes, bytes]]) -> str:
    scheme, _, presented = _header(headers, b"authorization").partition(" ")
    return presented.strip() if scheme.lower() == "bearer" else ""


def authenticated(headers: list[tuple[bytes, bytes]], admin_token: str) -> bool:
    """有沒有帶**管理者**憑證（管理者 token 或 Console cookie）。`admin_token` 空字串 = 沒啟用，一律 True。"""
    if not admin_token:
        return True
    presented = _bearer(headers)
    if presented and hmac.compare_digest(presented.encode(), admin_token.encode()):
        return True
    cookie = _cookie(headers, SESSION_COOKIE)
    return bool(cookie) and hmac.compare_digest(cookie.encode(), session_value(admin_token).encode())


@dataclass(frozen=True)
class Principal:
    """這個請求是誰。路由用 `actor_of(request)` 拿稽核欄位的名字。"""

    actor: str
    role: AccessTokenRole
    #: 只能碰這幾個 Application；None = 全部。
    applications: frozenset[str] | None = None
    access_token_id: uuid.UUID | None = None
    #: 只能碰這幾個專案裡的 Application；None = 全部。
    projects: frozenset[str] | None = None
    #: 使用者在每個專案的權限（{專案: read | deploy}）；None = 不是一般使用者（token、管理者）。
    project_roles: dict[str, AccessTokenRole] | None = None
    #: 使用者登入時是誰。
    user_id: uuid.UUID | None = None


def user_principal(member: "users.Member") -> Principal:
    """一個人 → Principal。管理者什麼都能；其他人只看得到有權限的專案，粗略等級取他最高的那個。"""
    user = member.user
    actor = f"user:{user.email}"[:64]
    if user.is_admin:
        return Principal(actor, ADMIN, user_id=user.id)
    roles = dict(member.projects)
    top = DEPLOY if DEPLOY in roles.values() else READ
    return Principal(actor, top, projects=frozenset(roles), project_roles=roles, user_id=user.id)


def principal_of(request) -> Principal | None:
    return (request.scope.get("state") or {}).get("principal")


def actor_of(request) -> str:
    """寫進部署、執行等稽核欄位的「誰做的」（≤ 32 字）。"""
    principal = principal_of(request)
    return principal.actor[:32] if principal else "anonymous"


def allowed_applications(request) -> list[str] | None:
    """這個請求只能看到哪幾個 Application；None = 不限。"""
    principal = principal_of(request)
    return sorted(principal.applications) if principal and principal.applications is not None else None


def allowed_projects(request) -> list[str] | None:
    """這個請求只能看到哪幾個專案裡的 Application；None = 不限。"""
    principal = principal_of(request)
    return sorted(principal.projects) if principal and principal.projects is not None else None


def _error_body(code: str, message: str, details: dict | None = None) -> bytes:
    return json.dumps({"error": {"code": code, "message": message, "run_id": None,
                                 "retryable": False, "details": details or {}}}).encode()


async def _respond(send, status: int, body: bytes) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def _outcome(status: int | None) -> AuditOutcome:
    if status is None or status >= 500:
        return AuditOutcome.FAILED
    if status in (401, 403, 429):
        return AuditOutcome.DENIED
    return AuditOutcome.FAILED if status >= 400 else AuditOutcome.OK


def _from_body(body: bytes, status: int | None, action: str) -> tuple[str | None, str | None]:
    """回應裡的錯誤 code 與 Application 名稱（紀錄用）。"""
    try:
        data = json.loads(body) if body else None
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) and status and status >= 400 else None
    name = data.get("application_name")
    if name is None and action == "application.create":
        name = data.get("name")
    return code, name if isinstance(name, str) else None


class AdminAuthMiddleware:
    """`/v1/*` 的認證、權限、操作紀錄。其他路徑（Console 靜態檔、`/mcp`、`/internal`）不經這裡。"""

    def __init__(self, app, *, admin_token: str) -> None:
        self.app = app
        self.admin_token = admin_token
        if not admin_token:
            log.warning("ZENTRA_ADMIN_TOKEN is not set: /v1 has no platform authentication. "
                        "Set it before exposing this host to anyone but yourself.")

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not (path == "/v1" or path.startswith("/v1/")):
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "")
        headers = scope.get("headers") or []
        route = match_route(method, path)
        writes = method not in _READ_METHODS

        if is_public(method, path):
            if writes and (path == "/v1/session" or path == "/v1/user-links/use"):
                # 登入、接受邀請也記：handler 把「是誰」放進 scope["state"]["audit_actor"]。
                await self._run_audited(scope, receive, send, route, Principal("console", ADMIN), app_name=None)
            else:
                await self.app(scope, receive, send)
            return

        principal, problem, rejected = await self._principal(headers)
        if principal is None:
            body = _error_body("UNAUTHENTICATED", problem)
            await _respond(send, 401, body)
            if _bearer(headers) or _cookie(headers, SESSION_COOKIE):
                # 已撤銷 / 過期的 token 平台認得：記它的名稱；不認得的只記開頭幾個字。
                await audit.record(source="rest", actor=f"token:{rejected.name}" if rejected
                                   else self._claimed_actor(headers),
                                   access_token_id=rejected.id if rejected else None, action=route.action,
                                   outcome=AuditOutcome.DENIED, method=method, path=path,
                                   application_name=route.app_ref, status_code=401, error_code="UNAUTHENTICATED")
            return

        denied, app_name = await self._authorize(principal, route)
        if denied:
            details = {"role": principal.role.value}
            if principal.project_roles is not None:
                details["projects"] = {name: role.value for name, role in sorted(principal.project_roles.items())}
            await _respond(send, 403, _error_body("PERMISSION_DENIED", denied, details))
            await audit.record(source="rest", actor=principal.actor, access_token_id=principal.access_token_id,
                               action=route.action, outcome=AuditOutcome.DENIED, method=method, path=path,
                               application_name=app_name, status_code=403, error_code="PERMISSION_DENIED")
            return

        scope.setdefault("state", {})["principal"] = principal
        if writes:
            await self._run_audited(scope, receive, send, route, principal, app_name=app_name)
        else:
            await self.app(scope, receive, send)

    def _claimed_actor(self, headers) -> str:
        presented = _bearer(headers)
        if access_tokens.looks_like_token(presented):
            return f"token:{presented[:len(access_tokens.TOKEN_PREFIX) + 6]}…"
        return "unknown-bearer" if presented else "unknown-cookie"

    async def _principal(self, headers) -> tuple[Principal | None, str, AccessToken | None]:
        """(principal, 拒絕原因, 被拒的已知 token)。"""
        presented = _bearer(headers)
        if presented and access_tokens.looks_like_token(presented):
            async with db.connection() as conn:
                row = await access_tokens.resolve(conn, presented)
                if row is None:
                    return None, "this token is not known to the platform", None
                state = access_tokens.state(row)
                if state != "active":
                    return None, f"this token is {state}; ask an admin for a new one", row
                await access_tokens.touch(conn, row)
            return Principal(
                actor=f"token:{row.name}", role=AccessTokenRole(row.role), access_token_id=row.id,
                applications=frozenset(row.applications) if row.applications is not None else None,
                projects=frozenset(row.projects) if row.projects is not None else None), "", None
        cookie = _cookie(headers, SESSION_COOKIE)
        if cookie and users.looks_like_session(cookie):
            async with db.connection() as conn:
                member = await users.resolve_session(conn, cookie)
            if member is None:
                return None, "your sign-in has expired or was ended; sign in again", None
            return user_principal(member), "", None
        if not self.admin_token:
            return Principal("anonymous", ADMIN), "", None
        if presented and hmac.compare_digest(presented.encode(), self.admin_token.encode()):
            return Principal("admin-token", ADMIN), "", None
        if cookie and hmac.compare_digest(cookie.encode(), session_value(self.admin_token).encode()):
            return Principal("console", ADMIN), "", None
        return None, ("this endpoint needs a token: send Authorization: Bearer <token> "
                      "(the admin token or an access token), or sign in to the Console"), None

    async def _authorize(self, principal: Principal, route: Route) -> tuple[str | None, str | None]:
        """回 (拒絕原因或 None, Application 名稱)。"""
        app_name = route.app_ref
        if principal.role is ADMIN:
            return None, app_name
        who = "you" if principal.user_id is not None else "this token"
        if route.level is ADMIN:
            if principal.user_id is not None:
                return "only an admin can do this", app_name
            return (f"this needs an admin token; this token can only "
                    f"{'read' if principal.role is READ else 'read and deploy'} applications"), app_name
        if principal.role.rank < route.level.rank:
            if principal.user_id is not None:
                return "you can only read; this action needs the deploy role in the project", app_name
            return "this token can only read; this action needs a deploy token", app_name
        unscoped = principal.applications is None and principal.projects is None
        if unscoped or (route.app_ref is None and route.deployment_id is None):
            return None, app_name
        app_name, project = await self._application_of(route)
        if principal.applications is not None and app_name in principal.applications:
            return None, app_name
        if principal.projects is not None and project is not None and project in principal.projects:
            # 使用者在不同專案的權限可能不同：以這個 Application 所在專案的為準。
            role = (principal.project_roles or {}).get(project)
            if principal.project_roles is not None and role is not None and role.rank < route.level.rank:
                return f"you can only read in project {project}; this action needs the deploy role", app_name
            return None, app_name
        # 只回呼叫端自己送來的字（UUID 就回 UUID），不透露它對應到哪個 Application。
        return f"{who} cannot access {route.app_ref or route.deployment_id}", app_name or route.app_ref

    @staticmethod
    async def _application_of(route: Route) -> tuple[str | None, str | None]:
        """(Application 名稱, 專案名稱)。`{app}` 可以是名稱或 UUID；部署 id 要查是哪個 Application 的。
        找不到時名稱照呼叫端送的（不存在的名稱還是能比對 Application 名單），專案是 None。"""
        select = "SELECT a.name, p.name AS project FROM applications a JOIN projects p ON p.id = a.project_id "
        async with db.connection() as conn:
            if route.deployment_id is not None:
                try:
                    dep = uuid.UUID(route.deployment_id)
                except ValueError:
                    return None, None
                rec = await conn.fetchrow(
                    select + "JOIN application_deployments d ON d.application_id = a.id WHERE d.id = $1", dep)
                return (rec["name"], rec["project"]) if rec else (None, None)
            ref = route.app_ref or ""
            try:
                rec = await conn.fetchrow(select + "WHERE a.id = $1", uuid.UUID(ref))
            except ValueError:
                rec = await conn.fetchrow(select + "WHERE a.name = $1", ref)
                return ref, rec["project"] if rec else None
            return (rec["name"], rec["project"]) if rec else (None, None)

    async def _run_audited(self, scope, receive, send, route: Route, principal: Principal, *,
                           app_name: str | None) -> None:
        status: int | None = None
        body = bytearray()

        async def capture(message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and len(body) < _AUDIT_BODY_LIMIT:
                body.extend(message.get("body", b"")[:_AUDIT_BODY_LIMIT - len(body)])
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            error_code, body_app = _from_body(bytes(body), status, route.action)
            actor = principal.actor
            claimed = (scope.get("state") or {}).get("audit_actor")
            if claimed:
                actor = claimed
            elif route.action == "console.sign_in" and status is not None and status >= 400:
                actor = "unknown-console"
            elif route.action == "user.link.use":
                actor = "unknown-link"
            await audit.record(
                source="rest", actor=actor, access_token_id=principal.access_token_id, action=route.action,
                outcome=_outcome(status), method=scope.get("method"), path=scope.get("path"),
                application_name=app_name or body_app, status_code=status or 500, error_code=error_code)
