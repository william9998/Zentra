"""使用者、邀請、一次性連結（specs/api.md〈使用者〉）。

- `/v1/users`、`/v1/user-invites`：只有管理者（`apps/api/auth.py` 的 `_ROUTES` 沒開給 read / deploy）。
- `/v1/user-links/check`、`/v1/user-links/use`：公開。連結本身就是憑證，放在 body，不進網址與存取紀錄。
  用完直接登入（設 cookie）。
"""

from fastapi import APIRouter, Request, Response

from apps.api import db
from apps.api.auth import actor_of, principal_of
from apps.api.enums import AccessTokenRole
from apps.api.rows import UserLink
from apps.api.routers.session import SessionResponse, _lock_key, _set_cookie, _view_user
from apps.api.schemas import (
    CheckUserLinkRequest,
    CreateUserInviteRequest,
    IssuedUserLinkResponse,
    UpdateUserRequest,
    UserInviteListResponse,
    UserInviteResponse,
    UserLinkResponse,
    UserListResponse,
    UserProjectRole,
    UserResponse,
    UseUserLinkRequest,
)
from apps.api.services import users

users_router = APIRouter(prefix="/v1/users", tags=["users"])
invites_router = APIRouter(prefix="/v1/user-invites", tags=["users"])
links_router = APIRouter(prefix="/v1/user-links", tags=["users"])


def _roles(items: list[UserProjectRole]) -> dict[str, AccessTokenRole]:
    return {item.project: item.role for item in items}


def _role_list(projects: dict[str, AccessTokenRole]) -> list[UserProjectRole]:
    return [UserProjectRole(project=name, role=role) for name, role in sorted(projects.items())]


def _link_roles(link: UserLink) -> list[UserProjectRole]:
    return [UserProjectRole(project=item["project"], role=AccessTokenRole(item["role"]))
            for item in link.projects or []]


def _view_user_row(member: users.Member) -> UserResponse:
    user = member.user
    return UserResponse(
        user_id=str(user.id), email=user.email, name=user.name, is_admin=user.is_admin,
        projects=_role_list(member.projects), state="disabled" if user.disabled_at else "active",
        created_by=user.created_by, created_at=user.created_at, last_login_at=user.last_login_at,
        disabled_at=user.disabled_at)


def _view_invite(link: UserLink) -> UserInviteResponse:
    return UserInviteResponse(
        invite_id=str(link.id), email=link.email, is_admin=link.is_admin, projects=_link_roles(link),
        state=users.link_state(link), created_by=link.created_by, created_at=link.created_at,
        expires_at=link.expires_at, used_at=link.used_at)


def _link_url(request: Request, issued: users.IssuedLink) -> str:
    """Console 的連結頁；token 放在 `#` 後面（瀏覽器不會送給伺服器）。"""
    return str(request.base_url).rstrip("/") + "/console/link#" + issued.token


def _issued(request: Request, issued: users.IssuedLink) -> IssuedUserLinkResponse:
    row = issued.row
    return IssuedUserLinkResponse(invite_id=str(row.id) if row.kind == "invite" else None, kind=row.kind,
                                  email=row.email, expires_at=row.expires_at, url=_link_url(request, issued))


# ── 使用者 ────────────────────────────────────────────────────────────


@users_router.get("", response_model=UserListResponse)
async def list_users() -> UserListResponse:
    """全部，含停用的。"""
    async with db.connection() as conn:
        members = await users.list_users(conn)
    return UserListResponse(items=[_view_user_row(m) for m in members])


@users_router.patch("/{user_id}", response_model=UserResponse)
async def update_user(user_id: str, body: UpdateUserRequest, request: Request) -> UserResponse:
    """改名字、管理者、專案權限（整份取代）、停用 / 恢復。停用立刻登出；權限改了下一個請求就生效。
    自己不能停用自己、不能拿掉自己的管理者。"""
    principal = principal_of(request)
    async with db.transaction() as conn:
        member = await users.load(conn, user_id, for_update=True)
        updated = await users.update(
            conn, member, actor_user_id=principal.user_id if principal else None, name=body.name,
            is_admin=body.is_admin, disabled=body.disabled,
            projects=None if body.projects is None else _roles(body.projects))
    return _view_user_row(updated)


@users_router.post("/{user_id}/reset-link", status_code=201, response_model=IssuedUserLinkResponse)
async def create_reset_link(user_id: str, request: Request) -> IssuedUserLinkResponse:
    """忘記密碼：產生一條重設密碼的連結（7 天、用一次），管理者自己傳給對方。之前沒用的那條作廢。"""
    async with db.transaction() as conn:
        member = await users.load(conn, user_id, for_update=True)
        issued = await users.reset_link(conn, member, created_by=actor_of(request))
    return _issued(request, issued)


# ── 邀請 ──────────────────────────────────────────────────────────────


@invites_router.post("", status_code=201, response_model=IssuedUserLinkResponse)
async def create_invite(body: CreateUserInviteRequest, request: Request) -> IssuedUserLinkResponse:
    """邀請一個 email：回一條一次性連結（7 天），**只出現這一次**。平台不寄信，管理者自己傳給對方。
    已經有帳號 → 409；同一個 email 之前還沒用的邀請作廢。"""
    async with db.transaction() as conn:
        issued = await users.invite(conn, email=body.email, is_admin=body.is_admin,
                                    projects=_roles(body.projects), created_by=actor_of(request))
    return _issued(request, issued)


@invites_router.get("", response_model=UserInviteListResponse)
async def list_invites() -> UserInviteListResponse:
    """還沒用的，和最近 30 天內用過 / 作廢 / 過期的。永不含連結本身。"""
    async with db.connection() as conn:
        links = await users.list_invites(conn)
    return UserInviteListResponse(items=[_view_invite(link) for link in links])


@invites_router.delete("/{invite_id}", response_model=UserInviteResponse)
async def revoke_invite(invite_id: str) -> UserInviteResponse:
    """作廢（連結立刻失效）。已經用過的不變。"""
    async with db.transaction() as conn:
        link = await users.revoke_link(conn, invite_id)
    return _view_invite(link)


# ── 一次性連結（公開）────────────────────────────────────────────────


@links_router.post("/check", response_model=UserLinkResponse)
async def check_link(body: CheckUserLinkRequest) -> UserLinkResponse:
    """打開連結時先看一下：是邀請還是重設密碼、給誰、什麼權限。不能用 → 404。"""
    async with db.connection() as conn:
        link = await users.link_by_token(conn, body.token)
    return UserLinkResponse(kind=link.kind, email=link.email, is_admin=link.is_admin,
                            projects=_link_roles(link), expires_at=link.expires_at)


@links_router.post("/use", response_model=SessionResponse)
async def use_link(body: UseUserLinkRequest, request: Request, response: Response) -> SessionResponse:
    """接受邀請（設名字、密碼，建立帳號）或重設密碼。用完連結失效，並直接登入。"""
    async with db.connection() as conn:
        link = await users.link_by_token(conn, body.token)
    password_hash = await users.link_password_hash(link, body.password)
    async with db.transaction() as conn:
        user = await users.use_link(conn, body.token, name=body.name, password_hash=password_hash)
        request.scope.setdefault("state", {})["audit_actor"] = f"user:{user.email}"[:64]
        cookie = await users.create_session(conn, user)
        member = await users.resolve_session(conn, cookie)
    # 管理者剛幫他重設密碼：之前打錯密碼的鎖一起解掉。
    await request.app.state.redis.delete(_lock_key(user.email))
    _set_cookie(response, request, cookie)
    return SessionResponse(auth_required=True, authenticated=True, user=_view_user(member),
                           access="admin" if user.is_admin else "user")
