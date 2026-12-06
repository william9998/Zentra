"""k3s 版的沙盒 driver（`SANDBOX_DRIVER=k3s`，見 deploy/k3s/README.md）。

和 DockerSandboxDriver 同一個介面，差別在「誰管容器」：

  · 發布檢查、一次性 Run → 一個 Pod（`restartPolicy: Never`），跑完由 worker 刪掉。
  · 常駐容器 → 一個版本一個 Deployment，k3s 負責健康檢查與重啟，KEDA 負責數量
    （`apps/sandbox/drivers/k3s_resident.py`）。

## 安全設定（每一條都對應 Docker 模式的一層，漏一條就是漏洞）

| Docker 模式                 | 這裡                                                              |
|-----------------------------|-------------------------------------------------------------------|
| internal network            | namespace 的 NetworkPolicy：全部拒絕，只准連出到 gateway          |
|                             | + init container `netguard`：確認規則已生效才啟動 agent           |
| 沒有任何憑證                | `automountServiceAccountToken: false`、`enableServiceLinks: false` |
| uid 65534、cap_drop ALL     | 同，另有 namespace 的 Pod Security `restricted` 擋漏設            |
| no-new-privileges           | `allowPrivilegeEscalation: false`、seccomp `RuntimeDefault`       |
| read_only + tmpfs           | `readOnlyRootFilesystem` + 記憶體型 emptyDir（不能 noexec）       |
| mem 2g / 2 CPU / pids 256   | limits 2Gi / 2；pids 由 kubelet `pod-max-pids=256`                |
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlparse

from kubernetes import client as k8s
from kubernetes import config as k8s_config
from kubernetes.client.rest import ApiException

from apps.sandbox.drivers.base import (
    DriverCapabilities,
    ImageMetadata,
    ImagePullError,
    OCI_RUNTIME_EXECUTABLE,
    SandboxCreateError,
    SandboxExit,
    SandboxHandle,
    SandboxMode,
    SandboxSpec,
)
from apps.sandbox.drivers.registry import RegistryInspector

log = logging.getLogger(__name__)

MANAGED_LABEL = "zentra.io/managed"
ROLE_LABEL = "zentra.io/role"
RESOURCE_LABEL = "zentra.io/resource-id"
AGENT_LABEL = "zentra.io/agent-id"
VERSION_LABEL = "zentra.io/version-id"
AGENT_CONTAINER = "agent"
HEALTH_PORT = 8080
#: 收尾上限：長輪詢 25 秒 + Run 上限 900 秒 + 緩衝（specs/runtime.md `serve`）。
SERVE_GRACE_SECONDS = 960
#: netguard 最多等網路規則生效多久。
NETGUARD_SECONDS = 60

#: 這些狀態代表 Pod 不會自己好起來，不必等到 timeout。
_FATAL_WAITING = {
    "ErrImagePull": "PULL", "ImagePullBackOff": "PULL", "InvalidImageName": "PULL",
    "ErrImageNeverPull": "PULL", "CreateContainerConfigError": "SANDBOX",
    "CreateContainerError": "SANDBOX", "RunContainerError": "SANDBOX",
}


def _host_port(address: str) -> tuple[str, int]:
    host, _, port = address.rpartition(":")
    return host, int(port)


def _gateway_host_port(gateway_url: str) -> tuple[str, int]:
    parsed = urlparse(gateway_url)
    return parsed.hostname or "", parsed.port or (443 if parsed.scheme == "https" else 80)


def _memory(value: str) -> str:
    """`2g` → `2Gi`（SandboxSpec 用 Docker 的寫法）。"""
    value = value.strip().lower()
    for suffix, unit in (("g", "Gi"), ("m", "Mi"), ("k", "Ki")):
        if value.endswith(suffix):
            return value[: -len(suffix)] + unit
    return value


class K3sSandboxDriver:
    def __init__(
        self,
        *,
        kubeconfig: str,
        namespace: str,
        isolation_probe: str,
        netguard_image: str,
        registry: RegistryInspector | None = None,
        registry_factory=None,
    ) -> None:
        api_client = k8s_config.new_client_from_config(config_file=kubeconfig)
        self.core = k8s.CoreV1Api(api_client)
        self.apps = k8s.AppsV1Api(api_client)
        self.custom = k8s.CustomObjectsApi(api_client)
        self.namespace = namespace
        self._isolation_probe = _host_port(isolation_probe)
        self._netguard_image = netguard_image
        self._registry = registry
        #: 需要節點平台才能建 RegistryInspector；第一次用到時才問 k3s。
        self._registry_factory = registry_factory

    # ── image ──────────────────────────────────────────────────────────

    def node_platform(self) -> str:
        nodes = self.core.list_node().items
        if not nodes:
            raise ImagePullError("the k3s cluster has no nodes")
        info = nodes[0].status.node_info
        return f"{info.operating_system}/{info.architecture}"

    def _inspector(self) -> RegistryInspector:
        if self._registry is None:
            self._registry = self._registry_factory(self.node_platform())
        return self._registry

    async def prepare_image(self, image_ref: str) -> ImageMetadata:
        # 不在這裡 pull：節點的 containerd 建 Pod 時自己拉。這裡只確認 image 合格。
        return await asyncio.to_thread(lambda: self._inspector().inspect(image_ref))

    async def inspect_image(self, image_ref: str) -> ImageMetadata:
        return await self.prepare_image(image_ref)

    async def remove_image(self, image_ref: str) -> None:
        # 節點上的 image 快取由 kubelet 的 image GC 回收；registry 的 manifest 另外刪。
        return None

    # ── Pod 規格 ───────────────────────────────────────────────────────

    def labels(self, spec: SandboxSpec) -> dict[str, str]:
        return {MANAGED_LABEL: "true", ROLE_LABEL: spec.role, RESOURCE_LABEL: spec.resource_id}

    def pod_spec(self, spec: SandboxSpec, *, env: list[dict] | None = None) -> dict[str, Any]:
        """一個 agent Pod 的 spec。發布檢查、一次性 Run、常駐 Deployment 共用這一份。"""
        serve = spec.mode is SandboxMode.SERVE
        gateway_host, gateway_port = _gateway_host_port(spec.env["ZENTRA_GATEWAY_URL"])
        probe_host, probe_port = self._isolation_probe
        locked_down = {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "runAsUser": 65534,
            "runAsGroup": 65534,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        }
        agent: dict[str, Any] = {
            "name": AGENT_CONTAINER,
            "image": spec.image_ref,
            "imagePullPolicy": "IfNotPresent",
            "command": [OCI_RUNTIME_EXECUTABLE],
            "args": [spec.mode.value],
            # 只有平台給的 ZENTRA_*（SandboxSpec 已驗過是精確集合）。
            "env": env if env is not None else [{"name": k, "value": v} for k, v in spec.env.items()],
            "resources": {
                "limits": {"memory": _memory(spec.mem_limit), "cpu": str(spec.nano_cpus // 1_000_000_000)},
                "requests": {"memory": "128Mi", "cpu": "50m"},
            },
            "securityContext": locked_down,
            "volumeMounts": [{"name": "workspace", "mountPath": "/workspace"}],
        }
        if serve:
            agent["ports"] = [{"name": "health", "containerPort": HEALTH_PORT, "protocol": "TCP"}]
            probe = {"httpGet": {"path": "/healthz", "port": HEALTH_PORT}, "timeoutSeconds": 3}
            # 啟動最多給 60 秒（Python SDK 載入 LangGraph 要幾秒）；之後每 10 秒一次，連續 3 次失敗就換掉。
            agent["startupProbe"] = {**probe, "periodSeconds": 2, "failureThreshold": 30}
            # 健康檢查失敗才換掉時只給 5 秒收尾：卡死的程式處理不了 SIGTERM，照 Pod 的 960 秒
            # 會白等 16 分鐘（實測踩過）。正常縮減、換版仍然用 Pod 的 960 秒做完手上的 Run。
            agent["livenessProbe"] = {**probe, "periodSeconds": 10, "failureThreshold": 3,
                                      "terminationGracePeriodSeconds": 5}
        netguard = {
            "name": "netguard",
            "image": self._netguard_image,
            "imagePullPolicy": "IfNotPresent",
            "command": ["sh", "-c", (
                f"i=0; until ! nc -z -w 2 {probe_host} {probe_port} && nc -z -w 2 {gateway_host} {gateway_port}; "
                f"do i=$((i+1)); [ $i -ge {NETGUARD_SECONDS * 2} ] && "
                "{ echo 'netguard: network isolation is not in effect' >&2; exit 1; }; sleep 0.5; done"
            )],
            "resources": {"limits": {"memory": "16Mi", "cpu": "100m"}, "requests": {"memory": "8Mi", "cpu": "10m"}},
            "securityContext": locked_down,
        }
        return {
            "restartPolicy": "Always" if serve else "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": SERVE_GRACE_SECONDS if serve else 5,
            "securityContext": {
                "runAsNonRoot": True, "runAsUser": 65534, "runAsGroup": 65534,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "initContainers": [netguard],
            "containers": [agent],
            "volumes": [{"name": "workspace",
                         "emptyDir": {"medium": "Memory", "sizeLimit": _memory(spec.workspace_size)}}],
        }

    # ── 一次性 Pod（發布檢查、一次性 Run）──────────────────────────────

    async def create(self, spec: SandboxSpec) -> SandboxHandle:
        if spec.mode is SandboxMode.SERVE:
            # 常駐容器是 Deployment，由 k3s_resident 管，不經過這裡。
            raise SandboxCreateError("k3s mode runs resident containers as Deployments", retryable=False)
        name = f"zentra-{spec.role}-{spec.resource_id}".lower()
        body = {
            "apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": name, "namespace": self.namespace, "labels": self.labels(spec)},
            "spec": self.pod_spec(spec),
        }

        def _create() -> None:
            try:
                self.core.create_namespaced_pod(self.namespace, body)
            except ApiException as exc:
                if exc.status == 409:            # 重送的任務：先清掉上一個再建
                    self._delete_pod(name)
                    self._wait_gone(name)
                    self.core.create_namespaced_pod(self.namespace, body)
                else:
                    raise

        try:
            await asyncio.to_thread(_create)
        except ApiException as exc:
            stage = "INSPECT" if spec.mode is SandboxMode.VALIDATE else "SANDBOX"
            raise SandboxCreateError(
                f"failed to create {spec.role} pod: {exc.status} {exc.reason}",
                stage=stage, retryable=spec.mode is SandboxMode.RUN) from exc
        log.info("%s pod created resource_id=%s pod=%s", spec.role, spec.resource_id, name)
        return SandboxHandle(id=name, name=name)

    async def wait(self, handle: SandboxHandle, timeout: float) -> SandboxExit:
        return await asyncio.to_thread(self._wait, handle, timeout)

    def _wait(self, handle: SandboxHandle, timeout: float) -> SandboxExit:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                pod = self.core.read_namespaced_pod(handle.id, self.namespace)
            except ApiException as exc:
                if exc.status == 404:
                    return SandboxExit(exit_code=-1, logs="pod disappeared before it finished")
                raise
            phase = pod.status.phase
            init = next(iter(pod.status.init_container_statuses or []), None)
            if init is not None and init.state.terminated and init.state.terminated.exit_code != 0:
                logs = self._logs(handle.id, container="netguard", tail=20)
                self._delete_pod(handle.id)
                raise SandboxCreateError(f"network isolation could not be confirmed: {logs.strip()}")
            for status in (pod.status.init_container_statuses or []) + (pod.status.container_statuses or []):
                waiting = status.state.waiting if status.state else None
                if waiting is not None and waiting.reason in _FATAL_WAITING:
                    stage = _FATAL_WAITING[waiting.reason]
                    message = f"{waiting.reason}: {(waiting.message or '')[:300]}"
                    self._delete_pod(handle.id)
                    if stage == "PULL":
                        raise ImagePullError(f"k3s could not pull the image: {message}")
                    raise SandboxCreateError(f"k3s could not start the container: {message}")
            if phase in ("Succeeded", "Failed"):
                agent = next((s for s in pod.status.container_statuses or [] if s.name == AGENT_CONTAINER), None)
                terminated = agent.state.terminated if agent is not None and agent.state else None
                code = terminated.exit_code if terminated is not None else -1
                return SandboxExit(exit_code=int(code), logs=self._logs(handle.id))
            if time.monotonic() >= deadline:
                logs = self._logs(handle.id)
                self._delete_pod(handle.id)
                return SandboxExit(exit_code=-1, timed_out=True, logs=logs)
            time.sleep(1)

    async def logs(self, handle: SandboxHandle, tail: int = 200) -> str:
        return await asyncio.to_thread(self._logs, handle.id, AGENT_CONTAINER, tail)

    def _logs(self, pod_name: str, container: str = AGENT_CONTAINER, tail: int = 200) -> str:
        try:
            return self.core.read_namespaced_pod_log(
                pod_name, self.namespace, container=container, tail_lines=tail) or ""
        except ApiException:
            return ""

    async def destroy(self, handle: SandboxHandle) -> None:
        await asyncio.to_thread(self._delete_pod, handle.id)

    def _delete_pod(self, name: str) -> None:
        try:
            self.core.delete_namespaced_pod(name, self.namespace, grace_period_seconds=0)
        except ApiException as exc:
            if exc.status != 404:
                raise

    def _wait_gone(self, name: str, timeout: float = 30) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self.core.read_namespaced_pod(name, self.namespace)
            except ApiException as exc:
                if exc.status == 404:
                    return
                raise
            time.sleep(0.5)

    # ── 常駐容器：一個版本 = Secret + Deployment + KEDA ScaledObject ─────────
    #
    # 數量交給 KEDA：它每 `polling_seconds` 問 app「這個版本有多少 Run（排隊 + 執行中）」，
    # 需要的容器數 = ceil(Run 數 / 每個容器的名額)，0 到 `max_replicas`；
    # 沒有 Run 持續 `idle_seconds` 就縮到 0。健康檢查與重啟交給 k3s（`/healthz`）。

    def ensure_resident(
        self,
        spec: SandboxSpec,
        *,
        agent_id: str,
        version_id: str,
        scaling_url: str,
        per_pod: int,
        max_replicas: int,
        idle_seconds: int,
        polling_seconds: int = 5,
    ) -> str:
        """建立或更新這個版本的常駐容器組。回傳名稱（Deployment / Secret / ScaledObject 同名）。

        token 放 Secret，Pod 用 `secretKeyRef` 讀：Deployment 本身不含 token，
        而 KEDA 問 app 時也用同一把（只能讀這個版本自己的工作量）。
        token 換了（重啟）→ Pod 範本的註記跟著換 → k3s 逐一換掉舊 Pod，舊 Pod 收到 SIGTERM 會先做完手上的 Run。
        """
        import hashlib

        if spec.mode is not SandboxMode.SERVE:
            raise ValueError("ensure_resident needs a SERVE spec")
        name = f"zentra-serve-{spec.resource_id}".lower()
        token = spec.env["ZENTRA_CONTAINER_TOKEN"]
        labels = {**self.labels(spec), AGENT_LABEL: agent_id, VERSION_LABEL: version_id}
        env = [
            {"name": k, "value": v} if k != "ZENTRA_CONTAINER_TOKEN"
            else {"name": k, "valueFrom": {"secretKeyRef": {"name": name, "key": k}}}
            for k, v in spec.env.items()
        ]
        secret = {
            "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
            "metadata": {"name": name, "namespace": self.namespace, "labels": labels},
            "stringData": {"ZENTRA_CONTAINER_TOKEN": token},
        }
        deployment = {
            "apiVersion": "apps/v1", "kind": "Deployment",
            "metadata": {"name": name, "namespace": self.namespace, "labels": labels},
            "spec": {
                # 由 KEDA 決定；新建時給 1，第一筆 Run 不用等 KEDA 下一輪。
                "replicas": 1,
                "selector": {"matchLabels": {RESOURCE_LABEL: spec.resource_id}},
                # 換版（重啟）時先起新的再收舊的；舊的收尾最多 960 秒，不會中斷手上的 Run。
                "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
                "template": {
                    "metadata": {
                        "labels": labels,
                        "annotations": {"zentra.io/token-hash": hashlib.sha256(token.encode()).hexdigest()[:16]},
                    },
                    "spec": self.pod_spec(spec, env=env),
                },
            },
        }
        auth = {
            "apiVersion": "keda.sh/v1alpha1", "kind": "TriggerAuthentication",
            "metadata": {"name": name, "namespace": self.namespace, "labels": labels},
            "spec": {"secretTargetRef": [{"parameter": "token", "name": name, "key": "ZENTRA_CONTAINER_TOKEN"}]},
        }
        scaled = {
            "apiVersion": "keda.sh/v1alpha1", "kind": "ScaledObject",
            "metadata": {"name": name, "namespace": self.namespace, "labels": labels},
            "spec": {
                "scaleTargetRef": {"name": name},
                "minReplicaCount": 0,
                "maxReplicaCount": max_replicas,
                "pollingInterval": polling_seconds,
                "cooldownPeriod": idle_seconds,
                "triggers": [{
                    "type": "metrics-api",
                    "metadata": {
                        "url": scaling_url, "valueLocation": "load", "format": "json",
                        "targetValue": str(per_pod), "activationTargetValue": "0",
                        "authMode": "bearer",
                    },
                    "authenticationRef": {"name": name},
                }],
            },
        }
        self._apply(secret, self.core.create_namespaced_secret, self.core.replace_namespaced_secret)
        self._apply(deployment, self.apps.create_namespaced_deployment, self._patch_deployment)
        for body, plural in ((auth, "triggerauthentications"), (scaled, "scaledobjects")):
            self._apply_custom(body, plural)
        log.info("resident deployment applied name=%s version=%s", name, version_id)
        return name

    def _apply(self, body: dict, create, replace) -> None:
        name = body["metadata"]["name"]
        try:
            create(self.namespace, body)
        except ApiException as exc:
            if exc.status != 409:
                raise
            replace(name, self.namespace, body)

    def _patch_deployment(self, name: str, namespace: str, body: dict) -> None:
        # 不碰 replicas：那是 KEDA 的。只換 Pod 範本（token、image 不變，註記變 → 滾動更新）。
        self.apps.patch_namespaced_deployment(name, namespace, {"spec": {"template": body["spec"]["template"]}})

    def _apply_custom(self, body: dict, plural: str) -> None:
        name = body["metadata"]["name"]
        try:
            self.custom.create_namespaced_custom_object("keda.sh", "v1alpha1", self.namespace, plural, body)
        except ApiException as exc:
            if exc.status != 409:
                raise
            current = self.custom.get_namespaced_custom_object("keda.sh", "v1alpha1", self.namespace, plural, name)
            body["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
            self.custom.replace_namespaced_custom_object("keda.sh", "v1alpha1", self.namespace, plural, name, body)

    def remove_resident(self, name: str) -> None:
        """收掉一組常駐容器。Pod 收到 SIGTERM 後會先做完手上的 Run（最多 960 秒）。冪等。"""
        for plural in ("scaledobjects", "triggerauthentications"):
            try:
                self.custom.delete_namespaced_custom_object("keda.sh", "v1alpha1", self.namespace, plural, name)
            except ApiException as exc:
                if exc.status != 404:
                    raise
        for delete in (self.apps.delete_namespaced_deployment, self.core.delete_namespaced_secret):
            try:
                delete(name, self.namespace, propagation_policy="Background")
            except ApiException as exc:
                if exc.status != 404:
                    raise

    def resident_status(self, name: str) -> dict | None:
        """這組容器現在的樣子。Deployment 不存在回 None。

        `pods` 每項：name、phase、ready、restarts、waiting（例 CrashLoopBackOff）、
        last_exit（上次結束的 exit code、原因、時間）、terminating。
        """
        try:
            deployment = self.apps.read_namespaced_deployment(name, self.namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        resource_id = deployment.metadata.labels.get(RESOURCE_LABEL, "")
        pods = self.core.list_namespaced_pod(self.namespace, label_selector=f"{RESOURCE_LABEL}={resource_id}").items
        result = []
        for pod in pods:
            agent = next((c for c in pod.status.container_statuses or [] if c.name == AGENT_CONTAINER), None)
            last = agent.last_state.terminated if agent is not None and agent.last_state else None
            waiting = agent.state.waiting if agent is not None and agent.state else None
            result.append({
                "name": pod.metadata.name,
                "phase": pod.status.phase,
                "ready": bool(agent and agent.ready),
                "restarts": int(agent.restart_count) if agent else 0,
                "waiting": waiting.reason if waiting else None,
                "last_exit": None if last is None else {
                    "code": last.exit_code, "reason": last.reason,
                    "finished_at": last.finished_at.isoformat() if last.finished_at else None,
                },
                "terminating": pod.metadata.deletion_timestamp is not None,
                "started_at": pod.status.start_time.isoformat() if pod.status.start_time else None,
            })
        return {"replicas": int(deployment.spec.replicas or 0),
                "ready": int(deployment.status.ready_replicas or 0), "pods": result}

    def pod_logs(self, pod_name: str, *, previous: bool = False, tail: int = 100) -> str:
        try:
            return self.core.read_namespaced_pod_log(
                pod_name, self.namespace, container=AGENT_CONTAINER, previous=previous, tail_lines=tail) or ""
        except ApiException:
            return ""

    # Docker 模式的存活檢查用這兩個；k3s 模式那段由 k3s 負責，不會呼叫到。
    async def inspect_container(self, docker_id: str) -> dict:
        return {"State": {"Running": False, "ExitCode": None}}

    async def container_logs(self, docker_id: str, tail: int = 100) -> str:
        return await asyncio.to_thread(self._logs, docker_id, AGENT_CONTAINER, tail)

    async def capabilities(self) -> DriverCapabilities:
        return DriverCapabilities(
            driver="k3s",
            l1_network_isolation=True,      # NetworkPolicy + netguard（只有這一層，見 README）
            l2_kernel_isolation=False,
            l3_resource_limits=True,
            l4_filesystem_isolation=True,   # 根目錄唯讀；/workspace 不能 noexec
            l5_sdk_interception=False,
        )
