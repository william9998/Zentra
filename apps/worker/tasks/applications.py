"""Application 的部署與刪除（specs/application.md）。api 登記期望狀態，這裡把它變成 k3s 上的實際狀態。

## 一次部署

    PENDING ──（輪到它）──▶ IN_PROGRESS ──▶ SUCCEEDED：live_revision 換成這個版本
                                        └─▶ FAILED：退回原本的版本（第一次部署就整組收掉）

- 同一個 Application 同時只有一筆 IN_PROGRESS，那筆本身就是鎖（不用 Redis 鎖）。輪不到的任務 5 秒後重試。
- 輪到時如果已經有更新的 PENDING，這筆直接 SUPERSEDED：CI 連推三次只部署最後一次。
- DB 交易裡不碰 k3s（specs/db.md）：先在交易裡把狀態改成 IN_PROGRESS，交易結束才動 k3s。
- 機密（spec.secrets）：DB 讀密文 → 交易外解開 → 建這次部署專屬的 k3s Secret → 才套用 Deployment。
  結束後只留線上那次部署的 Secret（driver 的 `prune_env_secrets`）。
- `type = mcp`：健康檢查之外還要通過 MCP 檢查（`initialize` / `tools/list`）新版才接流量，結果存進 `mcp_check`。
- 專案（specs/application.md〈Project〉）：Application 在它專案的 namespace 裡（`default` = `APPS_NAMESPACE`）。
  部署、執行前先確保專案的 namespace 與上限在 k3s 上（冪等）；`project_sync` / `project_delete` 處理專案本身。
- 同一筆部署可能被派好幾次（api 一次、每分鐘撿漏又一次）。Redis 的認領鍵 `app_deploy:{id}` 保證只有一個任務在處理它；
  其他的直接結束。worker 中途掛掉時認領鍵留著，等「上線上限 + 5 分鐘」後撿漏把它收成 FAILED。
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from redis import Redis

from apps.api.config import get_settings
from apps.api.enums import DeploymentStatus, ErrorCode
from apps.api.rows import Application, ApplicationDeployment, ApplicationRevision, ApplicationSecret
from apps.worker import db
from apps.worker.celery_app import celery_app

log = logging.getLogger(__name__)
settings = get_settings()

#: 輪不到時多久後再試。
RETRY_SECONDS = 5
#: IN_PROGRESS 超過「上線上限 + 這段時間」還沒結束 = 執行它的 worker 掛了，收成 FAILED 讓後面的能跑。
STUCK_GRACE_SECONDS = 300

_driver = None


def deploy_claim_key(deployment_id: uuid.UUID) -> str:
    """「有一個任務正在處理這筆部署」。值是任務 id，TTL = 上線上限 + 5 分鐘（和撿漏判定卡住的時間一致）。"""
    return f"app_deploy:{deployment_id}"


class NotConfigured(Exception):
    pass


def _k3s():
    """每個行程建一次。kubeconfig 沒給（Docker 模式的空檔）就拋 NotConfigured。"""
    global _driver
    if _driver is None:
        from apps.sandbox.drivers.k3s_apps import K3sAppsDriver

        try:
            _driver = K3sAppsDriver(
                kubeconfig=settings.k3s_kubeconfig,
                namespace=settings.apps_namespace,
                domain=settings.apps_domain,
                ingress_class=settings.apps_ingress_class,
                isolation_probe=settings.k3s_isolation_probe,
                netguard_image=settings.k3s_netguard_image,
                deny_cidrs=[c.strip() for c in settings.apps_egress_deny_cidrs.split(",") if c.strip()],
            )
        except Exception as exc:  # kubeconfig 是空檔或讀不到
            raise NotConfigured(
                "applications need k3s: run deploy/k3s/up.sh and set "
                "ZENTRA_KUBECONFIG_FILE=deploy/k3s/kubeconfig.worker (see deploy/k3s/README.md)"
            ) from exc
    return _driver


def _project(conn, project_id: uuid.UUID) -> dict | None:
    """Application 所在的專案；`default`（沒有自己的 namespace）回 None。"""
    rec = conn.execute("SELECT name, namespace, cpu_millis, memory_mib FROM projects WHERE id = %(id)s",
                       {"id": project_id}).fetchone()
    return dict(rec) if rec and rec["namespace"] else None


def _project_by_app_name(app_name: str) -> dict | None:
    with db.connection() as conn:
        rec = conn.execute("SELECT project_id FROM applications WHERE name = %(n)s", {"n": app_name}).fetchone()
        return _project(conn, rec["project_id"]) if rec else None


def _scoped(project: dict | None, *, ensure: bool = False):
    """這個專案的 driver。`ensure`：先確保 namespace、權限、網路規則、上限都在（建不起來拋 RolloutFailed）。"""
    from kubernetes.client.rest import ApiException

    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    driver = _k3s()
    if project is None:
        return driver
    driver = driver.scoped(project["namespace"])
    if ensure:
        try:
            driver.ensure_namespace(project["name"], cpu_millis=project["cpu_millis"],
                                    memory_mib=project["memory_mib"])
        except ApiException as exc:
            raise RolloutFailed(f"could not prepare the project's namespace {project['namespace']}: "
                                f"{exc.status} {exc.reason}", stage="CONFIG") from exc
    return driver


def _all_namespaces() -> list[str]:
    """所有放 Application 的 namespace：default 專案的 + 每個專案的。"""
    with db.connection() as conn:
        recs = conn.execute("SELECT namespace FROM projects WHERE namespace IS NOT NULL ORDER BY name").fetchall()
    return [settings.apps_namespace, *(rec["namespace"] for rec in recs)]


def _error(message: str, stage: str, details: dict | None = None) -> dict:
    return {"code": ErrorCode.DEPLOYMENT_FAILED.value, "message": message[:4000], "run_id": None,
            "retryable": False, "details": {"stage": stage, **(details or {})}}


def _load(conn, deployment_id: uuid.UUID):
    rec = conn.execute(
        f"SELECT {ApplicationDeployment.returning()} FROM application_deployments WHERE id = %(id)s",
        {"id": deployment_id}).fetchone()
    if rec is None:
        return None, None
    row = ApplicationDeployment.from_row(rec)
    app = conn.execute(
        f"SELECT {Application.returning()} FROM applications WHERE id = %(id)s FOR UPDATE",
        {"id": row.application_id}).fetchone()
    return row, Application.from_row(app)


def _revision(conn, revision_id: uuid.UUID) -> ApplicationRevision:
    rec = conn.execute(
        f"SELECT {ApplicationRevision.returning()} FROM application_revisions WHERE id = %(id)s",
        {"id": revision_id}).fetchone()
    return ApplicationRevision.from_row(rec)


def _target(app_name: str, app_type: str, deployment_id: uuid.UUID, revision: ApplicationRevision,
            pull_secret: str | None, volume_gib: int | None = None):
    from apps.sandbox.drivers.k3s_apps import AppTarget

    return AppTarget(name=app_name, deployment_id=str(deployment_id), revision=revision.number,
                     image_ref=revision.image_ref, spec=revision.spec, pull_secret=pull_secret, app_type=app_type,
                     volume_gib=volume_gib)


def _pull_secret(driver, image_ref: str) -> str | None:
    """這個 image 的 registry 有存憑證 → 建 / 更新 k3s 的 pull secret，回傳名稱；沒有 → None（當公開 image 拉）。

    DB 讀完才動 k3s（交易裡不做外部 I/O）。解不開憑證拋 RolloutFailed(CONFIG)。
    """
    from apps.api.rows import RegistryCredential
    from apps.api.services import apps_vault, oci
    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    host = oci.parse(image_ref).host
    with db.connection() as conn:
        rec = conn.execute(f"SELECT {RegistryCredential.returning()} FROM registry_credentials WHERE host = %(h)s",
                           {"h": host}).fetchone()
    if rec is None:
        return None
    row = RegistryCredential.from_row(rec)
    try:
        password = apps_vault.decrypt(row.ciphertext)
    except (apps_vault.KeyMissing, apps_vault.InvalidToken):
        raise RolloutFailed(
            f"credentials for {host} cannot be decrypted on the worker: set ZENTRA_APPS_SECRET_KEY on the "
            "worker (the same value as on app), or save the credentials again", stage="CONFIG") from None
    return driver.ensure_pull_secret(host, oci.docker_config_json(host, row.username, password))


def _secret_ciphertexts(conn, application_id: uuid.UUID, revision: ApplicationRevision) -> dict[str, str]:
    """這個版本引用的機密：{機密名: 密文}。缺的就不在裡面（交給 `_secret_values` 報錯）。"""
    names = sorted(set((revision.spec.get("secrets") or {}).values()))
    if not names:
        return {}
    recs = conn.execute(
        f"SELECT {ApplicationSecret.returning()} FROM application_secrets "
        "WHERE application_id = %(app)s AND name = ANY(%(names)s)",
        {"app": application_id, "names": names}).fetchall()
    return {rec["name"]: rec["ciphertext"] for rec in recs}


def _secret_values(revision: ApplicationRevision, ciphertexts: dict[str, str]) -> dict[str, str]:
    """{環境變數名: 明文}。缺機密、解不開 → RolloutFailed(CONFIG)，還沒動到 k3s。"""
    from apps.api.services import apps_vault
    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    refs = revision.spec.get("secrets") or {}
    missing = sorted({name for name in refs.values() if name not in ciphertexts})
    if missing:
        raise RolloutFailed(f"secrets {', '.join(missing)} do not exist (deleted after the deployment was "
                            "requested?); create them and deploy again", stage="CONFIG",
                            details={"missing": missing})
    try:
        plain = {name: apps_vault.decrypt(ciphertexts[name]) for name in set(refs.values())}
    except (apps_vault.KeyMissing, apps_vault.InvalidToken):
        raise RolloutFailed("the secrets cannot be decrypted on the worker: set ZENTRA_APPS_SECRET_KEY on the "
                            "worker (the same value as on app), or save the secrets again", stage="CONFIG") from None
    return {env: plain[name] for env, name in refs.items()}


def _check_platform(driver, revision: ApplicationRevision) -> None:
    """image 沒有節點的平台（例 只有 amd64，節點是 arm64）→ 不必等它拉下來才失敗。"""
    from apps.api.services import oci
    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    if not revision.platforms:
        return
    node = driver.node_platform()
    if not oci.platform_matches(revision.platforms, node):
        raise RolloutFailed(
            f"the image is built for {', '.join(revision.platforms)} but the k3s node is {node}; "
            f"build it for {node} (docker buildx --platform {node})", stage="IMAGE",
            details={"image_platforms": revision.platforms, "node_platform": node})


def _finish(deployment_id: uuid.UUID, status: DeploymentStatus, *, error: dict | None = None,
            live_revision_id: uuid.UUID | None = None, mcp_check: dict | None = None) -> None:
    from psycopg.types.json import Jsonb

    with db.transaction() as conn:
        rec = conn.execute(
            "UPDATE application_deployments SET status = %(status)s, error = %(error)s, finished_at = now(), "
            "mcp_check = %(mcp)s WHERE id = %(id)s RETURNING application_id",
            {"id": deployment_id, "status": status.value, "error": Jsonb(error) if error else None,
             "mcp": Jsonb(mcp_check) if mcp_check else None}).fetchone()
        if rec is not None and live_revision_id is not None:
            # 上線成功：這個版本的 spec 也成為之後「只帶 image」的部署要用的 spec。
            conn.execute(
                "UPDATE applications SET live_revision_id = %(rev)s, updated_at = now(), "
                "spec = (SELECT spec FROM application_revisions WHERE id = %(rev)s) WHERE id = %(id)s",
                {"id": rec["application_id"], "rev": live_revision_id})


@celery_app.task(name="zentra.app.deploy", bind=True, max_retries=None, acks_late=True)
def deploy(self, deployment_id: str) -> None:
    did = uuid.UUID(deployment_id)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    claim = deploy_claim_key(did)
    ttl = settings.apps_rollout_timeout_seconds + STUCK_GRACE_SECONDS
    if not redis.set(claim, self.request.id or "-", nx=True, ex=ttl):
        return  # 另一個任務正在處理它
    try:
        _deploy(self, did)
    finally:
        redis.delete(claim)


def _deploy(task, did: uuid.UUID) -> None:
    # ── 1. 輪到了沒（交易裡只看 DB）──────────────────────────────────
    with db.transaction() as conn:
        row, app = _load(conn, did)
        if row is None:
            return
        status = DeploymentStatus(row.status)
        if status.is_terminal:
            return
        if status is DeploymentStatus.PENDING:
            if app.deleting_at is not None:
                conn.execute("UPDATE application_deployments SET status = %(s)s, finished_at = now() "
                             "WHERE id = %(id)s", {"id": did, "s": DeploymentStatus.SUPERSEDED.value})
                return
            newer = conn.execute(
                "SELECT 1 FROM application_deployments WHERE application_id = %(app)s AND status = %(s)s "
                "AND (created_at, id) > (%(at)s, %(id)s) LIMIT 1",
                {"app": app.id, "s": DeploymentStatus.PENDING.value, "at": row.created_at, "id": did}).fetchone()
            if newer is not None:
                conn.execute("UPDATE application_deployments SET status = %(s)s, finished_at = now() "
                             "WHERE id = %(id)s", {"id": did, "s": DeploymentStatus.SUPERSEDED.value})
                log.info("deployment superseded deployment=%s app=%s", did, app.name)
                return
            busy = conn.execute(
                "SELECT id FROM application_deployments WHERE application_id = %(app)s AND status = %(s)s "
                "AND id <> %(id)s LIMIT 1",
                {"app": app.id, "s": DeploymentStatus.IN_PROGRESS.value, "id": did}).fetchone()
            if busy is not None:
                raise task.retry(countdown=RETRY_SECONDS)
            conn.execute(
                "UPDATE application_deployments SET status = %(s)s, started_at = now(), "
                "previous_revision_id = %(prev)s WHERE id = %(id)s",
                {"id": did, "s": DeploymentStatus.IN_PROGRESS.value, "prev": app.live_revision_id})
            previous_revision_id = app.live_revision_id
        else:  # IN_PROGRESS：worker 掛掉後重送，接著做
            previous_revision_id = row.previous_revision_id
        revision = _revision(conn, row.revision_id)
        ciphertexts = _secret_ciphertexts(conn, app.id, revision)
        previous = _revision(conn, previous_revision_id) if previous_revision_id else None
        # 退回舊版要用「當初讓它上線的那次部署」的 id，k3s 才會認出是同一組 Pod、直接沿用。
        previous_deployment = None
        if previous is not None:
            rec = conn.execute(
                "SELECT id FROM application_deployments WHERE application_id = %(app)s AND revision_id = %(rev)s "
                "AND status = %(s)s ORDER BY finished_at DESC LIMIT 1",
                {"app": app.id, "rev": previous.id, "s": DeploymentStatus.SUCCEEDED.value}).fetchone()
            previous_deployment = rec["id"] if rec else None
        app_name = app.name
        app_type = app.type
        volume = app.volume_gib  # 硬碟跟著 Application：新版、退回的舊版都掛
        paused = app.schedule_paused_at is not None
        project_id = app.project_id
        project = _project(conn, project_id)

    # ── 2. 動 k3s（交易外）──────────────────────────────────────────
    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    timeout = settings.apps_rollout_timeout_seconds
    try:
        driver = _scoped(project, ensure=True)
    except NotConfigured as exc:
        _finish(did, DeploymentStatus.FAILED, error=_error(str(exc), "CONFIG"))
        return
    except RolloutFailed as exc:
        _finish(did, DeploymentStatus.FAILED, error=_error(str(exc), exc.stage, exc.details))
        return
    log.info("deploying app=%s revision=%s deployment=%s", app_name, revision.number, did)
    keep_on_failure = {str(previous_deployment)} if previous_deployment else set()
    try:
        _check_platform(driver, revision)
        secrets = _secret_values(revision, ciphertexts)
        target = _target(app_name, app_type, did, revision, _pull_secret(driver, revision.image_ref), volume)
        if secrets:
            driver.ensure_env_secret(target, secrets)
        if _is_job(app_type):
            # 排程工作：換掉下次排程要用的版本就算上線，不會現在跑（specs/application.md〈排程工作〉）。
            driver.apply_job(target, paused=paused)
            mcp_check = None
        else:
            driver.apply(target, timeout_seconds=timeout)
            mcp_check = driver.wait_rollout(target, timeout_seconds=timeout)
    except RolloutFailed as exc:
        log.warning("deployment failed app=%s deployment=%s stage=%s: %s", app_name, did, exc.stage, exc)
        if exc.stage not in ("IMAGE", "CONFIG"):  # 這兩種還沒動到 k3s 的 workload，不用退
            _restore(driver, app_name, app_type, previous, previous_deployment, timeout, paused=paused,
                     volume=volume)
        driver.prune_env_secrets(app_name, _keep(driver, app_name, app_type, keep_on_failure))
        _finish(did, DeploymentStatus.FAILED, error=_error(str(exc), exc.stage, exc.details))
        return
    except Exception as exc:
        log.exception("deployment crashed app=%s deployment=%s", app_name, did)
        _restore(driver, app_name, app_type, previous, previous_deployment, timeout, paused=paused, volume=volume)
        driver.prune_env_secrets(app_name, _keep(driver, app_name, app_type, keep_on_failure))
        _finish(did, DeploymentStatus.FAILED, error=_error(f"unexpected error: {type(exc).__name__}", "APPLY"))
        return
    driver.prune_env_secrets(app_name, _keep(driver, app_name, app_type, {str(did)}))
    _finish(did, DeploymentStatus.SUCCEEDED, live_revision_id=revision.id, mcp_check=mcp_check)
    log.info("deployment succeeded app=%s revision=%s", app_name, revision.number)
    # 線上版本換了：它的 spec.callers 可能跟著變，重算這個專案的互連規則。
    project_network.apply_async(args=[str(project_id)])


def _is_job(app_type: str) -> bool:
    from apps.api.enums import ApplicationType

    return ApplicationType(app_type).is_job


def _keep(driver, app_name: str, app_type: str, keep: set[str]) -> set[str]:
    """清機密快照時要留的部署 id：線上那次 + 還在跑的 Job 用到的（排程工作換版時舊版可能還在跑）。"""
    if not _is_job(app_type):
        return keep
    try:
        return keep | driver.active_job_deployments(app_name)
    except Exception:  # noqa: BLE001 —— 讀不到就保守一點：這次不清
        log.exception("could not list running jobs of app %s; keeping all secret snapshots", app_name)
        return keep | {"*"}


def _restore(driver, app_name: str, app_type: str, previous: ApplicationRevision | None,
             previous_deployment: uuid.UUID | None, timeout: int, *, paused: bool = False,
             volume: int | None = None) -> None:
    """新版沒上線：退回原本的版本；第一次部署就整組收掉，不留一半的東西（硬碟也是：還沒上線過，
    裡面只有失敗那次寫的東西）。失敗只記 log。"""
    try:
        if previous is None or previous_deployment is None:
            driver.teardown(app_name)
            return
        target = _target(app_name, app_type, previous_deployment, previous,
                         _pull_secret(driver, previous.image_ref), volume)
        if _is_job(app_type):
            driver.apply_job(target, paused=paused)
            return
        driver.apply(target, timeout_seconds=timeout)
        driver.wait_rollout(target, timeout_seconds=timeout, fail_fast=False)
    except Exception:
        log.exception("could not restore the previous version app=%s", app_name)


@celery_app.task(name="zentra.app.teardown", bind=True, max_retries=None, acks_late=True)
def teardown(self, application_id: str) -> None:
    """收掉已登記刪除的 Application：k3s 資源 → DB 列（revision、部署紀錄跟著 CASCADE）。"""
    aid = uuid.UUID(application_id)
    with db.transaction() as conn:
        rec = conn.execute(f"SELECT {Application.returning()} FROM applications WHERE id = %(id)s",
                           {"id": aid}).fetchone()
        if rec is None:
            return
        app = Application.from_row(rec)
        if app.deleting_at is None:
            return
        busy = conn.execute(
            "SELECT 1 FROM application_deployments WHERE application_id = %(id)s AND status = %(s)s LIMIT 1",
            {"id": aid, "s": DeploymentStatus.IN_PROGRESS.value}).fetchone()
        project = _project(conn, app.project_id)
    if busy is not None:
        raise self.retry(countdown=RETRY_SECONDS)
    try:
        _scoped(project).teardown(app.name)
    except NotConfigured:
        log.warning("k3s is not configured; deleting application %s from the database only", app.name)
    with db.transaction() as conn:
        conn.execute("DELETE FROM applications WHERE id = %(id)s AND deleting_at IS NOT NULL", {"id": aid})
    log.info("application deleted app=%s", app.name)
    # 它可能呼叫別人、或被別人呼叫：重算互連規則（被呼叫的那條 teardown 已經刪了）。
    project_network.apply_async(args=[str(app.project_id)])


@celery_app.task(name="zentra.app.inspect")
def inspect(app_name: str, kind: str, params: dict) -> dict:
    """api 要看 k3s 上的實況（api 沒有 kubeconfig）：`kind` ∈ status / logs / usage。
    api 同步等結果（Celery result backend），所以這裡不拋例外，錯誤放在 `error` 裡回去。"""
    from kubernetes.client.rest import ApiException

    try:
        driver = _scoped(_project_by_app_name(app_name))
    except NotConfigured as exc:
        return {"error": {"reason": "NOT_CONFIGURED", "message": str(exc)}}
    try:
        if kind == "status":
            return {"status": driver.status(app_name)}
        if kind == "logs":
            pods = driver.logs(app_name, tail=int(params["tail"]), since_seconds=params.get("since_seconds"),
                               previous=bool(params.get("previous")), pod=params.get("pod"))
            if pods is None:
                return {"error": {"reason": "POD_NOT_FOUND", "message": "that pod does not belong to this application"}}
            return {"pods": pods}
        if kind == "usage":
            return {"usage": driver.usage(app_name)}
    except ApiException as exc:
        log.warning("inspect %s of app %s failed: %s", kind, app_name, exc.status)
        return {"error": {"reason": "K3S_ERROR", "message": f"k3s returned {exc.status}"}}
    return {"error": {"reason": "INVALID", "message": f"unknown kind {kind!r}"}}


@celery_app.task(name="zentra.app.mcp_gates")
def mcp_gates() -> None:
    """每 5 秒：部署之外冒出來的 MCP Pod（被重排、刪掉重建）補做 MCP 檢查，過了才接流量。
    沒有待檢查的 Pod 就不碰 DB；k3s 沒設定就什麼都不做。"""
    from kubernetes.client.rest import ApiException

    try:
        base = _k3s()
    except NotConfigured:
        return
    live: set[str] | None = None
    for namespace in _all_namespaces():
        driver = base.scoped(namespace)
        try:
            pods = driver.pending_mcp_pods()
            if not pods:
                continue
            if live is None:
                with db.connection() as conn:
                    live = {str(rec["id"]) for rec in conn.execute(
                        "SELECT d.id FROM application_deployments d JOIN applications a ON a.id = d.application_id "
                        "WHERE a.type = 'mcp' AND d.status = %(s)s AND d.revision_id = a.live_revision_id",
                        {"s": DeploymentStatus.SUCCEEDED.value}).fetchall()}
            driver.reconcile_mcp_gates(pods, live)
        except ApiException as exc:
            log.warning("mcp gate reconcile failed in %s: %s %s", namespace, exc.status, exc.reason)


@celery_app.task(name="zentra.app.sweep")
def sweep() -> None:
    """每分鐘撿漏：任務遺失的 PENDING、執行者掛掉的 IN_PROGRESS、還沒收完的刪除。"""
    now = datetime.now(UTC)
    stuck_after = timedelta(seconds=settings.apps_rollout_timeout_seconds + STUCK_GRACE_SECONDS)
    with db.transaction() as conn:
        pending = conn.execute(
            "SELECT id FROM application_deployments WHERE status = %(s)s AND created_at < %(at)s",
            {"s": DeploymentStatus.PENDING.value, "at": now - timedelta(seconds=60)}).fetchall()
        stuck = conn.execute(
            "UPDATE application_deployments SET status = %(failed)s, finished_at = now(), error = %(error)s "
            "WHERE status = %(s)s AND started_at < %(at)s RETURNING id",
            {"failed": DeploymentStatus.FAILED.value, "s": DeploymentStatus.IN_PROGRESS.value,
             "at": now - stuck_after,
             "error": _jsonb(_error("the worker stopped while this deployment was running; deploy again",
                                    "ROLLOUT"))}).fetchall()
        deleting = conn.execute(
            "SELECT id FROM applications WHERE deleting_at < %(at)s",
            {"at": now - timedelta(seconds=60)}).fetchall()
    for rec in pending:
        deploy.apply_async(args=[str(rec["id"])], queue="q.build")
    for rec in stuck:
        log.warning("deployment %s was stuck in progress; marked FAILED", rec["id"])
    for rec in deleting:
        teardown.apply_async(args=[str(rec["id"])], queue="q.build")


def _jsonb(value: dict):
    from psycopg.types.json import Jsonb

    return Jsonb(value)


# ── 排程工作的執行（specs/application.md〈排程工作〉）──────────────────
#
# - 手動 / 重跑：api 寫一筆 PENDING 的 application_runs → `start_run` 建 k3s Job → RUNNING。
# - 排程：k3s 的 CronJob 自己建 Job；`sync_runs` 看到沒登記過的 Job 就補一筆（trigger SCHEDULE）。
# - 結果：`sync_runs` 每 10 秒看一次 Job，跑完的記下結果與 log 最後 64 KB，然後刪掉 Job（DB 才是長期紀錄）。

#: 每個 Application 留幾筆執行紀錄。
MAX_RUNS_PER_APP = 100
#: PENDING 超過這麼久還沒有 Job = 任務遺失，重派一次。
RUN_REDISPATCH_SECONDS = 60
SYNC_LOCK_KEY = "app_runs:sync"


def _finish_run(conn, run_id: uuid.UUID, outcome: dict, log_text: str | None = None,
                truncated: bool = False, finished_at=None, started_at=None) -> None:
    conn.execute(
        "UPDATE application_runs SET status = %(status)s, exit_code = %(exit)s, reason = %(reason)s, "
        "message = %(message)s, log_tail = COALESCE(%(log)s, log_tail), log_truncated = %(trunc)s, "
        "finished_at = COALESCE(%(fin)s, now()), started_at = COALESCE(started_at, %(start)s, %(fin)s, now()) "
        "WHERE id = %(id)s AND status IN ('PENDING', 'RUNNING')",
        {"id": run_id, "status": outcome["status"], "exit": outcome.get("exit_code"),
         "reason": outcome.get("reason"), "message": (outcome.get("message") or "")[:4000] or None,
         "log": log_text, "trunc": truncated, "fin": finished_at, "start": started_at})


@celery_app.task(name="zentra.app.start_run", bind=True, max_retries=None, acks_late=True)
def start_run(self, run_id: str) -> None:
    """把一筆手動 / 重跑的執行交給 k3s（建 Job）。只處理還是 PENDING 的；Job 已經在就當成功（重送）。"""
    from apps.api.rows import ApplicationRun
    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    rid = uuid.UUID(run_id)
    with db.transaction() as conn:
        rec = conn.execute(f"SELECT {ApplicationRun.returning()} FROM application_runs WHERE id = %(id)s",
                           {"id": rid}).fetchone()
        if rec is None:
            return
        run = ApplicationRun.from_row(rec)
        if run.status != "PENDING":
            return
        app = Application.from_row(conn.execute(
            f"SELECT {Application.returning()} FROM applications WHERE id = %(id)s",
            {"id": run.application_id}).fetchone())
        if app.deleting_at is not None or run.revision_id is None:
            _finish_run(conn, rid, {"status": "FAILED", "reason": "Cancelled",
                                    "message": "the application is being deleted" if app.deleting_at
                                    else "the version this run uses no longer exists"})
            return
        revision = _revision(conn, run.revision_id)
        ciphertexts = _secret_ciphertexts(conn, app.id, revision)
        project = _project(conn, app.project_id)
    try:
        driver = _scoped(project, ensure=True)
    except NotConfigured as exc:
        with db.transaction() as conn:
            _finish_run(conn, rid, {"status": "FAILED", "reason": "NotConfigured", "message": str(exc)})
        return
    except RolloutFailed as exc:
        with db.transaction() as conn:
            _finish_run(conn, rid, {"status": "FAILED", "reason": exc.stage, "message": str(exc)})
        return
    deployment_id = run.deployment_id or rid
    try:
        _check_platform(driver, revision)
        target = _target(app.name, app.type, deployment_id, revision, _pull_secret(driver, revision.image_ref),
                         app.volume_gib)
        secrets = _secret_values(revision, ciphertexts)
        if secrets:
            # 線上那次部署的快照通常已經在（建了就不改）；被清掉了才用現在的值補建。
            driver.ensure_env_secret(target, secrets)
        driver.start_job(target, job_name=run.job_name, run_id=str(rid))
    except RolloutFailed as exc:
        with db.transaction() as conn:
            _finish_run(conn, rid, {"status": "FAILED", "reason": exc.stage, "message": str(exc)})
        return
    with db.transaction() as conn:
        conn.execute("UPDATE application_runs SET status = 'RUNNING' WHERE id = %(id)s AND status = 'PENDING'",
                     {"id": rid})
    log.info("run started app=%s run=%s job=%s", app.name, rid, run.job_name)


@celery_app.task(name="zentra.app.sync_schedule")
def sync_schedule(application_id: str) -> None:
    """讓 k3s 的 CronJob 跟上 DB 的暫停 / 恢復。沒有 CronJob（沒排程、還沒上線）就沒事。"""
    with db.connection() as conn:
        rec = conn.execute(f"SELECT {Application.returning()} FROM applications WHERE id = %(id)s",
                           {"id": uuid.UUID(application_id)}).fetchone()
    if rec is None:
        return
    app = Application.from_row(rec)
    with db.connection() as conn:
        project = _project(conn, app.project_id)
    try:
        driver = _scoped(project)
    except NotConfigured:
        return
    driver.set_paused(app.name, app.schedule_paused_at is not None)


def _parse_time(value: str | None):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


@celery_app.task(name="zentra.app.sync_runs")
def sync_runs() -> None:
    """每 10 秒：k3s 的 Job → application_runs。補登記排程觸發的、記下跑完的結果與 log、刪掉跑完的 Job。"""
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    if not redis.set(SYNC_LOCK_KEY, "1", nx=True, ex=120):
        return  # 上一輪還在跑
    try:
        _sync_runs()
    finally:
        redis.delete(SYNC_LOCK_KEY)


def _sync_runs() -> None:
    from kubernetes.client.rest import ApiException

    from apps.api.rows import ApplicationRun

    try:
        base = _k3s()
    except NotConfigured:
        return
    # 1. k3s 現況（交易外），每個專案的 namespace 各看一次。任何一個讀不到就這輪不做：
    #    不然那個 namespace 的 Job 會被當成「不見了」。
    jobs = []
    drivers = {}
    for namespace in _all_namespaces():
        drivers[namespace] = base.scoped(namespace)
        try:
            jobs.extend({**job, "namespace": namespace} for job in drivers[namespace].jobs())
        except ApiException as exc:
            log.warning("could not list jobs in %s: %s %s", namespace, exc.status, exc.reason)
            return
    names = [job["name"] for job in jobs]
    now = datetime.now(UTC)
    # 2. 對照 DB。
    with db.transaction() as conn:
        known = {rec["job_name"]: ApplicationRun.from_row(rec) for rec in conn.execute(
            f"SELECT {ApplicationRun.returning()} FROM application_runs WHERE job_name = ANY(%(n)s)",
            {"n": names}).fetchall()}
        open_runs = [ApplicationRun.from_row(rec) for rec in conn.execute(
            f"SELECT {ApplicationRun.returning()} FROM application_runs WHERE status IN ('PENDING', 'RUNNING')"
        ).fetchall()]
        apps = {rec["name"]: rec["id"] for rec in conn.execute(
            "SELECT id, name FROM applications WHERE name = ANY(%(n)s)",
            {"n": sorted({job["app"] for job in jobs if job["app"]})}).fetchall()}
        for job in jobs:
            if job["name"] in known or job["run_id"] or job["app"] not in apps:
                continue
            # 排程觸發的：補登記。
            app_id = apps[job["app"]]
            revision_id = conn.execute(
                "SELECT id FROM application_revisions WHERE application_id = %(a)s AND number = %(n)s",
                {"a": app_id, "n": job["revision"]}).fetchone() if job["revision"] else None
            deployment_ok = None
            if job["deployment_id"]:
                deployment_ok = conn.execute("SELECT id FROM application_deployments WHERE id = %(d)s",
                                             {"d": uuid.UUID(job["deployment_id"])}).fetchone()
            rec = conn.execute(
                "INSERT INTO application_runs (id, application_id, revision_id, deployment_id, trigger, status, "
                "job_name, scheduled_at, created_at, started_at) VALUES (%(id)s, %(app)s, %(rev)s, %(dep)s, "
                "'SCHEDULE', 'RUNNING', %(job)s, %(sched)s, %(created)s, %(started)s) "
                f"ON CONFLICT (job_name) DO NOTHING RETURNING {ApplicationRun.returning()}",
                {"id": _uuid7(), "app": app_id, "rev": revision_id["id"] if revision_id else None,
                 "dep": deployment_ok["id"] if deployment_ok else None, "job": job["name"],
                 "sched": _parse_time(job["scheduled_at"]), "created": job["created_at"] or now,
                 "started": job["started_at"]}).fetchone()
            if rec is not None:
                known[job["name"]] = ApplicationRun.from_row(rec)
                log.info("scheduled run recorded app=%s job=%s", job["app"], job["name"])
        for job in jobs:
            run = known.get(job["name"])
            if run is not None and job["outcome"] is None and job["started_at"] and run.started_at is None:
                conn.execute("UPDATE application_runs SET status = 'RUNNING', started_at = %(s)s "
                             "WHERE id = %(id)s AND status IN ('PENDING', 'RUNNING')",
                             {"id": run.id, "s": job["started_at"]})
    # 還在跑的：存一份 log 快照。超時時 k3s 會立刻刪掉容器，結束後就讀不到了（實測 log 全空），
    # 這時留下的是最後一次快照（最多晚 10 秒）。
    for job in jobs:
        run = known.get(job["name"])
        if run is None or job["outcome"] is not None or not job["pods"] or not _is_open(run.status):
            continue
        try:
            text, truncated = drivers[job["namespace"]].job_log(job["pods"])
        except ApiException:
            continue
        if text:
            with db.transaction() as conn:
                conn.execute("UPDATE application_runs SET log_tail = %(log)s, log_truncated = %(t)s "
                             "WHERE id = %(id)s AND status IN ('PENDING', 'RUNNING')",
                             {"id": run.id, "log": text, "t": truncated})
    # 3. 跑完的：讀 log（交易外）→ 寫結果 → 刪 Job。
    finished = [job for job in jobs if job["outcome"] is not None]
    changed = False
    for job in finished:
        run = known.get(job["name"])
        text, truncated = ("", False)
        if run is not None and _is_open(run.status):
            try:
                text, truncated = drivers[job["namespace"]].job_log(job["pods"])
            except ApiException:
                log.warning("could not read the log of job %s", job["name"])
            with db.transaction() as conn:
                # 讀不到（容器已經被收掉）就留著跑的時候存的快照。
                if text:
                    _finish_run(conn, run.id, job["outcome"], text, truncated, job["finished_at"], job["started_at"])
                else:
                    _finish_run(conn, run.id, job["outcome"], None, run.log_truncated, job["finished_at"],
                                job["started_at"])
            changed = True
            log.info("run finished app=%s job=%s status=%s reason=%s", job["app"], job["name"],
                     job["outcome"]["status"], job["outcome"].get("reason"))
        try:
            drivers[job["namespace"]].delete_job(job["name"])  # 停掉（拉不到 image 這種）並收掉；紀錄已經在 DB
        except ApiException:
            log.warning("could not delete job %s", job["name"])
    # 4. DB 說在跑、k3s 卻沒有 Job 的。
    present = set(names)
    redispatch = []
    with db.transaction() as conn:
        for run in open_runs:
            if run.job_name in present:
                continue
            age = (now - run.created_at).total_seconds()
            if run.status == "PENDING":
                if age > RUN_REDISPATCH_SECONDS:
                    redispatch.append(run.id)
                continue
            if age > 30:  # 剛建的 Job 可能這一輪還沒列到
                _finish_run(conn, run.id, {"status": "FAILED", "reason": "Disappeared",
                                           "message": "the job is gone from k3s before it reported a result "
                                                      "(deleted by hand, or the node was reset)"})
                changed = True
        if changed:
            conn.execute(
                "DELETE FROM application_runs WHERE id IN (SELECT id FROM (SELECT id, row_number() OVER "
                "(PARTITION BY application_id ORDER BY created_at DESC, id DESC) AS n FROM application_runs) t "
                "WHERE t.n > %(max)s) AND status IN ('SUCCEEDED', 'FAILED')", {"max": MAX_RUNS_PER_APP})
    for run_id in redispatch:
        start_run.apply_async(args=[str(run_id)], queue="q.build")


def _is_open(status: str) -> bool:
    return status in ("PENDING", "RUNNING")


def _uuid7():
    from apps.api.ids import uuid7

    return uuid7()


# ── 專案（specs/application.md〈Project〉）────────────────────────────


@celery_app.task(name="zentra.project.network", bind=True, max_retries=5, acks_late=True)
def project_network(self, project_id: str) -> None:
    """照每個 Application **線上版本**的 `spec.callers` 對齊這個專案的互連規則（specs/application.md〈專案內互連〉）。
    部署成功、刪除 Application 之後各跑一次；冪等，重跑沒關係。"""
    from kubernetes.client.rest import ApiException

    from apps.api.enums import ApplicationType

    pid = uuid.UUID(project_id)
    with db.connection() as conn:
        project = _project(conn, pid)
        recs = conn.execute(
            "SELECT a.name, a.type, r.spec FROM applications a "
            "JOIN application_revisions r ON r.id = a.live_revision_id "
            "WHERE a.project_id = %(p)s AND a.deleting_at IS NULL", {"p": pid}).fetchall()
    callees = {}
    for rec in recs:
        kind = ApplicationType(rec["type"])
        if not (kind.is_job or kind.is_worker) and (rec["spec"] or {}).get("callers"):
            callees[rec["name"]] = list(rec["spec"]["callers"])
    try:
        count = _scoped(project).sync_internal(callees)
    except NotConfigured:
        return
    except ApiException as exc:
        log.warning("could not sync the internal network of project %s: %s %s", project_id, exc.status, exc.reason)
        raise self.retry(countdown=10) from exc
    log.info("project network synced project=%s policies=%s", project["name"] if project else "default", count)


@celery_app.task(name="zentra.project.sync", bind=True, max_retries=5, acks_late=True)
def project_sync(self, project_id: str) -> None:
    """專案建立 / 修改後：namespace、權限、網路規則、上限跟上 DB。部署前也會再確保一次，這裡失敗不致命。"""
    from kubernetes.client.rest import ApiException

    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    with db.connection() as conn:
        project = _project(conn, uuid.UUID(project_id))
    if project is None:
        return
    try:
        _scoped(project, ensure=True)
    except NotConfigured:
        return
    except (RolloutFailed, ApiException) as exc:
        log.warning("could not sync project %s: %s", project["name"], exc)
        raise self.retry(countdown=10) from exc
    log.info("project synced project=%s namespace=%s", project["name"], project["namespace"])


@celery_app.task(name="zentra.project.delete", bind=True, max_retries=5, acks_late=True)
def project_delete(self, namespace: str) -> None:
    """專案刪掉之後收掉它的 namespace（專案要先空了才刪得掉，裡面不會有 Application）。"""
    from kubernetes.client.rest import ApiException

    from apps.api.services.projects import NAMESPACE_PREFIX

    if not namespace.startswith(NAMESPACE_PREFIX):
        return
    with db.connection() as conn:
        if conn.execute("SELECT 1 FROM projects WHERE namespace = %(ns)s", {"ns": namespace}).fetchone():
            return  # 同名專案又建回來了
    try:
        _k3s().scoped(namespace).delete_namespace()
    except NotConfigured:
        return
    except ApiException as exc:
        log.warning("could not delete namespace %s: %s %s", namespace, exc.status, exc.reason)
        raise self.retry(countdown=10) from exc
    log.info("project namespace deleted namespace=%s", namespace)


@celery_app.task(name="zentra.app.measure_volumes")
def measure_volumes() -> None:
    """把 disk-meter 量到的硬碟用量寫回 DB（specs/application.md〈硬碟〉）。每分鐘看一次，disk-meter 每 5 分鐘量一次。

    量不到（disk-meter 沒在跑、還沒量到這顆硬碟）就不動，留著上一次的數字與時間。
    """
    from apps.sandbox.drivers.k3s_apps import volume_claim_name

    with db.connection() as conn:
        recs = conn.execute(
            "SELECT a.id, a.name, p.namespace, a.volume_measured_at FROM applications a "
            "JOIN projects p ON p.id = a.project_id WHERE a.volume_gib IS NOT NULL").fetchall()
    if not recs:
        return
    try:
        reading = _k3s().read_disk_meter()
    except NotConfigured:
        return
    except Exception:  # noqa: BLE001 —— 量不到只是少一筆數字
        log.exception("could not read the disk meter")
        return
    if reading is None:
        return
    at, usage = reading
    measured_at = datetime.fromtimestamp(at, UTC)
    with db.transaction() as conn:
        for rec in recs:
            used = usage.get((rec["namespace"] or settings.apps_namespace, volume_claim_name(rec["name"])))
            if used is None or (rec["volume_measured_at"] and rec["volume_measured_at"] >= measured_at):
                continue
            conn.execute("UPDATE applications SET volume_used_bytes = %(u)s, volume_measured_at = %(at)s "
                         "WHERE id = %(id)s", {"u": used, "at": measured_at, "id": rec["id"]})
