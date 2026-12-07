"""Pydantic request/response schemas for API contract v0.3.1.

**欄位名不准自創。** 契約要改 → 開 SPEC-QUESTION，不要在這裡偷加欄位。
"""

import ipaddress
import re
from datetime import datetime
from typing import Annotated, Any, Literal

from uuid import UUID

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from apps.api.enums import (
    AccessTokenRole, AgentSourceType, AgentVersionStatus, ApplicationType, AuditOutcome, DeleteRequestStatus, DeploymentStatus, ErrorCode, EventType,
    JobRunStatus,
    JobRunTrigger,
)


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunConfig(StrictRequest):
    timeout_seconds: int = Field(default=900, ge=1, le=900, strict=True)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CreateRunRequest(StrictRequest):
    entrypoint: str = "default"
    input: dict[str, Any]
    version: str | None = None
    config: RunConfig = Field(default_factory=RunConfig)


class CreateRunResponse(BaseModel):
    run_id: str
    agent_id: str
    agent_version: str
    status: str
    created_at: datetime
    events_url: str


class RunResponse(BaseModel):
    run_id: str
    agent_id: str
    agent_version: str
    status: str
    trigger: str
    input: dict[str, Any]
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    usage: dict[str, Any] | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunSummary(BaseModel):
    run_id: str
    agent_id: str
    #: Agent 名稱。**跟 id 一起給** —— 只有 id 的話列表要人肉比對 UUID，
    #: 只有名稱的話又跳不到那個 Agent。兩個都要。
    agent_name: str
    agent_version: str
    status: str
    trigger: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RunListResponse(BaseModel):
    items: list[RunSummary]
    next_cursor: str | None


class CreateAgentRequest(StrictRequest):
    name: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    description: str | None = Field(default=None, max_length=4000)


class UpdateAgentRequest(StrictRequest):
    name: str | None = Field(default=None, min_length=1, max_length=255,
                             pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    description: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="after")
    def not_empty(self):
        if not self.model_fields_set:
            raise ValueError("at least one metadata field is required")
        return self


class AgentSummary(BaseModel):
    agent_id: str
    name: str
    description: str | None
    latest_published_version: str | None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CreateAgentResponse(BaseModel):
    agent_id: str
    name: str
    description: str | None
    latest_published_version: str | None
    created_at: datetime


class AgentEndpoints(BaseModel):
    rest: str
    openapi: str


class AgentDetail(AgentSummary):
    endpoints: AgentEndpoints


class AgentListResponse(BaseModel):
    items: list[AgentSummary]
    next_cursor: str | None


def parse_image_ref(value: str) -> tuple[str, str]:
    if value.count("@") != 1:
        raise ValueError("image_ref must contain exactly one digest separator")
    repository, digest = value.split("@", 1)
    if not repository or "/" not in repository or repository != repository.lower():
        raise ValueError("image_ref must contain a canonical lowercase repository")
    if any(char.isspace() for char in repository) or ":" in repository.rsplit("/", 1)[-1]:
        raise ValueError("image_ref must not contain a tag")
    prefix, separator, hex_digest = digest.partition(":")
    if separator != ":" or prefix != "sha256" or len(hex_digest) != 64:
        raise ValueError("image_ref must use a complete sha256 digest")
    if any(char not in "0123456789abcdef" for char in hex_digest):
        raise ValueError("image_ref digest must be lowercase hexadecimal")
    return repository, digest


class CreateAgentVersionRequest(StrictRequest):
    semver: str = Field(min_length=1, max_length=64,
                        pattern=r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
    image_ref: str = Field(min_length=1, max_length=2048)

    @field_validator("image_ref")
    @classmethod
    def canonical_image_ref(cls, value: str) -> str:
        parse_image_ref(value)
        return value


class ImageArtifact(BaseModel):
    image_ref: str
    digest: str
    platform: str | None
    size_bytes: int | None
    runtime_contract: str | None


class AgentVersionResponse(BaseModel):
    agent_version_id: str
    semver: str
    version_id: str
    source_type: AgentSourceType
    artifact: ImageArtifact
    status: AgentVersionStatus
    error: dict[str, Any] | None
    created_at: datetime
    manifest: dict[str, Any] | None = None
    entrypoints: list[dict[str, Any]] | None = None


class AgentVersionListResponse(BaseModel):
    items: list[AgentVersionResponse]
    next_cursor: str | None


# ---- Internal Gateway（沙盒專用，不對外）----

class BootstrapResponse(BaseModel):
    run_id: str
    entrypoint: str
    input: dict[str, Any]
    manifest: dict[str, Any]
    #: 這個 Agent 沒指定 model 時要用哪個（憑證設定 → 平台預設）。
    #: **平台算好再送進沙盒** —— SDK 自己猜一個的話，使用者在 Console 上設的值
    #: 永遠到不了，而且「沒生效」看起來跟「生效了」一模一樣。
    default_model: str = ""
    #: ZEN-019：§2.6 的設定，**原封不動**。
    #: **頂層欄位，不得合併進 `manifest`**（契約 §4.1 第 1 點）——
    #: manifest 是版本的不可變內容，把可變設定攪進去會讓 P5 在 runtime
    #: 這一側失去實體。SDK 的 `ctx.config` 讀這個欄位。
    config: dict[str, Any] = Field(default_factory=dict)
    #: ZEN-019：排序後的機密名字。**沒有值、沒有長度、沒有尾四碼。**
    #: 給名字是為了讓 agent 能 fail fast 說出「缺 SMTP_PASSWORD」。
    secret_names: list[str] = Field(default_factory=list)


class ValidationPayload(StrictRequest):
    valid: bool
    runtime_contract: str
    manifest: dict[str, Any] | None
    entrypoints: list[dict[str, Any]] | None
    error: dict[str, Any] | None

    @model_validator(mode="after")
    def complete_validation(self):
        if self.valid:
            if self.runtime_contract != "zentra.image/v1":
                raise ValueError("runtime_contract must be zentra.image/v1")
            if self.manifest is None or not self.entrypoints or self.error is not None:
                raise ValueError("valid payload requires manifest and entrypoints only")
        else:
            if self.manifest is not None or self.entrypoints is not None or self.error is None:
                raise ValueError("invalid payload requires only an error")
            if self.error.get("code") != ErrorCode.BUILD_FAILED:
                raise ValueError("validation error code must be BUILD_FAILED")
        # 容器可以用任何語言寫（specs/runtime.md），不能假設它跑過 Python SDK 的檢查，
        # 所以入口的形狀在平台這側完整再驗一次。
        names: set[str] = set()
        for entrypoint in self.entrypoints or []:
            required = {"name", "description", "input_schema", "output_schema"}
            if not isinstance(entrypoint, dict) or set(entrypoint) != required:
                raise ValueError("entrypoint shape is invalid")
            if not isinstance(entrypoint["name"], str) or not entrypoint["name"]:
                raise ValueError("entrypoint name must be a non-empty string")
            if not isinstance(entrypoint["description"], str) or not entrypoint["description"]:
                raise ValueError("entrypoint description must be a non-empty string")
            if entrypoint["name"] in names:
                raise ValueError("entrypoint names must be unique")
            names.add(entrypoint["name"])
            for key in ("input_schema", "output_schema"):
                schema = entrypoint[key]
                if not isinstance(schema, dict) or schema.get("type") != "object":
                    raise ValueError(f"{key} must be an object JSON Schema")
                try:
                    Draft202012Validator.check_schema(schema)
                except SchemaError as exc:
                    raise ValueError(f"{key} is not a valid JSON Schema: {exc.message}") from exc
        return self


class SandboxEvent(BaseModel):
    event_id: UUID
    type: EventType
    payload: dict[str, Any]

    @field_validator("event_id")
    @classmethod
    def uuid_version(cls, value: UUID) -> UUID:
        if value.version != 7:
            raise ValueError("event_id must be UUID v7")
        return value

    @field_validator("type")
    @classmethod
    def sandbox_event_type(cls, value: EventType) -> EventType:
        if value == EventType.RUN_STATUS:
            raise ValueError("run.status is reserved for the worker")
        return value


class SandboxResult(BaseModel):
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    usage: dict[str, Any] | None

    @model_validator(mode="after")
    def complete_result(self):
        if (self.output is None) == (self.error is None):
            raise ValueError("provide either output or error")
        if self.error is not None:
            ErrorCode(self.error.get("code"))
        return self


class SetAgentLlmCredentialRequest(BaseModel):
    """註冊或覆寫一個 Agent 的 LLM 憑證（ZEN-012）。

    **覆寫會立刻對該 Agent 的所有版本生效** —— 憑證綁 Agent 不綁版本（ADR-0011）。
    """

    api_key: str = Field(min_length=8, max_length=512,
                         description="供應商金鑰。寫進去就讀不出來了。")
    base_url: str | None = Field(
        default=None, max_length=2048,
        description="OpenAI 相容端點。省略則用平台預設。金鑰與端點通常是一組的。",
    )
    default_model: str | None = Field(
        default=None, max_length=128,
        description="這個 Agent 沒指定 model 時用哪個。省略則用平台預設。",
    )


class AgentLlmCredentialResponse(BaseModel):
    """**永遠不含金鑰**，連密文都沒有。`last_four` 是唯一的線索。"""

    configured: bool
    last_four: str | None = None
    base_url: str | None = None
    default_model: str | None = None
    updated_at: datetime | None = None


class IssueAgentApiKeyRequest(StrictRequest):
    """發一把新的下游 key（ZEN-015）。"""

    name: str = Field(
        min_length=1, max_length=128,
        description="給人看的名字，例如下游應用名。撤銷時靠它認出是哪一把。",
    )


class AgentApiKeyResponse(BaseModel):
    """**不含 key 本身**。`key_prefix` 只是辨識用的前幾碼。"""

    key_id: str
    agent_id: str
    name: str
    key_prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class IssuedAgentApiKeyResponse(AgentApiKeyResponse):
    """建立時的回應，**唯一一次**看得到明文。

    平台只存雜湊，所以這個值遺失了就只能重發一把。這是刻意的。
    """

    key: str


class AgentApiKeyListResponse(BaseModel):
    """含已撤銷的 key —— 歷史用量還掛在它們身上。"""

    items: list[AgentApiKeyResponse]


class CreateMcpKeyRequest(StrictRequest):
    """發一把 MCP key，並勾選它看得到的 Agent。"""

    name: str = Field(min_length=1, max_length=128,
                      description="給人看的名字，例如對端 AI 平台名。")
    agent_ids: list[str] = Field(default_factory=list, max_length=200)
    #: 開了，這把 key 多出管理 Application 的工具（部署、回滾…；刪除只能申請）。
    manage_applications: bool = False
    #: 管理工具只碰得到這幾個專案；省略 = 全部。
    application_projects: list[Annotated[str, Field(pattern=r"^[a-z]([a-z0-9-]{0,28}[a-z0-9])?$")]] | None = Field(
        default=None, min_length=1, max_length=50)


class SetMcpKeyPermissionsRequest(StrictRequest):
    """這把 key 能不能管理 Application。下一次 `tools/list` 就生效。"""

    manage_applications: bool
    #: 管理工具只碰得到這幾個專案；省略或 null = 全部。
    application_projects: list[Annotated[str, Field(pattern=r"^[a-z]([a-z0-9-]{0,28}[a-z0-9])?$")]] | None = Field(
        default=None, min_length=1, max_length=50)


class SetMcpKeyAgentsRequest(StrictRequest):
    """整份取代這把 key 的勾選。"""

    agent_ids: list[str] = Field(max_length=200)


class McpKeyResponse(BaseModel):
    """**不含 key 本身**。`agent_ids` 只含仍存在的 Agent。"""

    key_id: str
    name: str
    key_prefix: str
    agent_ids: list[str]
    manage_applications: bool = False
    #: 管理工具只碰得到這幾個專案；null = 全部。
    application_projects: list[str] | None = None
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


class IssuedMcpKeyResponse(McpKeyResponse):
    """建立時的回應，**唯一一次**看得到明文。"""

    key: str


class McpKeyListResponse(BaseModel):
    """含已撤銷的 key —— 歷史 Run 還掛在它們身上。"""

    endpoint: str
    items: list[McpKeyResponse]


class UsageTotals(BaseModel):
    """與契約 §1 的 Run `usage` 同一個形狀，所以前端只要會讀一種。"""

    llm_calls: int
    input_tokens: int
    output_tokens: int
    #: 十進位字串，不是 float。這是帳，浮點誤差會變成對不起來的數字。
    cost_usd: str


class UsageByKey(UsageTotals):
    """`key_id` 為 null 代表 Console 發起、沒有歸戶的用量 —— 那一列要留著。"""

    key_id: str | None = None
    name: str | None = None
    key_prefix: str | None = None


class UsageByModel(UsageTotals):
    model: str


class AgentUsageResponse(BaseModel):
    """三種切面一次回。除錯時它們是一起看的，拆成三次往返只是把拼裝推給前端。"""

    totals: UsageTotals
    by_key: list[UsageByKey]
    by_model: list[UsageByModel]


class LlmCallSummary(BaseModel):
    """一次 LLM 呼叫。帶著 `run_id` 與 `api_key_id`，所以查到哪筆錯就能直接跳過去。"""

    call_id: str
    run_id: str
    run_status: str
    api_key_id: str | None = None
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: str
    latency_ms: int | None = None
    status_code: int | None = None
    error: str | None = None
    credential_source: str
    created_at: datetime


class LlmCallListResponse(BaseModel):
    items: list[LlmCallSummary]
    #: 無下一頁為 null。**key 一定在**（契約 §0），不然前端只能靠它在不在去猜。
    next_cursor: str | None = None


class AgentContainerPod(BaseModel):
    """k3s 模式下一組常駐容器裡的一個 Pod（ZEN-015）。"""

    name: str
    phase: str | None = None          # Pending | Running | Succeeded | Failed
    ready: bool
    restarts: int
    waiting: str | None = None        # 例 ContainerCreating、CrashLoopBackOff
    terminating: bool = False         # 收到 SIGTERM，正在做完手上的 Run
    last_exit_code: int | None = None
    last_exit_reason: str | None = None
    started_at: datetime | None = None


class AgentContainerResponse(BaseModel):
    """常駐容器的狀態（ZEN-015）。

    `restart_count` 刻意回給使用者：一直重啟的容器是壞掉了，
    而那件事在畫面上看起來跟「剛啟動」一模一樣，沒有這個數字分不出來。
    """

    container_id: str
    agent_id: str
    agent_version: str
    status: str                 # STARTING | READY | UNHEALTHY | STOPPED | FAILED
    inflight_runs: int
    max_concurrent_runs: int
    restart_count: int
    started_at: datetime | None = None
    last_health_at: datetime | None = None
    error: str | None = None
    #: `docker`：一列就是一個容器。`k3s`：一列是一組，實際幾個由 KEDA 決定，見 `pods`。
    driver: str = "docker"
    #: 以下只有 k3s 模式、而且這組正在服務時才有。快照最多慢幾秒，看 `observed_at`。
    max_replicas: int | None = None
    replicas: int | None = None
    ready_replicas: int | None = None
    pods: list[AgentContainerPod] | None = None
    observed_at: datetime | None = None


class AgentContainerListResponse(BaseModel):
    items: list[AgentContainerResponse]


class StartAgentContainerRequest(StrictRequest):
    """省略 `version` 就用最新的 `PUBLISHED`。"""

    version: str | None = None


# ---- ZEN-019：per-agent 設定、機密、對外能力（api-contract §2.6–§2.10）----


class AgentConfigRequest(StrictRequest):
    """`PUT /v1/agents/{id}/config` —— **整份取代**（§2.6）。

    body 必須是 `{"config": {...}}`，**不是裸物件**：留這一層是為了之後要加
    `updated_by` 之類的欄位時不必改形狀。
    """

    config: dict[str, Any] = Field(
        description="原封不動送進沙盒 ctx.config 的 JSON。**這裡不是放密碼的地方**，"
                    "那是 §2.7 的機密。",
    )


class AgentConfigResponse(BaseModel):
    """`config` 這個 key 一定在，不會是 `null`。未設定過時是 `{}` 且 `updated_at: null`。"""

    config: dict[str, Any]
    updated_at: datetime | None


class SetAgentSecretRequest(StrictRequest):
    """`PUT /v1/agents/{id}/secrets/{name}`（§2.7）。名字在路徑上，值在 body。"""

    value: str = Field(min_length=1, max_length=4096,
                       description="寫進去就讀不出來了。沙盒只拿得到名字。")


class AgentSecretResponse(BaseModel):
    """**永遠不含明文，連密文都沒有。** `last_four` 是唯一的線索。"""

    name: str
    last_four: str
    created_at: datetime
    updated_at: datetime


class AgentSecretListResponse(BaseModel):
    items: list[AgentSecretResponse]


class EgressRuleRequest(StrictRequest):
    """出口白名單的一條規則（§2.8）。欄位層級的規則在 `services/egress_rules.py`。

    這裡刻意只做型別與長度，**語意檢查（`*`、scheme、port、IP 字面值、
    method 白名單、auth 成對）全部在服務層**：那些錯誤要說出「哪裡不合法」，
    而 pydantic 的欄位錯誤講不出那種話。
    """

    host: str = Field(min_length=1, max_length=253)
    methods: list[str] | None = Field(default=None, max_length=2)
    path_prefix: str | None = Field(default=None, max_length=1024)
    auth_secret_name: str | None = Field(default=None, max_length=64)
    auth_header: str | None = Field(default=None, max_length=64)
    description: str | None = Field(default=None, max_length=200)


class EgressRuleResponse(BaseModel):
    rule_id: str
    agent_id: str
    host: str
    methods: list[str]
    path_prefix: str | None
    auth_secret_name: str | None
    auth_header: str | None
    description: str | None
    created_at: datetime
    updated_at: datetime


class EgressRuleListResponse(BaseModel):
    items: list[EgressRuleResponse]


class EmailSenderRequest(BaseModel):
    """寄件者（§2.9）。**這裡沒有密碼欄位** —— 只能以 `password_secret_name` 指名。"""

    model_config = ConfigDict(extra="forbid")

    smtp_host: str = Field(min_length=1, max_length=253)
    smtp_port: int
    username: str = Field(min_length=1, max_length=320)
    from_address: str = Field(min_length=3, max_length=320)
    password_secret_name: str = Field(min_length=1, max_length=64)
    allowed_recipients: list[str] = Field(min_length=1, max_length=10)

    @model_validator(mode="before")
    @classmethod
    def no_password_here(cls, data):
        """帶密碼進來時要說出**該去哪裡存**，不是只回一句「多了欄位」。

        `extra="forbid"` 會擋下來，但它的訊息是 `extra_forbidden` ——
        看到那個的人會以為欄位名打錯了，然後試 `smtp_password`、`pass`…
        """
        known = {
            "smtp_host", "smtp_port", "username", "from_address",
            "password_secret_name", "allowed_recipients",
        }
        if isinstance(data, dict):
            for key in data:
                lowered = str(key).lower()
                if key in known:
                    continue
                if "password" in lowered or "secret" in lowered:
                    raise ValueError(
                        f"{key!r} does not belong here: this table has no password "
                        "column on purpose. Store the password with "
                        "PUT /v1/agents/{id}/secrets/{name} and point at it with "
                        "password_secret_name -- one place to store secrets means "
                        "one way to encrypt them and one way to leak them."
                    )
        return data


class EmailSenderResponse(BaseModel):
    """未設定時 `configured: false`，其餘欄位 `null`。"""

    configured: bool
    smtp_host: str | None = None
    smtp_port: int | None = None
    username: str | None = None
    from_address: str | None = None
    password_secret_name: str | None = None
    allowed_recipients: list[str] | None = None
    updated_at: datetime | None = None


class EgressCallSummary(BaseModel):
    """一列稽核（§2.10）。HTTP 與寄信共用，用 `kind` 分。"""

    call_id: str
    run_id: str
    kind: str
    rule_id: str | None
    method: str | None
    host: str
    #: **不含 query string。** kind=EMAIL 時是收件人（以 `, ` 串接）。
    path: str
    status_code: int | None
    request_bytes: int
    response_bytes: int
    latency_ms: int | None
    error: str | None
    created_at: datetime


class EgressCallListResponse(BaseModel):
    items: list[EgressCallSummary]
    next_cursor: str | None = None


# ---- Internal Gateway：出口代打與寄信（§4.2、§4.4）----


class EgressRequest(StrictRequest):
    """沙盒送來的代打請求（§4.2）。

    `headers` **只准 Accept 與 Content-Type**，其餘在服務層回 422 並指名 ——
    默默丟掉會讓「我的 key 怎麼沒生效」變成查半天的謎（E3）。
    """

    url: str = Field(min_length=1, max_length=4096)
    method: str = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    #: **`> 15`、`<= 0`、非整數一律 `422`，不夾值**（v0.12.1，U4）。
    #: 靜默夾值會讓「我設了 60 秒卻 15 秒就斷」變成查不出原因的怪事。
    timeout_seconds: int = Field(default=10, ge=1, le=15, strict=True)

    @field_validator("method")
    @classmethod
    def only_get_or_post(cls, value: str) -> str:
        if value not in ("GET", "POST"):
            raise ValueError("only GET and POST are proxied")
        return value

    @model_validator(mode="after")
    def body_needs_post(self):
        if self.body is not None and self.method != "POST":
            raise ValueError("only POST may carry a body")
        return self


class EgressResponseEnvelope(BaseModel):
    """**信封語意**：只要請求真的送出去了，Gateway 回 200，上游狀態碼在 `status`。

    上游回 418／429／500 不是平台錯誤 —— agent 要看得到狀態碼才切得了備援。
    """

    status: int
    headers: dict[str, str]
    body: str


class NotifyEmailRequest(StrictRequest):
    """沙盒送來的寄信請求（§4.4）。

    **不能指定 `from`、SMTP 主機或密碼** —— 那些由平台決定（§2.9）。
    `extra="forbid"` 讓那些欄位直接回 422。
    """

    to: list[str] = Field(min_length=1, max_length=10)
    subject: str = Field(min_length=1, max_length=200)
    text: str | None = None
    html: str | None = None

    @model_validator(mode="after")
    def needs_a_body(self):
        if not self.text and not self.html:
            raise ValueError("provide text, html, or both")
        return self


class NotifyEmailResponse(BaseModel):
    """`202` 表示 SMTP 伺服器**收下了**，不表示對方讀到了。"""

    accepted: bool
    message_id: str


# ---- Application（specs/application.md）----

APPLICATION_NAME_PATTERN = r"^[a-z]([a-z0-9-]{0,28}[a-z0-9])?$"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_CPU = re.compile(r"^(?:([1-9][0-9]{0,4})m|([1-9][0-9]?)(?:\.([0-9]{1,3}))?|0\.([0-9]{1,3}))$")
_MEMORY = re.compile(r"^([1-9][0-9]{0,5})(Mi|Gi)$")
#: Application 機密的名稱（`PUT /v1/applications/{app}/secrets/{name}`）。
APPLICATION_SECRET_NAME_PATTERN = r"^[A-Za-z0-9]([A-Za-z0-9_.-]{0,62}[A-Za-z0-9])?$"
_SECRET_NAME = re.compile(APPLICATION_SECRET_NAME_PATTERN)
APPLICATION_MAX_SECRETS = 50
APPLICATION_SECRET_MAX_BYTES = 16384
#: 一個容器最多能要多少。和 agent 容器同一個量級（specs/agent.md 〈容器限制〉）。
APPLICATION_MAX_CPU_MILLIS = 2000
APPLICATION_MAX_MEMORY_MIB = 2048


def cpu_millis(value: str) -> int:
    """`500m` → 500，`1` → 1000，`1.5` → 1500。格式不對拋 ValueError。"""
    match = _CPU.match(value)
    if not match:
        raise ValueError("cpu must look like 250m, 1 or 1.5")
    milli, whole, frac, small = match.groups()
    if milli:
        return int(milli)
    if whole:
        return int(whole) * 1000 + (int((frac or "0").ljust(3, "0")) if frac else 0)
    return int(small.ljust(3, "0"))


def memory_mib(value: str) -> int:
    match = _MEMORY.match(value)
    if not match:
        raise ValueError("memory must look like 256Mi or 1Gi")
    amount, unit = match.groups()
    return int(amount) * (1024 if unit == "Gi" else 1)


class ApplicationResources(StrictRequest):
    #: 上限。CPU 超過會被放慢；記憶體超過容器會被殺掉重啟。
    cpu: str = "500m"
    memory: str = "512Mi"

    @field_validator("cpu")
    @classmethod
    def _cpu(cls, value: str) -> str:
        millis = cpu_millis(value)
        if not 10 <= millis <= APPLICATION_MAX_CPU_MILLIS:
            raise ValueError(f"cpu must be between 10m and {APPLICATION_MAX_CPU_MILLIS}m")
        return value

    @field_validator("memory")
    @classmethod
    def _memory(cls, value: str) -> str:
        mib = memory_mib(value)
        if not 32 <= mib <= APPLICATION_MAX_MEMORY_MIB:
            raise ValueError(f"memory must be between 32Mi and {APPLICATION_MAX_MEMORY_MIB}Mi")
        return value


class EgressAllowRule(StrictRequest):
    """容器可以連出去的一個網段。預設什麼都連不到。"""

    #: IPv4 CIDR，例 `203.0.113.10/32`、`0.0.0.0/0`（= 外網全開，平台網段仍擋）。
    cidr: str
    #: 空 = 所有 port。
    ports: list[int] = Field(default_factory=list, max_length=10)

    @field_validator("cidr")
    @classmethod
    def _cidr(cls, value: str) -> str:
        try:
            network = ipaddress.IPv4Network(value, strict=True)
        except ValueError as exc:
            raise ValueError("cidr must be an IPv4 network such as 203.0.113.0/24 "
                             "(host bits must be zero)") from exc
        return str(network)

    @field_validator("ports")
    @classmethod
    def _ports(cls, value: list[int]) -> list[int]:
        if any(not 1 <= port <= 65535 for port in value):
            raise ValueError("ports must be between 1 and 65535")
        return sorted(set(value))


#: Application 硬碟的大小範圍（GiB）。
VOLUME_MIN_GIB = 1
VOLUME_MAX_GIB = 20
_GIB = re.compile(r"^([1-9][0-9]{0,3})Gi$")


def volume_gib(value: str) -> int:
    match = _GIB.match(value)
    if not match:
        raise ValueError("size must be whole gibibytes such as 1Gi or 5Gi")
    return int(match.group(1))


class VolumeSpec(StrictRequest):
    """Application 的硬碟（specs/application.md〈硬碟〉）：掛在 `/data`，換版、回滾、重啟都留著。"""

    #: 大小，整數 GiB，例 `5Gi`。之後可以加大；縮小要現在的實際用量放得下。
    size: str

    @field_validator("size")
    @classmethod
    def _size(cls, value: str) -> str:
        gib = volume_gib(value)
        if not VOLUME_MIN_GIB <= gib <= VOLUME_MAX_GIB:
            raise ValueError(f"size must be between {VOLUME_MIN_GIB}Gi and {VOLUME_MAX_GIB}Gi")
        return value


#: k3s CronJob 認得的縮寫。
_CRON_MACROS = {"@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly"}
#: 排程工作的欄位以外、只有服務才用的 spec 欄位（排程工作不能設）。
SERVICE_ONLY_SPEC_FIELDS = ("port", "health_path", "mcp_path", "replicas", "expose", "callers")
#: 背景工作（worker）沒有 port、沒有網址，這些欄位不能設。
NO_PORT_SPEC_FIELDS = ("port", "health_path", "mcp_path", "expose", "callers")


class JobSpec(StrictRequest):
    """排程工作（type = cronjob）怎麼跑。服務類型不能設。"""

    #: cron 寫法（5 欄，例 `0 2 * * *` = 每天 02:00）或 `@daily` 這類縮寫。null = 只能手動觸發。
    schedule: str | None = Field(default=None, max_length=100)
    #: 排程照哪個時區算（IANA 名稱，例 `Asia/Taipei`）。
    timezone: str = Field(default="UTC", max_length=64)
    #: 上一次還沒跑完時：`forbid` 這次跳過 / `allow` 同時跑 / `replace` 停掉舊的換新的。
    concurrency: Literal["forbid", "allow", "replace"] = "forbid"
    #: 最長跑多久，超過就停掉、算失敗。
    timeout_seconds: int = Field(default=3600, ge=10, le=86400)
    #: 程式失敗（結束代碼不是 0）時再試幾次。
    retries: int = Field(default=0, ge=0, le=10)

    @field_validator("schedule")
    @classmethod
    def _schedule(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            return None
        if value.startswith("@"):
            if value not in _CRON_MACROS:
                raise ValueError(f"unknown schedule {value!r}; use 5 cron fields or one of "
                                 f"{', '.join(sorted(_CRON_MACROS))}")
            return value
        from croniter import croniter

        if len(value.split(" ")) != 5 or not croniter.is_valid(value):
            raise ValueError(f"{value!r} is not a cron schedule: use 5 fields (minute hour day month weekday), "
                             "e.g. '0 2 * * *' for 02:00 every day; set the time zone in timezone")
        return value

    @field_validator("timezone")
    @classmethod
    def _timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone {value!r}; use an IANA name such as UTC or Asia/Taipei") from None
        return value


class ApplicationSpec(StrictRequest):
    """一個 Application 怎麼跑。存進 revision 後不再改變。

    服務（api / mcp / agent）用 port、health_path、replicas、expose；排程工作（cronjob）用 `job`；
    背景工作（worker）用 replicas、`rollout`，沒有 port 與網址。
    """

    #: 容器自己監聽的 port。容器不是 root，所以要 ≥ 1024。
    port: int = Field(default=8080, ge=1024, le=65535)
    #: 回 2xx 就算準備好的路徑。省略 = 只看 port 有沒有在聽。
    health_path: str | None = Field(default=None, max_length=256, pattern=r"^/[\x21-\x7e]*$")
    #: `type = mcp` 時 MCP（Streamable HTTP）的路徑；省略 = `/mcp`。其他類型不用。
    mcp_path: str | None = Field(default=None, max_length=256, pattern=r"^/[\x21-\x7e]*$")
    replicas: int = Field(default=1, ge=1, le=10)
    resources: ApplicationResources = Field(default_factory=ApplicationResources)
    #: 明文環境變數，會進容器，也會出現在 API 回應裡。機密放 `secrets`。
    env: dict[str, str] = Field(default_factory=dict)
    #: 機密：環境變數名 → 這個 Application 的機密名稱，例 `{"DATABASE_URL": "db-url"}`。
    #: 只存名稱；值另外存（`PUT …/secrets/{name}`），部署時才注入，不出現在 spec 與 revision。
    secrets: dict[str, str] = Field(default_factory=dict)
    #: `public` = 平台給一個對外網址；`none` = 不開網址（只有 `callers` 裡的 app 從專案內連得到）。
    expose: Literal["public", "none"] = "public"
    #: 同專案裡哪些 Application 可以呼叫這個服務（專案內網址 `http://app-<名稱>`）。`["*"]` = 整個專案。
    #: 空 = 沒有（預設）。只能寫同專案、已經存在的 Application；下次部署才生效（specs/application.md〈專案內互連〉）。
    callers: list[Annotated[str, Field(pattern=r"^(\*|[a-z]([a-z0-9-]{0,28}[a-z0-9])?)$")]] = Field(
        default_factory=list, max_length=50)
    #: 允許連出去的網段。空 = 什麼都連不到（含 DNS）。
    egress: list[EgressAllowRule] = Field(default_factory=list, max_length=20)
    #: 排程工作的設定（type = cronjob 才有，省略 = 全用預設）。
    job: JobSpec | None = None
    #: 背景工作（type = worker）換版的方式：`start_first` = 新的先起來、穩定了才停舊的（不中斷，
    #: 但會有幾秒新舊同時在跑）；`stop_first` = 先停舊的再起新的（保證同時只有一份，中間會停幾秒，
    #: 新版失敗時舊版要重新起來）。省略 = `start_first`。
    rollout: Literal["start_first", "stop_first"] | None = None
    #: 硬碟（掛在 `/data`）。省略 = 沒有。加上之後不能拿掉（刪 Application 才會刪），且 `replicas` 必須是 1。
    volume: VolumeSpec | None = None

    @field_validator("env")
    @classmethod
    def _env(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 100:
            raise ValueError("at most 100 environment variables")
        for name, item in value.items():
            if not _ENV_NAME.match(name):
                raise ValueError(f"environment variable name {name!r} is invalid")
            if len(item) > 4096:
                raise ValueError(f"environment variable {name!r} is longer than 4096 characters")
        return value

    @field_validator("callers")
    @classmethod
    def _callers(cls, value: list[str]) -> list[str]:
        if "*" in value and len(value) > 1:
            raise ValueError('"*" already means the whole project; leave it alone in the list')
        return sorted(set(value))

    @field_validator("secrets")
    @classmethod
    def _secrets(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > APPLICATION_MAX_SECRETS:
            raise ValueError(f"at most {APPLICATION_MAX_SECRETS} secrets")
        for name, secret in value.items():
            if not _ENV_NAME.match(name):
                raise ValueError(f"environment variable name {name!r} is invalid")
            if not _SECRET_NAME.match(secret):
                raise ValueError(f"secret name {secret!r} is invalid (letters, digits, . _ -, at most 64)")
        return value

    @model_validator(mode="after")
    def _no_overlap(self) -> "ApplicationSpec":
        both = sorted(set(self.env) & set(self.secrets))
        if both:
            raise ValueError(f"{', '.join(both)} is in both env and secrets; keep it in one")
        return self


class CreateApplicationRequest(StrictRequest):
    name: str = Field(min_length=1, max_length=30, pattern=APPLICATION_NAME_PATTERN)
    #: 放在哪個專案。之後不能改。
    project: str = Field(default="default", min_length=1, max_length=30, pattern=APPLICATION_NAME_PATTERN)
    type: ApplicationType
    description: str | None = Field(default=None, max_length=1000)
    spec: ApplicationSpec = Field(default_factory=ApplicationSpec)


class UpdateApplicationRequest(StrictRequest):
    """`spec` 改的是**下一次部署**用的設定，不會自己重新部署。"""

    description: str | None = Field(default=None, max_length=1000)
    spec: ApplicationSpec | None = None

    @model_validator(mode="after")
    def _something(self) -> "UpdateApplicationRequest":
        if not self.model_fields_set:
            raise ValueError("send description and/or spec")
        return self


class CreateDeploymentRequest(StrictRequest):
    #: `ghcr.io/me/app:v1`（平台向 registry 換成 digest）或 `…@sha256:<64hex>`。私有 registry 先存憑證（/v1/registries）。
    image_ref: str = Field(min_length=1, max_length=2048)
    #: 省略 = 用 Application 現在的 spec；有帶就用這份，**上線成功後**它成為 Application 的 spec。
    spec: ApplicationSpec | None = None

    @field_validator("image_ref")
    @classmethod
    def _image_ref(cls, value: str) -> str:
        from apps.api.services import oci

        try:
            oci.parse(value)
        except oci.ImageError as exc:
            raise ValueError(str(exc)) from None
        return value.strip()


class ApplicationRevisionResponse(BaseModel):
    revision_id: str
    revision: int
    #: 一律是 digest 形式（`host/repo@sha256:…`）。
    image_ref: str
    digest: str
    #: image 支援的平台，例 ["linux/amd64", "linux/arm64"]。
    platforms: list[str] | None
    spec: dict[str, Any]
    created_at: datetime


class DeploymentResponse(BaseModel):
    deployment_id: str
    application_id: str
    application_name: str
    revision: int
    image_ref: str
    #: 呼叫端原本送的 image（可能是 tag）。
    requested_image: str | None
    #: 開始時線上的版本號；第一次部署或還沒開始時是 null。
    previous_revision: int | None
    status: DeploymentStatus
    error: dict[str, Any] | None
    actor: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    #: `type = mcp` 通過 MCP 檢查時的摘要（協定版本、服務名稱、工具）；其他情況 null。
    mcp_check: dict[str, Any] | None = None


class ApplicationResponse(BaseModel):
    application_id: str
    name: str
    #: 所屬專案的名稱。
    project: str
    type: ApplicationType
    description: str | None
    spec: dict[str, Any]
    #: 對外網址。`expose = none` 或還沒部署成功時是 null。
    endpoint: str | None
    #: 專案內網址：同專案、列在 `spec.callers` 裡的 Application 用它呼叫。背景工作、排程工作是 null（不能被呼叫）。
    internal_url: str | None = None
    live_revision: ApplicationRevisionResponse | None
    latest_deployment: DeploymentResponse | None
    #: 排程工作（cronjob）的排程狀況；服務類型是 null。
    schedule: "ApplicationScheduleResponse | None" = None
    #: 刪除已登記，平台正在收資源。
    deleting: bool
    #: AI 送來、還在等人處理的刪除申請。沒有是 null。
    delete_request: "DeleteRequestResponse | None" = None
    #: 硬碟。沒有是 null。
    volume: "ApplicationVolumeResponse | None" = None
    created_at: datetime
    updated_at: datetime


class ApplicationVolumeResponse(BaseModel):
    """Application 的硬碟。大小是平台記帳用的，k3s 不會硬擋寫超過（specs/application.md〈硬碟〉）。"""

    #: 掛在容器的哪裡。
    mount_path: str = "/data"
    size: str
    #: 最近一次量到的實際用量；還沒量到是 null。
    used_bytes: int | None = None
    measured_at: datetime | None = None
    #: 實際用量超過大小。
    over: bool = False


class DeleteRequestResponse(BaseModel):
    """AI（MCP）申請刪除 Application。`PENDING` 過了 `expires_at` 就算 `EXPIRED`。"""

    request_id: str
    application_id: str
    application_name: str
    status: DeleteRequestStatus
    reason: str | None
    #: 誰申請的，例 `mcp:Claude Code`。
    requested_by: str
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by: str | None


class DeleteRequestListResponse(BaseModel):
    items: list[DeleteRequestResponse]


class ApplicationScheduleResponse(BaseModel):
    """看的是**線上版本**的排程（不是還沒部署的 spec）。"""

    schedule: str | None
    timezone: str | None
    paused: bool
    #: 下一次排程執行的時間（UTC）。沒上線、沒排程、暫停中是 null。
    next_run_at: datetime | None


ApplicationResponse.model_rebuild()


class ApplicationRunResponse(BaseModel):
    run_id: str
    application_name: str
    #: 用哪個版本跑的。
    revision: int | None
    trigger: JobRunTrigger
    status: JobRunStatus
    #: 重跑的話，是重跑哪一筆。
    rerun_of: str | None
    job_name: str
    actor: str | None
    #: 排程本來該跑的時間（排程觸發才有）。
    scheduled_at: datetime | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    #: 失敗原因：Error（程式結束代碼不是 0）、OOMKilled、DeadlineExceeded（超過 timeout_seconds）、
    #: ImagePullBackOff 等拉不到 image、Disappeared（k3s 裡的 Job 不見了）。
    reason: str | None
    message: str | None
    #: log 最後 64 KB。只有單筆查詢（`GET …/runs/{id}`）有，清單裡是 null。
    log_tail: str | None = None
    log_truncated: bool


class ApplicationRunListResponse(BaseModel):
    items: list[ApplicationRunResponse]
    next_cursor: str | None


class ApplicationListResponse(BaseModel):
    items: list[ApplicationResponse]
    next_cursor: str | None


class DeploymentListResponse(BaseModel):
    items: list[DeploymentResponse]
    next_cursor: str | None


class ApplicationRevisionListResponse(BaseModel):
    items: list[ApplicationRevisionResponse]
    next_cursor: str | None


# ---- 私有 registry 憑證（specs/application.md §私有 registry）----


class RegistryCredentialRequest(StrictRequest):
    #: 只在 POST 用；PUT 不能改主機（換主機 = 刪掉再建）。
    host: str | None = Field(default=None, min_length=1, max_length=255)
    username: str = Field(min_length=1, max_length=255)
    #: 唯讀的 token（GHCR：只勾 read:packages 的 PAT）。只寫不讀。
    password: str = Field(min_length=1, max_length=4096)


class RegistryCredentialResponse(BaseModel):
    registry_id: str
    host: str
    username: str
    password_last_four: str
    created_at: datetime
    updated_at: datetime


class RegistryCredentialListResponse(BaseModel):
    items: list[RegistryCredentialResponse]


# ---- Application：機密、回滾、狀態、log（specs/application.md）----


class ApplicationSecretRequest(StrictRequest):
    value: str = Field(min_length=1, max_length=APPLICATION_SECRET_MAX_BYTES)


class ApplicationSecretResponse(BaseModel):
    """值只寫不讀，這裡沒有值。"""

    name: str
    #: Application 現在的 spec 裡引用它的環境變數。
    used_by: list[str]
    created_at: datetime
    updated_at: datetime


class ApplicationSecretListResponse(BaseModel):
    items: list[ApplicationSecretResponse]


class RollbackRequest(StrictRequest):
    #: 要回到的版本號。省略 = 目前線上版本之前、最近一次上線成功的版本。
    revision: int | None = Field(default=None, ge=1)


class ApplicationPodStatus(BaseModel):
    pod: str
    #: 這個 Pod 跑的是哪個版本、哪次部署帶上來的。
    revision: int | None
    deployment_id: str | None
    #: Pending / Running / Succeeded / Failed / Unknown
    phase: str | None
    ready: bool
    restarts: int
    #: 容器在等什麼，例 CrashLoopBackOff、ImagePullBackOff。
    waiting: str | None
    #: 上一次結束：{code, reason}，例 reason = OOMKilled。
    last_exit: dict[str, Any] | None
    started_at: datetime | None
    #: `type = mcp`：MCP 檢查過了沒（沒過的 Pod 不接流量）。其他類型 null。
    mcp_ready: bool | None = None


class ApplicationEvent(BaseModel):
    type: str
    reason: str | None
    message: str | None
    object: str | None
    count: int
    last_seen: datetime | None


class ApplicationStatusResponse(BaseModel):
    """k3s 上現在的實際狀況（不是 DB 裡的期望狀態）。"""

    application_name: str
    live_revision: int | None
    #: 要幾個、就緒幾個、已經是最新版的幾個。k3s 上沒有這個 Application 時都是 0。
    replicas: int
    ready_replicas: int
    updated_replicas: int
    pods: list[ApplicationPodStatus]
    #: 最近的警告（最多 20 筆），例 拉不到 image、健康檢查沒過、被 OOM 殺掉。
    events: list[ApplicationEvent]
    observed_at: datetime


class ApplicationPodLog(BaseModel):
    pod: str
    revision: int | None
    #: true = 上一次（已經結束的）容器的 log。
    previous: bool
    text: str
    #: 超過上限被截掉前面的部分。
    truncated: bool
    #: 讀不到時的原因，例 容器還沒啟動、要 previous 但沒有上一次。
    error: str | None


class ApplicationLogsResponse(BaseModel):
    application_name: str
    pods: list[ApplicationPodLog]
    observed_at: datetime


class ApplicationPodUsage(BaseModel):
    """一個 Pod 的 app 容器現在用了多少（k3s 的 metrics-server，約每 15 秒更新一次）。"""

    pod: str
    revision: int | None
    phase: str | None
    #: 剛起來的 Pod 還沒有數字：null。
    cpu_millicores: float | None
    memory_mib: float | None
    cpu_limit_millicores: float | None
    memory_limit_mib: float | None
    #: 占上限的百分比。CPU 超過上限會被放慢；記憶體到 100% 容器會被殺掉重啟。
    cpu_percent: float | None
    memory_percent: float | None


class ApplicationTrafficPoint(BaseModel):
    at: datetime
    #: 前 5 分鐘平均。
    requests_per_minute: float
    #: 5xx 占全部請求的比例（0–1）；沒有請求時 null。
    error_ratio: float | None
    #: 95% 的請求在這個時間內回完（毫秒）；沒有請求時 null。
    p95_ms: float | None


class ApplicationTraffic(BaseModel):
    """經過入口（Traefik）的請求。叢集內部互連不算（目前也還不能互連）。"""

    window_seconds: int
    step_seconds: int
    requests: int
    errors_5xx: int
    error_ratio: float | None
    p95_ms: float | None
    points: list[ApplicationTrafficPoint]


class ApplicationMetricsResponse(BaseModel):
    application_name: str
    pods: list[ApplicationPodUsage]
    #: pods 為什麼是空的或沒有數字：METRICS_UNAVAILABLE（叢集沒有 metrics-server）、K3S_ERROR、
    #: WORKER_TIMEOUT、NOT_CONFIGURED（沒設定 k3s）。null = 正常。
    usage_unavailable: str | None
    traffic: ApplicationTraffic | None
    #: traffic 為什麼是 null：NOT_CONFIGURED（沒設 PROMETHEUS_URL）、UNREACHABLE（Prometheus 連不上或回錯）、
    #: NO_INGRESS（背景工作、排程工作、expose = none：沒有經過入口的流量）。
    traffic_unavailable: str | None
    observed_at: datetime


# ---- 限定權限的 token 與操作紀錄（specs/api.md〈認證〉〈操作紀錄〉）----


class CreateAccessTokenRequest(StrictRequest):
    name: str = Field(min_length=1, max_length=128, description="給人看的名字，例如 GitHub Actions：my-api")
    #: read：只看 Application；deploy：再加部署、回滾、執行、改 spec；admin：全部（等於管理者 token）。
    role: AccessTokenRole
    #: 只能碰這幾個 Application（名稱，必須存在）。省略 = 全部。admin 不能限定。
    applications: list[Annotated[str, Field(pattern=APPLICATION_NAME_PATTERN)]] | None = Field(
        default=None, min_length=1, max_length=50)
    #: 只能碰這幾個專案裡的 Application（含之後新建的）。和 applications 二選一。
    projects: list[Annotated[str, Field(pattern=APPLICATION_NAME_PATTERN)]] | None = Field(
        default=None, min_length=1, max_length=50)
    #: 幾天後失效。省略 = 不過期。
    expires_in_days: int | None = Field(default=None, ge=1, le=3650)


class AccessTokenResponse(BaseModel):
    token_id: str
    name: str
    role: AccessTokenRole
    applications: list[str] | None
    projects: list[str] | None
    #: 明文的開頭，認 token 用（例 `zt_AbC123`）。
    token_prefix: str
    #: active / revoked / expired
    state: str
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class IssuedAccessTokenResponse(AccessTokenResponse):
    """建立時的回應，**唯一一次**看得到明文。"""

    token: str


class AccessTokenListResponse(BaseModel):
    items: list[AccessTokenResponse]


class AuditEventResponse(BaseModel):
    event_id: str
    created_at: datetime
    #: rest / mcp
    source: str
    #: admin-token、console、token:<名稱>、mcp:<key 名稱>、anonymous；認證失敗的是 unknown-*。
    actor: str
    access_token_id: str | None
    mcp_key_id: str | None
    #: 例 application.deploy；沒有名稱的路由是「方法 路徑」。
    action: str
    method: str | None
    path: str | None
    application_name: str | None
    status_code: int | None
    outcome: AuditOutcome
    error_code: str | None


class AuditEventListResponse(BaseModel):
    items: list[AuditEventResponse]
    next_cursor: str | None


# ---- Project（specs/application.md〈Project〉）----

#: 新專案沒給上限時的預設值。
PROJECT_DEFAULT_CPU = "4"
PROJECT_DEFAULT_MEMORY = "8Gi"
PROJECT_DEFAULT_APPLICATIONS = 20
PROJECT_DEFAULT_STORAGE = "20Gi"


class ProjectQuota(StrictRequest):
    """專案的上限。欄位給 null = 不限。"""

    #: 全部 Pod 的 CPU 上限加總，例 `4`、`2500m`。
    cpu: str | None = PROJECT_DEFAULT_CPU
    #: 全部 Pod 的記憶體上限加總，例 `8Gi`、`512Mi`。
    memory: str | None = PROJECT_DEFAULT_MEMORY
    applications: int | None = Field(default=PROJECT_DEFAULT_APPLICATIONS, ge=1, le=1000)
    #: 全部 Application 硬碟大小加總，例 `20Gi`。
    storage: str | None = PROJECT_DEFAULT_STORAGE

    @field_validator("cpu")
    @classmethod
    def _cpu(cls, value: str | None) -> str | None:
        if value is not None and not 100 <= cpu_millis(value) <= 256_000:
            raise ValueError("cpu must be between 100m and 256")
        return value

    @field_validator("memory")
    @classmethod
    def _memory(cls, value: str | None) -> str | None:
        if value is not None and not 64 <= memory_mib(value) <= 1024 * 1024:
            raise ValueError("memory must be between 64Mi and 1024Gi")
        return value

    @field_validator("storage")
    @classmethod
    def _storage(cls, value: str | None) -> str | None:
        if value is not None:
            volume_gib(value)
        return value


class CreateProjectRequest(StrictRequest):
    name: str = Field(min_length=1, max_length=30, pattern=APPLICATION_NAME_PATTERN)
    description: str | None = Field(default=None, max_length=1000)
    #: 省略 = 預設上限（CPU 4、記憶體 8Gi、20 個 Application、硬碟 20Gi）。
    quota: ProjectQuota = Field(default_factory=ProjectQuota)


class UpdateProjectRequest(StrictRequest):
    description: str | None = Field(default=None, max_length=1000)
    #: 整份取代上限。調低到比現在用量還低也可以：已經在跑的不受影響，之後的部署會被擋。
    quota: ProjectQuota | None = None


class ProjectUsage(BaseModel):
    """現在算進上限的量：線上版本的 Pod 數 × 每個 Pod 的上限（排程工作算一個 Pod）。"""

    cpu: str
    memory: str
    applications: int
    #: 硬碟大小加總（申請的大小，不是實際用量）。
    storage: str = "0"


class ProjectResponse(BaseModel):
    project_id: str
    name: str
    description: str | None
    #: k3s 裡的 namespace。
    namespace: str
    quota: ProjectQuota
    usage: ProjectUsage
    created_at: datetime
    updated_at: datetime


class ProjectListResponse(BaseModel):
    items: list[ProjectResponse]


# ── 使用者（specs/api.md〈使用者〉）──────────────────────────────────────

#: email 只做基本檢查（有 @、有網域、沒有空白）；真的對不對，邀請連結送不送得到就知道了。
EMAIL_PATTERN = r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$"


class UserProjectRole(BaseModel):
    """在一個專案裡能做什麼：read（看）/ deploy（看 + 部署、回滾、手動執行、改 spec）。"""

    model_config = ConfigDict(extra="forbid")

    project: str = Field(pattern=APPLICATION_NAME_PATTERN)
    role: AccessTokenRole

    @field_validator("role")
    @classmethod
    def _role(cls, value: AccessTokenRole) -> AccessTokenRole:
        if value is AccessTokenRole.ADMIN:
            raise ValueError("a project role is read or deploy; make the person an admin instead")
        return value


def _unique_projects(value: list[UserProjectRole]) -> list[UserProjectRole]:
    names = [item.project for item in value]
    if len(names) != len(set(names)):
        raise ValueError("each project can appear once")
    return sorted(value, key=lambda item: item.project)


class CreateUserInviteRequest(StrictRequest):
    email: str = Field(max_length=254, pattern=EMAIL_PATTERN)
    #: 平台管理者（什麼都能做）。是的話 projects 要空。
    is_admin: bool = False
    projects: list[UserProjectRole] = Field(default_factory=list, max_length=100)

    @field_validator("projects")
    @classmethod
    def _projects(cls, value: list[UserProjectRole]) -> list[UserProjectRole]:
        return _unique_projects(value)


class UserInviteResponse(BaseModel):
    invite_id: str
    email: str
    is_admin: bool
    projects: list[UserProjectRole]
    #: pending（還能用）/ used / revoked / expired
    state: str
    created_by: str
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None


class IssuedUserLinkResponse(BaseModel):
    """產生一次性連結的回應。**`url` 只出現這一次**，之後讀不回來；弄丟就再產生一條（舊的自動作廢）。"""

    #: 邀請：invite_id；重設密碼：null。
    invite_id: str | None
    kind: Literal["invite", "reset"]
    email: str
    expires_at: datetime
    #: 傳給對方的連結。token 在 `#` 後面，不會出現在伺服器的存取紀錄裡。
    url: str


class UserInviteListResponse(BaseModel):
    items: list[UserInviteResponse]


class UserResponse(BaseModel):
    user_id: str
    email: str
    name: str
    is_admin: bool
    projects: list[UserProjectRole]
    #: active / disabled
    state: str
    created_by: str
    created_at: datetime
    last_login_at: datetime | None
    disabled_at: datetime | None


class UserListResponse(BaseModel):
    items: list[UserResponse]


class UpdateUserRequest(StrictRequest):
    """只改有帶的欄位。projects 是整份取代。"""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    is_admin: bool | None = None
    #: true = 停用（立刻登出、不能再登入）；false = 恢復。
    disabled: bool | None = None
    projects: list[UserProjectRole] | None = Field(default=None, max_length=100)

    @field_validator("projects")
    @classmethod
    def _projects(cls, value: list[UserProjectRole] | None) -> list[UserProjectRole] | None:
        return None if value is None else _unique_projects(value)


class CheckUserLinkRequest(StrictRequest):
    token: str = Field(min_length=1, max_length=128)


class UserLinkResponse(BaseModel):
    """一次性連結的內容（打開連結時顯示「你被邀請成為…」）。"""

    kind: Literal["invite", "reset"]
    email: str
    is_admin: bool
    projects: list[UserProjectRole]
    expires_at: datetime


class UseUserLinkRequest(StrictRequest):
    token: str = Field(min_length=1, max_length=128)
    #: 邀請：要填；重設密碼：不用。
    name: str | None = Field(default=None, min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
