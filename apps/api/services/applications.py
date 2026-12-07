"""Application：使用者自己開 port 的服務（specs/application.md）。

api 這側只寫期望狀態（spec、revision、PENDING 的部署），然後發任務給 worker。
k3s 只有 worker 碰（`apps/sandbox/drivers/k3s_apps.py`）；api 沒有 kubeconfig。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import uuid
from typing import Any

import asyncpg

from apps.api.config import get_settings
from apps.api.enums import DeploymentStatus, ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import Application, ApplicationDeployment, ApplicationRevision, ApplicationSecret
from apps.api.schemas import (
    APPLICATION_MAX_SECRETS,
    APPLICATION_SECRET_NAME_PATTERN,
    ApplicationResponse,
    ApplicationRevisionResponse,
    ApplicationSecretResponse,
    ApplicationSpec,
    CreateApplicationRequest,
    DeploymentResponse,
    UpdateApplicationRequest,
    parse_image_ref,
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
    return spec_dict(spec)


def spec_dict(spec: ApplicationSpec) -> dict[str, Any]:
    """要存、要算雜湊的 spec。`mcp_path` 沒設就不放這個鍵：加這個欄位之前存的 spec 雜湊不變，
    同 image 重新部署不會多出一個版本，舊的 Idempotency-Key 也照樣對得上。"""
    stored = spec.model_dump(mode="json")
    if stored.get("mcp_path") is None:
        stored.pop("mcp_path", None)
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
        revision = revisions[row.revision_id]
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
    effective = check_spec(spec) if spec is not None else app.spec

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
    rec = await conn.fetchrow(
        "INSERT INTO application_deployments "
        "(id, application_id, revision_id, status, idempotency_key, request_hash, actor, requested_image) "
        f"VALUES ($1, $2, $3, $4, $5, $6, $7, $8) RETURNING {ApplicationDeployment.returning()}",
        uuid7(), app.id, revision.id, DeploymentStatus.PENDING.value, idempotency_key, hashed, actor,
        requested_image)
    return ApplicationDeployment.from_row(rec)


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
