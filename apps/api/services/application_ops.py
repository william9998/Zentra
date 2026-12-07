"""Application 的操作流程：讀、寫入 + 派工、問 k3s 實況。REST（`routers/applications.py`）與 MCP
（`mcp_app_tools.py`）共用這一份，兩邊的規則、檢查、稽核欄位不會走樣。

呼叫端只負責「誰做的」（`actor`）和把結果轉成自己的格式。寫入類只登記期望狀態，真正動 k3s 的是 worker。
外部 I/O（問 registry、派工、等 worker 回報）一律在交易外。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from apps.api import db
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.schemas import (
    ApplicationLogsResponse,
    ApplicationMetricsResponse,
    ApplicationResponse,
    ApplicationRevisionResponse,
    ApplicationRunResponse,
    ApplicationSecretResponse,
    ApplicationStatusResponse,
    CreateApplicationRequest,
    CreateDeploymentRequest,
    DeploymentResponse,
    UpdateApplicationRequest,
)
from apps.api.services import app_metrics
from apps.api.services import applications as service
from apps.api.services import projects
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


# ── 讀 ─────────────────────────────────────────────────────────────────


async def list_applications(*, limit: int, cursor: str | None, only: list[str] | None = None,
                            projects: list[str] | None = None) -> tuple[list[ApplicationResponse], str | None]:
    """`only` / `projects` 有給就只列那些（限定了範圍的 token、MCP key，或篩選）。"""
    async with db.connection() as conn:
        rows, next_cursor = await service.list_applications(conn, limit=limit, cursor=cursor, only=only,
                                                            projects=projects)
        return [await service.application_view(conn, row) for row in rows], next_cursor


async def get_application(app_ref: str) -> ApplicationResponse:
    async with db.connection() as conn:
        return await service.application_view(conn, await service.load(conn, app_ref))


async def list_deployments(app_ref: str, *, limit: int, cursor: str | None) -> tuple[list[DeploymentResponse], str | None]:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows, next_cursor = await service.list_deployments(conn, app, limit=limit, cursor=cursor)
        return await service.deployment_views(conn, app, rows), next_cursor


async def get_deployment(deployment_id: str) -> DeploymentResponse:
    async with db.connection() as conn:
        app, row = await service.load_deployment(conn, deployment_id)
        return (await service.deployment_views(conn, app, [row]))[0]


async def list_revisions(app_ref: str, *, limit: int, cursor: str | None) -> tuple[list[ApplicationRevisionResponse], str | None]:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows, next_cursor = await service.list_revisions(conn, app, limit=limit, cursor=cursor)
    return [service.revision_view(row) for row in rows], next_cursor


async def list_runs(app_ref: str, *, limit: int, cursor: str | None) -> tuple[list[ApplicationRunResponse], str | None]:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows, next_cursor = await service.list_runs(conn, app, limit=limit, cursor=cursor)
        return await service.run_views(conn, app, rows), next_cursor


async def get_run(app_ref: str, run_id: str) -> ApplicationRunResponse:
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        row = await service.load_run(conn, app, run_id)
        return (await service.run_views(conn, app, [row], with_log=True))[0]


async def list_secrets(app_ref: str) -> list[ApplicationSecretResponse]:
    """只有名稱與誰在用，沒有值。"""
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        rows = await service.list_secrets(conn, app)
    return [service.secret_view(app, row) for row in rows]


# ── 寫 ─────────────────────────────────────────────────────────────────


async def create_application(body: CreateApplicationRequest) -> ApplicationResponse:
    async with db.transaction() as conn:
        app = await service.create_application(conn, body)
        return await service.application_view(conn, app)


async def update_application(app_ref: str, body: UpdateApplicationRequest) -> ApplicationResponse:
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        app = await service.update_application(conn, app, body)
        return await service.application_view(conn, app)


async def delete_application(app_ref: str) -> ApplicationResponse:
    """直接登記刪除。**只給人用**（REST、Console、同意刪除申請）；MCP 只能 `app_delete_requests.request_delete`。"""
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        app = await service.mark_deleting(conn, app)
        view = await service.application_view(conn, app)
    await asyncio.to_thread(dispatch_app_teardown, str(app.id))
    return view


async def deploy(app_ref: str, body: CreateDeploymentRequest, *, idempotency_key: str | None,
                 actor: str) -> DeploymentResponse:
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
            spec=body.spec, idempotency_key=idempotency_key, actor=actor)
        view = (await service.deployment_views(conn, app, [row]))[0]
    if created:
        await asyncio.to_thread(dispatch_app_deploy, str(row.id))
    return view


async def rollback(app_ref: str, revision: int | None, *, idempotency_key: str | None,
                   actor: str) -> DeploymentResponse:
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        row, created = await service.create_rollback(
            conn, app, revision_number=revision, idempotency_key=idempotency_key, actor=actor)
        view = (await service.deployment_views(conn, app, [row]))[0]
    if created:
        await asyncio.to_thread(dispatch_app_deploy, str(row.id))
    return view


async def start_run(app_ref: str, *, rerun_of: str | None, idempotency_key: str | None,
                    actor: str) -> ApplicationRunResponse:
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        original = await service.load_run(conn, app, rerun_of) if rerun_of is not None else None
        row, created = await service.create_run(
            conn, app, rerun_of=original, idempotency_key=idempotency_key, actor=actor)
        view = (await service.run_views(conn, app, [row]))[0]
    if created:
        await asyncio.to_thread(dispatch_app_run, str(row.id))
    return view


async def set_paused(app_ref: str, paused: bool) -> ApplicationResponse:
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        app = await service.set_schedule_paused(conn, app, paused)
        view = await service.application_view(conn, app)
    await asyncio.to_thread(dispatch_app_schedule, str(app.id))
    return view


# ── k3s 上的實況（請 worker 去讀）──────────────────────────────────────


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


async def status(app_ref: str) -> ApplicationStatusResponse:
    app, result = await _inspect(app_ref, "status", {})
    async with db.connection() as conn:
        live = await service.live_revision_number(conn, app)
    return ApplicationStatusResponse(application_name=app.name, live_revision=live,
                                     observed_at=datetime.now(UTC), **result["status"])


async def logs(app_ref: str, *, tail: int, since_seconds: int | None, previous: bool,
               pod: str | None) -> ApplicationLogsResponse:
    params = {"tail": tail, "since_seconds": since_seconds, "previous": previous, "pod": pod}
    app, result = await _inspect(app_ref, "logs", params)
    return ApplicationLogsResponse(application_name=app.name, pods=result["pods"], observed_at=datetime.now(UTC))


async def metrics(app_ref: str) -> ApplicationMetricsResponse:
    """現在的 CPU / 記憶體（worker 問 k3s）與最近 1 小時的流量（問 Prometheus），兩邊同時問、各自可以缺。"""
    async with db.connection() as conn:
        app = await service.load(conn, app_ref)
        project = await projects.load_by_id(conn, app.project_id)
    (pods, usage_unavailable), (traffic, traffic_unavailable) = await asyncio.gather(
        app_metrics.usage(app.name, timeout=INSPECT_TIMEOUT_SECONDS),
        app_metrics.traffic(app, projects.namespace_of(project)))
    return ApplicationMetricsResponse(
        application_name=app.name, pods=pods, usage_unavailable=usage_unavailable,
        traffic=traffic, traffic_unavailable=traffic_unavailable, observed_at=datetime.now(UTC))
