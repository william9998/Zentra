"""Application 的 REST（specs/application.md）。

寫入類只登記期望狀態並回 202，真正動 k3s 的是 worker。流程在 `services/application_ops.py`（MCP 共用）。
CI 的典型呼叫：

    curl -X POST $ZENTRA/v1/applications/hello-api/deployments \
      -H "Authorization: Bearer $ZENTRA_ADMIN_TOKEN" -H "Idempotency-Key: $GITHUB_SHA" \
      -d '{"image_ref": "ghcr.io/me/hello@sha256:…"}'
    curl $ZENTRA/v1/deployments/<deployment_id>      # 輪詢到 SUCCEEDED / FAILED
"""

from fastapi import APIRouter, Header, Query, Request, Response

from apps.api import db
from apps.api.auth import actor_of, allowed_applications, allowed_projects
from apps.api.schemas import (
    ApplicationListResponse,
    ApplicationLogsResponse,
    ApplicationMetricsResponse,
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
from apps.api.services import application_ops as ops
from apps.api.services import applications as service

def _actor(request: Request) -> str:
    return actor_of(request)


router = APIRouter(prefix="/v1/applications", tags=["applications"])
deployments_router = APIRouter(prefix="/v1/deployments", tags=["applications"])


@router.post("", status_code=201, response_model=ApplicationResponse)
async def create_application(body: CreateApplicationRequest) -> ApplicationResponse:
    """建立 Application（還不會部署）。之後用 `POST …/deployments` 帶 image 上線。"""
    return await ops.create_application(body)


@router.get("", response_model=ApplicationListResponse)
async def list_applications(
    request: Request, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
    project: str | None = Query(default=None, max_length=30),
) -> ApplicationListResponse:
    """`project` 篩選專案。限定了 Application / 專案的 token 只看得到那些。"""
    projects = [project] if project else None
    scope = allowed_projects(request)
    if scope is not None:
        projects = scope if projects is None else [name for name in projects if name in scope]
    items, next_cursor = await ops.list_applications(limit=limit, cursor=cursor,
                                                     only=allowed_applications(request), projects=projects)
    return ApplicationListResponse(items=items, next_cursor=next_cursor)


@router.get("/{app_ref}", response_model=ApplicationResponse)
async def get_application(app_ref: str) -> ApplicationResponse:
    """`app_ref` 可以是 UUID 或名稱。"""
    return await ops.get_application(app_ref)


@router.patch("/{app_ref}", response_model=ApplicationResponse)
async def update_application(app_ref: str, body: UpdateApplicationRequest) -> ApplicationResponse:
    """改說明或**下一次部署**的 spec。不會自己重新部署。"""
    return await ops.update_application(app_ref, body)


@router.delete("/{app_ref}", status_code=202, response_model=ApplicationResponse)
async def delete_application(app_ref: str) -> ApplicationResponse:
    """登記刪除，回 202。worker 收掉 k3s 資源後連同 revision、部署紀錄一起刪掉。"""
    return await ops.delete_application(app_ref)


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
    return await ops.deploy(app_ref, body, idempotency_key=idempotency_key, actor=_actor(request))


@router.get("/{app_ref}/deployments", response_model=DeploymentListResponse)
async def list_deployments(
    app_ref: str, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> DeploymentListResponse:
    items, next_cursor = await ops.list_deployments(app_ref, limit=limit, cursor=cursor)
    return DeploymentListResponse(items=items, next_cursor=next_cursor)


@router.get("/{app_ref}/revisions", response_model=ApplicationRevisionListResponse)
async def list_revisions(
    app_ref: str, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> ApplicationRevisionListResponse:
    items, next_cursor = await ops.list_revisions(app_ref, limit=limit, cursor=cursor)
    return ApplicationRevisionListResponse(items=items, next_cursor=next_cursor)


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
    return await ops.rollback(app_ref, revision, idempotency_key=idempotency_key, actor=_actor(request))


# ── 排程工作：執行紀錄、立刻跑、重跑、暫停 ─────────────────────────────


@router.get("/{app_ref}/runs", response_model=ApplicationRunListResponse)
async def list_runs(
    app_ref: str, limit: int = Query(default=50, ge=1, le=100), cursor: str | None = None,
) -> ApplicationRunListResponse:
    """排程工作的執行紀錄，新的在前（每個 Application 留最近 100 筆）。log 要看單筆。"""
    items, next_cursor = await ops.list_runs(app_ref, limit=limit, cursor=cursor)
    return ApplicationRunListResponse(items=items, next_cursor=next_cursor)


@router.get("/{app_ref}/runs/{run_id}", response_model=ApplicationRunResponse)
async def get_run(app_ref: str, run_id: str) -> ApplicationRunResponse:
    """單筆，含 log 最後 64 KB（跑完才有；還在跑時看 `GET …/logs`）。"""
    return await ops.get_run(app_ref, run_id)


async def _start_run(app_ref: str, request: Request, idempotency_key: str | None,
                     rerun_of: str | None) -> ApplicationRunResponse:
    return await ops.start_run(app_ref, rerun_of=rerun_of, idempotency_key=idempotency_key, actor=_actor(request))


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
    return await ops.set_paused(app_ref, True)


@router.post("/{app_ref}/resume", response_model=ApplicationResponse)
async def resume_schedule(app_ref: str) -> ApplicationResponse:
    """恢復排程。暫停期間錯過的不會補跑。冪等。"""
    return await ops.set_paused(app_ref, False)


# ── 機密 ───────────────────────────────────────────────────────────────


@router.get("/{app_ref}/secrets", response_model=ApplicationSecretListResponse)
async def list_secrets(app_ref: str) -> ApplicationSecretListResponse:
    """只有名稱與誰在用，沒有值。"""
    return ApplicationSecretListResponse(items=await ops.list_secrets(app_ref))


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


@router.get("/{app_ref}/status", response_model=ApplicationStatusResponse)
async def get_status(app_ref: str) -> ApplicationStatusResponse:
    """k3s 上現在實際在跑什麼：副本數、每個 Pod（哪個版本、就緒沒、重啟幾次、上次為什麼結束）、最近的警告。"""
    return await ops.status(app_ref)


@router.get("/{app_ref}/metrics", response_model=ApplicationMetricsResponse)
async def get_metrics(app_ref: str) -> ApplicationMetricsResponse:
    """每個 Pod 現在用了多少 CPU / 記憶體，加上最近 1 小時經過入口的請求數、5xx 比例、回應時間 P95
    （要接監控的 Prometheus，沒接時 `traffic` 是 null、`traffic_unavailable` 說明原因）。"""
    return await ops.metrics(app_ref)


@router.get("/{app_ref}/logs", response_model=ApplicationLogsResponse)
async def get_logs(
    app_ref: str,
    tail: int = Query(default=200, ge=1, le=2000),
    since_seconds: int | None = Query(default=None, ge=1, le=7 * 24 * 3600),
    previous: bool = False,
    pod: str | None = Query(default=None, max_length=253),
) -> ApplicationLogsResponse:
    """每個 Pod 最後 `tail` 行（帶時間戳）。`previous=true` 看上一次（已經掛掉的）容器，查當機原因用。"""
    return await ops.logs(app_ref, tail=tail, since_seconds=since_seconds, previous=previous, pod=pod)


@deployments_router.get("/{deployment_id}", response_model=DeploymentResponse)
async def get_deployment(deployment_id: str) -> DeploymentResponse:
    return await ops.get_deployment(deployment_id)
