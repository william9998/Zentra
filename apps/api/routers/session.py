"""Console 登入（specs/api.md〈認證〉〈使用者〉）。

兩種登入，都換成 HttpOnly cookie（`zentra_session`），憑證不存進瀏覽器的任何儲存空間：

- email + 密碼（使用者）：cookie 是伺服器端登入狀態的隨機字串（`zs_…`），7 天。
  同一個 email 連續錯 5 次鎖 15 分鐘（Redis 計數，不論帳號存不存在，不透露有沒有這個人）。
- 管理者 token：第一次安裝、所有人都進不去時的備用入口。cookie 是 HMAC（同以前）。
"""

import hashlib
import hmac

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field, model_validator

from apps.api import db
from apps.api.auth import SESSION_COOKIE, SESSION_MAX_AGE, authenticated, principal_of, session_value
from apps.api.config import get_settings
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError
from apps.api.schemas import StrictRequest, UserProjectRole
from apps.api.services import users

router = APIRouter(prefix="/v1/session", tags=["session"])

#: 同一個 email 錯幾次就鎖、鎖多久。
MAX_FAILED_SIGN_INS = 5
LOCK_SECONDS = 15 * 60


class SignInRequest(StrictRequest):
    """email + password（使用者），或 token（管理者 token）。"""

    email: str | None = Field(default=None, min_length=3, max_length=254)
    password: str | None = Field(default=None, min_length=1, max_length=users.MAX_PASSWORD)
    token: str | None = Field(default=None, min_length=1, max_length=512)

    @model_validator(mode="after")
    def _one_way(self) -> "SignInRequest":
        if self.token is not None and (self.email is not None or self.password is not None):
            raise ValueError("send email and password, or token; not both")
        if self.token is None and (self.email is None or self.password is None):
            raise ValueError("send email and password (or the admin token)")
        return self


class SessionUser(BaseModel):
    user_id: str
    email: str
    name: str
    is_admin: bool
    #: 每個專案的權限；管理者是空的（全部都能）。
    projects: list[UserProjectRole]


class SessionResponse(BaseModel):
    #: 平台有沒有設管理者 token。false = `/v1` 全開，不需要登入。
    auth_required: bool
    authenticated: bool
    #: 用 email 登入的人；用管理者 token 登入或沒登入是 null。
    user: SessionUser | None = None
    #: 現在這個瀏覽器能做什麼：`admin`（全部）/ `user`（看 user.projects）/ `none`。
    access: str = "none"


class ChangePasswordRequest(StrictRequest):
    current_password: str = Field(min_length=1, max_length=users.MAX_PASSWORD)
    new_password: str = Field(min_length=1, max_length=users.MAX_PASSWORD)


def _view_user(member: users.Member) -> SessionUser:
    user = member.user
    return SessionUser(user_id=str(user.id), email=user.email, name=user.name, is_admin=user.is_admin,
                       projects=[UserProjectRole(project=name, role=role)
                                 for name, role in sorted(member.projects.items())])


def _set_cookie(response: Response, request: Request, value: str) -> None:
    response.set_cookie(SESSION_COOKIE, value, max_age=SESSION_MAX_AGE, path="/", httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")


def _lock_key(email: str) -> str:
    return "zentra:sign-in-failures:" + hashlib.sha256(email.encode()).hexdigest()


@router.get("", response_model=SessionResponse)
async def get_session(request: Request) -> SessionResponse:
    """現在是誰。Console 每頁開頭問一次，決定要不要導去登入、側欄顯示什麼。"""
    token = get_settings().admin_token
    cookie = request.cookies.get(SESSION_COOKIE) or ""
    if users.looks_like_session(cookie):
        async with db.connection() as conn:
            member = await users.resolve_session(conn, cookie)
        if member is not None:
            return SessionResponse(auth_required=True, authenticated=True, user=_view_user(member),
                                   access="admin" if member.user.is_admin else "user")
    ok = authenticated(request.scope.get("headers") or [], token) and not users.looks_like_session(cookie)
    return SessionResponse(auth_required=bool(token), authenticated=ok, access="admin" if ok else "none")


@router.post("", response_model=SessionResponse)
async def sign_in(body: SignInRequest, request: Request, response: Response) -> SessionResponse:
    state = request.scope.setdefault("state", {})
    if body.token is not None:
        token = get_settings().admin_token
        if not token:
            return SessionResponse(auth_required=False, authenticated=True, access="admin")
        if not hmac.compare_digest(body.token.encode(), token.encode()):
            raise ZentraError(ErrorCode.UNAUTHENTICATED, "the admin token is wrong", 401)
        _set_cookie(response, request, session_value(token))
        return SessionResponse(auth_required=True, authenticated=True, access="admin")

    email = users.normalize_email(body.email or "")
    state["audit_actor"] = f"user:{email}"[:64]
    redis = request.app.state.redis
    key = _lock_key(email)
    failures = int(await redis.get(key) or 0)
    if failures >= MAX_FAILED_SIGN_INS:
        wait = max(int(await redis.ttl(key)), 1)
        raise ZentraError(ErrorCode.RATE_LIMITED,
                          f"too many wrong passwords for this email; try again in {(wait + 59) // 60} minutes",
                          429, details={"retry_after_seconds": wait})
    async with db.connection() as conn:
        user = await users.find_by_email(conn, email)
    if not await users.password_ok(user, body.password or ""):
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, LOCK_SECONDS)
        raise ZentraError(ErrorCode.UNAUTHENTICATED, "the email or password is wrong", 401)
    await redis.delete(key)
    async with db.transaction() as conn:
        cookie = await users.create_session(conn, user)
        member = await users.resolve_session(conn, cookie)
    _set_cookie(response, request, cookie)
    return SessionResponse(auth_required=True, authenticated=True, user=_view_user(member),
                           access="admin" if user.is_admin else "user")


@router.delete("", status_code=204)
async def sign_out(request: Request, response: Response) -> Response:
    """登出。使用者的登入狀態在伺服器端刪掉（cookie 就算被複製走也沒用了）。"""
    cookie = request.cookies.get(SESSION_COOKIE) or ""
    if users.looks_like_session(cookie):
        async with db.connection() as conn:
            member = await users.resolve_session(conn, cookie)
            if member is not None:
                request.scope.setdefault("state", {})["audit_actor"] = f"user:{member.user.email}"[:64]
            await users.delete_session(conn, cookie)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.status_code = 204
    return response


@router.post("/password", status_code=204)
async def change_password(body: ChangePasswordRequest, request: Request) -> Response:
    """自己改密碼（要先對舊密碼）。其他瀏覽器的登入會被登出，現在這個保留。"""
    principal = principal_of(request)
    if principal is None or principal.user_id is None:
        raise ZentraError(ErrorCode.VALIDATION_ERROR,
                          "only a person signed in with email and password has a password to change", 422)
    async with db.connection() as conn:
        member = await users.load(conn, str(principal.user_id))
    password_hash = await users.new_password_hash(member.user, current_password=body.current_password,
                                                  new_password=body.new_password)
    async with db.transaction() as conn:
        await users.set_password(conn, member.user, password_hash, keep_session=request.cookies.get(SESSION_COOKIE))
    return Response(status_code=204)
