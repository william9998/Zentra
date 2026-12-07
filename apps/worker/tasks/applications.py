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
            pull_secret: str | None):
    from apps.sandbox.drivers.k3s_apps import AppTarget

    return AppTarget(name=app_name, deployment_id=str(deployment_id), revision=revision.number,
                     image_ref=revision.image_ref, spec=revision.spec, pull_secret=pull_secret, app_type=app_type)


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

    # ── 2. 動 k3s（交易外）──────────────────────────────────────────
    from apps.sandbox.drivers.k3s_apps import RolloutFailed

    timeout = settings.apps_rollout_timeout_seconds
    try:
        driver = _k3s()
    except NotConfigured as exc:
        _finish(did, DeploymentStatus.FAILED, error=_error(str(exc), "CONFIG"))
        return
    log.info("deploying app=%s revision=%s deployment=%s", app_name, revision.number, did)
    keep_on_failure = {str(previous_deployment)} if previous_deployment else set()
    try:
        _check_platform(driver, revision)
        secrets = _secret_values(revision, ciphertexts)
        target = _target(app_name, app_type, did, revision, _pull_secret(driver, revision.image_ref))
        if secrets:
            driver.ensure_env_secret(target, secrets)
        driver.apply(target, timeout_seconds=timeout)
        mcp_check = driver.wait_rollout(target, timeout_seconds=timeout)
    except RolloutFailed as exc:
        log.warning("deployment failed app=%s deployment=%s stage=%s: %s", app_name, did, exc.stage, exc)
        if exc.stage not in ("IMAGE", "CONFIG"):  # 這兩種還沒動到 k3s 的 workload，不用退
            _restore(driver, app_name, app_type, previous, previous_deployment, timeout)
        driver.prune_env_secrets(app_name, keep_on_failure)
        _finish(did, DeploymentStatus.FAILED, error=_error(str(exc), exc.stage, exc.details))
        return
    except Exception as exc:
        log.exception("deployment crashed app=%s deployment=%s", app_name, did)
        _restore(driver, app_name, app_type, previous, previous_deployment, timeout)
        driver.prune_env_secrets(app_name, keep_on_failure)
        _finish(did, DeploymentStatus.FAILED, error=_error(f"unexpected error: {type(exc).__name__}", "APPLY"))
        return
    driver.prune_env_secrets(app_name, {str(did)})
    _finish(did, DeploymentStatus.SUCCEEDED, live_revision_id=revision.id, mcp_check=mcp_check)
    log.info("deployment succeeded app=%s revision=%s", app_name, revision.number)


def _restore(driver, app_name: str, app_type: str, previous: ApplicationRevision | None,
             previous_deployment: uuid.UUID | None, timeout: int) -> None:
    """新版沒上線：退回原本的版本；第一次部署就整組收掉，不留一半的東西。失敗只記 log。"""
    try:
        if previous is None or previous_deployment is None:
            driver.teardown(app_name)
            return
        target = _target(app_name, app_type, previous_deployment, previous,
                         _pull_secret(driver, previous.image_ref))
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
    if busy is not None:
        raise self.retry(countdown=RETRY_SECONDS)
    try:
        _k3s().teardown(app.name)
    except NotConfigured:
        log.warning("k3s is not configured; deleting application %s from the database only", app.name)
    with db.transaction() as conn:
        conn.execute("DELETE FROM applications WHERE id = %(id)s AND deleting_at IS NOT NULL", {"id": aid})
    log.info("application deleted app=%s", app.name)


@celery_app.task(name="zentra.app.inspect")
def inspect(app_name: str, kind: str, params: dict) -> dict:
    """api 要看 k3s 上的實況（api 沒有 kubeconfig）：`kind` ∈ status / logs。
    api 同步等結果（Celery result backend），所以這裡不拋例外，錯誤放在 `error` 裡回去。"""
    from kubernetes.client.rest import ApiException

    try:
        driver = _k3s()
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
        driver = _k3s()
    except NotConfigured:
        return
    try:
        pods = driver.pending_mcp_pods()
        if not pods:
            return
        with db.connection() as conn:
            recs = conn.execute(
                "SELECT d.id FROM application_deployments d JOIN applications a ON a.id = d.application_id "
                "WHERE a.type = 'mcp' AND d.status = %(s)s AND d.revision_id = a.live_revision_id",
                {"s": DeploymentStatus.SUCCEEDED.value}).fetchall()
        driver.reconcile_mcp_gates(pods, {str(rec["id"]) for rec in recs})
    except ApiException as exc:
        log.warning("mcp gate reconcile failed: %s %s", exc.status, exc.reason)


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
