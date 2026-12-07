"""限定權限的 token 管理（specs/api.md〈認證〉）。只有 admin 能用（`apps/api/auth.py` 的 `_ROUTES`）。

明文只在 POST 的回應出現一次；DB 存的是 SHA-256，沒有任何端點讀得回來。
"""

from fastapi import APIRouter, Request

from apps.api import db
from apps.api.auth import actor_of
from apps.api.enums import AccessTokenRole
from apps.api.rows import AccessToken
from apps.api.schemas import (
    AccessTokenListResponse,
    AccessTokenResponse,
    CreateAccessTokenRequest,
    IssuedAccessTokenResponse,
)
from apps.api.services import access_tokens

router = APIRouter(prefix="/v1/access-tokens", tags=["access-tokens"])


def _view(row: AccessToken) -> AccessTokenResponse:
    return AccessTokenResponse(
        token_id=str(row.id), name=row.name, role=AccessTokenRole(row.role), applications=row.applications,
        projects=row.projects,
        token_prefix=row.token_prefix, state=access_tokens.state(row), created_by=row.created_by,
        created_at=row.created_at, expires_at=row.expires_at, last_used_at=row.last_used_at,
        revoked_at=row.revoked_at)


@router.post("", status_code=201, response_model=IssuedAccessTokenResponse)
async def create_access_token(body: CreateAccessTokenRequest, request: Request) -> IssuedAccessTokenResponse:
    """發一把 token。**`token` 只在這次回應出現，之後讀不回來。**"""
    async with db.transaction() as conn:
        issued = await access_tokens.issue(
            conn, name=body.name, role=body.role, applications=body.applications,
            expires_in_days=body.expires_in_days, created_by=actor_of(request), projects=body.projects)
    return IssuedAccessTokenResponse(**_view(issued.row).model_dump(), token=issued.plaintext)


@router.get("", response_model=AccessTokenListResponse)
async def list_access_tokens() -> AccessTokenListResponse:
    """全部，含已撤銷、已過期的；永不含 token 本身。"""
    async with db.connection() as conn:
        rows = await access_tokens.list_tokens(conn)
    return AccessTokenListResponse(items=[_view(row) for row in rows])


@router.delete("/{token_id}", response_model=AccessTokenResponse)
async def revoke_access_token(token_id: str) -> AccessTokenResponse:
    """立即失效（下一個請求就 401）。重複撤銷冪等。"""
    async with db.transaction() as conn:
        row = await access_tokens.revoke(conn, await access_tokens.load(conn, token_id))
    return _view(row)
