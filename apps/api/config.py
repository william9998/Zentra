from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse, urlunparse

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def normalize_database_url(url: str) -> str:
    """剝掉 +driver，一律變成 postgresql://。asyncpg 與 psycopg 都只接受這個。

    接受 postgresql://、postgres://、postgresql+asyncpg://、postgresql+psycopg://、
    postgresql+psycopg2://。其他 scheme 在啟動時報錯。
    """
    parsed = urlparse(url)
    scheme = parsed.scheme.split("+", 1)[0]
    if scheme not in ("postgresql", "postgres"):
        raise ValueError(
            f"unsupported DATABASE_URL scheme {parsed.scheme!r}; "
            "expected postgresql://, postgres://, postgresql+asyncpg://, "
            "or postgresql+psycopg://"
        )
    return urlunparse(parsed._replace(scheme="postgresql"))

# apps/api/config.py → apps/ → apps/console。容器內是 /srv/apps/console（api.Dockerfile
# 的 WORKDIR /srv），本機 uvicorn 則不管從哪個 cwd 啟動都解析得到。
_CONSOLE_DIR = Path(__file__).resolve().parent.parent / "console"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    zentra_env: str = "dev"

    database_url: str = "postgresql://zentra:zentra@postgres:5432/zentra"
    redis_url: str = "redis://redis:6379/0"

    # app **每個行程**的連線池。app 跑 APP_WORKERS 個 uvicorn 行程（compose.yaml），
    # 每個都有一份，所以整個 HTTP 端的上限是 APP_WORKERS ×（size + overflow）。
    # 等外部回應的路徑都會先結束交易，所以連線只在真的查詢時被占用。
    # ⚠️ 加總要低於 Postgres 的 max_connections（預設 100），worker 的 10 個子行程也要連：
    #    預設 2 × 15 = 30；APP_WORKERS 調到 4 也只有 60，加 worker 10、migration 1 仍在範圍內。
    db_pool_size: int = Field(default=5, validation_alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=10, validation_alias="DB_MAX_OVERFLOW")

    # Console 靜態檔（ADR-0006）：api 同時是 Console 的 web server，沒有 console 容器。
    console_dir: Path = _CONSOLE_DIR

    # app 開兩個入口（apps/api/serve.py、apps/api/portsplit.py）：
    #   public_port  —— `/v1`、`/mcp`、Console。給人和外部程式。
    #   gateway_port —— 只有 `/internal/*`。給容器（和 registry 的通知）。
    # 容器只准連 gateway_port，所以碰不到 `/v1`（管理介面，見 apps/api/auth.py）。
    public_port: int = Field(default=8000, validation_alias="APP_PORT")
    gateway_port: int = Field(default=8001, validation_alias="GATEWAY_PORT")
    #: Docker 模式沙盒網段。從這個網段連進 public_port 的請求一律拒絕
    #: （容器跟 app 在同一個網段，光靠「給它哪個網址」擋不住它自己去敲 8000）。
    sandbox_subnet: str | None = Field(default=None, validation_alias="SANDBOX_SUBNET")

    # 沙盒（P4：這裡不放任何長期憑證）
    sandbox_network: str = "zentra-sandbox-net"
    sandbox_gateway_url: str = "http://app:8001/internal"
    sandbox_max_concurrent: int = 10

    # 誰管 agent 容器：`docker`（worker 直接操作 docker.sock，平台自己做健康檢查與重啟）
    # 或 `k3s`（交給 k3s：健康檢查、重啟、KEDA 擴縮，見 deploy/k3s/README.md）。
    sandbox_driver: Literal["docker", "k3s"] = Field(
        default="docker", validation_alias="SANDBOX_DRIVER")
    # ── k3s 模式 ────────────────────────────────────────────────────────
    #: worker 連 k3s 用的 kubeconfig（compose secret，只有 zentra-agents namespace 的權限）。
    k3s_kubeconfig: str = Field(
        default="/run/secrets/zentra_kubeconfig", validation_alias="K3S_KUBECONFIG")
    k3s_namespace: str = Field(default="zentra-agents", validation_alias="K3S_NAMESPACE")
    #: 從 k3s 的 Pod 看 app 的位址。Lima VM 裡 192.168.5.2 就是主機的 127.0.0.1。
    k3s_gateway_url: str = Field(
        default="http://192.168.5.2:8001/internal", validation_alias="K3S_GATEWAY_URL")
    #: 一個「應該被網路規則擋住、但規則沒生效時連得到」的位址。每個 Pod 的 netguard
    #: 確認它連不到、gateway 連得到，才放 agent 程式啟動（k3s 套規則有約一秒的空檔）。
    k3s_isolation_probe: str = Field(
        default="192.168.5.2:6379", validation_alias="K3S_ISOLATION_PROBE")
    #: 一個版本最多開幾個常駐容器（KEDA 的上限）。每個容器吃 2 GB 上限，開發 VM 是 8 GB。
    k3s_max_replicas: int = Field(default=3, validation_alias="K3S_MAX_REPLICAS")
    #: netguard 用的 image，固定 digest。不是使用者的 image —— 守門的程式不能由被守的人提供。
    k3s_netguard_image: str = Field(
        default="docker.io/library/busybox@sha256:a7dbc319b1438115a207e11930dc4bb3e643dcb3ec0bdd694bb36cd8fad289ec",
        validation_alias="K3S_NETGUARD_IMAGE")

    # ── 管理者認證（apps/api/auth.py）───────────────────────────────────
    #: `/v1` 管理操作要帶的 token。空字串 = 不啟用（`/v1` 全開，舊行為）。只放 app 的環境變數。
    admin_token: str = Field(default="", validation_alias="ZENTRA_ADMIN_TOKEN")

    # ── Application（specs/application.md）：使用者自己開 port 的服務，只跑在 k3s ──
    #: Application 放在這個 namespace，和 agent 容器（k3s_namespace）分開，網路規則也分開。
    apps_namespace: str = Field(default="zentra-apps", validation_alias="APPS_NAMESPACE")
    #: 對外網址 = `{scheme}://{名稱}.{domain}:{port}`。`*.localhost` 在瀏覽器與 curl 都直接指回本機，
    #: 開發時不用設 DNS。正式環境換成自己的網域（DNS 要把 `*.<domain>` 指到入口）。
    apps_domain: str = Field(default="apps.localhost", validation_alias="APPS_DOMAIN")
    apps_public_scheme: str = Field(default="http", validation_alias="APPS_PUBLIC_SCHEME")
    #: 入口在主機上的 port（deploy/k3s/lima.yaml 轉出來的）。0 = 用 scheme 的預設 port，網址不帶 port。
    apps_public_port: int = Field(default=18080, validation_alias="APPS_PUBLIC_PORT")
    apps_ingress_class: str = Field(default="zentra", validation_alias="APPS_INGRESS_CLASS")
    apps_max_replicas: int = Field(default=3, validation_alias="APPS_MAX_REPLICAS")
    #: 一次部署最多等多久新版本上線（秒），超過就算失敗、留在舊版。含拉 image。
    apps_rollout_timeout_seconds: int = Field(default=300, validation_alias="APPS_ROLLOUT_TIMEOUT_SECONDS")
    #: Application 用的加密鑰匙（Fernet）：私有 registry 憑證、Application 的機密。app 加密、worker 解密
    #: （建 k3s 的 pull secret 與注入容器的 Secret）。
    #: 刻意和 ZENTRA_SECRET_KEY 分開：worker 拿得到這把，但不該解得開 Agent 的 LLM 金鑰。
    #: 空 = 不能存 registry 憑證與機密。舊名 ZENTRA_REGISTRY_SECRET_KEY 照樣認得。
    apps_secret_key: str = Field(
        default="", validation_alias=AliasChoices("ZENTRA_APPS_SECRET_KEY", "ZENTRA_REGISTRY_SECRET_KEY"))
    #: 不管使用者的連外規則怎麼寫，都連不到的網段：主機（postgres / redis / app 都在 192.168.5.2）、
    #: k3s 的 Pod 與 Service 網段、雲端 metadata。逗號分隔。
    apps_egress_deny_cidrs: str = Field(
        default="192.168.5.2/32,10.42.0.0/16,10.43.0.0/16,169.254.0.0/16",
        validation_alias="APPS_EGRESS_DENY_CIDRS")

    # ── 監控（specs/application.md〈用量與流量〉）────────────────────────
    #: 監控主機的 Prometheus（monitoring/server）。設了才有每個 Application 最近 1 小時的請求數、5xx、回應時間；
    #: 空 = 不接（/metrics 只回現在的 CPU / 記憶體）。平台不依賴它：連不上只是那一塊顯示不出來。
    prometheus_url: str = Field(default="", validation_alias="PROMETHEUS_URL")

    # SPEC §10：Run 最長 15 分鐘硬上限
    run_timeout_seconds: int = 900

    # 呼叫 Agent 是否**強制**帶 API key（ZEN-015）。
    #
    # 預設 false：契約 §0 寫明 `/v1` 的認證在 MVP 未實作，而 Console 目前也沒有
    # 帶 key 的能力（它該走同源 session，那還沒做）。所以現在的行為是
    # **有帶就驗、沒帶放行** —— key 買到的是「用量歸戶」，不是「擋住未授權的人」。
    #
    # 這兩件事不一樣，別混。要真的擋人就把它設成 true，但**設之前先確認 Console
    # 已經有辦法認證**，否則 Console 會整個不能用。
    require_agent_api_key: bool = Field(
        default=False, validation_alias="ZENTRA_REQUIRE_AGENT_API_KEY")

    # ── 常駐容器（ZEN-015 / ADR-0012）────────────────────────────────
    # 一個版本**只開一個**常駐容器，它同時最多跑這麼多個 Run。
    # 滿了不開第二個容器：多的工作留在 Redis 佇列，容器空出位子才會來拿。
    #
    # ⚠️ 這個數字與容器的 mem_limit（2 GB）是**一組的**：N=50 表示平均每 Run 約 40 MB。
    #    agent 若把大 payload 整份讀進記憶體，幾個並行就會吃掉額度，
    #    然後同容器的 N 個一起被 OOM killer 帶走。調 N 時要一起看記憶體。
    sandbox_runs_per_container: int = Field(
        default=50, validation_alias="SANDBOX_RUNS_PER_CONTAINER")
    # 一筆 Run 在常駐容器佇列裡最多等多久（秒）。排隊時間**不算**進 Run 的 timeout_seconds
    # （容器取走才開始計時），但不能無限等 —— 容器死掉時佇列裡的工作永遠不會被取走。
    run_queue_timeout_seconds: int = Field(
        default=3600, validation_alias="RUN_QUEUE_TIMEOUT_SECONDS")

    # 容器閒置多久回收（秒）。0 = 不自動回收，只能手動停止。
    #
    # **自動啟動之後這個值不能是 0。** 任何被呼叫過一次的 Agent 都會留下一個
    # 常駐容器，而每個容器吃 2 GB —— 不回收的話，叫過三個 Agent 就把這台機器塞滿。
    # 30 分鐘是「還會再被呼叫」與「別一直佔著」之間的折衷。
    container_idle_timeout_seconds: int = Field(
        default=1800, validation_alias="CONTAINER_IDLE_TIMEOUT_SECONDS")

    # 第一筆 Run 最多等常駐容器啟動多久（秒）。含 image pull。
    # 逾時不會讓 Run 失敗 —— 它會退回一次性沙盒，常駐只是效能手段。
    container_start_timeout_seconds: int = Field(
        default=180, validation_alias="CONTAINER_START_TIMEOUT_SECONDS")

    # 內部 Registry（ADR-0009 / ADR-0013）。
    #
    # 兩個值指的是**同一個 registry 的兩個視角**：`image_ref` 裡寫的是主機看得到的
    # `localhost:6000`（執行 pull 的是主機的 Docker daemon，它不在 zentra-net 上），
    # 而 worker 要刪 manifest 時是從 zentra-net 裡面打，位址是服務名。
    # 少了這組對應就會出現「刪不到但也不報錯」——它去 localhost 找一個不存在的 registry。
    internal_registry_host: str = Field(
        default="localhost:6000", validation_alias="INTERNAL_REGISTRY_HOST")
    internal_registry_url: str = Field(
        default="http://registry:5000", validation_alias="INTERNAL_REGISTRY_URL")

    # ── LLM（ZEN-002 / P4）────────────────────────────────────────────
    # 真金鑰**只**存在這裡，也就是 app 服務的環境變數裡。
    # 它永遠不進沙盒：沙盒拿到的是綁定單一 run_id 的 run token，
    # Internal Gateway 收到請求後才換上真金鑰（SPEC §7.3）。
    # 這幾個明確標 alias：這個 Settings 沒有 env_prefix，預設會去讀 `LLM_API_KEY`
    # 那種太通用、容易跟主機上別的東西撞名的名字。
    llm_base_url: str = Field(
        default="https://api.openai.com/v1", validation_alias="ZENTRA_LLM_BASE_URL")
    llm_api_key: str = Field(          # 空字串 = 未設定 → 呼叫回 LLM_ERROR
        default="", validation_alias="ZENTRA_LLM_API_KEY")
    llm_default_model: str = Field(
        default="gpt-4o-mini", validation_alias="ZENTRA_LLM_DEFAULT_MODEL")
    llm_timeout_seconds: float = Field(
        default=120.0, validation_alias="ZENTRA_LLM_TIMEOUT_SECONDS")

    # 靜態加密用的金鑰（ZEN-012）。使用者交給平台保管的 LLM 金鑰用它加密後才進 DB。
    # 產生方式：python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    #
    # **沒設定就不准存任何憑證** —— 服務會拒絕寫入並說明原因，而不是把明文寫進資料庫。
    # 換掉這把金鑰會讓既有的憑證全部解不開（那是設計如此：它就是那些憑證的鎖）。
    secret_key: str = Field(default="", validation_alias="ZENTRA_SECRET_KEY")

    # ── 對外出口與寄信（ZEN-019 / ADR-0014 E6、M3）─────────────────────
    #
    # 這幾個上限不是效能調校，是**防止被封 IP 與被鎖 Gmail 帳號**的閘門。
    # 被封的是整台主機、被鎖的是使用者本人的帳號 —— 兩者都不是這支 agent
    # 自己承擔後果，所以預設值要小，調大要有具體理由。
    # 這幾個**刻意不寫 validation_alias**：這個 Settings 沒有 env_prefix，
    # 欄位名本身就是環境變數名（大小寫不敏感），例如
    # `EGRESS_MAX_CALLS_PER_RUN` → `egress_max_calls_per_run`。
    # SPEC §10 要求全部可由環境變數調整，測試也要把上限調到 1–2 才驗得了。
    egress_max_calls_per_run: int = 100
    #: request body 與 response 的硬上限。**超量不截斷、不夾值，直接當錯誤** ——
    #: 截斷過的 JSON 解析失敗時，錯誤訊息會指向 agent 的解析程式碼。
    egress_max_request_bytes: int = 64 * 1024
    egress_max_response_bytes: int = 1024 * 1024
    email_max_per_run: int = 5
    #: **滾動 60 分鐘窗口，不是整點桶**（契約 §4.4 第 3 點）：整點桶允許
    #: `:59` 寄 60 封、`:01` 再寄 60 封，兩分鐘 120 封 —— 那正是這條上限要擋的。
    email_max_per_hour: int = 60
    email_max_body_bytes: int = 256 * 1024
    email_timeout_seconds: float = 30.0

    # 每百萬 token 的美金單價，用來算 `usage.cost_usd`。
    # 形狀：{"<model>": {"input": "0.15", "output": "0.60"}}
    # 沒設定的 model → 成本記 "0"。SPEC §11 把「計費出帳」列在範圍外，
    # 這裡只做計量；留空不影響 token 數的正確性。
    llm_prices: dict[str, dict[str, str]] = {}

    @field_validator("database_url")
    @classmethod
    def _normalize_database_url(cls, value: str) -> str:
        return normalize_database_url(value)

    @property
    def dsn(self) -> str:
        """正規化後的 postgresql://…，給 asyncpg / psycopg / runner 用。"""
        return self.database_url


@lru_cache
def get_settings() -> Settings:
    return Settings()


#: 正式環境（ZENTRA_ENV=production，deploy/install.sh 產生的 .env）少了這些就拒絕啟動，不默默不上鎖。
_REQUIRED_IN_PRODUCTION = {
    "app": (("admin_token", "ZENTRA_ADMIN_TOKEN", "without it /v1 is open to anyone who can reach port 8000"),
            ("secret_key", "ZENTRA_SECRET_KEY", "agent keys and secrets cannot be stored"),
            ("apps_secret_key", "ZENTRA_APPS_SECRET_KEY", "application secrets cannot be stored")),
    "worker": (("apps_secret_key", "ZENTRA_APPS_SECRET_KEY", "application secrets cannot be read"),),
}


def check_production(settings: "Settings", role: str) -> None:
    """ZENTRA_ENV=production 時檢查必要的金鑰；缺了就拋錯讓行程結束（log 寫明缺哪個、怎麼補）。"""
    if settings.zentra_env != "production":
        return
    missing = [f"{env} ({why})" for field, env, why in _REQUIRED_IN_PRODUCTION[role]
               if not getattr(settings, field)]
    if "@" in settings.database_url and settings.database_url.split("@")[0].endswith(":zentra"):
        missing.append("POSTGRES_PASSWORD / DATABASE_URL (still the default password 'zentra')")
    if missing:
        raise RuntimeError(
            "ZENTRA_ENV=production but these are not set: " + "; ".join(missing)
            + ". Run deploy/install.sh (it generates them into .env) or set them in .env, then "
            "docker compose up -d")
