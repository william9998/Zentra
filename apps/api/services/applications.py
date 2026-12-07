"""Application：使用者自己開 port 的服務與排程工作（specs/application.md）。

api 這側只寫期望狀態（spec、revision、PENDING 的部署），然後發任務給 worker。
k3s 只有 worker 碰（`apps/sandbox/drivers/k3s_apps.py`）；api 沒有 kubeconfig。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

import asyncpg

from apps.api.config import get_settings
from apps.api.enums import (
    ApplicationType, DeleteRequestStatus, DeploymentStatus, ErrorCode, JobRunStatus, JobRunTrigger,
)
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import (
    Application, ApplicationDeleteRequest, ApplicationDeployment, ApplicationRevision, ApplicationRun,
    ApplicationSecret,
)
from apps.api.schemas import (
    APPLICATION_MAX_SECRETS,
    APPLICATION_SECRET_NAME_PATTERN,
    ApplicationResponse,
    ApplicationVolumeResponse,
    NO_PORT_SPEC_FIELDS,
    SERVICE_ONLY_SPEC_FIELDS,
    ApplicationRevisionResponse,
    ApplicationRunResponse,
    ApplicationScheduleResponse,
    ApplicationSecretResponse,
    ApplicationSpec,
    JobSpec,
    CreateApplicationRequest,
    DeleteRequestResponse,
    DeploymentResponse,
    UpdateApplicationRequest,
    parse_image_ref,
    volume_gib,
)
from apps.api.services import apps_vault, pagination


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


def internal_url(name: str, app_type: str) -> str | None:
    """同專案的 app 呼叫它用的網址（Service `app-<名稱>`:80；同一個 namespace 裡短名稱就解析得到）。"""
    kind = ApplicationType(app_type)
    return None if kind.is_job or kind.is_worker else f"http://app-{name}"


async def check_callers(conn: asyncpg.Connection, project_id: Any, name: str, spec: dict[str, Any]) -> None:
    """`spec.callers` 只能寫同專案、已經存在的 Application（不能寫自己）。之後被刪掉的名稱留著沒關係：沒有那個 app 就沒有作用。"""
    wanted = [caller for caller in spec.get("callers") or [] if caller != "*"]
    if not wanted:
        return
    if name in wanted:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "an application does not need to list itself in callers",
                          422, details={"field": "spec.callers"})
    found = {rec["name"] for rec in await conn.fetch(
        "SELECT name FROM applications WHERE project_id = $1 AND name = ANY($2::text[])", project_id, wanted)}
    missing = [caller for caller in wanted if caller not in found]
    if missing:
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"callers must be applications in the same project; not found there: {', '.join(missing)}", 422,
            details={"field": "spec.callers", "missing": missing})


def is_job(app_type: str) -> bool:
    return ApplicationType(app_type).is_job


def _reject(spec: ApplicationSpec, fields: tuple[str, ...], why: str) -> None:
    given = [field for field in fields if field in spec.model_fields_set]
    if given:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"{', '.join(given)}: {why}", 422,
                          details={"field": f"spec.{given[0]}"})


def check_spec(spec: ApplicationSpec, app_type: str) -> dict[str, Any]:
    """平台設定相關的檢查（schema 檢查不到的部分），回傳要存的 dict。

    各類型用不到的欄位：明寫了就 422，沒寫就不存。
    - 排程工作（cronjob）：沒有 port、健康檢查、網址、副本數；`job` 省略 = 全用預設。
    - 背景工作（worker）：沒有 port、健康檢查、網址；`rollout` 省略 = `start_first`。
    - 服務：不能有 `job`、`rollout`。
    - 有硬碟（`volume`）：`replicas` 必須是 1；背景工作換版一律先停舊的（`stop_first`）。
    """
    kind = ApplicationType(app_type)
    if spec.volume is not None:
        if spec.replicas != 1:
            raise ZentraError(
                ErrorCode.VALIDATION_ERROR,
                "an application with a volume runs as a single copy (replicas must be 1): two copies writing "
                "the same disk can corrupt the data", 422, details={"field": "spec.replicas"})
        if kind.is_worker and spec.rollout == "start_first":
            raise ZentraError(
                ErrorCode.VALIDATION_ERROR,
                "an application with a volume stops the old version before starting the new one; "
                "use rollout stop_first (or leave it out)", 422, details={"field": "spec.rollout"})
    if kind.is_job:
        _reject(spec, (*SERVICE_ONLY_SPEC_FIELDS, "rollout"),
                f"a {app_type} has no port or URL and runs to completion (set spec.job for its schedule)")
        if spec.job is None:
            spec = spec.model_copy(update={"job": JobSpec()})
    elif kind.is_worker:
        _reject(spec, NO_PORT_SPEC_FIELDS,
                "a worker does not listen on a port and has no URL; it counts as started once it has "
                "kept running for 10 seconds")
        _reject(spec, ("job",), "a worker runs all the time; use a cronjob application for a schedule")
        if spec.rollout is None:
            spec = spec.model_copy(update={"rollout": "stop_first" if spec.volume else "start_first"})
    else:
        _reject(spec, ("job",), f"only cronjob applications have a schedule, not {app_type}")
        _reject(spec, ("rollout",), f"only worker applications choose a rollout, not {app_type}")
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
    stored = spec_dict(spec)
    unused = SERVICE_ONLY_SPEC_FIELDS if kind.is_job else NO_PORT_SPEC_FIELDS if kind.is_worker else ()
    for field in unused:
        stored.pop(field, None)
    return stored


def spec_dict(spec: ApplicationSpec) -> dict[str, Any]:
    """要存、要算雜湊的 spec。`mcp_path` 沒設就不放這個鍵：加這個欄位之前存的 spec 雜湊不變，
    同 image 重新部署不會多出一個版本，舊的 Idempotency-Key 也照樣對得上。"""
    stored = spec.model_dump(mode="json")
    for optional in ("mcp_path", "job", "rollout", "volume"):  # 沒設就不放（理由同上；job、rollout 只有特定類型有）
        if stored.get(optional) is None:
            stored.pop(optional, None)
    if not stored.get("callers"):  # 空的不放：加這個欄位之前存的 spec 雜湊不變
        stored.pop("callers", None)
    return stored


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


async def live_revision_number(conn: asyncpg.Connection, app: Application) -> int | None:
    live = await _revision(conn, app.live_revision_id)
    return live.number if live else None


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
        revision = revisions.get(row.revision_id)
        if revision is None:  # Application 剛好在這時刪完（版本跟著 CASCADE 掉了）
            continue
        previous = revisions.get(row.previous_revision_id) if row.previous_revision_id else None
        views.append(DeploymentResponse(
            deployment_id=str(row.id), application_id=str(app.id), application_name=app.name,
            revision=revision.number, image_ref=revision.image_ref, requested_image=row.requested_image,
            previous_revision=previous.number if previous else None,
            status=DeploymentStatus(row.status), error=row.error, actor=row.actor,
            created_at=row.created_at, started_at=row.started_at, finished_at=row.finished_at,
            mcp_check=row.mcp_check))
    return views


async def application_view(conn: asyncpg.Connection, app: Application) -> ApplicationResponse:
    live = await _revision(conn, app.live_revision_id)
    rec = await conn.fetchrow(
        f"SELECT {ApplicationDeployment.returning()} FROM application_deployments "
        "WHERE application_id = $1 ORDER BY created_at DESC, id DESC LIMIT 1", app.id)
    latest_views = await deployment_views(conn, app, [ApplicationDeployment.from_row(rec)]) if rec else []
    latest = latest_views[0] if latest_views else None
    project = await conn.fetchval("SELECT name FROM projects WHERE id = $1", app.project_id)
    return ApplicationResponse(
        application_id=str(app.id), name=app.name, project=project, type=app.type, description=app.description,
        spec=app.spec,
        endpoint=endpoint_url(app.name, live.spec) if live is not None else None,
        internal_url=internal_url(app.name, app.type),
        live_revision=revision_view(live) if live is not None else None,
        latest_deployment=latest, schedule=schedule_view(app, live), deleting=app.deleting_at is not None,
        delete_request=await pending_delete_request_view(conn, app),
        volume=volume_view(app),
        created_at=app.created_at, updated_at=app.updated_at)


def volume_view(app: Application) -> ApplicationVolumeResponse | None:
    if app.volume_gib is None:
        return None
    used = app.volume_used_bytes
    return ApplicationVolumeResponse(size=f"{app.volume_gib}Gi", used_bytes=used, measured_at=app.volume_measured_at,
                                     over=used is not None and used > app.volume_gib * GIB)


# ── 刪除申請（AI 只能申請，人同意才刪；流程在 services/app_delete_requests.py）──────


def delete_request_view(row: ApplicationDeleteRequest, app_name: str) -> DeleteRequestResponse:
    status = DeleteRequestStatus(row.status)
    if status is DeleteRequestStatus.PENDING and row.expires_at <= datetime.now(UTC):
        status = DeleteRequestStatus.EXPIRED  # 還沒被收成 EXPIRED，但已經不能同意了
    return DeleteRequestResponse(
        request_id=str(row.id), application_id=str(row.application_id), application_name=app_name,
        status=status, reason=row.reason, requested_by=row.requested_by, created_at=row.created_at,
        expires_at=row.expires_at, decided_at=row.decided_at, decided_by=row.decided_by)


async def pending_delete_request_view(conn: asyncpg.Connection, app: Application) -> DeleteRequestResponse | None:
    rec = await conn.fetchrow(
        f"SELECT {ApplicationDeleteRequest.returning()} FROM application_delete_requests "
        "WHERE application_id = $1 AND status = 'PENDING' AND expires_at > now()", app.id)
    return delete_request_view(ApplicationDeleteRequest.from_row(rec), app.name) if rec else None


def next_run_at(schedule: str | None, timezone: str | None, *, after: datetime | None = None) -> datetime | None:
    """cron 寫法在那個時區的下一次時間，回 UTC。"""
    if not schedule:
        return None
    from zoneinfo import ZoneInfo

    from croniter import croniter

    zone = ZoneInfo(timezone or "UTC")
    start = (after or datetime.now(UTC)).astimezone(zone)
    return croniter(schedule, start).get_next(datetime).astimezone(UTC)


def schedule_view(app: Application, live: ApplicationRevision | None) -> ApplicationScheduleResponse | None:
    if not is_job(app.type):
        return None
    job = (live.spec if live is not None else app.spec).get("job") or {}
    paused = app.schedule_paused_at is not None
    upcoming = None
    if live is not None and not paused and app.deleting_at is None:
        upcoming = next_run_at(job.get("schedule"), job.get("timezone"))
    return ApplicationScheduleResponse(schedule=job.get("schedule"), timezone=job.get("timezone"),
                                       paused=paused, next_run_at=upcoming)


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
    conn: asyncpg.Connection, *, limit: int, cursor: str | None, only: list[str] | None = None,
    projects: list[str] | None = None,
) -> tuple[list[Application], str | None]:
    """`only`：只列這些名稱；`projects`：只列這些專案裡的。兩個都給就要同時符合。"""
    args: list[Any] = []
    where = "TRUE"
    if only is not None:
        args.append(only)
        where += f" AND name = ANY(${len(args)}::text[])"
    if projects is not None:
        args.append(projects)
        where += f" AND project_id IN (SELECT id FROM projects WHERE name = ANY(${len(args)}::text[]))"
    where += _cursor_clause(cursor, args)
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
    from apps.api.services import projects

    spec = check_spec(body.spec, body.type.value)
    try:
        project = await projects.load(conn, body.project)
    except ZentraError:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"there is no project named {body.project!r}", 422,
                          details={"field": "project"}) from None
    await projects.check_application_slot(conn, project)
    await check_callers(conn, project.id, body.name, spec)
    try:
        rec = await conn.fetchrow(
            f"INSERT INTO applications (id, name, type, description, spec, project_id) "
            f"VALUES ($1, $2, $3, $4, $5, $6) RETURNING {Application.returning()}",
            uuid7(), body.name, body.type.value, body.description, spec, project.id)
    except asyncpg.UniqueViolationError:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"an application named {body.name!r} already exists",
                          422, details={"field": "name"}) from None
    return Application.from_row(rec)


async def update_application(
    conn: asyncpg.Connection, app: Application, body: UpdateApplicationRequest,
) -> Application:
    _not_deleting(app)
    description = body.description if "description" in body.model_fields_set else app.description
    spec = check_spec(body.spec, app.type) if body.spec is not None else app.spec
    if body.spec is not None:
        await check_callers(conn, app.project_id, app.name, spec)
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
        "image_ref": requested_image, "spec": spec_dict(spec) if spec is not None else None,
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
    effective = check_spec(spec, app.type) if spec is not None else app.spec
    if spec is None and app.volume_gib is not None and not effective.get("volume"):
        # 只帶 image 的部署（CI 常見）：回滾到加硬碟之前的版本後，Application 的 spec 裡沒有 volume，
        # 但硬碟還在。沿用現在的硬碟，不要當成「拿掉硬碟」擋下來。明寫 spec 沒帶 volume 才擋。
        effective = {**effective, "volume": {"size": f"{app.volume_gib}Gi"}}
        if ApplicationType(app.type).is_worker:
            effective["rollout"] = "stop_first"  # 有硬碟的一律先停舊的（driver 也會這樣做，spec 寫清楚）
    if spec is not None:
        await check_callers(conn, app.project_id, app.name, effective)

    await require_secrets(conn, app, effective)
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
    return await _insert_deployment(conn, app, revision, idempotency_key=idempotency_key, hashed=hashed,
                                    actor=actor, requested_image=requested_image), True


async def _insert_deployment(
    conn: asyncpg.Connection, app: Application, revision: ApplicationRevision, *,
    idempotency_key: str | None, hashed: str, actor: str, requested_image: str | None,
) -> ApplicationDeployment:
    from apps.api.services import projects

    volume = await _volume_after(app, revision.spec, rollback=requested_image is None)
    await projects.check_deploy(conn, app, revision.spec, volume_gib=volume)  # 專案上限：會超過就不登記
    if volume != app.volume_gib:
        # 送出部署時就記下新的大小（只是記帳；k3s 那邊的硬碟不用跟著改，見 specs/application.md〈硬碟〉）。
        await conn.execute("UPDATE applications SET volume_gib = $2, updated_at = now() WHERE id = $1",
                           app.id, volume)
    rec = await conn.fetchrow(
        "INSERT INTO application_deployments "
        "(id, application_id, revision_id, status, idempotency_key, request_hash, actor, requested_image) "
        f"VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING {ApplicationDeployment.returning()}",
        uuid7(), app.id, revision.id, DeploymentStatus.PENDING.value, idempotency_key, hashed, actor,
        requested_image)
    return ApplicationDeployment.from_row(rec)


GIB = 1024 ** 3
#: 縮小硬碟時，實際用量要是這麼久以內量到的才算數（worker 每 5 分鐘量一次）。
VOLUME_MEASURE_FRESH_SECONDS = 30 * 60


def _gib_text(size_bytes: int) -> str:
    return f"{size_bytes / GIB:.2f}Gi"


async def _volume_after(app: Application, spec: dict[str, Any], *, rollback: bool) -> int | None:
    """這次部署之後硬碟多大（GiB）；None = 沒有硬碟。硬碟屬於 Application，不屬於版本：

    - 已經有硬碟：部署的 spec 不能拿掉它；回滾到沒有硬碟、或大小不同的版本，硬碟照舊（大小不變）。
    - 縮小：最近量到的實際用量要放得下；量不到就擋（加大照常）。
    - 有硬碟就只能跑一份：回滾到 `replicas` > 1 的版本也擋。
    """
    current = app.volume_gib
    requested = volume_gib(spec["volume"]["size"]) if spec.get("volume") else None
    if rollback and current is not None:
        after = current
    elif current is not None and requested is None:
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"{app.name} has a {current}Gi volume; it cannot be removed from the spec (its data would be lost). "
            f"Keep spec.volume, or delete the application to delete the volume", 422,
            details={"field": "spec.volume", "current_size": f"{current}Gi"})
    else:
        after = requested
    if after is not None and int(spec.get("replicas") or 1) > 1:
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"{app.name} has a volume, so it runs as a single copy; this version has replicas "
            f"{spec.get('replicas')}", 422, details={"field": "spec.replicas"})
    if current is not None and after is not None and after < current:
        used, measured = app.volume_used_bytes, app.volume_measured_at
        fresh = measured is not None and (datetime.now(UTC) - measured).total_seconds() <= VOLUME_MEASURE_FRESH_SECONDS
        if used is None or not fresh:
            raise ZentraError(
                ErrorCode.VALIDATION_ERROR,
                f"cannot shrink the volume from {current}Gi to {after}Gi: its current usage has not been measured "
                "in the last 30 minutes (it is measured every 5 minutes after the application is running)", 422,
                details={"field": "spec.volume.size", "current_size": f"{current}Gi", "used": None})
        if used >= after * GIB:
            raise ZentraError(
                ErrorCode.VALIDATION_ERROR,
                f"cannot shrink the volume to {after}Gi: {_gib_text(used)} is in use (measured "
                f"{measured.isoformat(timespec='seconds')}). Delete data first or choose a larger size", 422,
                details={"field": "spec.volume.size", "current_size": f"{current}Gi", "used": _gib_text(used)})
    return after


def rollback_hash(revision: int | None) -> str:
    return hashlib.sha256(_canonical({"rollback": revision}).encode()).hexdigest()


async def create_rollback(
    conn: asyncpg.Connection, app: Application, *, revision_number: int | None,
    idempotency_key: str | None, actor: str,
) -> tuple[ApplicationDeployment, bool]:
    """把一個以前的版本重新帶上線 = 一筆新的部署，走同一套流程（先起來、通過檢查才換）。

    不重問 registry（image 早就用 digest 記下來了）。機密用**現在的值**。
    `revision_number` 省略 = 目前線上版本之前、最近一次上線成功的版本。
    """
    _not_deleting(app)
    hashed = rollback_hash(revision_number)
    existing = await idempotent_replay(conn, app, idempotency_key, hashed)
    if existing is not None:
        return existing, False
    if revision_number is None:
        rec = await conn.fetchrow(
            f"SELECT {', '.join('r.' + c for c in ApplicationRevision.COLUMNS)} "
            "FROM application_deployments d JOIN application_revisions r ON r.id = d.revision_id "
            "WHERE d.application_id = $1 AND d.status = $2 AND d.revision_id IS DISTINCT FROM $3 "
            "ORDER BY d.finished_at DESC LIMIT 1",
            app.id, DeploymentStatus.SUCCEEDED.value, app.live_revision_id)
        if rec is None:
            raise ZentraError(ErrorCode.VALIDATION_ERROR,
                              "there is no earlier version that was live; pass {\"revision\": N}", 422,
                              details={"field": "revision"})
    else:
        rec = await conn.fetchrow(
            f"SELECT {ApplicationRevision.returning()} FROM application_revisions "
            "WHERE application_id = $1 AND number = $2", app.id, revision_number)
        if rec is None:
            raise ZentraError(ErrorCode.NOT_FOUND, f"revision {revision_number} not found", 404,
                              details={"field": "revision"})
    revision = ApplicationRevision.from_row(rec)
    await require_secrets(conn, app, revision.spec)
    return await _insert_deployment(conn, app, revision, idempotency_key=idempotency_key, hashed=hashed,
                                    actor=actor, requested_image=None), True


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


# ── 機密（specs/application.md §機密）──────────────────────────────────


def _check_secret_name(name: str) -> None:
    if not re.match(APPLICATION_SECRET_NAME_PATTERN, name):
        raise ZentraError(ErrorCode.VALIDATION_ERROR,
                          "secret names are letters, digits and . _ - (at most 64, starting and ending with a "
                          "letter or digit)", 422, details={"field": "name"})


def _used_by(app: Application, name: str) -> list[str]:
    return sorted(env for env, secret in (app.spec.get("secrets") or {}).items() if secret == name)


def secret_view(app: Application, row: ApplicationSecret) -> ApplicationSecretResponse:
    return ApplicationSecretResponse(name=row.name, used_by=_used_by(app, row.name),
                                     created_at=row.created_at, updated_at=row.updated_at)


async def list_secrets(conn: asyncpg.Connection, app: Application) -> list[ApplicationSecret]:
    recs = await conn.fetch(
        f"SELECT {ApplicationSecret.returning()} FROM application_secrets WHERE application_id = $1 ORDER BY name",
        app.id)
    return [ApplicationSecret.from_row(rec) for rec in recs]


async def put_secret(conn: asyncpg.Connection, app: Application, name: str, value: str) -> ApplicationSecret:
    """建立或換值。換值不影響正在跑的容器，下一次部署起生效。"""
    _not_deleting(app)
    _check_secret_name(name)
    count = await conn.fetchval("SELECT count(*) FROM application_secrets WHERE application_id = $1 AND name <> $2",
                                app.id, name)
    if count >= APPLICATION_MAX_SECRETS:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"an application can have at most {APPLICATION_MAX_SECRETS} "
                          "secrets", 422, details={"field": "name"})
    ciphertext = apps_vault.encrypt(value, what="secrets", field="value")
    rec = await conn.fetchrow(
        "INSERT INTO application_secrets (application_id, name, ciphertext) VALUES ($1, $2, $3) "
        "ON CONFLICT (application_id, name) DO UPDATE SET ciphertext = EXCLUDED.ciphertext, updated_at = now() "
        f"RETURNING {ApplicationSecret.returning()}", app.id, name, ciphertext)
    return ApplicationSecret.from_row(rec)


async def delete_secret(conn: asyncpg.Connection, app: Application, name: str) -> None:
    """還被現在的 spec 引用 → 409（不然下一次部署一定失敗）。正在跑的容器不受影響。"""
    used = _used_by(app, name)
    if used:
        raise ZentraError(ErrorCode.VERSION_CONFLICT,
                          f"secret {name!r} is used by {', '.join(used)} in the application's spec; "
                          "remove it from spec.secrets first", 409, details={"used_by": used})
    status = await conn.execute("DELETE FROM application_secrets WHERE application_id = $1 AND name = $2",
                                app.id, name)
    if status.endswith(" 0"):
        raise not_found("secret")


async def require_secrets(conn: asyncpg.Connection, app: Application, spec: dict[str, Any]) -> None:
    """spec 引用的機密都要存在，不然部署當下就 422（不必等 worker 失敗）。"""
    wanted = sorted(set((spec.get("secrets") or {}).values()))
    if not wanted:
        return
    have = {rec["name"] for rec in await conn.fetch(
        "SELECT name FROM application_secrets WHERE application_id = $1 AND name = ANY($2::text[])",
        app.id, wanted)}
    missing = [name for name in wanted if name not in have]
    if missing:
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"spec.secrets refers to secrets that do not exist: {', '.join(missing)}; "
            f"create them with PUT /v1/applications/{app.name}/secrets/{{name}}", 422,
            details={"field": "spec.secrets", "missing": missing})


# ── 排程工作的執行（specs/application.md〈排程工作〉）──────────────────


def _require_job(app: Application) -> None:
    if not is_job(app.type):
        raise ZentraError(ErrorCode.VALIDATION_ERROR,
                          f"runs are for cronjob applications; {app.name} is {app.type}", 422,
                          details={"field": "type"})


def job_name(app_name: str, run_id: uuid.UUID) -> str:
    """手動 / 重跑的 k3s Job 名稱。排程觸發的由 k3s CronJob 命名（`app-<name>-<分鐘數>`）。"""
    return f"app-{app_name}-r-{run_id.hex[-10:]}"


async def run_views(
    conn: asyncpg.Connection, app: Application, rows: list[ApplicationRun], *, with_log: bool = False,
) -> list[ApplicationRunResponse]:
    revisions = await _revision_numbers(conn, {r.revision_id for r in rows if r.revision_id})
    return [ApplicationRunResponse(
        run_id=str(row.id), application_name=app.name,
        revision=revisions[row.revision_id].number if row.revision_id in revisions else None,
        trigger=JobRunTrigger(row.trigger), status=JobRunStatus(row.status),
        rerun_of=str(row.rerun_of) if row.rerun_of else None, job_name=row.job_name, actor=row.actor,
        scheduled_at=row.scheduled_at, created_at=row.created_at, started_at=row.started_at,
        finished_at=row.finished_at, exit_code=row.exit_code, reason=row.reason, message=row.message,
        log_tail=row.log_tail if with_log else None, log_truncated=row.log_truncated,
    ) for row in rows]


async def list_runs(
    conn: asyncpg.Connection, app: Application, *, limit: int, cursor: str | None,
) -> tuple[list[ApplicationRun], str | None]:
    args: list[Any] = [app.id]
    where = "application_id = $1" + _cursor_clause(cursor, args)
    recs = await conn.fetch(
        f"SELECT {ApplicationRun.returning()} FROM application_runs WHERE {where} "
        f"ORDER BY created_at DESC, id DESC LIMIT ${len(args) + 1}", *args, limit + 1)
    recs, next_cursor = _page(list(recs), limit)
    return [ApplicationRun.from_row(rec) for rec in recs], next_cursor


async def load_run(conn: asyncpg.Connection, app: Application, run_id: str) -> ApplicationRun:
    try:
        key = uuid.UUID(run_id)
    except ValueError:
        raise not_found("run") from None
    rec = await conn.fetchrow(
        f"SELECT {ApplicationRun.returning()} FROM application_runs WHERE id = $1 AND application_id = $2",
        key, app.id)
    if rec is None:
        raise not_found("run")
    return ApplicationRun.from_row(rec)


async def create_run(
    conn: asyncpg.Connection, app: Application, *, rerun_of: ApplicationRun | None,
    idempotency_key: str | None, actor: str,
) -> tuple[ApplicationRun, bool]:
    """立刻跑一次（`rerun_of` = None）或重跑某一筆。都用**現在線上的版本**。回傳 `(執行, 是否新建)`。

    呼叫端要先 `load(..., for_update=True)`（同一個 Application 的手動觸發排隊進來，才不會同時通過「沒有在跑」的檢查）。
    """
    _require_job(app)
    _not_deleting(app)
    trigger = JobRunTrigger.RERUN if rerun_of is not None else JobRunTrigger.MANUAL
    if idempotency_key is not None:
        rec = await conn.fetchrow(
            f"SELECT {ApplicationRun.returning()} FROM application_runs "
            "WHERE application_id = $1 AND idempotency_key = $2", app.id, idempotency_key)
        if rec is not None:
            existing = ApplicationRun.from_row(rec)
            if existing.trigger != trigger.value or existing.rerun_of != (rerun_of.id if rerun_of else None):
                raise ZentraError(ErrorCode.VERSION_CONFLICT,
                                  "this Idempotency-Key was already used with a different request", 409,
                                  details={"run_id": str(existing.id)})
            return existing, False
    if rerun_of is not None and not JobRunStatus(rerun_of.status).is_terminal:
        raise ZentraError(ErrorCode.VERSION_CONFLICT, "that run has not finished yet", 409,
                          details={"run_id": str(rerun_of.id)})
    live = await _revision(conn, app.live_revision_id)
    if live is None:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "deploy an image first; there is no live version to run",
                          422, details={"field": "live_revision"})
    job = live.spec.get("job") or {}
    if job.get("concurrency", "forbid") != "allow":
        busy = await conn.fetchval(
            "SELECT id FROM application_runs WHERE application_id = $1 AND status = ANY($2::text[]) LIMIT 1",
            app.id, [JobRunStatus.PENDING.value, JobRunStatus.RUNNING.value])
        if busy is not None:
            raise ZentraError(
                ErrorCode.VERSION_CONFLICT,
                "a run is still in progress; wait for it (or set spec.job.concurrency to allow)", 409,
                details={"run_id": str(busy)})
    deployment_id = await conn.fetchval(
        "SELECT id FROM application_deployments WHERE application_id = $1 AND revision_id = $2 AND status = $3 "
        "ORDER BY finished_at DESC LIMIT 1", app.id, live.id, DeploymentStatus.SUCCEEDED.value)
    run_id = uuid7()
    rec = await conn.fetchrow(
        "INSERT INTO application_runs (id, application_id, revision_id, deployment_id, trigger, status, rerun_of, "
        "job_name, actor, idempotency_key) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) "
        f"RETURNING {ApplicationRun.returning()}",
        run_id, app.id, live.id, deployment_id, trigger.value, JobRunStatus.PENDING.value,
        rerun_of.id if rerun_of else None, job_name(app.name, run_id), actor, idempotency_key)
    return ApplicationRun.from_row(rec), True


async def set_schedule_paused(conn: asyncpg.Connection, app: Application, paused: bool) -> Application:
    """暫停 / 恢復排程（手動執行不受影響）。k3s 那邊由 worker 跟上（`zentra.app.sync_schedule`）。"""
    _require_job(app)
    _not_deleting(app)
    rec = await conn.fetchrow(
        "UPDATE applications SET schedule_paused_at = CASE WHEN $2 THEN COALESCE(schedule_paused_at, now()) "
        f"ELSE NULL END, updated_at = now() WHERE id = $1 RETURNING {Application.returning()}", app.id, paused)
    return Application.from_row(rec)
