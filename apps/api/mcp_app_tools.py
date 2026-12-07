"""`/mcp` 上管理 Application 的工具（specs/mcp.md〈管理 Application〉）。

MCP key 開了 `manage_applications` 才有這些工具。流程全部走 `services/application_ops.py`，
和 REST 同一份規則；稽核欄位記成 `mcp:<key 名稱>`。

刻意做不到的事：
- **刪除**：只能 `app_request_delete` 建一筆申請，人在 Console 同意才刪（`services/app_delete_requests.py`）。
- **機密的值**：讀不到、也寫不了，只能在 spec 裡引用機密名稱；值由人在 Console 填。
- 管理 MCP key、registry 憑證、專案：沒有工具。

key 限定了專案（`application_projects`）時，每個工具先確認 Application 在那些專案裡；
不在的一律當作不存在（NOT_FOUND），不透露別的專案有什麼。
"""

from __future__ import annotations

import functools
from typing import Annotated, Any, Awaitable, Callable, Literal, TypeVar

from fastmcp.exceptions import ToolError
from fastmcp.tools import Tool
from mcp.types import ToolAnnotations
from pydantic import Field, ValidationError

from apps.api.enums import AuditOutcome
from apps.api.errors import ZentraError
from apps.api.rows import McpKey
from apps.api.schemas import CreateApplicationRequest, CreateDeploymentRequest, UpdateApplicationRequest
from apps.api.services import app_delete_requests, audit
from apps.api.services import application_ops as ops

T = TypeVar("T")

AppRef = Annotated[str, Field(description="Application name (or id)", min_length=1, max_length=64)]

_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)


async def _guard(call: Awaitable[T]) -> T:
    """平台錯誤 → MCP 的 isError（`<code>: <message>`），和 Agent 工具的錯誤長得一樣。"""
    try:
        return await call
    except ZentraError as exc:
        detail = f" {exc.details}" if exc.details else ""
        raise ToolError(f"{exc.code}: {exc.message}{detail}") from None
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5])
        raise ToolError(f"VALIDATION_ERROR: {problems}") from None


def _audited(fn: Callable[..., Awaitable[Any]], key: McpKey, actor: str) -> Callable[..., Awaitable[Any]]:
    """修改類工具：每次呼叫寫一筆操作紀錄（specs/api.md〈操作紀錄〉），成功、失敗都記。

    `functools.wraps` 保留參數簽名，FastMCP 照原本的參數產生 schema。
    """

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        app = kwargs.get("app") or kwargs.get("name")
        common = {"source": "mcp", "actor": actor, "mcp_key_id": key.id, "action": fn.__name__,
                  "application_name": app if isinstance(app, str) else None}
        try:
            result = await fn(*args, **kwargs)
        except ToolError as exc:
            code = str(exc).split(":", 1)[0]
            await audit.record(**common, outcome=AuditOutcome.FAILED,
                               error_code=code if code.isupper() else "TOOL_ERROR")
            raise
        await audit.record(**common, outcome=AuditOutcome.OK)
        return result

    return wrapper


def _scoped(fn: Callable[..., Awaitable[Any]], projects: list[str]) -> Callable[..., Awaitable[Any]]:
    """帶 `app` 參數的工具：Application 不在這把 key 的專案裡就當作不存在。"""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        ref = kwargs.get("app")
        if isinstance(ref, str):
            app = await _guard(ops.get_application(ref))
            if app.project not in projects:
                raise ToolError("NOT_FOUND: application not found")
        return await fn(*args, **kwargs)

    return wrapper


def _dump(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _summary(app: Any) -> dict[str, Any]:
    latest = app.latest_deployment
    return {
        "name": app.name, "type": app.type.value, "description": app.description,
        "live_revision": app.live_revision.revision if app.live_revision else None,
        "latest_deployment": {"deployment_id": latest.deployment_id, "status": latest.status.value,
                              "revision": latest.revision} if latest else None,
        "endpoint": app.endpoint,
        "schedule": _dump(app.schedule) if app.schedule else None,
        "deleting": app.deleting,
        "delete_request_pending": app.delete_request is not None,
    }


def build_tools(key: McpKey, *, console_url: str) -> list[Tool]:
    """這把 key 的管理工具。每個 `/mcp` 請求建一次（同 Agent 工具，沒有跨請求狀態）。"""
    actor = f"mcp:{key.name}"[:32]
    allowed = key.application_projects

    async def app_list(limit: Annotated[int, Field(ge=1, le=100)] = 50) -> dict[str, Any]:
        items, more = await _guard(ops.list_applications(limit=limit, cursor=None, projects=allowed))
        return {"applications": [_summary(app) for app in items], "more": more is not None}

    async def app_get(app: AppRef) -> dict[str, Any]:
        return _dump(await _guard(ops.get_application(app)))

    async def app_status(app: AppRef) -> dict[str, Any]:
        return _dump(await _guard(ops.status(app)))

    async def app_metrics(app: AppRef) -> dict[str, Any]:
        return _dump(await _guard(ops.metrics(app)))

    async def app_logs(
        app: AppRef,
        tail: Annotated[int, Field(ge=1, le=2000, description="lines per pod")] = 100,
        previous: Annotated[bool, Field(description="the previous (crashed) container, to see why it died")] = False,
        since_seconds: Annotated[int | None, Field(ge=1, le=7 * 24 * 3600)] = None,
        pod: Annotated[str | None, Field(max_length=253, description="one pod; default all")] = None,
    ) -> dict[str, Any]:
        return _dump(await _guard(ops.logs(app, tail=tail, since_seconds=since_seconds, previous=previous, pod=pod)))

    async def app_deployments(app: AppRef, limit: Annotated[int, Field(ge=1, le=100)] = 10) -> dict[str, Any]:
        items, _ = await _guard(ops.list_deployments(app, limit=limit, cursor=None))
        return {"deployments": [_dump(item) for item in items]}

    async def app_deployment(deployment_id: Annotated[str, Field(min_length=1, max_length=64)]) -> dict[str, Any]:
        deployment = await _guard(ops.get_deployment(deployment_id))
        if allowed is not None and (await _guard(ops.get_application(deployment.application_id))).project not in allowed:
            raise ToolError("NOT_FOUND: deployment not found")
        return _dump(deployment)

    async def app_revisions(app: AppRef, limit: Annotated[int, Field(ge=1, le=100)] = 20) -> dict[str, Any]:
        items, _ = await _guard(ops.list_revisions(app, limit=limit, cursor=None))
        return {"revisions": [_dump(item) for item in items]}

    async def app_create(
        name: Annotated[str, Field(description="lowercase letters, digits and -, at most 30; becomes part of the URL")],
        type: Literal["api", "mcp", "agent", "cronjob", "worker"],
        description: str | None = None,
        spec: Annotated[dict[str, Any] | None, Field(description="see app_get of an existing app; omit for defaults")] = None,
        project: Annotated[str | None, Field(
            description="project to create it in (cannot change later); omit = default, or the only project "
                        "this key may use")] = None,
    ) -> dict[str, Any]:
        if project is None:
            if allowed is None or "default" in allowed:
                project = "default"
            elif len(allowed) == 1:
                project = allowed[0]
            else:
                raise ToolError(f"VALIDATION_ERROR: choose a project: {', '.join(allowed)}")
        if allowed is not None and project not in allowed:
            raise ToolError(f"PERMISSION_DENIED: this key may only create applications in: {', '.join(allowed)}")
        body = {"name": name, "type": type, "description": description, "project": project}
        if spec is not None:
            body["spec"] = spec
        request = await _guard(_validated(CreateApplicationRequest, body))
        return _dump(await _guard(ops.create_application(request)))

    async def app_update(
        app: AppRef,
        description: str | None = None,
        spec: Annotated[dict[str, Any] | None, Field(
            description="replaces the WHOLE spec used by the next deploy (read app_get first and send it back "
                        "changed); does not redeploy by itself")] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if description is not None:
            body["description"] = description
        if spec is not None:
            body["spec"] = spec
        request = await _guard(_validated(UpdateApplicationRequest, body))
        return _dump(await _guard(ops.update_application(app, request)))

    async def app_deploy(
        app: AppRef,
        image_ref: Annotated[str, Field(description="image with a tag or digest, e.g. ghcr.io/me/app:v2")],
        spec: Annotated[dict[str, Any] | None, Field(
            description="optional full spec for this deploy only; becomes the app's spec if it succeeds")] = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"image_ref": image_ref}
        if spec is not None:
            body["spec"] = spec
        request = await _guard(_validated(CreateDeploymentRequest, body))
        return _dump(await _guard(ops.deploy(app, request, idempotency_key=None, actor=actor)))

    async def app_rollback(
        app: AppRef,
        revision: Annotated[int | None, Field(ge=1, description="omit = the previous version that was live")] = None,
    ) -> dict[str, Any]:
        return _dump(await _guard(ops.rollback(app, revision, idempotency_key=None, actor=actor)))

    async def app_runs(app: AppRef, limit: Annotated[int, Field(ge=1, le=100)] = 20) -> dict[str, Any]:
        items, _ = await _guard(ops.list_runs(app, limit=limit, cursor=None))
        return {"runs": [_dump(item) for item in items]}

    async def app_run(app: AppRef, run_id: Annotated[str, Field(min_length=1, max_length=64)]) -> dict[str, Any]:
        return _dump(await _guard(ops.get_run(app, run_id)))

    async def app_run_start(app: AppRef) -> dict[str, Any]:
        return _dump(await _guard(ops.start_run(app, rerun_of=None, idempotency_key=None, actor=actor)))

    async def app_run_rerun(app: AppRef, run_id: Annotated[str, Field(min_length=1, max_length=64)]) -> dict[str, Any]:
        return _dump(await _guard(ops.start_run(app, rerun_of=run_id, idempotency_key=None, actor=actor)))

    async def app_pause_schedule(app: AppRef) -> dict[str, Any]:
        return _summary(await _guard(ops.set_paused(app, True)))

    async def app_resume_schedule(app: AppRef) -> dict[str, Any]:
        return _summary(await _guard(ops.set_paused(app, False)))

    async def app_secrets(app: AppRef) -> dict[str, Any]:
        items = await _guard(ops.list_secrets(app))
        return {"secrets": [_dump(item) for item in items],
                "note": "values are never shown and cannot be set here; a person sets them in the Console. "
                        "Reference one in spec.secrets as {\"ENV_NAME\": \"secret-name\"}."}

    async def app_request_delete(
        app: AppRef,
        reason: Annotated[str, Field(min_length=1, max_length=1000, description="why it should be deleted")],
    ) -> dict[str, Any]:
        view, created = await _guard(app_delete_requests.request_delete(
            app, reason=reason, requested_by=actor, mcp_key_id=key.id))
        return {
            **_dump(view),
            "created": created,
            "message": ("Nothing has been deleted. A person must approve this request in the Console "
                        f"({console_url}/console/applications) before "
                        f"{view.expires_at.isoformat()}; until then the application keeps running."),
        }

    specs: list[tuple[Any, str, ToolAnnotations]] = [
        (app_list, "List applications with their type, live version, latest deployment and URL.", _READ),
        (app_get, "One application: its spec (used by the next deploy), live version, latest deployment, "
                  "URL, schedule and any pending delete request.", _READ),
        (app_status, "What is running on k3s now: replicas, each pod's version, readiness, restarts and why it "
                     "last stopped, plus recent warnings.", _READ),
        (app_metrics, "How much CPU and memory each pod uses now against its limit, and the last hour of "
                      "requests through the ingress: request count, 5xx ratio and p95 latency. traffic is null "
                      "when monitoring is not connected (traffic_unavailable says why).", _READ),
        (app_logs, "Last log lines of each pod. previous=true shows the container that crashed.", _READ),
        (app_deployments, "Recent deployments, newest first, with status and failure details.", _READ),
        (app_deployment, "One deployment. Poll this after app_deploy / app_rollback until status is SUCCEEDED "
                         "or FAILED (error.details has pod states and logs).", _READ),
        (app_revisions, "Versions (image digest + spec), newest first. Use the number with app_rollback.", _READ),
        (app_create, "Create an application (it does not deploy). Types: api / mcp / agent listen on a port and "
                     "get a URL; cronjob runs to completion on spec.job.schedule or on demand; worker runs all "
                     "the time without a port. spec.volume {\"size\": \"5Gi\"} gives it a disk at /data that "
                     "survives deploys and restarts (single copy only; it cannot be removed later).", _WRITE),
        (app_update, "Change the description or the spec used by the NEXT deploy. Does not redeploy.", _WRITE),
        (app_deploy, "Deploy an image. Returns at once with a deployment_id (status PENDING); poll "
                     "app_deployment. A new version only takes over once it is healthy; if it fails the live "
                     "version stays.", _WRITE),
        (app_rollback, "Deploy an earlier version again (default: the previous one that was live). Same safety "
                       "as a deploy; poll app_deployment.", _WRITE),
        (app_runs, "Run history of a cronjob application, newest first.", _READ),
        (app_run, "One cronjob run, including the last 64 KB of its log once it has finished.", _READ),
        (app_run_start, "Run a cronjob application once now with its live version.", _WRITE),
        (app_run_rerun, "Run a finished cronjob run again with the CURRENT live version.", _WRITE),
        (app_pause_schedule, "Stop a cronjob application's schedule from firing (manual runs still work).", _WRITE),
        (app_resume_schedule, "Resume a paused schedule. Missed runs are not made up.", _WRITE),
        (app_secrets, "Secret names of an application and which env vars use them. Never the values.", _READ),
        (app_request_delete, "Ask a person to delete an application. This does NOT delete anything: a person "
                             "approves or rejects it in the Console; it expires after 24 hours.", _WRITE),
    ]
    def wrap(fn: Callable[..., Awaitable[Any]], annotations: ToolAnnotations) -> Callable[..., Awaitable[Any]]:
        if allowed is not None:
            fn = _scoped(fn, allowed)
        return fn if annotations is _READ else _audited(fn, key, actor)

    return [Tool.from_function(wrap(fn, annotations), name=fn.__name__, description=text, annotations=annotations)
            for fn, text, annotations in specs]


async def _validated(model: type[T], body: dict[str, Any]) -> T:
    return model.model_validate(body)  # type: ignore[attr-defined]
