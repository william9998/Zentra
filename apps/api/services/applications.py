"""Application：使用者自己開 port 的服務（specs/application.md）。

api 這側只寫期望狀態（spec、revision、PENDING 的部署），然後發任務給 worker。
k3s 只有 worker 碰（`apps/sandbox/drivers/k3s_apps.py`）；api 沒有 kubeconfig。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import uuid
from typing import Any

import asyncpg

from apps.api.config import get_settings
from apps.api.enums import DeploymentStatus, ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import Application, ApplicationDeployment, ApplicationRevision
from apps.api.schemas import (
    ApplicationResponse,
    ApplicationRevisionResponse,
    ApplicationSpec,
    CreateApplicationRequest,
    DeploymentResponse,
    UpdateApplicationRequest,
    parse_image_ref,
)
from apps.api.services import pagination


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def spec_hash(spec: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(spec).encode()).hexdigest()


def endpoint_url(name: str, spec: dict[str, Any]) -> str | None:
    if spec.get("expose") != "public":
        return None
    settings = get_settings()
    port = settings.apps_public_port
    default = {"http": 80, "https": 443}.get(settings.apps_public_scheme)
    suffix = "" if not port or port == default else f":{port}"
    return f"{settings.apps_public_scheme}://{name}.{settings.apps_domain}{suffix}"


def check_spec(spec: ApplicationSpec) -> dict[str, Any]:
    """平台設定相關的檢查（schema 檢查不到的部分），回傳要存的 dict。"""
    settings = get_settings()
    if spec.replicas > settings.apps_max_replicas:
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"replicas must be at most {settings.apps_max_replicas} on this platform", 422,
            details={"field": "spec.replicas"})
    deny = [ipaddress.IPv4Network(item.strip()) for item in settings.apps_egress_deny_cidrs.split(",")
            if item.strip()]
    for index, rule in enumerate(spec.egress):
        network = ipaddress.IPv4Network(rule.cidr)
        for blocked in deny:
            # 規則整個落在平台網段裡 = 這條規則唯一的作用就是連平台。比它大的網段由 k3s 規則挖掉平台那段。
            if network.subnet_of(blocked):
                raise ZentraError(
                    ErrorCode.VALIDATION_ERROR,
                    f"{rule.cidr} is part of the platform network {blocked}, which applications can never reach",
                    422,
                    details={"field": f"spec.egress[{index}].cidr"})
    return spec.model_dump(mode="json")


# ── 讀 ─────────────────────────────────────────────────────────────────


async def load(conn: asyncpg.Connection, ref: str, *, for_update: bool = False) -> Application:
    """`ref` 是 UUID 或名稱（名稱最長 30 字，不會和 36 字的 UUID 撞）。"""
    lock = " FOR UPDATE" if for_update else ""
    try:
        key: Any = uuid.UUID(ref)
        column = "id"
    except ValueError:
        key, column = ref, "name"
    rec = await conn.fetchrow(
        f"SELECT {Application.returning()} FROM applications WHERE {column} = $1{lock}", key)
    if rec is None:
        raise not_found("application")
    return Application.from_row(rec)


async def _revision(conn: asyncpg.Connection, revision_id: uuid.UUID | None) -> ApplicationRevision | None:
    if revision_id is None:
        return None
    rec = await conn.fetchrow(
        f"SELECT {ApplicationRevision.returning()} FROM application_revisions WHERE id = $1", revision_id)
    return ApplicationRevision.from_row(rec) if rec else None


async def _revision_numbers(conn: asyncpg.Connection, ids: set[uuid.UUID]) -> dict[uuid.UUID, ApplicationRevision]:
    if not ids:
        return {}
    recs = await conn.fetch(
        f"SELECT {ApplicationRevision.returning()} FROM application_revisions WHERE id = ANY($1::uuid[])",
        list(ids))
    return {rec["id"]: ApplicationRevision.from_row(rec) for rec in recs}


def revision_view(row: ApplicationRevision) -> ApplicationRevisionResponse:
    return ApplicationRevisionResponse(
        revision_id=str(row.id), revision=row.number, image_ref=row.image_ref,
        digest=row.image_digest, platforms=row.platforms, spec=row.spec, created_at=row.created_at)


async def deployment_views(
    conn: asyncpg.Connection, app: Application, rows: list[ApplicationDeployment],
) -> list[DeploymentResponse]:
    revisions = await _revision_numbers(
        conn, {r.revision_id for r in rows} | {r.previous_revision_id for r in rows if r.previous_revision_id})
    views = []
    for row in rows:
        revision = revisions[row.revision_id]
        previous = revisions.get(row.previous_revision_id) if row.previous_revision_id else None
        views.append(DeploymentResponse(
            deployment_id=str(row.id), application_id=str(app.id), application_name=app.name,
            revision=revision.number, image_ref=revision.image_ref, requested_image=row.requested_image,
            previous_revision=previous.number if previous else None,
            status=DeploymentStatus(row.status), error=row.error, actor=row.actor,
            created_at=row.created_at, started_at=row.started_at, finished_at=row.finished_at))
    return views


async def application_view(conn: asyncpg.Connection, app: Application) -> ApplicationResponse:
    live = await _revision(conn, app.live_revision_id)
    rec = await conn.fetchrow(
        f"SELECT {ApplicationDeployment.returning()} FROM application_deployments "
        "WHERE application_id = $1 ORDER BY created_at DESC, id DESC LIMIT 1", app.id)
    latest = (await deployment_views(conn, app, [ApplicationDeployment.from_row(rec)]))[0] if rec else None
    return ApplicationResponse(
        application_id=str(app.id), name=app.name, type=app.type, description=app.description,
        spec=app.spec,
        endpoint=endpoint_url(app.name, live.spec) if live is not None else None,
        live_revision=revision_view(live) if live is not None else None,
        latest_deployment=latest, deleting=app.deleting_at is not None,
        created_at=app.created_at, updated_at=app.updated_at)


def _page(rows: list, limit: int) -> tuple[list, str | None]:
    has_more = len(rows) > limit
    rows = rows[:limit]
    return rows, (pagination.encode(rows[-1]["created_at"], rows[-1]["id"]) if has_more and rows else None)


def _cursor_clause(cursor: str | None, args: list[Any]) -> str:
    if not cursor:
        return ""
    created_at, row_id = pagination.decode(cursor)
    args.extend([created_at, row_id])
    return f" AND (created_at < ${len(args) - 1} OR (created_at = ${len(args) - 1} AND id < ${len(args)}))"


async def list_applications(
    conn: asyncpg.Connection, *, limit: int, cursor: str | None,
) -> tuple[list[Application], str | None]:
    args: list[Any] = []
    where = "TRUE" + _cursor_clause(cursor, args)
    recs = await conn.fetch(
        f"SELECT {Application.returning()} FROM applications WHERE {where} "
        f"ORDER BY created_at DESC, id DESC LIMIT ${len(args) + 1}", *args, limit + 1)
    recs, next_cursor = _page(list(recs), limit)
    return [Application.from_row(rec) for rec in recs], next_cursor


async def list_deployments(
    conn: asyncpg.Connection, app: Application, *, limit: int, cursor: str | None,
) -> tuple[list[ApplicationDeployment], str | None]:
    args: list[Any] = [app.id]
    where = "application_id = $1" + _cursor_clause(cursor, args)
    recs = await conn.fetch(
        f"SELECT {ApplicationDeployment.returning()} FROM application_deployments WHERE {where} "
        f"ORDER BY created_at DESC, id DESC LIMIT ${len(args) + 1}", *args, limit + 1)
    recs, next_cursor = _page(list(recs), limit)
    return [ApplicationDeployment.from_row(rec) for rec in recs], next_cursor


async def list_revisions(
    conn: asyncpg.Connection, app: Application, *, limit: int, cursor: str | None,
) -> tuple[list[ApplicationRevision], str | None]:
    args: list[Any] = [app.id]
    where = "application_id = $1" + _cursor_clause(cursor, args)
    recs = await conn.fetch(
        f"SELECT {ApplicationRevision.returning()} FROM application_revisions WHERE {where} "
        f"ORDER BY created_at DESC, id DESC LIMIT ${len(args) + 1}", *args, limit + 1)
    recs, next_cursor = _page(list(recs), limit)
    return [ApplicationRevision.from_row(rec) for rec in recs], next_cursor


async def load_deployment(conn: asyncpg.Connection, deployment_id: str) -> tuple[Application, ApplicationDeployment]:
    try:
        key = uuid.UUID(deployment_id)
    except ValueError:
        raise not_found("deployment") from None
    rec = await conn.fetchrow(
        f"SELECT {ApplicationDeployment.returning()} FROM application_deployments WHERE id = $1", key)
    if rec is None:
        raise not_found("deployment")
    row = ApplicationDeployment.from_row(rec)
    return await load(conn, str(row.application_id)), row


# ── 寫 ─────────────────────────────────────────────────────────────────


def _not_deleting(app: Application) -> None:
    if app.deleting_at is not None:
        raise ZentraError(ErrorCode.VERSION_CONFLICT, "this application is being deleted", 409)


async def create_application(conn: asyncpg.Connection, body: CreateApplicationRequest) -> Application:
    spec = check_spec(body.spec)
    try:
        rec = await conn.fetchrow(
            f"INSERT INTO applications (id, name, type, description, spec) VALUES ($1, $2, $3, $4, $5) "
            f"RETURNING {Application.returning()}",
            uuid7(), body.name, body.type.value, body.description, spec)
    except asyncpg.UniqueViolationError:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"an application named {body.name!r} already exists",
                          422, details={"field": "name"}) from None
    return Application.from_row(rec)


async def update_application(
    conn: asyncpg.Connection, app: Application, body: UpdateApplicationRequest,
) -> Application:
    _not_deleting(app)
    description = body.description if "description" in body.model_fields_set else app.description
    spec = check_spec(body.spec) if body.spec is not None else app.spec
    rec = await conn.fetchrow(
        f"UPDATE applications SET description = $2, spec = $3, updated_at = now() WHERE id = $1 "
        f"RETURNING {Application.returning()}", app.id, description, spec)
    return Application.from_row(rec)


async def mark_deleting(conn: asyncpg.Connection, app: Application) -> Application:
    """登記刪除。k3s 資源由 worker 收，收完才刪 DB 列（`zentra.app.teardown`）。重複呼叫冪等。"""
    if app.deleting_at is not None:
        return app
    rec = await conn.fetchrow(
        f"UPDATE applications SET deleting_at = now(), updated_at = now() WHERE id = $1 "
        f"RETURNING {Application.returning()}", app.id)
    # 還沒開始的部署不必做了；正在跑的那筆 worker 做完會看到 deleting_at。
    await conn.execute(
        "UPDATE application_deployments SET status = $2, finished_at = now() "
        "WHERE application_id = $1 AND status = $3",
        app.id, DeploymentStatus.SUPERSEDED.value, DeploymentStatus.PENDING.value)
    return Application.from_row(rec)


def request_hash(requested_image: str, spec: ApplicationSpec | None) -> str:
    return hashlib.sha256(_canonical({
        "image_ref": requested_image, "spec": spec.model_dump(mode="json") if spec is not None else None,
    }).encode()).hexdigest()


async def idempotent_replay(
    conn: asyncpg.Connection, app: Application, idempotency_key: str | None, hashed: str,
) -> ApplicationDeployment | None:
    """同一個 Idempotency-Key：內容相同回原本那筆，內容不同 → 409。沒用過回 None。"""
    if idempotency_key is None:
        return None
    rec = await conn.fetchrow(
        f"SELECT {ApplicationDeployment.returning()} FROM application_deployments "
        "WHERE application_id = $1 AND idempotency_key = $2", app.id, idempotency_key)
    if rec is None:
        return None
    existing = ApplicationDeployment.from_row(rec)
    if existing.request_hash != hashed:
        raise ZentraError(
            ErrorCode.VERSION_CONFLICT, "this Idempotency-Key was already used with a different request", 409,
            details={"deployment_id": str(existing.id)})
    return existing


async def create_deployment(
    conn: asyncpg.Connection,
    app: Application,
    *,
    image_ref: str,
    requested_image: str,
    platforms: list[str] | None,
    spec: ApplicationSpec | None,
    idempotency_key: str | None,
    actor: str,
) -> tuple[ApplicationDeployment, bool]:
    """登記一次部署。回傳 `(部署, 是否新建)`。呼叫端要在同一個交易裡先 `load(..., for_update=True)`。

    `image_ref` 是已經解析好的 digest 形式；`requested_image` 是呼叫端原本送的（可能是 tag）。
    """
    _not_deleting(app)
    hashed = request_hash(requested_image, spec)
    existing = await idempotent_replay(conn, app, idempotency_key, hashed)
    if existing is not None:
        return existing, False

    # 帶了 spec 只用在這一次；成功上線後 worker 才把它存成 Application 的 spec。
    # 失敗的設定不留下來 —— 否則 CI 之後只帶 image 的部署會一直沿用壞掉的設定（實測踩過）。
    effective = check_spec(spec) if spec is not None else app.spec

    _, digest = parse_image_ref(image_ref)
    effective_hash = spec_hash(effective)
    rec = await conn.fetchrow(
        f"SELECT {ApplicationRevision.returning()} FROM application_revisions "
        "WHERE application_id = $1 AND image_digest = $2 AND spec_hash = $3",
        app.id, digest, effective_hash)
    if rec is None:
        number = await conn.fetchval(
            "SELECT COALESCE(MAX(number), 0) + 1 FROM application_revisions WHERE application_id = $1",
            app.id)
        rec = await conn.fetchrow(
            "INSERT INTO application_revisions "
            "(id, application_id, number, image_ref, image_digest, spec, spec_hash, platforms) "
            f"VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING {ApplicationRevision.returning()}",
            uuid7(), app.id, number, image_ref, digest, effective, effective_hash, platforms)
    revision = ApplicationRevision.from_row(rec)

    rec = await conn.fetchrow(
        "INSERT INTO application_deployments "
        "(id, application_id, revision_id, status, idempotency_key, request_hash, actor, requested_image) "
        f"VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING {ApplicationDeployment.returning()}",
        uuid7(), app.id, revision.id, DeploymentStatus.PENDING.value, idempotency_key, hashed, actor,
        requested_image)
    return ApplicationDeployment.from_row(rec), True


def resolve_image(requested: str, login: tuple[str, str] | None) -> tuple[str, list[str]]:
    """tag 或 digest → (`host/repo@sha256:…`, 平台清單)。同步（打 registry），用 asyncio.to_thread 呼叫。

    內部 registry 的主機名（localhost:6000）在 app 容器裡連不到，換成 zentra-net 上的位址去問；
    image_ref 照樣寫主機視角的名字（k3s 節點用那個名字拉）。
    """
    from apps.api.services import oci

    settings = get_settings()
    name = oci.parse(requested)
    if name.host == settings.internal_registry_host:
        base = settings.internal_registry_url
    elif name.host == oci.DOCKER_HUB:
        base = "https://registry-1.docker.io"
    else:
        base = f"https://{name.host}"
    username, password = login if login else (None, None)
    try:
        resolved = oci.RegistryClient(base, username=username, password=password).resolve(name)
    except oci.ImageError as exc:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, str(exc), 422,
                          details={"field": "image_ref", "reason": exc.reason}) from None
    return name.pinned(resolved.digest), resolved.platforms
