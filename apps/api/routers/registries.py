"""私有 registry 的唯讀憑證（BYOR，specs/application.md §私有 registry）。密碼只寫不讀。"""

from fastapi import APIRouter, Response

from apps.api import db
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError
from apps.api.schemas import (
    RegistryCredentialListResponse,
    RegistryCredentialRequest,
    RegistryCredentialResponse,
)
from apps.api.services import registries as service

router = APIRouter(prefix="/v1/registries", tags=["registries"])


def _view(row) -> RegistryCredentialResponse:
    return RegistryCredentialResponse(
        registry_id=str(row.id), host=row.host, username=row.username,
        password_last_four=row.last_four, created_at=row.created_at, updated_at=row.updated_at)


@router.post("", status_code=201, response_model=RegistryCredentialResponse)
async def create_registry(body: RegistryCredentialRequest) -> RegistryCredentialResponse:
    """存一個 registry 主機的唯讀憑證。之後部署這個主機的 image 自動使用。同主機已存在 → 409。"""
    if not body.host:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "host is required", 422, details={"field": "host"})
    async with db.transaction() as conn:
        return _view(await service.create(conn, body.host, body.username, body.password))


@router.get("", response_model=RegistryCredentialListResponse)
async def list_registries() -> RegistryCredentialListResponse:
    async with db.connection() as conn:
        return RegistryCredentialListResponse(items=[_view(r) for r in await service.list_all(conn)])


@router.put("/{registry_id}", response_model=RegistryCredentialResponse)
async def replace_registry(registry_id: str, body: RegistryCredentialRequest) -> RegistryCredentialResponse:
    """換帳密（輪替 token）。下一次部署起生效；已經在跑的容器不受影響。"""
    async with db.transaction() as conn:
        row = await service.load(conn, registry_id)
        if body.host is not None and service.host_or_422(body.host) != row.host:
            raise ZentraError(ErrorCode.VALIDATION_ERROR, "host cannot be changed; delete and create instead",
                              422, details={"field": "host"})
        return _view(await service.replace(conn, row, body.username, body.password))


@router.delete("/{registry_id}", status_code=204)
async def delete_registry(registry_id: str) -> Response:
    """刪掉。之後這個主機的 image 當公開 image 拉；已經在跑的容器不受影響。"""
    async with db.transaction() as conn:
        await service.delete(conn, await service.load(conn, registry_id))
    return Response(status_code=204)
