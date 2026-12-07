"""每張表一個 frozen dataclass。純資料，不 import 任何 driver。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, ClassVar, Mapping, Self


class RowMixin:
    COLUMNS: ClassVar[tuple[str, ...]]
    TABLE: ClassVar[str]

    @classmethod
    def from_row(cls, mapping: Mapping[str, Any]) -> Self:
        return cls(**{name: mapping[name] for name in cls.COLUMNS})

    @classmethod
    def returning(cls) -> str:
        return ", ".join(cls.COLUMNS)


@dataclass(frozen=True, slots=True)
class Agent(RowMixin):
    TABLE: ClassVar[str] = "agents"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "owner_id", "name", "description",
        "created_at", "updated_at", "deleted_at",
    )
    id: uuid.UUID
    owner_id: uuid.UUID | None
    name: str
    description: str | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


@dataclass(frozen=True, slots=True)
class AgentVersion(RowMixin):
    TABLE: ClassVar[str] = "agent_versions"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "agent_id", "semver", "source_type", "image_ref", "image_digest",
        "version_id", "image_platform", "image_size_bytes", "runtime_contract",
        "manifest", "entrypoints", "status", "error", "validation_payload",
        "build_claimed_at", "builder_task_id", "created_at", "published_at",
        "superseded_at",
    )
    id: uuid.UUID
    agent_id: uuid.UUID
    semver: str
    source_type: str
    image_ref: str
    image_digest: str
    version_id: str
    image_platform: str | None
    image_size_bytes: int | None
    runtime_contract: str | None
    manifest: Any
    entrypoints: Any
    status: str
    error: Any
    validation_payload: Any
    build_claimed_at: datetime | None
    builder_task_id: str | None
    created_at: datetime
    published_at: datetime | None
    superseded_at: datetime | None


@dataclass(frozen=True, slots=True)
class Run(RowMixin):
    TABLE: ClassVar[str] = "runs"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "agent_id", "agent_version_id", "owner_id", "status", "trigger",
        "entrypoint", "celery_task_id", "sandbox_id", "input", "output", "error",
        "usage", "timeout_seconds", "api_key_id", "mcp_key_id", "session_id", "container_id",
        "created_at", "started_at", "finished_at", "result_received_at",
    )
    id: uuid.UUID
    agent_id: uuid.UUID
    agent_version_id: uuid.UUID | None
    owner_id: str | None
    status: str
    trigger: str
    entrypoint: str
    celery_task_id: str | None
    sandbox_id: str | None
    input: Any
    output: Any
    error: Any
    usage: Any
    timeout_seconds: int
    api_key_id: uuid.UUID | None
    mcp_key_id: uuid.UUID | None
    session_id: uuid.UUID | None
    container_id: uuid.UUID | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    result_received_at: datetime | None


@dataclass(frozen=True, slots=True)
class RunEvent(RowMixin):
    TABLE: ClassVar[str] = "run_events"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "seq", "run_id", "type", "event_id", "terminal",
        "published_at", "payload", "ts",
    )
    seq: int
    run_id: uuid.UUID
    type: str
    event_id: uuid.UUID
    terminal: bool
    published_at: datetime | None
    payload: Any
    ts: datetime


@dataclass(frozen=True, slots=True)
class LlmCall(RowMixin):
    TABLE: ClassVar[str] = "llm_calls"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "run_id", "model", "input_tokens", "output_tokens", "cost_usd",
        "latency_ms", "status_code", "error", "credential_source", "created_at",
    )
    id: uuid.UUID
    run_id: uuid.UUID
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    latency_ms: int | None
    status_code: int | None
    error: str | None
    credential_source: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AgentLlmCredential(RowMixin):
    TABLE: ClassVar[str] = "agent_llm_credentials"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "agent_id", "ciphertext", "last_four", "base_url", "default_model",
        "created_at", "updated_at",
    )
    agent_id: uuid.UUID
    ciphertext: str
    last_four: str
    base_url: str | None
    default_model: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AgentContainer(RowMixin):
    TABLE: ClassVar[str] = "agent_containers"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "agent_id", "agent_version_id", "container_id", "status",
        "inflight_runs", "started_at", "last_health_at", "restart_count",
        "error", "created_at",
        "restart_window_started_at", "restarts_in_window", "last_died_at", "last_death_reason",
    )
    id: uuid.UUID
    agent_id: uuid.UUID
    agent_version_id: uuid.UUID
    container_id: str | None
    status: str
    inflight_runs: int
    started_at: datetime | None
    last_health_at: datetime | None
    restart_count: int
    error: str | None
    created_at: datetime
    restart_window_started_at: datetime | None
    restarts_in_window: int
    last_died_at: datetime | None
    last_death_reason: str | None


@dataclass(frozen=True, slots=True)
class AgentApiKey(RowMixin):
    TABLE: ClassVar[str] = "agent_api_keys"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "agent_id", "name", "key_hash", "key_prefix",
        "created_at", "last_used_at", "revoked_at",
    )
    id: uuid.UUID
    agent_id: uuid.UUID
    name: str
    key_hash: str
    key_prefix: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None


@dataclass(frozen=True, slots=True)
class McpKey(RowMixin):
    TABLE: ClassVar[str] = "mcp_keys"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "name", "key_hash", "key_prefix",
        "created_at", "last_used_at", "revoked_at", "manage_applications", "application_projects",
    )
    id: uuid.UUID
    name: str
    key_hash: str
    key_prefix: str
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    #: 開了才多出管理 Application 的 MCP 工具。
    manage_applications: bool
    #: 管理工具只碰得到這幾個專案（名稱）；None = 全部。
    application_projects: list[str] | None


@dataclass(frozen=True, slots=True)
class AgentSettings(RowMixin):
    TABLE: ClassVar[str] = "agent_settings"
    COLUMNS: ClassVar[tuple[str, ...]] = ("agent_id", "config", "created_at", "updated_at")
    agent_id: uuid.UUID
    config: Any
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AgentSecret(RowMixin):
    TABLE: ClassVar[str] = "agent_secrets"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "agent_id", "name", "ciphertext", "last_four", "created_at", "updated_at",
    )
    agent_id: uuid.UUID
    name: str
    ciphertext: str
    last_four: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AgentEgressRule(RowMixin):
    TABLE: ClassVar[str] = "agent_egress_rules"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "rule_id", "agent_id", "host", "methods", "path_prefix",
        "auth_secret_name", "auth_header", "description", "created_at", "updated_at",
    )
    rule_id: uuid.UUID
    agent_id: uuid.UUID
    host: str
    methods: list[str]
    path_prefix: str | None
    auth_secret_name: str | None
    auth_header: str | None
    description: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class AgentEmailSender(RowMixin):
    TABLE: ClassVar[str] = "agent_email_sender"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "agent_id", "smtp_host", "smtp_port", "username", "from_address",
        "password_secret_name", "allowed_recipients", "created_at", "updated_at",
    )
    agent_id: uuid.UUID
    smtp_host: str
    smtp_port: int
    username: str
    from_address: str
    password_secret_name: str
    allowed_recipients: list[str]
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class EgressCall(RowMixin):
    TABLE: ClassVar[str] = "egress_calls"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "call_id", "run_id", "agent_id", "kind", "rule_id", "method", "host",
        "path", "status_code", "request_bytes", "response_bytes", "latency_ms",
        "error", "created_at",
    )
    call_id: uuid.UUID
    run_id: uuid.UUID
    agent_id: uuid.UUID
    kind: str
    rule_id: uuid.UUID | None
    method: str | None
    host: str
    path: str
    status_code: int | None
    request_bytes: int
    response_bytes: int
    latency_ms: int | None
    error: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Application(RowMixin):
    TABLE: ClassVar[str] = "applications"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "name", "type", "description", "spec", "live_revision_id",
        "deleting_at", "created_at", "updated_at", "schedule_paused_at", "project_id",
        "volume_gib", "volume_used_bytes", "volume_measured_at",
    )
    id: uuid.UUID
    name: str
    type: str
    description: str | None
    spec: Any
    live_revision_id: uuid.UUID | None
    deleting_at: datetime | None
    created_at: datetime
    updated_at: datetime
    #: 排程工作暫停排程的時間；null = 沒暫停。手動執行不受影響。
    schedule_paused_at: datetime | None
    #: 屬於哪個專案（projects）。不能改。
    project_id: uuid.UUID
    #: 硬碟大小（GiB，平台記帳用）；None = 沒有硬碟。硬碟屬於 Application，不屬於某個版本。
    volume_gib: int | None = None
    #: 最近一次量到的實際用量（worker 每 5 分鐘量一次）；None = 還沒量到。
    volume_used_bytes: int | None = None
    volume_measured_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ApplicationRevision(RowMixin):
    TABLE: ClassVar[str] = "application_revisions"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "application_id", "number", "image_ref", "image_digest", "spec",
        "spec_hash", "platforms", "created_at",
    )
    id: uuid.UUID
    application_id: uuid.UUID
    number: int
    image_ref: str
    image_digest: str
    spec: Any
    spec_hash: str
    platforms: Any
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ApplicationDeployment(RowMixin):
    TABLE: ClassVar[str] = "application_deployments"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "application_id", "revision_id", "previous_revision_id", "status",
        "error", "idempotency_key", "request_hash", "actor", "requested_image",
        "created_at", "started_at", "finished_at", "mcp_check",
    )
    id: uuid.UUID
    application_id: uuid.UUID
    revision_id: uuid.UUID
    previous_revision_id: uuid.UUID | None
    status: str
    error: Any
    idempotency_key: str | None
    request_hash: str
    actor: str
    requested_image: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    mcp_check: Any


@dataclass(frozen=True, slots=True)
class RegistryCredential(RowMixin):
    TABLE: ClassVar[str] = "registry_credentials"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "host", "username", "ciphertext", "last_four", "created_at", "updated_at",
    )
    id: uuid.UUID
    host: str
    username: str
    ciphertext: str
    last_four: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ApplicationSecret(RowMixin):
    TABLE: ClassVar[str] = "application_secrets"
    COLUMNS: ClassVar[tuple[str, ...]] = ("application_id", "name", "ciphertext", "created_at", "updated_at")
    application_id: uuid.UUID
    name: str
    ciphertext: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ApplicationRun(RowMixin):
    """排程工作的一次執行。k3s 的 Job 跑完會被收掉，這裡是長期紀錄（含 log 尾巴）。"""

    TABLE: ClassVar[str] = "application_runs"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "application_id", "revision_id", "deployment_id", "trigger", "status", "rerun_of",
        "job_name", "actor", "idempotency_key", "scheduled_at", "created_at", "started_at", "finished_at",
        "exit_code", "reason", "message", "log_tail", "log_truncated",
    )
    id: uuid.UUID
    application_id: uuid.UUID
    revision_id: uuid.UUID | None
    deployment_id: uuid.UUID | None
    trigger: str
    status: str
    rerun_of: uuid.UUID | None
    job_name: str
    actor: str | None
    idempotency_key: str | None
    scheduled_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    reason: str | None
    message: str | None
    log_tail: str | None
    log_truncated: bool


@dataclass(frozen=True, slots=True)
class ApplicationDeleteRequest(RowMixin):
    """AI（MCP）申請刪除 Application；人在 Console 同意才刪。"""

    TABLE: ClassVar[str] = "application_delete_requests"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "application_id", "status", "reason", "requested_by", "mcp_key_id",
        "created_at", "expires_at", "decided_at", "decided_by",
    )
    id: uuid.UUID
    application_id: uuid.UUID
    status: str
    reason: str | None
    requested_by: str
    mcp_key_id: uuid.UUID | None
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by: str | None


@dataclass(frozen=True, slots=True)
class AccessToken(RowMixin):
    """管理者發的限定權限 token（specs/api.md〈認證〉）。"""

    TABLE: ClassVar[str] = "access_tokens"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "name", "role", "applications", "token_hash", "token_prefix",
        "created_by", "created_at", "expires_at", "last_used_at", "revoked_at", "projects",
    )
    id: uuid.UUID
    name: str
    role: str
    #: 只能碰這幾個 Application（名稱）；None = 全部。
    applications: list[str] | None
    token_hash: str
    token_prefix: str
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None
    #: 只能碰這幾個專案（名稱）裡的 Application；None = 不限。和 applications 二選一。
    projects: list[str] | None


@dataclass(frozen=True, slots=True)
class Project(RowMixin):
    """Application 的分組（specs/application.md〈Project〉）。"""

    TABLE: ClassVar[str] = "projects"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "name", "description", "namespace", "cpu_millis", "memory_mib", "max_applications",
        "created_at", "updated_at", "storage_gib",
    )
    id: uuid.UUID
    name: str
    description: str | None
    #: k3s namespace；None = 平台預設的 APPS_NAMESPACE（default 專案）。
    namespace: str | None
    #: 上限；None = 不限。
    cpu_millis: int | None
    memory_mib: int | None
    max_applications: int | None
    created_at: datetime
    updated_at: datetime
    #: 硬碟總量上限（GiB）；None = 不限。
    storage_gib: int | None = None


@dataclass(frozen=True, slots=True)
class AuditEvent(RowMixin):
    """一筆操作紀錄（specs/api.md〈操作紀錄〉）。"""

    TABLE: ClassVar[str] = "audit_events"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "created_at", "source", "actor", "access_token_id", "mcp_key_id", "action",
        "method", "path", "application_name", "status_code", "outcome", "error_code",
    )
    id: uuid.UUID
    created_at: datetime
    source: str
    actor: str
    access_token_id: uuid.UUID | None
    mcp_key_id: uuid.UUID | None
    action: str
    method: str | None
    path: str | None
    application_name: str | None
    status_code: int | None
    outcome: str
    error_code: str | None


ALL_ROWS: tuple[type[RowMixin], ...] = (
    Agent, AgentVersion, Run, RunEvent, LlmCall, AgentLlmCredential,
    AgentContainer, AgentApiKey, AgentSettings, AgentSecret,
    AgentEgressRule, AgentEmailSender, EgressCall,
    Application, ApplicationRevision, ApplicationDeployment, RegistryCredential, ApplicationSecret,
    ApplicationRun, ApplicationDeleteRequest, AccessToken, AuditEvent, Project,
)


@dataclass(frozen=True, slots=True)
class User(RowMixin):
    """一個人（specs/api.md〈使用者〉）。"""

    TABLE: ClassVar[str] = "users"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "email", "name", "password_hash", "is_admin", "created_by", "created_at", "updated_at",
        "last_login_at", "disabled_at",
    )
    id: uuid.UUID
    email: str
    name: str
    password_hash: str
    is_admin: bool
    created_by: str
    created_at: datetime
    updated_at: datetime
    last_login_at: datetime | None
    disabled_at: datetime | None


@dataclass(frozen=True, slots=True)
class UserLink(RowMixin):
    """管理者產生的一次性連結：邀請或重設密碼。"""

    TABLE: ClassVar[str] = "user_links"
    COLUMNS: ClassVar[tuple[str, ...]] = (
        "id", "kind", "email", "user_id", "is_admin", "projects", "created_by", "created_at", "expires_at",
        "used_at", "revoked_at",
    )
    id: uuid.UUID
    kind: str
    email: str
    user_id: uuid.UUID | None
    is_admin: bool
    #: [{"project": 名稱, "role": "read" | "deploy"}]
    projects: Any
    created_by: str
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None
    revoked_at: datetime | None
