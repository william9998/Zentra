"""Application 的 REST（specs/application.md）。

寫入類只登記期望狀態並回 202，真正動 k3s 的是 worker。CI 的典型呼叫：

    curl -X POST $ZENTRA/v1/applications/hello-api/deployments \
      -H "Authorization: Bearer $ZENTRA_ADMIN_TOKEN" -H "Idempotency-Key: $GITHUB_SHA" \
      -d '{"image_ref": "ghcr.io/me/hello@sha256:…"}'
    curl $ZENTRA/v1/deployments/<deployment_id>      # 輪詢到 SUCCEEDED / FAILED
"""

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Header, Query, Request, Response

from apps.api import db
from apps.api.auth import actor
from apps.api.config import get_settings
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.schemas import (
    ApplicationListResponse,
    ApplicationLogsResponse,
    ApplicationResponse,
    ApplicationRevisionListResponse,
    ApplicationRunListResponse,
    ApplicationRunResponse,
    ApplicationSecretListResponse,
    ApplicationSecretRequest,
    ApplicationSecretResponse,
    ApplicationStatusResponse,
    CreateApplicationRequest,
    CreateDeploymentRequest,
    DeploymentListResponse,
    DeploymentResponse,
    RollbackRequest,
    UpdateApplicationRequest,
)
from apps.api.services import applications as service
from apps.api.services import oci, registries
from apps.api.tasks import (
    dispatch_app_deploy,
    dispatch_app_run,
    dispatch_app_schedule,
    dispatch_app_teardown,
    inspect_app,
)

#: 等 worker 回報 k3s 實況最多幾秒。
INSPECT_TIMEOUT_SECONDS = 15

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


@router.post("/{app_ref}/rollback", status_code=202, response_model=DeploymentResponse)
async def rollback(
    app_ref: str,
    request: Request,
    body: RollbackRequest | None = None,
    idempotency_key: str | None = Header(default=None, max_length=128),
) -> DeploymentResponse:
    """把以前的版本重新帶上線。就是一筆新的部署（202，用 `GET /v1/deployments/{id}` 看進度），
    同樣是新的先起來、通過健康檢查才換。不帶 `revision` = 回到上一個上線成功過的版本。機密用現在的值。"""
    revision = body.revision if body is not None else None
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        row, created = await service.create_rollback(
            conn, app, revision_number=revision, idempotency_key=idempotency_key,
            actor=actor(request.scope.get("headers") or [], get_settings().admin_token))
        view = (await service.deployment_views(conn, app, [row]))[0]
    if created:
        await asyncio.to_thread(dispatch_app_deploy, str(row.id))
    return view


# ── 排程工作：執行紀錄、立刻跑、重跑、暫停 ─────────────────────────────


@router.get("/{app_ref}/runs", response_model=ApplicationRunListResponse)
async def list_runs(
    app_ref: str, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> ApplicationRunListResponse:
    """排程工作的執行紀錄，新的在前（每個 Application 留最近 100 筆）。log 要看單筆。"""
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows, next_cursor = await service.list_runs(conn, app, limit=limit, cursor=cursor)
        items = await service.run_views(conn, app, rows)
    return ApplicationRunListResponse(items=items, next_cursor=next_cursor)


@router.get("/{app_ref}/runs/{run_id}", response_model=ApplicationRunResponse)
async def get_run(app_ref: str, run_id: str) -> ApplicationRunResponse:
    """單筆，含 log 最後 64 KB（跑完才有；還在跑時看 `GET …/logs`）。"""
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        row = await service.load_run(conn, app, run_id)
        return (await service.run_views(conn, app, [row], with_log=True))[0]


async def _start_run(app_ref: str, request: Request, idempotency_key: str | None,
                     rerun_of: str | None) -> ApplicationRunResponse:
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        original = await service.load_run(conn, app, rerun_of) if rerun_of is not None else None
        row, created = await service.create_run(
            conn, app, rerun_of=original, idempotency_key=idempotency_key,
            actor=actor(request.scope.get("headers") or [], get_settings().admin_token))
        view = (await service.run_views(conn, app, [row]))[0]
    if created:
        await asyncio.to_thread(dispatch_app_run, str(row.id))
    return view


@router.post("/{app_ref}/runs", status_code=202, response_model=ApplicationRunResponse)
async def start_run(
    app_ref: str, request: Request, idempotency_key: str | None = Header(default=None, max_length=128),
) -> ApplicationRunResponse:
    """用現在線上的版本立刻跑一次（暫停排程時也可以）。202，用 `GET …/runs/{id}` 看結果。
    還有一筆在跑、且 `spec.job.concurrency` 不是 `allow` → 409。"""
    return await _start_run(app_ref, request, idempotency_key, None)


@router.post("/{app_ref}/runs/{run_id}/rerun", status_code=202, response_model=ApplicationRunResponse)
async def rerun(
    app_ref: str, run_id: str, request: Request,
    idempotency_key: str | None = Header(default=None, max_length=128),
) -> ApplicationRunResponse:
    """把某一筆（跑完的）再跑一次，用的是**現在線上的版本**：修好程式部署後重跑昨晚失敗的那次。"""
    return await _start_run(app_ref, request, idempotency_key, run_id)


@router.post("/{app_ref}/pause", response_model=ApplicationResponse)
async def pause_schedule(app_ref: str) -> ApplicationResponse:
    """暫停排程：不再自動觸發（正在跑的不受影響，手動還是可以跑）。冪等。"""
    return await _set_paused(app_ref, True)


@router.post("/{app_ref}/resume", response_model=ApplicationResponse)
async def resume_schedule(app_ref: str) -> ApplicationResponse:
    """恢復排程。暫停期間錯過的不會補跑。冪等。"""
    return await _set_paused(app_ref, False)


async def _set_paused(app_ref: str, paused: bool) -> ApplicationResponse:
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        app = await service.set_schedule_paused(conn, app, paused)
        view = await service.application_view(conn, app)
    await asyncio.to_thread(dispatch_app_schedule, str(app.id))
    return view


# ── 機密 ───────────────────────────────────────────────────────────────


@router.get("/{app_ref}/secrets", response_model=ApplicationSecretListResponse)
async def list_secrets(app_ref: str) -> ApplicationSecretListResponse:
    """只有名稱與誰在用，沒有值。"""
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows = await service.list_secrets(conn, app)
    return ApplicationSecretListResponse(items=[service.secret_view(app, row) for row in rows])


@router.put("/{app_ref}/secrets/{name}", response_model=ApplicationSecretResponse)
async def put_secret(app_ref: str, name: str, body: ApplicationSecretRequest) -> ApplicationSecretResponse:
    """建立或換值。**下一次部署起生效**，正在跑的容器不受影響（要立刻生效就重新部署同一個 image）。"""
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        return service.secret_view(app, await service.put_secret(conn, app, name, body.value))


@router.delete("/{app_ref}/secrets/{name}", status_code=204)
async def delete_secret(app_ref: str, name: str) -> Response:
    """還被 Application 的 spec 引用 → 409。"""
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        await service.delete_secret(conn, app, name)
    return Response(status_code=204)


# ── k3s 上的實況 ───────────────────────────────────────────────────────


async def _inspect(app_ref: str, kind: str, params: dict) -> tuple[object, dict]:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
    result = await asyncio.to_thread(inspect_app, app.name, kind, params, timeout=INSPECT_TIMEOUT_SECONDS)
    if result is None:
        raise ZentraError(ErrorCode.SANDBOX_ERROR, "the worker did not answer in time; try again", 503)
    error = result.get("error")
    if error:
        if error.get("reason") == "POD_NOT_FOUND":
            raise not_found("pod")
        raise ZentraError(ErrorCode.SANDBOX_ERROR, error.get("message") or "cannot read k3s", 503,
                          details={"reason": error.get("reason")})
    return app, result


@router.get("/{app_ref}/status", response_model=ApplicationStatusResponse)
async def get_status(app_ref: str) -> ApplicationStatusResponse:
    """k3s 上現在實際在跑什麼：副本數、每個 Pod（哪個版本、就緒沒、重啟幾次、上次為什麼結束）、最近的警告。"""
    app, result = await _inspect(app_ref, "status", {})
    async with db.connection() as conn:
        live = await service.live_revision_number(conn, app)
    return ApplicationStatusResponse(application_name=app.name, live_revision=live,
                                     observed_at=datetime.now(UTC), **result["status"])


@router.get("/{app_ref}/logs", response_model=ApplicationLogsResponse)
async def get_logs(
    app_ref: str,
    tail: int = Query(default=200, ge=1, le=2000),
    since_seconds: int | None = Query(default=None, ge=1, le=7 * 24 * 3600),
    previous: bool = False,
    pod: str | None = Query(default=None, max_length=253),
) -> ApplicationLogsResponse:
    """每個 Pod 最後 `tail` 行（帶時間戳）。`previous=true` 看上一次（已經掛掉的）容器，查當機原因用。"""
    params = {"tail": tail, "since_seconds": since_seconds, "previous": previous, "pod": pod}
    app, result = await _inspect(app_ref, "logs", params)
    return ApplicationLogsResponse(application_name=app.name, pods=result["pods"], observed_at=datetime.now(UTC))


@deployments_router.get("/{deployment_id}", response_model=DeploymentResponse)
async def get_deployment(deployment_id: str) -> DeploymentResponse:
    async with db.connection() as conn:
        app, row = await service.load_deployment(conn, deployment_id)
        return (await service.deployment_views(conn, app, [row]))[0]
