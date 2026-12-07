"""Project：Application 的分組與資源上限（specs/application.md〈Project〉）。

- 每個專案在 k3s 有自己的 namespace（`zentra-apps-<名稱>`）；`default` 沿用平台設定的 `APPS_NAMESPACE`。
  namespace 由 worker 建（`zentra.project.sync`），這裡只登記。
- 上限：CPU、記憶體（全部 Pod 的上限加總）、Application 數與硬碟大小加總。k3s 的 ResourceQuota 會擋，
  但它擋的時候部署已經開始了（Pod 建不出來），所以**部署前先在這裡算**，超過就當場拒絕並說明差多少。
- 用量怎麼算（和 k3s 算法一致）：每個 Pod 的上限 = max(app 容器, netguard init 容器)；
  服務 / 背景工作 = 線上版本的 replicas 個 Pod；排程工作 = 1 個 Pod（同時只跑一個，預留給它）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg

from apps.api.config import get_settings
from apps.api.enums import ApplicationType, ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import Application, Project
from apps.api.schemas import (
    CreateProjectRequest,
    ProjectQuota,
    ProjectResponse,
    ProjectUsage,
    UpdateProjectRequest,
    cpu_millis,
    memory_mib,
    volume_gib,
)

DEFAULT_PROJECT = "default"
NAMESPACE_PREFIX = "zentra-apps-"
#: netguard init 容器的上限（apps/sandbox/drivers/k3s_apps.py）。k3s 算 Pod 上限時取 init 與 app 容器的較大者。
_INIT_CPU_MILLIS = 100
_INIT_MEMORY_MIB = 16


@dataclass(frozen=True)
class Footprint:
    cpu: int = 0
    memory: int = 0

    def __add__(self, other: "Footprint") -> "Footprint":
        return Footprint(self.cpu + other.cpu, self.memory + other.memory)


def namespace_of(project: Project) -> str:
    return project.namespace or get_settings().apps_namespace


def format_cpu(millis: int) -> str:
    return str(millis // 1000) if millis % 1000 == 0 else f"{millis}m"


def format_memory(mib: int) -> str:
    if mib == 0:
        return "0"
    return f"{mib // 1024}Gi" if mib % 1024 == 0 else f"{mib}Mi"


def pod_footprint(spec: dict[str, Any]) -> Footprint:
    resources = spec.get("resources") or {}
    return Footprint(max(cpu_millis(resources.get("cpu", "500m")), _INIT_CPU_MILLIS),
                     max(memory_mib(resources.get("memory", "512Mi")), _INIT_MEMORY_MIB))


def app_footprint(app_type: str, spec: dict[str, Any]) -> Footprint:
    """這個 Application 用這份 spec 跑起來時算進上限的量。"""
    pod = pod_footprint(spec)
    count = 1 if ApplicationType(app_type).is_job else int(spec.get("replicas") or 1)
    return Footprint(pod.cpu * count, pod.memory * count)


def rollout_peak(app_type: str, old: dict[str, Any] | None, new: dict[str, Any], *,
                 has_volume: bool = False) -> Footprint:
    """換版時最多同時用多少。先起新再停舊：舊的全部 + 一個新 Pod（maxSurge 1），或新的全部，取大的。
    有硬碟的一律先停舊再起新，只算新版。"""
    new_total = app_footprint(app_type, new)
    kind = ApplicationType(app_type)
    stop_first = has_volume or (kind.is_worker and new.get("rollout") == "stop_first")
    if old is None or kind.is_job or stop_first:
        return new_total
    old_total = app_footprint(app_type, old)
    surge = pod_footprint(new)
    return Footprint(max(old_total.cpu + surge.cpu, new_total.cpu),
                     max(old_total.memory + surge.memory, new_total.memory))


def _quota_view(project: Project) -> ProjectQuota:
    return ProjectQuota(
        cpu=format_cpu(project.cpu_millis) if project.cpu_millis else None,
        memory=format_memory(project.memory_mib) if project.memory_mib else None,
        applications=project.max_applications,
        storage=f"{project.storage_gib}Gi" if project.storage_gib else None)


async def _live_specs(conn: asyncpg.Connection, project_id: uuid.UUID,
                      exclude: uuid.UUID | None = None) -> list[tuple[str, dict[str, Any]]]:
    recs = await conn.fetch(
        "SELECT a.type, r.spec FROM applications a JOIN application_revisions r ON r.id = a.live_revision_id "
        "WHERE a.project_id = $1 AND a.id IS DISTINCT FROM $2", project_id, exclude)
    return [(rec["type"], rec["spec"]) for rec in recs]


async def usage(conn: asyncpg.Connection, project: Project, *, exclude: uuid.UUID | None = None) -> Footprint:
    total = Footprint()
    for app_type, spec in await _live_specs(conn, project.id, exclude):
        total = total + app_footprint(app_type, spec)
    return total


async def storage_usage(conn: asyncpg.Connection, project: Project, *, exclude: uuid.UUID | None = None) -> int:
    """硬碟大小加總（GiB，含刪除中的：硬碟要等 k3s 收掉才真的不見）。"""
    return await conn.fetchval(
        "SELECT COALESCE(SUM(volume_gib), 0) FROM applications WHERE project_id = $1 AND id IS DISTINCT FROM $2",
        project.id, exclude)


async def application_count(conn: asyncpg.Connection, project: Project) -> int:
    return await conn.fetchval("SELECT count(*) FROM applications WHERE project_id = $1", project.id)


async def view(conn: asyncpg.Connection, project: Project) -> ProjectResponse:
    used = await usage(conn, project)
    return ProjectResponse(
        project_id=str(project.id), name=project.name, description=project.description,
        namespace=namespace_of(project), quota=_quota_view(project),
        usage=ProjectUsage(cpu=format_cpu(used.cpu), memory=format_memory(used.memory),
                           applications=await application_count(conn, project),
                           storage=f"{await storage_usage(conn, project)}Gi"),
        created_at=project.created_at, updated_at=project.updated_at)


async def load(conn: asyncpg.Connection, ref: str, *, for_update: bool = False) -> Project:
    """`ref` 是名稱或 UUID。"""
    lock = " FOR UPDATE" if for_update else ""
    try:
        key: Any = uuid.UUID(ref)
        column = "id"
    except ValueError:
        key, column = ref, "name"
    rec = await conn.fetchrow(f"SELECT {Project.returning()} FROM projects WHERE {column} = $1{lock}", key)
    if rec is None:
        raise not_found("project")
    return Project.from_row(rec)


async def load_by_id(conn: asyncpg.Connection, project_id: uuid.UUID, *, for_update: bool = False) -> Project:
    lock = " FOR UPDATE" if for_update else ""
    rec = await conn.fetchrow(f"SELECT {Project.returning()} FROM projects WHERE id = $1{lock}", project_id)
    return Project.from_row(rec)


async def names_by_id(conn: asyncpg.Connection, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    recs = await conn.fetch("SELECT id, name FROM projects WHERE id = ANY($1::uuid[])", list(ids))
    return {rec["id"]: rec["name"] for rec in recs}


async def list_projects(conn: asyncpg.Connection) -> list[Project]:
    recs = await conn.fetch(f"SELECT {Project.returning()} FROM projects ORDER BY name = 'default' DESC, name")
    return [Project.from_row(rec) for rec in recs]


def _quota_columns(quota: ProjectQuota) -> tuple[int | None, int | None, int | None, int | None]:
    return (cpu_millis(quota.cpu) if quota.cpu else None, memory_mib(quota.memory) if quota.memory else None,
            quota.applications, volume_gib(quota.storage) if quota.storage else None)


async def create(conn: asyncpg.Connection, body: CreateProjectRequest) -> Project:
    if body.name == DEFAULT_PROJECT:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "the default project already exists", 422,
                          details={"field": "name"})
    cpu, memory, apps, storage = _quota_columns(body.quota)
    now = datetime.now(UTC)
    try:
        rec = await conn.fetchrow(
            "INSERT INTO projects (id, name, description, namespace, cpu_millis, memory_mib, max_applications, "
            "storage_gib, created_at, updated_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9) "
            f"RETURNING {Project.returning()}",
            uuid7(), body.name, body.description, NAMESPACE_PREFIX + body.name, cpu, memory, apps, storage, now)
    except asyncpg.UniqueViolationError:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"a project named {body.name!r} already exists", 422,
                          details={"field": "name"}) from None
    return Project.from_row(rec)


async def update(conn: asyncpg.Connection, project: Project, body: UpdateProjectRequest) -> Project:
    description = body.description if "description" in body.model_fields_set else project.description
    cpu, memory, apps, storage = (
        _quota_columns(body.quota) if body.quota is not None
        else (project.cpu_millis, project.memory_mib, project.max_applications, project.storage_gib))
    rec = await conn.fetchrow(
        "UPDATE projects SET description = $2, cpu_millis = $3, memory_mib = $4, max_applications = $5, "
        f"storage_gib = $6, updated_at = now() WHERE id = $1 RETURNING {Project.returning()}",
        project.id, description, cpu, memory, apps, storage)
    return Project.from_row(rec)


async def delete(conn: asyncpg.Connection, project: Project) -> None:
    if project.name == DEFAULT_PROJECT:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "the default project cannot be deleted", 422)
    count = await application_count(conn, project)
    if count:
        raise ZentraError(ErrorCode.VERSION_CONFLICT,
                          f"project {project.name} still has {count} application(s); delete them first "
                          "(applications cannot move to another project)", 409,
                          details={"applications": count})
    await conn.execute("DELETE FROM projects WHERE id = $1", project.id)


# ── 上限檢查（呼叫端在同一個交易裡）──────────────────────────────────────


def _over(what: str, project: Project, used: int, needed: int, limit: int, fmt) -> ZentraError:
    return ZentraError(
        ErrorCode.VALIDATION_ERROR,
        f"project {project.name} allows {fmt(limit)} {what} in total; {fmt(used)} is in use by other "
        f"applications and this needs {fmt(needed)} at its peak (over by {fmt(used + needed - limit)}). "
        f"Lower spec.resources / spec.replicas, or raise the project's quota", 422,
        details={"field": "quota", "reason": "PROJECT_QUOTA", "resource": what, "limit": fmt(limit),
                 "in_use": fmt(used), "needed": fmt(needed)})


async def check_application_slot(conn: asyncpg.Connection, project: Project) -> None:
    """建立 Application 前：數量上限。鎖住專案列，同時建立的不會一起擠過去。"""
    await conn.execute("SELECT 1 FROM projects WHERE id = $1 FOR UPDATE", project.id)
    if project.max_applications is None:
        return
    count = await application_count(conn, project)
    if count >= project.max_applications:
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"project {project.name} allows {project.max_applications} applications and has {count}; "
            "delete one or raise the project's quota", 422,
            details={"field": "project", "reason": "PROJECT_QUOTA", "resource": "applications",
                     "limit": project.max_applications, "in_use": count})


async def check_deploy(conn: asyncpg.Connection, app: Application, new_spec: dict[str, Any], *,
                       volume_gib: int | None = None) -> None:
    """部署 / 回滾前：這個版本上線過程中最多用多少，加上同專案其他 Application，會不會超過上限。
    `volume_gib` = 部署後的硬碟大小（加大才檢查硬碟上限；縮小、不變不擋）。

    鎖住專案列：同一個專案的部署請求一個一個算，不會兩個各自剛好沒超、加起來超過。
    """
    project = await load_by_id(conn, app.project_id, for_update=True)
    if (project.storage_gib is not None and volume_gib is not None
            and volume_gib > (app.volume_gib or 0)):
        others = await storage_usage(conn, project, exclude=app.id)
        if others + volume_gib > project.storage_gib:
            raise ZentraError(
                ErrorCode.VALIDATION_ERROR,
                f"project {project.name} allows {project.storage_gib}Gi of volumes in total; {others}Gi is used by "
                f"other applications and this needs {volume_gib}Gi (over by {others + volume_gib - project.storage_gib}Gi). "
                "Choose a smaller spec.volume.size, or raise the project's storage quota", 422,
                details={"field": "quota", "reason": "PROJECT_QUOTA", "resource": "storage",
                         "limit": f"{project.storage_gib}Gi", "in_use": f"{others}Gi", "needed": f"{volume_gib}Gi"})
    if project.cpu_millis is None and project.memory_mib is None:
        return
    old = await conn.fetchval("SELECT spec FROM application_revisions WHERE id = $1", app.live_revision_id) \
        if app.live_revision_id else None
    peak = rollout_peak(app.type, old, new_spec, has_volume=volume_gib is not None)
    others = await usage(conn, project, exclude=app.id)
    if project.cpu_millis is not None and others.cpu + peak.cpu > project.cpu_millis:
        raise _over("cpu", project, others.cpu, peak.cpu, project.cpu_millis, format_cpu)
    if project.memory_mib is not None and others.memory + peak.memory > project.memory_mib:
        raise _over("memory", project, others.memory, peak.memory, project.memory_mib, format_memory)
