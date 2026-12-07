"""Console 登入（specs/api.md §認證）。用管理者 token 換一個 HttpOnly cookie。"""

import hmac

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field

from apps.api.auth import SESSION_COOKIE, SESSION_MAX_AGE, authenticated, session_value
from apps.api.config import get_settings
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError
from apps.api.schemas import StrictRequest

router = APIRouter(prefix="/v1/session", tags=["session"])


class SignInRequest(StrictRequest):
    token: str = Field(min_length=1, max_length=512)


class SessionResponse(BaseModel):
    #: 平台有沒有設管理者 token。false = `/v1` 全開，不需要登入。
    auth_required: bool
    authenticated: bool


@router.get("", response_model=SessionResponse)
async def get_session(request: Request) -> SessionResponse:
    token = get_settings().admin_token
    return SessionResponse(auth_required=bool(token),
                           authenticated=authenticated(request.scope.get("headers") or [], token))


@router.post("", response_model=SessionResponse)
async def sign_in(body: SignInRequest, request: Request, response: Response) -> SessionResponse:
    token = get_settings().admin_token
    if not token:
        return SessionResponse(auth_required=False, authenticated=True)
    if not hmac.compare_digest(body.token.encode(), token.encode()):
        raise ZentraError(ErrorCode.UNAUTHENTICATED, "the admin token is wrong", 401)
    response.set_cookie(
        SESSION_COOKIE, session_value(token), max_age=SESSION_MAX_AGE, path="/",
        httponly=True, samesite="strict", secure=request.url.scheme == "https",
    )
    return SessionResponse(auth_required=True, authenticated=True)


@router.delete("", status_code=204)
async def sign_out(response: Response) -> Response:
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.status_code = 204
    return response
