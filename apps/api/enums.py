"""全平台的枚舉常數 —— 見 specs/api.md。

**不得自創。** 前端、後端、QA 的狀態顯示與斷言都必須引用這裡，
不要在別處寫字串字面值（spec-keeper 會 grep）。
"""

from enum import StrEnum


class RunStatus(StrEnum):
    """SPEC §9 的唯一定義。

    QUEUED → SCHEDULING → RUNNING → ┬→ SUCCEEDED
                                    ├→ FAILED
                                    └→ CANCELLED

    注意：`WAITING_INPUT`（HITL）已於 SPEC v0.2.0 移出 MVP，**不要加回來**。
    """

    QUEUED = "QUEUED"
    SCHEDULING = "SCHEDULING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL


_TERMINAL = frozenset({RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED})


class RunTrigger(StrEnum):
    API = "API"
    MCP = "MCP"


class AgentVersionStatus(StrEnum):
    BUILDING = "BUILDING"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
    #: 同版號重新註冊後被取代的舊紀錄（ADR-0016）。不出現在任何版本端點，
    #: 只留給綁著它的舊 Run 查當時跑的是哪個 digest。
    SUPERSEDED = "SUPERSEDED"

    @property
    def is_terminal(self) -> bool:
        return self in {self.PUBLISHED, self.FAILED, self.SUPERSEDED}


class AgentSourceType(StrEnum):
    OCI_IMAGE = "OCI_IMAGE"


class ApplicationType(StrEnum):
    """Application 做什麼（specs/application.md）。

    - 服務（api / mcp / agent）：常駐、聽 port，平台給網址。`mcp` 多一道 MCP 檢查。
    - 排程工作（cronjob）：跑完就結束，照 `spec.job.schedule` 或手動觸發。
    - 背景工作（worker）：常駐、不聽 port、沒有網址；連續跑 10 秒沒當掉就算啟動成功。
    """

    API = "api"
    MCP = "mcp"
    AGENT = "agent"
    CRONJOB = "cronjob"
    WORKER = "worker"

    @property
    def is_job(self) -> bool:
        return self is self.CRONJOB

    @property
    def is_worker(self) -> bool:
        return self is self.WORKER


class JobRunStatus(StrEnum):
    """排程工作的一次執行（specs/application.md〈排程工作〉）。

    PENDING（登記了、還沒交給 k3s）→ RUNNING → SUCCEEDED / FAILED
    """

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"

    @property
    def is_terminal(self) -> bool:
        return self in {self.SUCCEEDED, self.FAILED}


class JobRunTrigger(StrEnum):
    SCHEDULE = "SCHEDULE"
    MANUAL = "MANUAL"
    RERUN = "RERUN"


class DeleteRequestStatus(StrEnum):
    """AI 申請刪除 Application（specs/mcp.md〈管理 Application〉）。人同意才真的刪。"""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    #: 24 小時沒人處理。
    EXPIRED = "EXPIRED"


class AccessTokenRole(StrEnum):
    """限定權限的 token 能做什麼（specs/api.md〈認證〉）。後面的包含前面的。"""

    #: 只看 Application：清單、狀態、log、部署 / 執行紀錄、機密名稱。
    READ = "read"
    #: 再加上部署、回滾、手動執行、暫停 / 恢復排程、改 spec。不能建立 / 刪除 Application、存機密的值。
    DEPLOY = "deploy"
    #: 全部，等於管理者 token（含 Agent、MCP key、registry 憑證、發 token）。
    ADMIN = "admin"

    @property
    def rank(self) -> int:
        return ("read", "deploy", "admin").index(self.value)


class AuditOutcome(StrEnum):
    """操作紀錄的結果（specs/api.md〈操作紀錄〉）。"""

    OK = "OK"
    #: 被認證或權限擋下（401 / 403）。
    DENIED = "DENIED"
    #: 平台拒絕或出錯（其他 4xx / 5xx、MCP 工具回錯誤）。
    FAILED = "FAILED"


class DeploymentStatus(StrEnum):
    """一次部署（specs/application.md）。

    PENDING → IN_PROGRESS → ┬→ SUCCEEDED
                            ├→ FAILED（新版沒上線，留在舊版）
    PENDING ────────────────┴→ SUPERSEDED（還沒開始就有更新的部署進來）
    """

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"

    @property
    def is_terminal(self) -> bool:
        return self in {self.SUCCEEDED, self.FAILED, self.SUPERSEDED}


class ErrorCode(StrEnum):
    """錯誤 code 枚舉（specs/api.md）。要加先改 spec。"""

    UNAUTHENTICATED = "UNAUTHENTICATED"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    #: 短時間內試太多次（例：登入密碼錯 5 次，鎖 15 分鐘）。`details.retry_after_seconds`。
    RATE_LIMITED = "RATE_LIMITED"
    NOT_FOUND = "NOT_FOUND"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    AGENT_NOT_PUBLISHED = "AGENT_NOT_PUBLISHED"
    #: ZEN-015：呼叫了沒有 READY 常駐容器的 Agent
    AGENT_NOT_RUNNING = "AGENT_NOT_RUNNING"
    VERSION_CONFLICT = "VERSION_CONFLICT"
    BUILD_FAILED = "BUILD_FAILED"
    SANDBOX_TIMEOUT = "SANDBOX_TIMEOUT"
    SANDBOX_ERROR = "SANDBOX_ERROR"
    LLM_ERROR = "LLM_ERROR"
    #: 出口請求被平台政策擋下（v0.12.0 語意擴充：涵蓋 §4.2 的 HTTP proxy 與
    #: §4.4 的寄信）。HTTP 403，**不可重試** —— 政策不會因為再打一次就改變。
    #: 具體原因在 `details.reason`（枚舉 `EgressReason`）。
    EGRESS_BLOCKED = "EGRESS_BLOCKED"
    #: 政策放行了，但上游打不通（DNS、連線被拒、逾時、SMTP 連不上）。
    #: HTTP 502，可重試。與 EGRESS_BLOCKED 的分界是「該不該重試」。
    EGRESS_FAILED = "EGRESS_FAILED"
    USER_CODE_ERROR = "USER_CODE_ERROR"
    #: Application 的新版本沒能上線（`details.stage` ∈ CONFIG / IMAGE / APPLY / ROLLOUT / MCP）。只出現在部署的 `error`。
    DEPLOYMENT_FAILED = "DEPLOYMENT_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class EgressReason(StrEnum):
    """`EGRESS_BLOCKED` 的 `details.reason`（api-contract §4.3）。

    **錯誤 code 是公開契約、發布後要長期相容；會成長的那一維放在這裡。**
    之後加原因時不用改 `ErrorCode`。
    """

    # ── HTTP（§4.2）──────────────────────────────────────────────────
    NO_RULES = "NO_RULES"
    HOST_NOT_ALLOWED = "HOST_NOT_ALLOWED"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    PATH_NOT_ALLOWED = "PATH_NOT_ALLOWED"
    SCHEME_NOT_ALLOWED = "SCHEME_NOT_ALLOWED"
    #: **這裡沒有 HEADER_NOT_ALLOWED**（v0.12.1，U1）：沙盒自帶 header 是
    #: 「這個請求本身寫錯了」→ `422 VALIDATION_ERROR` + `details.header`，
    #: 不是「一個格式正確的請求被政策擋下」。這張表只服務 EGRESS_BLOCKED/403。
    REDIRECT = "REDIRECT"
    REQUEST_TOO_LARGE = "REQUEST_TOO_LARGE"
    RESPONSE_TOO_LARGE = "RESPONSE_TOO_LARGE"
    RUN_CALL_LIMIT = "RUN_CALL_LIMIT"
    # ── 寄信（§4.4）──────────────────────────────────────────────────
    SENDER_NOT_CONFIGURED = "SENDER_NOT_CONFIGURED"
    RECIPIENT_NOT_ALLOWED = "RECIPIENT_NOT_ALLOWED"
    BODY_TOO_LARGE = "BODY_TOO_LARGE"
    RUN_EMAIL_LIMIT = "RUN_EMAIL_LIMIT"
    HOURLY_EMAIL_LIMIT = "HOURLY_EMAIL_LIMIT"
    #: 密碼錯了重試一百次還是錯，而且 Gmail 會因此鎖帳號 —— 所以歸在 blocked。
    SMTP_AUTH = "SMTP_AUTH"
    TLS_REQUIRED = "TLS_REQUIRED"


class EgressKind(StrEnum):
    """`egress_calls.kind`。HTTP 與寄信共用一張稽核表（ADR-0014 M4）。"""

    HTTP = "HTTP"
    EMAIL = "EMAIL"


class EventType(StrEnum):
    """SSE 事件型別枚舉（specs/api.md）。

    `tool.call` / `tool.result` / `interrupt` 已於 v0.2.0 移除，不要加回來。
    """

    RUN_STATUS = "run.status"
    NODE_START = "node.start"
    NODE_END = "node.end"
    TOKEN = "token"
    LOG = "log"
    CUSTOM = "custom"
    ERROR = "error"
