"""Application 的 REST（specs/application.md）。

寫入類只登記期望狀態並回 202，真正動 k3s 的是 worker。CI 的典型呼叫：

    curl -X POST $ZENTRA/v1/applications/hello-api/deployments \
      -H "Authorization: Bearer $ZENTRA_ADMIN_TOKEN" -H "Idempotency-Key: $GITHUB_SHA" \
      -d '{"image_ref": "ghcr.io/me/hello@sha256:…"}'
    curl $ZENTRA/v1/deployments/<deployment_id>      # 輪詢到 SUCCEEDED / FAILED
"""

import asyncio

from fastapi import APIRouter, Header, Query, Request

from apps.api import db
from apps.api.auth import actor
from apps.api.config import get_settings
from apps.api.schemas import (
    ApplicationListResponse,
    ApplicationResponse,
    ApplicationRevisionListResponse,
    CreateApplicationRequest,
    CreateDeploymentRequest,
    DeploymentListResponse,
    DeploymentResponse,
    UpdateApplicationRequest,
)
from apps.api.services import applications as service
from apps.api.services import oci, registries
from apps.api.tasks import dispatch_app_deploy, dispatch_app_teardown

router = APIRouter(prefix="/v1/applications", tags=["applications"])
deployments_router = APIRouter(prefix="/v1/deployments", tags=["applications"])


@router.post("", status_code=201, response_model=ApplicationResponse)
async def create_application(body: CreateApplicationRequest) -> ApplicationResponse:
    """建立 Application（還不會部署）。之後用 `POST …/deployments` 帶 image 上線。"""
    async with db.transaction() as conn:
        app = await service.create_application(conn, body)
        return await service.application_view(conn, app)


@router.get("", response_model=ApplicationListResponse)
async def list_applications(
    limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> ApplicationListResponse:
    async with db.connection() as conn:
        rows, next_cursor = await service.list_applications(conn, limit=limit, cursor=cursor)
        items = [await service.application_view(conn, row) for row in rows]
    return ApplicationListResponse(items=items, next_cursor=next_cursor)


@router.get("/{app_ref}", response_model=ApplicationResponse)
async def get_application(app_ref: str) -> ApplicationResponse:
    """`app_ref` 可以是 UUID 或名稱。"""
    async with db.connection() as conn:
        return await service.application_view(conn, await service.load(conn, app_ref))


@router.patch("/{app_ref}", response_model=ApplicationResponse)
async def update_application(app_ref: str, body: UpdateApplicationRequest) -> ApplicationResponse:
    """改說明或**下一次部署**的 spec。不會自己重新部署。"""
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        app = await service.update_application(conn, app, body)
        return await service.application_view(conn, app)


@router.delete("/{app_ref}", status_code=202, response_model=ApplicationResponse)
async def delete_application(app_ref: str) -> ApplicationResponse:
    """登記刪除，回 202。worker 收掉 k3s 資源後連同 revision、部署紀錄一起刪掉。"""
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        app = await service.mark_deleting(conn, app)
        view = await service.application_view(conn, app)
    await asyncio.to_thread(dispatch_app_teardown, str(app.id))
    return view


@router.post("/{app_ref}/deployments", status_code=202, response_model=DeploymentResponse)
async def create_deployment(
    app_ref: str,
    body: CreateDeploymentRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None, max_length=128),
) -> DeploymentResponse:
    """把一個 image 帶上線。立刻回 202 + 部署 ID，用 `GET /v1/deployments/{id}` 看進度。

    `image_ref` 可以是 tag（平台當下向 registry 換成 digest，之後只認 digest）或 digest。
    registry 拒絕、找不到、連不到 → 422，`details.reason` ∈ NOT_FOUND / UNAUTHORIZED / UNREACHABLE / …。

    新版本沒通過健康檢查就算失敗，線上留在原本的版本。
    同一個 Application 同時只有一筆在跑；排隊中又有更新的進來，舊的變 `SUPERSEDED`。
    """
    # 1. 重送（同 Idempotency-Key）直接回原本那筆，不必再問 registry。
    hashed = service.request_hash(body.image_ref, body.spec)
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        existing = await service.idempotent_replay(conn, app, idempotency_key, hashed)
        if existing is not None:
            return (await service.deployment_views(conn, app, [existing]))[0]
        login = await registries.login_for(conn, oci.parse(body.image_ref).host)
    # 2. 問 registry：tag → digest、平台清單。不在交易裡做（外部 I/O）。
    image_ref, platforms = await asyncio.to_thread(service.resolve_image, body.image_ref, login)
    # 3. 寫入。
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        row, created = await service.create_deployment(
            conn, app, image_ref=image_ref, requested_image=body.image_ref, platforms=platforms,
            spec=body.spec, idempotency_key=idempotency_key,
            actor=actor(request.scope.get("headers") or [], get_settings().admin_token))
        view = (await service.deployment_views(conn, app, [row]))[0]
    if created:
        await asyncio.to_thread(dispatch_app_deploy, str(row.id))
    return view


@router.get("/{app_ref}/deployments", response_model=DeploymentListResponse)
async def list_deployments(
    app_ref: str, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> DeploymentListResponse:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows, next_cursor = await service.list_deployments(conn, app, limit=limit, cursor=cursor)
        items = await service.deployment_views(conn, app, rows)
    return DeploymentListResponse(items=items, next_cursor=next_cursor)


@router.get("/{app_ref}/revisions", response_model=ApplicationRevisionListResponse)
async def list_revisions(
    app_ref: str, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> ApplicationRevisionListResponse:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows, next_cursor = await service.list_revisions(conn, app, limit=limit, cursor=cursor)
    return ApplicationRevisionListResponse(
        items=[service.revision_view(row) for row in rows], next_cursor=next_cursor)


@deployments_router.get("/{deployment_id}", response_model=DeploymentResponse)
async def get_deployment(deployment_id: str) -> DeploymentResponse:
    async with db.connection() as conn:
        app, row = await service.load_deployment(conn, deployment_id)
        return (await service.deployment_views(conn, app, [row]))[0]
