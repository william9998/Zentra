"""Application 在 k3s 上的樣子（specs/application.md）。只有 worker 用。

一個 Application = 同名的一組 k3s 資源（名稱 `app-<name>`，namespace 是它專案的：`default` 專案 `zentra-apps`，
其他專案 `zentra-apps-<專案名>`，見〈專案〉）：

| 資源 | 用途 |
|---|---|
| Deployment | 跑使用者的 image；新版本先起來、通過健康檢查才收舊的 |
| Service | 叢集內的固定位址（:80 → 容器的 port）。背景工作沒有 |
| Ingress | 對外網址 `<name>.<domain>`（`expose = public` 才有）。背景工作沒有 |
| NetworkPolicy `app-<name>-egress` | 使用者允許的連出網段（有規則才有；namespace 預設全擋） |
| NetworkPolicy `app-<name>-callers` | 同專案裡誰可以連進來（`spec.callers` 有寫才有）；namespace 另有一條 `internal-callers` 讓那些 app 連得出去（`sync_internal`） |
| CronJob（排程工作、有排程才有） | 照 `spec.job.schedule` 建 Job；手動 / 重跑直接建 Job `app-<name>-r-<id>` |
| Secret `app-<name>-env-<部署 id>` | `spec.secrets` 的值（有引用才有）。每次部署一份、建了就不改（immutable） |
| PersistentVolumeClaim `app-<name>-data` | 硬碟（有 `volume` 才有），掛在 `/data`。跟著 Application，刪 Application 才刪 |

## 硬碟

用 k3s 內建的 local-path（資料在節點的 `/var/lib/rancher/k3s/storage/` 底下）。它不硬擋大小、也不能改大小，
所以 PVC 維持建立時的大小，大小由平台記帳（specs/application.md〈硬碟〉）。
有硬碟的 Application 一律先停舊的再起新的（Deployment `Recreate`），同時只有一份在寫。
實際用量由 `zentra-storage` namespace 的 disk-meter 量（`read_disk_meter`）。

## MCP 檢查（`type = mcp`）

Pod 多一道就緒條件（readiness gate `zentra.io/mcp-ready`）：健康檢查過了還不夠，要平台經過 API server 的
Pod proxy 實際打過 `initialize` / `tools/list`（`apps/sandbox/mcp_probe.py`）、把條件設成 True，Pod 才接流量。
所以新版不會講 MCP 時，流量一直留在舊版，舊版也不會被收掉。

- 部署時 `wait_rollout` 檢查新 Pod：健康檢查過了之後 `MCP_CHECK_GRACE_SECONDS` 內還不通過 → 失敗（stage `MCP`）。
- 之後才冒出來的 Pod（被重排、刪掉重建）由 worker 每 5 秒的 `reconcile_mcp_gates` 補檢查，
  不然它永遠不會接流量。

## 背景工作（`type = worker`）

和服務一樣是 Deployment，但不聽 port：沒有健康檢查、Service、Ingress。
「啟動成功」= 容器連續跑 `WORKER_STABLE_SECONDS` 秒沒結束（`minReadySeconds`）；期間當掉就從頭算，
重啟 `MAX_RESTARTS_DURING_ROLLOUT` 次判失敗。程式卡住但沒結束，平台看不出來。
換版看 `spec.rollout`：`start_first` 同服務（新舊會同時跑幾秒）；`stop_first` 用 Recreate（先收舊的，
同時只有一份；新版失敗時 worker 重新套舊版，舊版要重新起來）。

機密每次部署凍結一份：新版失敗退回舊版時，舊版拿回的是**它當時的值**，不是剛換的新值。
上線結束後只留線上那次部署的一份，其餘刪掉。

## 專案

每個專案一個 namespace。driver 建立時綁一個 namespace，`scoped(ns)` 換成另一個（共用連線）。
`ensure_namespace` 建好專案 namespace 該有的東西，和 `deploy/k3s/manifests/30-apps.yaml` 給 `zentra-apps` 的一樣：
Pod Security restricted、worker 的權限（RoleBinding → ClusterRole zentra-app-manager）、
預設全擋 + 只准入口連進來的網路規則、預設 ServiceAccount 不掛 token；再加上專案上限（ResourceQuota）。
k3s 的准入規則（35-projects.yaml）限制 worker 只能碰 `zentra-apps-*` 的 namespace。

## 安全基線（不管使用者怎麼設都一樣）

- 非 root（uid 65534）、拿掉所有 capability、不能提權、seccomp `RuntimeDefault`
- 根目錄唯讀，只有 `/tmp` 可寫（有硬碟的再加 `/data`）
- 沒有 k3s 憑證（`automountServiceAccountToken: false`）、沒有其他服務的環境變數
- namespace 的 Pod Security `restricted` 再擋一次（driver 漏設時的第二道關）
- 連出：namespace 預設全擋；使用者開的網段一律挖掉平台網段（`APPS_EGRESS_DENY_CIDRS` + 每個節點的 IP）
- init container `netguard`：確認連不到平台（redis）才啟動使用者程式（k3s 套網路規則有約一秒空檔）
"""

from __future__ import annotations

import copy
import ipaddress
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import urllib3
from kubernetes import client as k8s
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException

log = logging.getLogger(__name__)

MANAGED_LABEL = "zentra.io/managed"
APP_LABEL = "zentra.io/app"
DEPLOYMENT_LABEL = "zentra.io/deployment-id"
REVISION_ANNOTATION = "zentra.io/revision"
KIND_LABEL = "zentra.io/kind"
#: Application 的類型（api / mcp / agent），放在 Pod 上，撿漏時不用讀 DB。
TYPE_LABEL = "zentra.io/type"
MCP_GATE = "zentra.io/mcp-ready"
#: 背景工作連續跑多久沒當掉才算啟動成功。
WORKER_STABLE_SECONDS = 10
MCP_PATH_ANNOTATION = "zentra.io/mcp-path"
DEFAULT_MCP_PATH = "/mcp"
#: 健康檢查過了之後，MCP 檢查最多再等這麼久（程式可能還在載入工具）。
MCP_CHECK_GRACE_SECONDS = 30
#: 撿漏只碰「健康檢查過了這麼久還沒通過」的 Pod：部署中的新 Pod 留給 wait_rollout 判。
MCP_RECONCILE_AFTER_SECONDS = MCP_CHECK_GRACE_SECONDS + 30
#: 排程工作：Pod / Job 上標 `job`，和服務分開找。
WORKLOAD_LABEL = "zentra.io/workload"
#: 手動 / 重跑的 Job 帶這次執行的 id（排程觸發的沒有，由 worker 補登記）。
RUN_LABEL = "zentra.io/run-id"
STARTING_DEADLINE_SECONDS = 300
JOB_TTL_SECONDS = 3600
#: Pod 排不上節點（資源預留滿了）多久就判部署失敗，不等到逾時。
UNSCHEDULABLE_GRACE_SECONDS = 60
#: 同名專案刪掉又馬上建回來時，最多等舊 namespace 收完多久。
NAMESPACE_TERMINATING_WAIT_SECONDS = 180
#: 每次執行存下來的 log：最後 64 KB（specs/application.md〈排程工作〉）。
MAX_RUN_LOG_CHARS = 64 * 1024
MAX_RUN_LOG_LINES = 20000
#: 一次最多讀幾個 Pod 的 log、每個 Pod 最多回多少字。
MAX_LOG_PODS = 10
MAX_LOG_CHARS = 256 * 1024
APP_CONTAINER = "app"
VOLUME_MOUNT_PATH = "/data"
#: 量硬碟用量的 DaemonSet（deploy/k3s/manifests/60-storage.yaml）。
DISK_METER_NAMESPACE = "zentra-storage"
DISK_METER_LABEL = "app.kubernetes.io/name=disk-meter"
NETGUARD_SECONDS = 60
#: 連續重啟這麼多次就不等了，直接判失敗（多半是程式一啟動就掛）。
MAX_RESTARTS_DURING_ROLLOUT = 3
PROJECT_LABEL = "zentra.io/project"
QUOTA_NAME = "project-quota"
APP_MANAGER_ROLE = "zentra-app-manager"
POD_SECURITY_VERSION = "v1.31"
#: 專案內互連的網路規則（`sync_internal`）：每個被呼叫的 app 一條 `app-<名稱>-callers`，namespace 一條 `internal-callers`。
CALLERS_POLICY_KIND = "callers"
INTERNAL_POLICY = "internal-callers"
_DNS_EGRESS = {
    "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
}

#: 這些狀態代表容器不會自己好起來。
_FATAL_WAITING = {
    "ImagePullBackOff": "拉不到 image",
    "InvalidImageName": "image 名稱不合法",
    "ErrImageNeverPull": "拉不到 image",
    "CreateContainerConfigError": "容器設定有誤",
    "CreateContainerError": "容器建立失敗",
    "RunContainerError": "容器啟動失敗",
}


class RolloutFailed(Exception):
    """新版本沒能上線。`stage` ∈ APPLY / ROLLOUT / MCP。"""

    def __init__(self, message: str, *, stage: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.details = details or {}


@dataclass(frozen=True)
class AppTarget:
    """要部署的東西。driver 不讀 DB，worker 把需要的欄位交進來。"""

    name: str
    deployment_id: str
    revision: int
    image_ref: str
    spec: dict[str, Any]
    #: 私有 registry 的 pull secret 名稱（`ensure_pull_secret` 建的）。公開 image 是 None。
    pull_secret: str | None = None
    #: Application 的類型。`mcp` 會多一道 MCP 檢查。
    app_type: str = "api"
    #: 硬碟大小（GiB）；None = 沒有硬碟。來自 Application（不是 revision），回滾到沒有硬碟的版本也照樣掛。
    volume_gib: int | None = None

    @property
    def is_worker(self) -> bool:
        return self.app_type == "worker"

    @property
    def mcp_path(self) -> str | None:
        if self.app_type != "mcp":
            return None
        return self.spec.get("mcp_path") or DEFAULT_MCP_PATH


def resource_name(app_name: str) -> str:
    return f"app-{app_name}"


def volume_claim_name(app_name: str) -> str:
    return f"{resource_name(app_name)}-data"


def env_secret_name(app_name: str, deployment_id: str) -> str:
    return f"{resource_name(app_name)}-env-{deployment_id}"


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _host_port(address: str) -> tuple[str, int]:
    host, _, port = address.rpartition(":")
    return host, int(port)


class K3sAppsDriver:
    def __init__(
        self,
        *,
        kubeconfig: str,
        namespace: str,
        domain: str,
        ingress_class: str,
        isolation_probe: str,
        netguard_image: str,
        deny_cidrs: list[str],
    ) -> None:
        api_client = k8s_config.new_client_from_config(config_file=kubeconfig)
        self._api_client = api_client
        self.core = k8s.CoreV1Api(api_client)
        self.apps = k8s.AppsV1Api(api_client)
        self.net = k8s.NetworkingV1Api(api_client)
        self.batch = k8s.BatchV1Api(api_client)
        self.namespace = namespace
        self.domain = domain
        self.ingress_class = ingress_class
        self._probe = _host_port(isolation_probe)
        self._netguard_image = netguard_image
        self._deny = [ipaddress.IPv4Network(cidr) for cidr in deny_cidrs]
        self.rbac = k8s.RbacAuthorizationV1Api(api_client)
        self.custom = k8s.CustomObjectsApi(api_client)

    def scoped(self, namespace: str) -> "K3sAppsDriver":
        """同一組連線，換一個 namespace（專案）。"""
        if namespace == self.namespace:
            return self
        clone = copy.copy(self)
        clone.namespace = namespace
        return clone

    # ── 專案的 namespace ───────────────────────────────────────────────

    def ensure_namespace(self, project: str, *, cpu_millis: int | None, memory_mib: int | None,
                         worker_account: tuple[str, str] = ("zentra-agents", "zentra-worker")) -> None:
        """建立或更新這個 driver 的 namespace（專案用）。冪等，每次部署前也會跑一次。"""
        ns = self.namespace
        labels = {
            "pod-security.kubernetes.io/enforce": "restricted",
            "pod-security.kubernetes.io/enforce-version": POD_SECURITY_VERSION,
            MANAGED_LABEL: "true",
            PROJECT_LABEL: project,
        }
        # 同名專案剛刪掉又建回來：舊 namespace 還在收（Terminating），裡面什麼都建不了（403）。等它收完再建。
        deadline = time.monotonic() + NAMESPACE_TERMINATING_WAIT_SECONDS
        while True:
            try:
                self.core.create_namespace({"apiVersion": "v1", "kind": "Namespace",
                                            "metadata": {"name": ns, "labels": labels}})
                break
            except ApiException as exc:
                if exc.status != 409:
                    raise
            try:
                existing = self.core.read_namespace(ns)
            except ApiException as exc:
                if exc.status == 404:
                    continue
                raise
            if existing.status and existing.status.phase == "Terminating":
                if time.monotonic() > deadline:
                    raise RolloutFailed(f"namespace {ns} is still being deleted (the project was just removed); "
                                       "try again in a minute", stage="CONFIG")
                time.sleep(2)
                continue
            self.core.patch_namespace(ns, {"metadata": {"labels": labels}})
            break
        account_ns, account = worker_account
        try:
            self.rbac.create_namespaced_role_binding(ns, {
                "apiVersion": "rbac.authorization.k8s.io/v1", "kind": "RoleBinding",
                "metadata": {"name": APP_MANAGER_ROLE, "namespace": ns, "labels": {MANAGED_LABEL: "true"}},
                "subjects": [{"kind": "ServiceAccount", "name": account, "namespace": account_ns}],
                "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole",
                            "name": APP_MANAGER_ROLE},
            })
        except ApiException as exc:
            if exc.status != 409:
                raise
        # 權限剛綁上，k3s 可能要一下子才生效。
        for attempt in range(10):
            try:
                self._ensure_namespace_contents(project, cpu_millis=cpu_millis, memory_mib=memory_mib)
                return
            except ApiException as exc:
                if exc.status != 403 or attempt == 9:
                    raise
                time.sleep(0.5)

    def _ensure_namespace_contents(self, project: str, *, cpu_millis: int | None, memory_mib: int | None) -> None:
        meta = {"namespace": self.namespace, "labels": {MANAGED_LABEL: "true"}}
        self._upsert({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                      "metadata": {**meta, "name": "default-deny"},
                      "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}},
                     self.net.create_namespaced_network_policy, self.net.replace_namespaced_network_policy)
        self._upsert({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                      "metadata": {**meta, "name": "allow-from-ingress"},
                      "spec": {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": [{"from": [{
                          "namespaceSelector": {"matchLabels": {
                              "kubernetes.io/metadata.name": "zentra-ingress"}}}]}]}},
                     self.net.create_namespaced_network_policy, self.net.replace_namespaced_network_policy)
        hard = {}
        if cpu_millis is not None:
            hard["limits.cpu"] = f"{cpu_millis}m"
        if memory_mib is not None:
            hard["limits.memory"] = f"{memory_mib}Mi"
        if hard:
            self._upsert({"apiVersion": "v1", "kind": "ResourceQuota",
                          "metadata": {**meta, "name": QUOTA_NAME, "labels": {MANAGED_LABEL: "true",
                                                                              PROJECT_LABEL: project}},
                          "spec": {"hard": hard}},
                         self.core.create_namespaced_resource_quota, self.core.replace_namespaced_resource_quota)
        else:
            self._delete(self.core.delete_namespaced_resource_quota, QUOTA_NAME)
        # 預設 ServiceAccount 是 namespace 建好後 k3s 才補的；Pod 本身已經設了不掛 token，這裡是第二道。
        try:
            self.core.patch_namespaced_service_account("default", self.namespace,
                                                       {"automountServiceAccountToken": False})
        except ApiException as exc:
            if exc.status != 404:
                raise

    def delete_namespace(self) -> None:
        """刪掉這個 driver 的 namespace（專案刪除後）。裡面的東西 k3s 一起收。冪等。"""
        try:
            self.core.delete_namespace(self.namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise

    # ── 產生資源 ───────────────────────────────────────────────────────

    def _labels(self, target: AppTarget) -> dict[str, str]:
        return {MANAGED_LABEL: "true", APP_LABEL: target.name}

    _LOCKED_DOWN: dict[str, Any] = {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "runAsNonRoot": True,
        "runAsUser": 65534,
        "runAsGroup": 65534,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }

    def _app_container(self, target: AppTarget) -> dict[str, Any]:
        """服務與排程工作共用的部分：image、env、機密、資源上限、安全基線。"""
        spec = target.spec
        limits = spec["resources"]
        return {
            "name": APP_CONTAINER,
            "image": target.image_ref,
            "imagePullPolicy": "IfNotPresent",
            "env": [{"name": k, "value": v} for k, v in sorted(spec.get("env", {}).items())] + [
                {"name": k, "valueFrom": {"secretKeyRef": {
                    "name": env_secret_name(target.name, target.deployment_id), "key": k}}}
                for k in sorted(spec.get("secrets") or {})],
            "resources": {
                "limits": {"cpu": limits["cpu"], "memory": limits["memory"]},
                # 記憶體要多少就先保留多少，避免節點超賣後隨機被殺。
                "requests": {"cpu": "50m", "memory": limits["memory"]},
            },
            "securityContext": self._LOCKED_DOWN,
            "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}] + (
                [{"name": "data", "mountPath": VOLUME_MOUNT_PATH}] if target.volume_gib else []),
        }

    def _pod_spec(self, target: AppTarget, app: dict[str, Any], **extra: Any) -> dict[str, Any]:
        probe_host, probe_port = self._probe
        netguard = {
            "name": "netguard",
            "image": self._netguard_image,
            "imagePullPolicy": "IfNotPresent",
            "command": ["sh", "-c", (
                f"i=0; until ! nc -z -w 2 {probe_host} {probe_port}; "
                f"do i=$((i+1)); [ $i -ge {NETGUARD_SECONDS * 2} ] && "
                "{ echo 'netguard: network isolation is not in effect' >&2; exit 1; }; sleep 0.5; done"
            )],
            "resources": {"limits": {"memory": "16Mi", "cpu": "100m"}, "requests": {"memory": "8Mi", "cpu": "10m"}},
            "securityContext": self._LOCKED_DOWN,
        }
        return {
            **extra,
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 30,
            "securityContext": {
                "runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "initContainers": [netguard],
            "containers": [app],
            "imagePullSecrets": [{"name": target.pull_secret}] if target.pull_secret else [],
            "volumes": [{"name": "tmp", "emptyDir": {"sizeLimit": "256Mi"}}] + (
                [{"name": "data", "persistentVolumeClaim": {"claimName": volume_claim_name(target.name)}}]
                if target.volume_gib else []),
        }

    def render_deployment(self, target: AppTarget, *, timeout_seconds: int) -> dict[str, Any]:
        """同一個 target 一定產生同一份 Pod 範本：退回舊版時 k3s 會直接沿用舊版那組 Pod。"""
        if target.is_worker:
            return self._render_worker(target, timeout_seconds=timeout_seconds)
        spec = target.spec
        name = resource_name(target.name)
        probe: dict[str, Any] = (
            {"httpGet": {"path": spec["health_path"], "port": "http"}} if spec.get("health_path")
            else {"tcpSocket": {"port": "http"}})
        probe["timeoutSeconds"] = 3
        app = {
            **self._app_container(target),
            "ports": [{"name": "http", "containerPort": spec["port"], "protocol": "TCP"}],
            # 啟動最多給 120 秒；之後每 10 秒一次，連續 3 次失敗就重啟容器。
            "startupProbe": {**probe, "periodSeconds": 2, "failureThreshold": 60},
            "readinessProbe": {**probe, "periodSeconds": 5, "failureThreshold": 3},
            "livenessProbe": {**probe, "periodSeconds": 10, "failureThreshold": 3},
            # 換版時舊容器先等 5 秒才收到 SIGTERM：入口要一兩秒才知道它下線了，
            # 這段時間進來的請求還會送到它。實測不等的話換版那一刻會有 502。
            # 用 k3s 內建的 sleep，不靠 image 裡有沒有 sleep 指令。
            # 有硬碟的是先停舊再起新，這段時間本來就沒有別的 Pod 能接，等了只是多斷 5 秒。
            **({} if target.volume_gib else {"lifecycle": {"preStop": {"sleep": {"seconds": 5}}}}),
        }
        labels = self._labels(target)
        pod_labels = {**labels, DEPLOYMENT_LABEL: target.deployment_id}
        pod_annotations = {REVISION_ANNOTATION: str(target.revision)}
        gates: dict[str, Any] = {}
        if target.mcp_path:
            pod_labels[TYPE_LABEL] = "mcp"
            pod_annotations[MCP_PATH_ANNOTATION] = target.mcp_path
            gates["readinessGates"] = [{"conditionType": MCP_GATE}]
        return {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": self.namespace, "labels": labels},
            "spec": {
                "replicas": spec["replicas"],
                "selector": {"matchLabels": {APP_LABEL: target.name}},
                # 新的先起來、通過健康檢查，才收舊的：新版壞掉時舊版一直在服務。
                # 有硬碟的例外：先收舊的再起新的，同時只有一份在寫（換版會中斷幾秒）。
                "strategy": ({"type": "Recreate"} if target.volume_gib else
                             {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}}),
                "progressDeadlineSeconds": timeout_seconds,
                "revisionHistoryLimit": 5,
                "template": {
                    "metadata": {"labels": pod_labels, "annotations": pod_annotations},
                    "spec": self._pod_spec(target, app, **gates),
                },
            },
        }

    def _render_worker(self, target: AppTarget, *, timeout_seconds: int) -> dict[str, Any]:
        """背景工作：沒有 port、沒有健康檢查。容器在跑就算就緒，再撐 `WORKER_STABLE_SECONDS` 秒才算可用。"""
        labels = self._labels(target)
        if target.spec.get("rollout") == "stop_first" or target.volume_gib:
            # 先收舊的再起新的：同時只會有一份在跑（例：聊天機器人同時兩份會互搶訊息）。
            strategy: dict[str, Any] = {"type": "Recreate"}
        else:
            strategy = {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}}
        return {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": resource_name(target.name), "namespace": self.namespace, "labels": labels},
            "spec": {
                "replicas": target.spec["replicas"],
                "selector": {"matchLabels": {APP_LABEL: target.name}},
                "strategy": strategy,
                "minReadySeconds": WORKER_STABLE_SECONDS,
                "progressDeadlineSeconds": timeout_seconds,
                "revisionHistoryLimit": 5,
                "template": {
                    "metadata": {"labels": {**labels, DEPLOYMENT_LABEL: target.deployment_id},
                                 "annotations": {REVISION_ANNOTATION: str(target.revision)}},
                    "spec": self._pod_spec(target, self._app_container(target)),
                },
            },
        }

    # ── 排程工作（cronjob）────────────────────────────────────────

    def render_job_spec(self, target: AppTarget, *, run_id: str | None = None) -> dict[str, Any]:
        """一次執行的 Job 內容。排程（CronJob 的 jobTemplate）和手動（直接建 Job）共用。"""
        job = target.spec.get("job") or {}
        labels = {**self._labels(target), WORKLOAD_LABEL: "job", DEPLOYMENT_LABEL: target.deployment_id}
        if run_id:
            labels[RUN_LABEL] = run_id
        return {
            "metadata": {"labels": labels, "annotations": {REVISION_ANNOTATION: str(target.revision)}},
            "spec": {
                # 程式失敗再試幾次（每次一個新的 Pod）。
                "backoffLimit": int(job.get("retries", 0)),
                "activeDeadlineSeconds": int(job.get("timeout_seconds", 3600)),
                # 平台記下結果後就刪 Job（`delete_job`）；這是 worker 停很久時的保險。
                "ttlSecondsAfterFinished": JOB_TTL_SECONDS,
                "template": {
                    "metadata": {"labels": labels, "annotations": {REVISION_ANNOTATION: str(target.revision)}},
                    "spec": self._pod_spec(target, self._app_container(target), restartPolicy="Never"),
                },
            },
        }

    def render_cronjob(self, target: AppTarget, *, paused: bool) -> dict[str, Any]:
        job = target.spec.get("job") or {}
        return {
            "apiVersion": "batch/v1", "kind": "CronJob",
            "metadata": {"name": resource_name(target.name), "namespace": self.namespace,
                         "labels": {**self._labels(target), WORKLOAD_LABEL: "job"}},
            "spec": {
                "schedule": job["schedule"],
                "timeZone": job.get("timezone") or "UTC",
                "concurrencyPolicy": {"forbid": "Forbid", "allow": "Allow", "replace": "Replace"}[
                    job.get("concurrency", "forbid")],
                # 平台或 k3s 停機時錯過的排程：5 分鐘內恢復就補跑，超過就跳過（不會一次補一堆）。
                "startingDeadlineSeconds": STARTING_DEADLINE_SECONDS,
                "suspend": paused,
                "successfulJobsHistoryLimit": 5,
                "failedJobsHistoryLimit": 5,
                "jobTemplate": self.render_job_spec(target),
            },
        }

    def apply_job(self, target: AppTarget, *, paused: bool) -> None:
        """排程工作「上線」= 換掉下次排程要用的版本，**不會**現在就跑。沒有排程就不留 CronJob（只能手動跑）。"""
        name = resource_name(target.name)
        try:
            self.ensure_volume(target)
            egress = self.render_egress(target, extra_deny=self._node_networks())
            if egress is None:
                self._delete(self.net.delete_namespaced_network_policy, f"{name}-egress")
            else:
                self._upsert(egress, self.net.create_namespaced_network_policy,
                             self.net.replace_namespaced_network_policy)
            if (target.spec.get("job") or {}).get("schedule"):
                self._upsert(self.render_cronjob(target, paused=paused), self.batch.create_namespaced_cron_job,
                             self.batch.replace_namespaced_cron_job)
            else:
                self._delete(self.batch.delete_namespaced_cron_job, name)
        except ApiException as exc:
            raise RolloutFailed(f"k3s rejected the resources: {exc.status} {_reason(exc)}",
                                stage="APPLY") from exc

    def set_paused(self, app_name: str, paused: bool) -> bool:
        """暫停 / 恢復排程。沒有 CronJob（沒排程或還沒上線）回 False。

        恢復時**重建** CronJob，不是只把 suspend 改回 false：k3s 會把暫停期間錯過的最近一次
        （在 startingDeadlineSeconds 內）立刻補跑（實測恢復後馬上多跑一次）。新建的 CronJob 沒有
        「上次排程時間」，只從現在往後排。舊 CronJob 底下還在跑的 Job 留著（Orphan），照樣同步結果。
        """
        name = resource_name(app_name)
        try:
            current = self.batch.read_namespaced_cron_job(name, self.namespace)
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise
        if paused:
            if not current.spec.suspend:
                self.batch.patch_namespaced_cron_job(name, self.namespace, {"spec": {"suspend": True}})
            return True
        if not current.spec.suspend:
            return True
        body = self._api_client.sanitize_for_serialization(current)
        body["metadata"] = {k: v for k, v in body["metadata"].items() if k in ("name", "namespace", "labels")}
        body.pop("status", None)
        body["spec"]["suspend"] = False
        self.batch.delete_namespaced_cron_job(name, self.namespace, propagation_policy="Orphan")
        for _ in range(20):  # 等舊的真的不見（有 finalizer 時要一點時間）
            try:
                self.batch.read_namespaced_cron_job(name, self.namespace)
            except ApiException as exc:
                if exc.status == 404:
                    break
                raise
            time.sleep(0.25)
        self.batch.create_namespaced_cron_job(self.namespace, body)
        return True

    def start_job(self, target: AppTarget, *, job_name: str, run_id: str) -> None:
        """手動 / 重跑：直接建一個 Job。已經有了（worker 重送）就算成功。"""
        body = self.render_job_spec(target, run_id=run_id)
        body = {"apiVersion": "batch/v1", "kind": "Job",
                "metadata": {**body["metadata"], "name": job_name, "namespace": self.namespace},
                "spec": body["spec"]}
        try:
            self.batch.create_namespaced_job(self.namespace, body)
        except ApiException as exc:
            if exc.status != 409:
                raise RolloutFailed(f"k3s rejected the job: {exc.status} {_reason(exc)}", stage="APPLY") from exc

    def jobs(self) -> list[dict[str, Any]]:
        """namespace 裡所有排程工作的 Job，和它現在的結果（還在跑的 outcome 是 None）。"""
        jobs = self.batch.list_namespaced_job(self.namespace, label_selector=f"{WORKLOAD_LABEL}=job").items
        if not jobs:
            return []
        pods = self.core.list_namespaced_pod(self.namespace, label_selector=f"{WORKLOAD_LABEL}=job").items
        by_job: dict[str, list] = {}
        for pod in pods:
            owner = (pod.metadata.labels or {}).get("batch.kubernetes.io/job-name") or \
                (pod.metadata.labels or {}).get("job-name")
            if owner:
                by_job.setdefault(owner, []).append(pod)
        out = []
        for job in jobs:
            labels = job.metadata.labels or {}
            annotations = job.metadata.annotations or {}
            revision = annotations.get(REVISION_ANNOTATION) or \
                ((job.spec.template.metadata.annotations or {}).get(REVISION_ANNOTATION)
                 if job.spec.template.metadata else None)
            job_pods = sorted(by_job.get(job.metadata.name, []), key=lambda p: p.metadata.creation_timestamp)
            out.append({
                "name": job.metadata.name,
                "app": labels.get(APP_LABEL),
                "run_id": labels.get(RUN_LABEL),
                "deployment_id": labels.get(DEPLOYMENT_LABEL),
                "revision": int(revision) if revision and revision.isdigit() else None,
                "scheduled_at": annotations.get("batch.kubernetes.io/cronjob-scheduled-timestamp"),
                "created_at": job.metadata.creation_timestamp,
                "started_at": job.status.start_time,
                "finished_at": job.status.completion_time,
                "outcome": self._job_outcome(job, job_pods),
                "pods": [p.metadata.name for p in job_pods],
            })
        return out

    @staticmethod
    def _job_outcome(job, pods: list) -> dict[str, Any] | None:
        """結果：{status, exit_code, reason, message}。還在跑 → None。
        拉不到 image、容器設定錯這種不會自己好的，直接當失敗（不然要等到 timeout）。"""
        last = pods[-1] if pods else None
        app_status = None
        if last is not None:
            app_status = next((c for c in last.status.container_statuses or [] if c.name == APP_CONTAINER), None)
        terminated = app_status.state.terminated if app_status and app_status.state else None
        if terminated is None and app_status and app_status.last_state:
            terminated = app_status.last_state.terminated
        exit_code = terminated.exit_code if terminated else None
        container_reason = terminated.reason if terminated else None
        for condition in job.status.conditions or []:
            if condition.status != "True":
                continue
            if condition.type == "Complete":
                return {"status": "SUCCEEDED", "exit_code": exit_code if exit_code is not None else 0,
                        "reason": None, "message": None}
            if condition.type == "Failed":
                if condition.reason == "DeadlineExceeded":
                    limit = job.spec.active_deadline_seconds
                    return {"status": "FAILED", "exit_code": exit_code, "reason": "DeadlineExceeded",
                            "message": f"ran longer than timeout_seconds ({limit}) and was stopped"}
                reason = container_reason or condition.reason or "Failed"
                # cgroup v2 上 k3s 偶爾把記憶體爆掉回報成 Error / 137（OOM 事件比結束事件晚到）：137 = 被 SIGKILL，
                # 最常見就是記憶體，所以照樣提示，但 reason 不改（不確定的事不寫成確定）。
                message = ("the container ran out of memory (raise spec.resources.memory)"
                           if reason == "OOMKilled" else
                           "exited with code 137: it was killed, most likely because it ran out of memory "
                           "(raise spec.resources.memory)" if exit_code == 137 else
                           f"exited with code {exit_code}" if exit_code is not None else condition.message)
                return {"status": "FAILED", "exit_code": exit_code, "reason": reason, "message": message}
        if last is not None:
            for status in last.status.init_container_statuses or []:
                done = status.state.terminated if status.state else None
                if status.name == "netguard" and done is not None and done.exit_code != 0:
                    return {"status": "FAILED", "exit_code": None, "reason": "NetworkIsolation",
                            "message": "network isolation could not be confirmed, so the job was not started"}
            waiting = app_status.state.waiting if app_status and app_status.state else None
            if waiting is not None and waiting.reason in _FATAL_WAITING:
                return {"status": "FAILED", "exit_code": None, "reason": waiting.reason,
                        "message": f"{_FATAL_WAITING[waiting.reason]}: {(waiting.message or '')[:300]}"}
        return None

    def job_log(self, pod_names: list[str]) -> tuple[str, bool]:
        """最後一個 Pod（重試時是最後一次）的 log 最後 `MAX_RUN_LOG_CHARS` 字。回 (log, 是否被截斷)。"""
        for pod_name in reversed(pod_names):
            try:
                text = self.core.read_namespaced_pod_log(
                    pod_name, self.namespace, container=APP_CONTAINER, tail_lines=MAX_RUN_LOG_LINES) or ""
            except ApiException:
                continue
            if text.startswith("unable to retrieve"):
                continue
            truncated = len(text) > MAX_RUN_LOG_CHARS or text.count("\n") >= MAX_RUN_LOG_LINES
            return text[-MAX_RUN_LOG_CHARS:], truncated
        return "", False

    def delete_job(self, job_name: str) -> None:
        try:
            self.batch.delete_namespaced_job(job_name, self.namespace, propagation_policy="Background")
        except ApiException as exc:
            if exc.status != 404:
                raise

    def active_job_deployments(self, app_name: str) -> set[str]:
        """這個 app 還在跑的 Job 用的是哪幾次部署的機密快照（清快照時要留著）。"""
        jobs = self.batch.list_namespaced_job(
            self.namespace, label_selector=f"{APP_LABEL}={app_name},{WORKLOAD_LABEL}=job").items
        return {(j.metadata.labels or {}).get(DEPLOYMENT_LABEL) for j in jobs
                if not j.status.completion_time and not any(
                    c.type == "Failed" and c.status == "True" for c in j.status.conditions or [])} - {None}

    def render_service(self, target: AppTarget) -> dict[str, Any]:
        return {
            "apiVersion": "v1", "kind": "Service",
            "metadata": {"name": resource_name(target.name), "namespace": self.namespace,
                         "labels": self._labels(target)},
            "spec": {
                "type": "ClusterIP",
                "selector": {APP_LABEL: target.name},
                "ports": [{"name": "http", "port": 80, "targetPort": "http", "protocol": "TCP"}],
            },
        }

    def host(self, app_name: str) -> str:
        return f"{app_name}.{self.domain}"

    def render_ingress(self, target: AppTarget) -> dict[str, Any]:
        name = resource_name(target.name)
        return {
            "apiVersion": "networking.k8s.io/v1", "kind": "Ingress",
            "metadata": {"name": name, "namespace": self.namespace, "labels": self._labels(target)},
            "spec": {
                "ingressClassName": self.ingress_class,
                "rules": [{"host": self.host(target.name), "http": {"paths": [{
                    "path": "/", "pathType": "Prefix",
                    "backend": {"service": {"name": name, "port": {"number": 80}}},
                }]}}],
            },
        }

    def _node_networks(self) -> list[ipaddress.IPv4Network]:
        """節點自己的 IP。k3s API（`10.43.0.1`）轉址後實際連到的是節點 IP:16443，
        網路規則比對的是轉址後的位址 —— 只擋 Service 網段擋不住（實測連得到）。kubelet 也在節點 IP 上。"""
        networks = []
        for node in self.core.list_node().items:
            for address in node.status.addresses or []:
                if address.type in ("InternalIP", "ExternalIP"):
                    try:
                        networks.append(ipaddress.IPv4Network(f"{address.address}/32"))
                    except ValueError:
                        continue
        return networks

    def render_egress(self, target: AppTarget, *, extra_deny: list[ipaddress.IPv4Network] = ()) -> dict[str, Any] | None:
        rules = target.spec.get("egress") or []
        if not rules:
            return None
        deny = [*self._deny, *extra_deny]
        egress: list[dict[str, Any]] = []
        for rule in rules:
            network = ipaddress.IPv4Network(rule["cidr"])
            if any(network.subnet_of(d) for d in deny):
                # 整條落在平台網段裡（API 擋得到的已經擋了；這裡是節點 IP 這種只有 k3s 知道的）。
                log.warning("egress rule %s of app %s is inside a platform network; dropped", network, target.name)
                continue
            # 比平台網段大的規則（例 0.0.0.0/0）把平台那段挖掉。
            excepted = [str(d) for d in deny if d.subnet_of(network)]
            peer: dict[str, Any] = {"ipBlock": {"cidr": str(network)}}
            if excepted:
                peer["ipBlock"]["except"] = excepted
            item: dict[str, Any] = {"to": [peer]}
            if rule.get("ports"):
                item["ports"] = [{"protocol": proto, "port": port}
                                 for port in rule["ports"] for proto in ("TCP", "UDP")]
            egress.append(item)
        if not egress:
            return None
        # 有開任何連出就一起開 DNS（只到叢集的 CoreDNS），不然只能寫 IP。
        egress.append(_DNS_EGRESS)
        return {
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": f"{resource_name(target.name)}-egress", "namespace": self.namespace,
                         "labels": self._labels(target)},
            "spec": {"podSelector": {"matchLabels": {APP_LABEL: target.name}},
                     "policyTypes": ["Egress"], "egress": egress},
        }

    # ── 專案內互連（specs/application.md〈專案內互連〉）──────────────────

    @staticmethod
    def _app_peers(names: set[str]) -> dict[str, Any]:
        """「這些 app 的 Pod」；`*` = 這個 namespace 裡平台管的全部 Pod。"""
        if "*" in names:
            return {"podSelector": {"matchLabels": {MANAGED_LABEL: "true"}}}
        return {"podSelector": {"matchExpressions": [
            {"key": APP_LABEL, "operator": "In", "values": sorted(names)}]}}

    def render_internal(self, callees: dict[str, list[str]]) -> list[dict[str, Any]]:
        """`callees`：被呼叫的 app → 它的 `spec.callers`（線上版本的）。兩種規則，缺一不可（namespace 預設兩個方向都擋）：

        - 被呼叫的一方 `app-<名稱>-callers`：只准列名的 app 連進它的 port。
        - 呼叫的一方 `internal-callers`：被列名的 app 可以連出到「被呼叫的 app 的 Pod」，加上 DNS（只到 CoreDNS），
          才能用 `http://app-<名稱>` 呼叫。沒參與互連的 app 不在這條裡，連外照舊全擋（含 DNS）。
        平台網段照樣擋：這裡開的只有同 namespace、平台管的 Pod。
        """
        policies = []
        everyone: set[str] = set()
        for callee, callers in sorted(callees.items()):
            if not callers:
                continue
            everyone |= set(callers)
            policies.append({
                "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                "metadata": {"name": f"{resource_name(callee)}-callers", "namespace": self.namespace,
                             "labels": {MANAGED_LABEL: "true", APP_LABEL: callee, KIND_LABEL: CALLERS_POLICY_KIND}},
                "spec": {
                    "podSelector": {"matchLabels": {APP_LABEL: callee}},
                    "policyTypes": ["Ingress"],
                    "ingress": [{"from": [self._app_peers(set(callers))],
                                 "ports": [{"protocol": "TCP", "port": "http"}]}],
                },
            })
        targets = {callee for callee, callers in callees.items() if callers}
        if everyone:
            caller_pods = self._app_peers(everyone)["podSelector"]
            policies.append({
                "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                "metadata": {"name": INTERNAL_POLICY, "namespace": self.namespace,
                             "labels": {MANAGED_LABEL: "true", KIND_LABEL: CALLERS_POLICY_KIND}},
                "spec": {
                    "podSelector": caller_pods,
                    "policyTypes": ["Egress"],
                    "egress": [{"to": [self._app_peers(targets)]}, _DNS_EGRESS],
                },
            })
        return policies

    def sync_internal(self, callees: dict[str, list[str]]) -> int:
        """把這個 namespace 的互連規則對齊 `callees`：該有的建 / 換，多的刪。回傳現在有幾條。"""
        desired = {p["metadata"]["name"]: p for p in self.render_internal(callees)}
        for body in desired.values():
            self._upsert(body, self.net.create_namespaced_network_policy,
                         self.net.replace_namespaced_network_policy)
        existing = self.net.list_namespaced_network_policy(
            self.namespace, label_selector=f"{KIND_LABEL}={CALLERS_POLICY_KIND}").items
        for policy in existing:
            if policy.metadata.name not in desired:
                self._delete(self.net.delete_namespaced_network_policy, policy.metadata.name)
        return len(desired)

    # ── image ──────────────────────────────────────────────────────────

    def node_platform(self) -> str:
        """節點的 `os/arch`（例 `linux/arm64`）。單節點；多節點時以第一個為準。"""
        nodes = self.core.list_node().items
        if not nodes:
            raise RolloutFailed("the k3s cluster has no nodes", stage="APPLY")
        info = nodes[0].status.node_info
        return f"{info.operating_system}/{info.architecture}"

    def ensure_pull_secret(self, host: str, docker_config_json: str) -> str:
        """建立或更新這個 registry 主機的 pull secret，回傳名稱。同主機的 Application 共用一份。

        只有節點拉 image 時用得到；Pod 本身拿不到（沒有掛進容器）。
        """
        name = "zentra-registry-" + re.sub(r"[^a-z0-9]+", "-", host.lower()).strip("-")
        body = {
            "apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/dockerconfigjson",
            "metadata": {"name": name, "namespace": self.namespace, "labels": {MANAGED_LABEL: "true"}},
            "stringData": {".dockerconfigjson": docker_config_json},
        }
        try:
            self._upsert(body, self.core.create_namespaced_secret, self.core.replace_namespaced_secret)
        except ApiException as exc:
            raise RolloutFailed(f"could not store the registry credentials in k3s: {exc.status} {_reason(exc)}",
                                stage="APPLY") from exc
        return name

    def ensure_env_secret(self, target: AppTarget, values: dict[str, str]) -> None:
        """這次部署的機密快照（key = 環境變數名）。已經有了（worker 重送）就沿用，不改：它是 immutable。"""
        body = {
            "apiVersion": "v1", "kind": "Secret", "type": "Opaque", "immutable": True,
            "metadata": {"name": env_secret_name(target.name, target.deployment_id), "namespace": self.namespace,
                         "labels": {**self._labels(target), KIND_LABEL: "env",
                                    DEPLOYMENT_LABEL: target.deployment_id}},
            "stringData": values,
        }
        try:
            self.core.create_namespaced_secret(self.namespace, body)
        except ApiException as exc:
            if exc.status != 409:
                raise RolloutFailed(f"could not store the secrets in k3s: {exc.status} {_reason(exc)}",
                                    stage="APPLY") from exc

    def prune_env_secrets(self, app_name: str, keep: set[str]) -> None:
        """刪掉這個 Application 用不到的機密快照（`keep` = 要留的部署 id；含 `*` = 這次全部留著）。
        失敗只記 log，下次再刪。"""
        if "*" in keep:
            return
        try:
            items = self.core.list_namespaced_secret(
                self.namespace, label_selector=f"{APP_LABEL}={app_name},{KIND_LABEL}=env").items
            for item in items:
                if (item.metadata.labels or {}).get(DEPLOYMENT_LABEL) not in keep:
                    self._delete(self.core.delete_namespaced_secret, item.metadata.name)
        except ApiException:
            log.exception("could not prune old secrets of app %s", app_name)

    # ── 套用 ───────────────────────────────────────────────────────────

    def apply(self, target: AppTarget, *, timeout_seconds: int) -> None:
        """把 target 寫進 k3s（不等它上線）。順序：網路規則 → Deployment → Service → Ingress（背景工作沒有後兩個）。"""
        name = resource_name(target.name)
        try:
            self.ensure_volume(target)
            egress = self.render_egress(target, extra_deny=self._node_networks())
            if egress is None:
                self._delete(self.net.delete_namespaced_network_policy, f"{name}-egress")
            else:
                self._upsert(egress, self.net.create_namespaced_network_policy,
                             self.net.replace_namespaced_network_policy)
            self._upsert(self.render_deployment(target, timeout_seconds=timeout_seconds),
                         self.apps.create_namespaced_deployment, self.apps.replace_namespaced_deployment)
            if target.is_worker:
                # 背景工作沒有 port，也就沒有 Service、網址。
                self._delete(self.net.delete_namespaced_ingress, name)
                self._delete(self.core.delete_namespaced_service, name)
                return
            # Service 的 clusterIP 是 k3s 指派、不能改，所以用 patch 不用整份取代。
            self._upsert(self.render_service(target), self.core.create_namespaced_service,
                         self.core.patch_namespaced_service)
            if target.spec.get("expose") == "public":
                self._upsert(self.render_ingress(target), self.net.create_namespaced_ingress,
                             self.net.replace_namespaced_ingress)
            else:
                self._delete(self.net.delete_namespaced_ingress, name)
        except ApiException as exc:
            raise RolloutFailed(f"k3s rejected the resources: {exc.status} {_reason(exc)}",
                                stage="APPLY") from exc

    def ensure_volume(self, target: AppTarget) -> None:
        """有硬碟就確保 PVC 在。已經有了就不動：local-path 不能改大小，大小由平台記帳。"""
        if not target.volume_gib:
            return
        body = {
            "apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": volume_claim_name(target.name), "namespace": self.namespace,
                         "labels": self._labels(target)},
            "spec": {"accessModes": ["ReadWriteOnce"],
                     "resources": {"requests": {"storage": f"{target.volume_gib}Gi"}}},
        }
        try:
            self.core.create_namespaced_persistent_volume_claim(self.namespace, body)
        except ApiException as exc:
            if exc.status != 409:
                raise

    def read_disk_meter(self) -> tuple[float, dict[tuple[str, str], int]] | None:
        """disk-meter 最近一次量到的結果：(量的時間 epoch 秒, {(namespace, PVC 名稱): bytes})。量不到回 None。

        disk-meter 每 5 分鐘在 stdout 印一行 JSON：`{"at": <epoch>, "kib": {"<目錄名>": <KiB>, ...}}`，
        目錄名是 local-path 取的 `pvc-<uid>_<namespace>_<PVC 名稱>`。
        """
        pods = self.core.list_namespaced_pod(DISK_METER_NAMESPACE, label_selector=DISK_METER_LABEL).items
        running = [pod for pod in pods if pod.status and pod.status.phase == "Running"]
        if not running:
            return None
        text = self.core.read_namespaced_pod_log(running[0].metadata.name, DISK_METER_NAMESPACE, tail_lines=5)
        for line in reversed((text or "").splitlines()):
            try:
                data = json.loads(line)
                at = float(data["at"])
                sizes = data["kib"]
            except (ValueError, KeyError, TypeError):
                continue
            usage: dict[tuple[str, str], int] = {}
            for directory, kib in sizes.items():
                parts = directory.split("_", 2)
                if len(parts) == 3 and parts[0].startswith("pvc-"):
                    usage[(parts[1], parts[2])] = int(kib) * 1024
            return at, usage
        return None

    def _upsert(self, body: dict, create, update) -> None:
        try:
            create(self.namespace, body)
        except ApiException as exc:
            if exc.status != 409:
                raise
            update(body["metadata"]["name"], self.namespace, body)

    def _delete(self, delete, name: str) -> None:
        try:
            delete(name, self.namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise

    # ── 等上線 ─────────────────────────────────────────────────────────

    def wait_rollout(self, target: AppTarget, *, timeout_seconds: int,
                     fail_fast: bool = True) -> dict[str, Any] | None:
        """等這次部署的 Pod 全部就緒、舊的收完。失敗拋 RolloutFailed（stage ROLLOUT / MCP）。

        `fail_fast`：看到拉不到 image、一直重啟、MCP 檢查一直不過就立刻判失敗。
        退回舊版時關掉 —— 舊 Pod 的重啟次數是以前累積的。
        回傳 MCP 檢查的摘要（`type = mcp` 且這次真的檢查過才有）。
        """
        name = resource_name(target.name)
        deadline = time.monotonic() + timeout_seconds
        mcp_failing: dict[str, float] = {}
        mcp_result: dict[str, Any] | None = None
        while True:
            deployment = self.apps.read_namespaced_deployment(name, self.namespace)
            if fail_fast:
                self._check_pods(target)
            if target.mcp_path:
                mcp_result = self._verify_mcp_pods(target, mcp_failing, fail_fast=fail_fast) or mcp_result
            status = deployment.status
            wanted = int(deployment.spec.replicas or 0)
            for condition in status.conditions or []:
                if (condition.type == "ReplicaFailure" and condition.status == "True"
                        and "exceeded quota" in (condition.message or "")):
                    # 專案上限擋下來了（api 部署前已經算過，會到這裡多半是上限剛被調低）。
                    raise RolloutFailed(
                        "the project's quota does not leave room for the new version: "
                        f"{condition.message}", stage="ROLLOUT", details={"reason": "PROJECT_QUOTA"})
                if condition.type == "Progressing" and condition.reason == "ProgressDeadlineExceeded":
                    raise RolloutFailed(
                        f"the new version did not become ready within {timeout_seconds} seconds",
                        stage="ROLLOUT", details=self._pod_details(target))
            if ((status.observed_generation or 0) >= (deployment.metadata.generation or 0)
                    and int(status.updated_replicas or 0) == wanted
                    and int(status.available_replicas or 0) == wanted
                    and int(status.replicas or 0) == wanted):
                return mcp_result
            if time.monotonic() >= deadline:
                raise RolloutFailed(
                    f"the new version did not become ready within {timeout_seconds} seconds",
                    stage="ROLLOUT", details=self._pod_details(target))
            time.sleep(2)

    # ── MCP 檢查 ───────────────────────────────────────────────────────

    def _verify_mcp_pods(self, target: AppTarget, failing: dict[str, float], *,
                         fail_fast: bool) -> dict[str, Any] | None:
        """這次部署裡健康檢查已經過、MCP 還沒過的 Pod：打一次，過了就放行。回傳最後一次通過的摘要。"""
        from apps.sandbox.mcp_probe import McpCheckFailed

        result = None
        for pod in self._pods(target):
            if not _containers_ready(pod) or _gate_passed(pod):
                continue
            pod_name = pod.metadata.name
            try:
                result = self.check_mcp(pod)
            except McpCheckFailed as exc:
                first = failing.setdefault(pod_name, time.monotonic())
                log.info("mcp check of pod %s not passing yet: %s", pod_name, exc)
                if fail_fast and time.monotonic() - first >= MCP_CHECK_GRACE_SECONDS:
                    raise RolloutFailed(
                        f"the new version passed its health check but does not speak MCP at "
                        f"{target.mcp_path}: {exc}", stage="MCP",
                        details={**self._pod_details(target), "mcp": exc.details}) from exc
                continue
            try:
                self._pass_gate(pod_name)
            except ApiException as exc:
                raise RolloutFailed(f"the MCP check passed but k3s refused to mark the pod ready: {exc.status} "
                                    f"{_reason(exc)} (does the worker role allow pods/status?)",
                                    stage="MCP") from exc
            failing.pop(pod_name, None)
        return result

    def check_mcp(self, pod) -> dict[str, Any]:
        """經過 API server 的 Pod proxy 對這個 Pod 做 MCP 檢查（Pod 還沒接流量也打得到）。"""
        from apps.sandbox import mcp_probe

        path = (pod.metadata.annotations or {}).get(MCP_PATH_ANNOTATION) or DEFAULT_MCP_PATH
        port = next((p.container_port for c in pod.spec.containers if c.name == APP_CONTAINER
                     for p in c.ports or [] if p.name == "http"), None)
        if port is None:
            raise mcp_probe.McpCheckFailed("the pod has no http port", step="connect")
        resource = f"/api/v1/namespaces/{self.namespace}/pods/{pod.metadata.name}:{port}/proxy{path}"

        def send(method: str, headers: dict[str, str], body: bytes | None) -> mcp_probe.Reply:
            _, url, all_headers, _, _ = self._api_client.param_serialize(
                method=method, resource_path=resource, header_params=dict(headers), auth_settings=["BearerToken"])
            try:
                raw = self._api_client.rest_client.pool_manager.request(
                    method, url, body=body, headers=all_headers, preload_content=False,
                    timeout=urllib3.Timeout(connect=5, read=15),
                    redirect=False, retries=False)
            except Exception as exc:  # noqa: BLE001 —— 連不上、逾時
                raise mcp_probe.McpCheckFailed(f"could not reach the pod: {type(exc).__name__}",
                                               step="connect") from exc
            headers_out = {k.lower(): v for k, v in raw.headers.items()}
            def close() -> None:
                raw.close()  # 不重用：SSE 可能沒讀完
                raw.release_conn()

            return mcp_probe.Reply(status=raw.status, headers=headers_out, chunks=raw.stream(16 * 1024),
                                   close=close)

        return mcp_probe.check(send, path=path)

    def _pass_gate(self, pod_name: str) -> None:
        from datetime import UTC, datetime

        self.core.patch_namespaced_pod_status(
            pod_name, self.namespace,
            {"status": {"conditions": [{
                "type": MCP_GATE, "status": "True", "reason": "McpCheckPassed",
                "message": "initialize and tools/list answered correctly",
                "lastTransitionTime": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }]}},
            _content_type="application/strategic-merge-patch+json")

    def pending_mcp_pods(self) -> list:
        """健康檢查過了、MCP 還沒過的 Pod（全部 MCP Application）。"""
        pods = self.core.list_namespaced_pod(self.namespace, label_selector=f"{TYPE_LABEL}=mcp").items
        return [pod for pod in pods if pod.metadata.deletion_timestamp is None
                and _containers_ready(pod) and not _gate_passed(pod)]

    def reconcile_mcp_gates(self, pods: list, live_deployments: set[str]) -> int:
        """部署之外冒出來的 MCP Pod（被重排、刪掉重建）補做檢查，過了才接流量。回傳放行了幾個。

        `live_deployments`：線上版本的部署 id。這些 Pod 是線上版本的替身，馬上檢查；
        其他的（部署中的新版本）留給 wait_rollout，除非健康檢查過了很久還沒人處理（worker 中途掛掉）。
        """
        from apps.sandbox.mcp_probe import McpCheckFailed

        passed = 0
        now = time.time()
        for pod in pods:
            deployment_id = (pod.metadata.labels or {}).get(DEPLOYMENT_LABEL)
            since = _containers_ready_since(pod)
            if deployment_id not in live_deployments and (since is None or now - since < MCP_RECONCILE_AFTER_SECONDS):
                continue
            try:
                self.check_mcp(pod)
            except McpCheckFailed as exc:
                log.warning("mcp check of pod %s failed; it stays out of traffic: %s", pod.metadata.name, exc)
                continue
            self._pass_gate(pod.metadata.name)
            passed += 1
            log.info("mcp check passed for pod %s; it now takes traffic", pod.metadata.name)
        return passed

    def _pods(self, target: AppTarget) -> list:
        return self.core.list_namespaced_pod(
            self.namespace, label_selector=f"{DEPLOYMENT_LABEL}={target.deployment_id}").items

    def _check_pods(self, target: AppTarget) -> None:
        for pod in self._pods(target):
            # 節點放不下（CPU / 記憶體預留滿了、Pod 數到頂）：k3s 會一直等有空位，不會自己好。
            # 等一小段（舊版收掉、別的部署結束可能騰出空位）還是放不下就判失敗，不要等到逾時。
            for condition in pod.status.conditions or []:
                if (condition.type == "PodScheduled" and condition.status == "False"
                        and condition.reason == "Unschedulable" and condition.last_transition_time is not None
                        and (datetime.now(timezone.utc) - condition.last_transition_time).total_seconds()
                        >= UNSCHEDULABLE_GRACE_SECONDS):
                    raise RolloutFailed(
                        "the cluster has no room for the new version (every node's CPU or memory is already "
                        f"reserved): {(condition.message or '')[:300]}",
                        stage="ROLLOUT", details={"reason": "NO_CAPACITY", **self._pod_details(target)})
            for status in pod.status.init_container_statuses or []:
                terminated = status.state.terminated if status.state else None
                if status.name == "netguard" and terminated is not None and terminated.exit_code != 0:
                    raise RolloutFailed("network isolation could not be confirmed, so the app was not started",
                                        stage="ROLLOUT", details=self._pod_details(target))
            for status in pod.status.container_statuses or []:
                waiting = status.state.waiting if status.state else None
                if waiting is not None and waiting.reason in _FATAL_WAITING:
                    raise RolloutFailed(
                        f"{_FATAL_WAITING[waiting.reason]}（{waiting.reason}）: {(waiting.message or '')[:300]}",
                        stage="ROLLOUT", details=self._pod_details(target))
                if int(status.restart_count or 0) >= MAX_RESTARTS_DURING_ROLLOUT:
                    message = (f"the worker exited {status.restart_count} times before it had kept running for "
                               f"{WORKER_STABLE_SECONDS} seconds; a worker must keep running"
                               if target.is_worker else
                               f"the container restarted {status.restart_count} times while starting")
                    raise RolloutFailed(message, stage="ROLLOUT", details=self._pod_details(target))

    def _pod_details(self, target: AppTarget) -> dict[str, Any]:
        """失敗時附上的線索：每個 Pod 的狀態、上次結束原因（例 OOMKilled）、最後幾行 log。"""
        pods = []
        for pod in self._pods(target)[:3]:
            app = next((s for s in pod.status.container_statuses or [] if s.name == APP_CONTAINER), None)
            last = app.last_state.terminated if app is not None and app.last_state else None
            waiting = app.state.waiting if app is not None and app.state else None
            pods.append({
                "pod": pod.metadata.name,
                "phase": pod.status.phase,
                "ready": bool(app and app.ready),
                "restarts": int(app.restart_count) if app else 0,
                "waiting": waiting.reason if waiting else None,
                "last_exit": None if last is None else {"code": last.exit_code, "reason": last.reason},
                "log_tail": self._log_tail(pod.metadata.name, previous=last is not None),
            })
        return {"pods": pods}

    def _log_tail(self, pod_name: str, *, previous: bool) -> str:
        """一直重啟的容器，「上一次」的 log 常常已經被換掉（實測回 `unable to retrieve…`）；
        不帶 previous 時 k3s 會給最近一次結束的那份。所以先讀目前的，沒有才讀上一次的。"""
        for prev in ((False, True) if previous else (False,)):
            try:
                text = self.core.read_namespaced_pod_log(
                    pod_name, self.namespace, container=APP_CONTAINER, previous=prev, tail_lines=20) or ""
            except ApiException:
                continue
            if text.strip() and not text.startswith("unable to retrieve"):
                return text[-2000:]
        return ""

    # ── 查看（狀態、log、用量）────────────────────────────────────────

    def status(self, app_name: str) -> dict[str, Any]:
        """k3s 上現在的樣子：副本數、每個 Pod、最近的警告。沒部署過就是空的。"""
        name = resource_name(app_name)
        try:
            deployment = self.apps.read_namespaced_deployment(name, self.namespace)
            dstatus = deployment.status
            counts = {"replicas": int(deployment.spec.replicas or 0),
                      "ready_replicas": int(dstatus.ready_replicas or 0),
                      "updated_replicas": int(dstatus.updated_replicas or 0)}
        except ApiException as exc:
            if exc.status != 404:
                raise
            counts = {"replicas": 0, "ready_replicas": 0, "updated_replicas": 0}
        pods = self.core.list_namespaced_pod(self.namespace, label_selector=f"{APP_LABEL}={app_name}").items
        replica_sets = self.apps.list_namespaced_replica_set(
            self.namespace, label_selector=f"{APP_LABEL}={app_name}").items
        # 只用 `app-<name>-` 當前綴會撞到名字較長的其他 app（`app-<name>-x-…`），所以用這個 app 的
        # ReplicaSet 名稱（帶雜湊）當前綴：已經被收掉的 Pod（例 剛才失敗那版）的警告也找得到。
        rs_names = {rs.metadata.name for rs in replica_sets}
        prefixes = tuple(f"{rs}-" for rs in rs_names)
        names = {name} | rs_names | {pod.metadata.name for pod in pods}
        events = [e for e in self.core.list_namespaced_event(self.namespace, field_selector="type=Warning").items
                  if e.involved_object and (e.involved_object.name in names
                                            or (prefixes and e.involved_object.name.startswith(prefixes)))]
        events.sort(key=lambda e: _event_time(e) or "", reverse=True)
        return {
            **counts,
            "pods": [self._pod_status(pod) for pod in sorted(pods, key=lambda p: p.metadata.name)],
            "events": [{
                "type": e.type, "reason": e.reason, "message": (e.message or "")[:1000],
                "object": f"{e.involved_object.kind}/{e.involved_object.name}",
                "count": int(e.count or 1), "last_seen": _event_time(e),
            } for e in events[:20]],
        }

    @staticmethod
    def _pod_status(pod) -> dict[str, Any]:
        app = next((s for s in pod.status.container_statuses or [] if s.name == APP_CONTAINER), None)
        last = app.last_state.terminated if app is not None and app.last_state else None
        waiting = app.state.waiting if app is not None and app.state else None
        running = app.state.running if app is not None and app.state else None
        revision = (pod.metadata.annotations or {}).get(REVISION_ANNOTATION)
        return {
            "pod": pod.metadata.name,
            "revision": int(revision) if revision and revision.isdigit() else None,
            "deployment_id": (pod.metadata.labels or {}).get(DEPLOYMENT_LABEL),
            "phase": pod.status.phase,
            "ready": bool(app and app.ready),
            "restarts": int(app.restart_count) if app else 0,
            "waiting": waiting.reason if waiting else None,
            "last_exit": None if last is None else {"code": last.exit_code, "reason": last.reason},
            "started_at": _iso(running.started_at) if running else None,
            # MCP 檢查：null = 這個 Pod 不用檢查（不是 mcp 類型）。
            "mcp_ready": _gate_passed(pod) if (pod.metadata.labels or {}).get(TYPE_LABEL) == "mcp" else None,
        }

    def logs(self, app_name: str, *, tail: int, since_seconds: int | None, previous: bool,
             pod: str | None = None) -> list[dict[str, Any]] | None:
        """每個 Pod 最後 `tail` 行（帶時間戳）。指定的 `pod` 不屬於這個 app → None。"""
        pods = self.core.list_namespaced_pod(self.namespace, label_selector=f"{APP_LABEL}={app_name}").items
        pods.sort(key=lambda p: p.metadata.name)
        if pod is not None:
            pods = [p for p in pods if p.metadata.name == pod]
            if not pods:
                return None
        out = []
        for item in pods[:MAX_LOG_PODS]:
            revision = (item.metadata.annotations or {}).get(REVISION_ANNOTATION)
            entry: dict[str, Any] = {"pod": item.metadata.name, "previous": previous,
                                     "revision": int(revision) if revision and revision.isdigit() else None,
                                     "text": "", "truncated": False, "error": None}
            try:
                kwargs: dict[str, Any] = {"container": APP_CONTAINER, "previous": previous,
                                          "tail_lines": tail, "timestamps": True}
                if since_seconds:
                    kwargs["since_seconds"] = since_seconds
                text = self.core.read_namespaced_pod_log(item.metadata.name, self.namespace, **kwargs) or ""
                entry["truncated"] = len(text) > MAX_LOG_CHARS
                entry["text"] = text[-MAX_LOG_CHARS:]
            except ApiException as exc:
                # 例 容器還沒啟動、previous 但沒有上一次。
                entry["error"] = _reason(exc) or f"k3s returned {exc.status}"
            out.append(entry)
        return out

    def usage(self, app_name: str) -> dict[str, Any]:
        """每個 Pod 的 app 容器現在用了多少 CPU / 記憶體（k3s 內建的 metrics-server，約每 15 秒更新），
        和它的上限比。剛起來的 Pod 還沒有數字（null）。叢集沒有 metrics-server → `error`。"""
        pods = self.core.list_namespaced_pod(self.namespace, label_selector=f"{APP_LABEL}={app_name}").items
        pods.sort(key=lambda p: p.metadata.name)
        error = None
        measured: dict[str, dict[str, str]] = {}
        try:
            result = self.custom.list_namespaced_custom_object(
                "metrics.k8s.io", "v1beta1", self.namespace, "pods", label_selector=f"{APP_LABEL}={app_name}")
            for item in result.get("items", []):
                for container in item.get("containers", []):
                    if container.get("name") == APP_CONTAINER:
                        measured[item["metadata"]["name"]] = container.get("usage") or {}
        except ApiException as exc:
            if exc.status not in (404, 503):
                raise
            error = "METRICS_UNAVAILABLE"
        out = []
        for pod in pods:
            app = next((c for c in pod.spec.containers if c.name == APP_CONTAINER), None)
            limits = (app.resources.limits or {}) if app is not None and app.resources else {}
            cpu_limit = _cpu_millicores(limits["cpu"]) if limits.get("cpu") else None
            memory_limit = _mebibytes(limits["memory"]) if limits.get("memory") else None
            used = measured.get(pod.metadata.name)
            cpu = _cpu_millicores(used["cpu"]) if used and used.get("cpu") else None
            memory = _mebibytes(used["memory"]) if used and used.get("memory") else None
            revision = (pod.metadata.annotations or {}).get(REVISION_ANNOTATION)
            out.append({
                "pod": pod.metadata.name,
                "revision": int(revision) if revision and revision.isdigit() else None,
                "phase": pod.status.phase,
                "cpu_millicores": None if cpu is None else round(cpu, 1),
                "memory_mib": None if memory is None else round(memory, 1),
                "cpu_limit_millicores": cpu_limit,
                "memory_limit_mib": memory_limit,
                "cpu_percent": round(100 * cpu / cpu_limit, 1) if cpu is not None and cpu_limit else None,
                "memory_percent": round(100 * memory / memory_limit, 1) if memory is not None and memory_limit else None,
            })
        return {"pods": out, "error": error}

    # ── 收掉 ───────────────────────────────────────────────────────────

    def teardown(self, app_name: str) -> None:
        """收掉這個 Application 的所有 k3s 資源。冪等。"""
        name = resource_name(app_name)
        self._delete(self.net.delete_namespaced_ingress, name)
        self._delete(self.core.delete_namespaced_service, name)
        try:
            self.apps.delete_namespaced_deployment(name, self.namespace, propagation_policy="Background")
        except ApiException as exc:
            if exc.status != 404:
                raise
        self._delete(self.batch.delete_namespaced_cron_job, name)
        for job in self.batch.list_namespaced_job(self.namespace, label_selector=f"{APP_LABEL}={app_name}").items:
            self.delete_job(job.metadata.name)
        self._delete(self.net.delete_namespaced_network_policy, f"{name}-egress")
        self._delete(self.net.delete_namespaced_network_policy, f"{name}-callers")
        self.prune_env_secrets(app_name, keep=set())
        # 硬碟最後刪：k3s 會等用它的 Pod 都結束才真的刪（local-path 連資料一起清掉）。
        self._delete(self.core.delete_namespaced_persistent_volume_claim, volume_claim_name(app_name))


_CPU_UNITS = {"n": 1e-6, "u": 1e-3, "m": 1.0, "": 1000.0}
_MEMORY_UNITS = {"": 1 / 2**20, "k": 1e3 / 2**20, "M": 1e6 / 2**20, "G": 1e9 / 2**20,
                 "Ki": 1 / 1024, "Mi": 1.0, "Gi": 1024.0, "Ti": 1024.0 ** 2}


def _cpu_millicores(quantity: str) -> float:
    """k3s 的 CPU 量：`123456789n` / `250m` / `1.5` → 毫核。"""
    match = re.fullmatch(r"([0-9.]+)([num]?)", quantity)
    if not match:
        raise ValueError(f"unexpected cpu quantity {quantity!r}")
    return float(match.group(1)) * _CPU_UNITS[match.group(2)]


def _mebibytes(quantity: str) -> float:
    """k3s 的記憶體量：`51904Ki` / `512Mi` / `1G` / 位元組 → MiB。"""
    match = re.fullmatch(r"([0-9.]+)(Ki|Mi|Gi|Ti|k|M|G)?", quantity)
    if not match:
        raise ValueError(f"unexpected memory quantity {quantity!r}")
    return float(match.group(1)) * _MEMORY_UNITS[match.group(2) or ""]


def _condition(pod, kind: str):
    return next((c for c in pod.status.conditions or [] if c.type == kind), None)


def _containers_ready(pod) -> bool:
    condition = _condition(pod, "ContainersReady")
    return condition is not None and condition.status == "True"


def _containers_ready_since(pod) -> float | None:
    condition = _condition(pod, "ContainersReady")
    if condition is None or condition.status != "True" or condition.last_transition_time is None:
        return None
    return condition.last_transition_time.timestamp()


def _gate_passed(pod) -> bool:
    condition = _condition(pod, MCP_GATE)
    return condition is not None and condition.status == "True"


def _event_time(event) -> str | None:
    value = event.last_timestamp or event.event_time or event.first_timestamp or event.metadata.creation_timestamp
    return _iso(value)


def _reason(exc: ApiException) -> str:
    """k3s 的錯誤 body 是 JSON，取 message 就好，不要把整串原文丟給使用者。"""
    import json

    try:
        return json.loads(exc.body or "{}").get("message") or exc.reason or ""
    except (ValueError, AttributeError):
        return exc.reason or ""
