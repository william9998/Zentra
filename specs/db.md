# 資料層：PostgreSQL + Redis

事後要查得到的 → PostgreSQL。會過期的（佇列、token、通知、租約）→ Redis。Redis 清空只會掉進行中的工作，不掉紀錄。
容器連不到兩者，一律經 `app` 的 `/internal/*`。

## PostgreSQL

**schema 的唯一來源是 `apps/api/migrations/NNNN_*.sql`**，每列的形狀在 `apps/api/rows.py`。

### 存取

- 純 SQL：`app` 用 asyncpg（連線池），`worker` 用 psycopg 3。沒有 ORM、沒有 Alembic。
- `application_name`：`zentra-app` / `zentra-worker` / `zentra-migrate`。
- **連線只在一個 `transaction()` / `connection()` 區塊內借出，區塊內不准做 HTTP / Redis / sleep / Docker 等外部 I/O。** 安全網：`idle_in_transaction_session_timeout = 60s`。
- 連線數：`APP_WORKERS`（2）× (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`) + worker 10 + migrate 1，要低於 100。

### Migration

```bash
docker compose exec -T app python -m apps.api.migrations
```

- 啟動時不會自動跑。每支 `.sql` 一個交易，只有往前。
- `schema_migrations` 記 checksum，**已套用的 `.sql` 不得修改**。advisory lock `820020` 互斥。
- 改 schema：新增 `NNNN_<name>.sql` → 跑 migration → 同步 `rows.py` → 更新本文件。

### 慣例

- 主鍵 UUID v7，由 `apps/api/ids.py::uuid7()` 產生（例外：`run_events.seq` bigserial；一對一的表以 `agent_id` 為主鍵）。
- 時間 `timestamptz`（UTC）；狀態 `varchar + CHECK`；彈性結構 `jsonb`；金額 `numeric(12,6)`。

### 表

| 表 | 一列代表 | 重點 |
|---|---|---|
| `agents` | Agent | `name` 唯一。`deleted_at` 遺留欄位，現在是硬刪 |
| `agent_versions` | 一個版本（一個 digest） | `status` ∈ BUILDING / PUBLISHED / FAILED / SUPERSEDED。`image_ref` 原樣儲存、digest 永不改寫。partial unique：每個 `(agent_id, semver)` 最多一筆 PUBLISHED、一筆 BUILDING。`entrypoints` 是 REST / MCP / OpenAPI 的唯一 schema 來源 |
| `runs` | 一次呼叫 | `status` 六種；`trigger` ∈ API / MCP；`timeout_seconds` 1–900；`agent_version_id` 建立時決定；`container_id` / `api_key_id` / `mcp_key_id` 可 NULL；`result_received_at` 做結果冪等；`sandbox_id` = 一次性沙盒的容器 id，或常駐容器取工作時自報的名字（`X-Zentra-Instance`，k3s 是 Pod 名，用來找出 Pod 死掉時一起中斷的 Run） |
| `run_events` | Run 的事件 | `seq` 就是 SSE id。UNIQUE `(run_id, event_id)`；UNIQUE `(run_id) WHERE terminal`；`published_at` NULL = 尚未 XADD |
| `llm_calls` | 一次 LLM 代打（含失敗） | `cost_usd` 呼叫當下算好；`credential_source` ∈ PLATFORM / AGENT；歸戶 join `runs.api_key_id` |
| `egress_calls` | 一次外部 HTTP 或寄信（含被擋） | `kind` ∈ HTTP / EMAIL；`path` 不含 query；索引 `(agent_id, created_at DESC)`、`(run_id)` 給上限計數 |
| `agent_llm_credentials` | Agent 的 LLM 金鑰 | Fernet `ciphertext` + `last_four` + `base_url` + `default_model` |
| `agent_api_keys` | 下游 REST key | `key_hash`（SHA-256，唯一）+ `key_prefix`；`revoked_at` 軟撤銷 |
| `mcp_keys` / `mcp_key_agents` | MCP key / 勾選 | 同上存雜湊；勾選 `(mcp_key_id, agent_id)`，改勾選 = 同交易刪光再插入；`manage_applications` 開了才有管理 Application 的工具；`application_projects` 名稱陣列，`NULL` = 全部專案 |
| `agent_containers` | 常駐容器 | `status` ∈ STARTING / READY / UNHEALTHY / STOPPED / FAILED；`inflight_runs`；`restart_window_started_at` + `restarts_in_window`（FAILED 且 ≥ 3 = 已放棄）；`last_died_at` / `last_death_reason`。k3s 模式一列 = 一組容器（0 到 `K3S_MAX_REPLICAS` 個 Pod，KEDA 決定），`container_id` 是那組的名字，`inflight_runs` 不用來擋容量 |
| `agent_settings` | 設定 | `config jsonb`，明文 |
| `agent_secrets` | 機密 | `(agent_id, name)`，Fernet |
| `agent_egress_rules` | 白名單 | UNIQUE `(agent_id, host)`；`auth_secret_name` / `auth_header` 成對 |
| `agent_email_sender` | 寄件者 | port ∈ 25 / 465 / 587；收件人 1–10；沒有密碼欄位 |
| `projects` | 專案（`specs/application.md`〈Project〉） | `name` 唯一；`namespace` 唯一，`NULL` = 用 `APPS_NAMESPACE`（只有 `default`，id 固定 `00000000-0000-7000-8000-000000000001`）；`cpu_millis` / `memory_mib` / `max_applications` / `storage_gib` 上限，`NULL` = 不限 |
| `applications` | Application（`specs/application.md`） | `name` 唯一（全平台，不分專案）、DNS label（≤ 30）；`project_id` 必填，建立後不改；`type` ∈ api / mcp / agent / cronjob / worker；`spec` = 下一次部署用的設定；`live_revision_id` 線上版本；`deleting_at` 非 NULL = 刪除中；`schedule_paused_at` 非 NULL = 排程暫停（排程工作）；`volume_gib` 硬碟大小（平台記帳用，NULL = 沒有硬碟），`volume_used_bytes` / `volume_measured_at` 最近量到的實際用量（worker 每分鐘寫回） |
| `application_revisions` | image digest + spec 的不可變組合 | `number` 每個 Application 從 1 起；UNIQUE `(application_id, image_digest, spec_hash)` 同組合重用；`platforms` image 支援的平台 |
| `application_deployments` | 一次部署 | `status` ∈ PENDING / IN_PROGRESS / SUCCEEDED / FAILED / SUPERSEDED；同 Application 同時最多一筆 IN_PROGRESS（worker 保證）；partial unique `(application_id, idempotency_key)`；`request_hash` 判斷同 key 是否同內容；`requested_image` 呼叫端原本送的（可能是 tag）；`mcp_check` MCP 檢查通過的摘要（`type = mcp`，其他是 NULL） |
| `registry_credentials` | 一個 registry 主機的唯讀憑證 | `host` 唯一（`docker.io` 已正規化）；`ciphertext` 用 `ZENTRA_APPS_SECRET_KEY`（不是 `ZENTRA_SECRET_KEY`）加密；`last_four` 給畫面 |
| `application_runs` | 排程工作的一次執行 | `status` ∈ PENDING / RUNNING / SUCCEEDED / FAILED；`trigger` ∈ SCHEDULE / MANUAL / RERUN；`job_name`（k3s Job）唯一；`log_tail` 最後 64 KB；每 Application 留 100 筆；跟著 Application `CASCADE` |
| `access_tokens` | 限定權限的 token（`specs/api.md`〈認證〉） | 只存 SHA-256（`token_hash` 唯一）；`role` ∈ read / deploy / admin；`applications` / `projects` 是名稱陣列，`NULL` = 全部，兩個最多一個有值、admin 都必須 `NULL`（CHECK）；撤銷是軟的 |
| `audit_events` | 操作紀錄（`specs/api.md`〈操作紀錄〉） | `source` ∈ rest / mcp；`outcome` ∈ OK / DENIED / FAILED；token、MCP key 刪掉時 `SET NULL`；留 90 天，app 寫入時順手刪更舊的 |
| `users` | Console 的人（`specs/api.md`〈使用者〉） | `email` 唯一、一律小寫（CHECK）；`password_hash` 是 scrypt；`is_admin`；停用是軟的（`disabled_at`） |
| `user_projects` | 一個人在一個專案的權限 | PK (`user_id`, `project_id`)；`role` ∈ read / deploy；人或專案刪掉跟著刪 |
| `user_links` | 一次性連結：邀請 / 重設密碼 | `kind` ∈ invite / reset（reset 一定有 `user_id`）；只存 SHA-256；`projects` 是 JSONB `[{project, role}]`，接受時才寫進 `user_projects`；7 天、用一次 |
| `user_sessions` | Console 的登入狀態 | 只存 SHA-256；7 天；登出、停用、改 / 重設密碼時刪掉 |
| `application_delete_requests` | AI（MCP）申請刪除 Application | `status` ∈ PENDING / APPROVED / REJECTED / EXPIRED；一個 Application 同時只有一筆 PENDING（部分唯一索引）；`expires_at` = 建立 + 24 小時，過期的 PENDING 在讀寫時收成 EXPIRED；跟著 Application `CASCADE` |
| `application_secrets` | Application 的機密 | PK `(application_id, name)`，跟著 Application `CASCADE`；`ciphertext` 用 `ZENTRA_APPS_SECRET_KEY` 加密；spec 只存名稱 |

Fernet 密文（`agent_secrets`、`agent_llm_credentials`）用 `ZENTRA_SECRET_KEY`，`registry_credentials`、`application_secrets` 用 `ZENTRA_APPS_SECRET_KEY`（舊名 `ZENTRA_REGISTRY_SECRET_KEY`），換掉就全部解不開；key 類只存雜湊。worker 只拿得到後者（compose 對 worker 清空前者與 LLM 金鑰）。

### 外鍵

| 子 → 父 | ON DELETE |
|---|---|
| 所有 `agent_*.agent_id`、`egress_calls.agent_id`、`mcp_key_agents.*` | CASCADE |
| `application_revisions` / `application_deployments` 的 `application_id`、`application_deployments.revision_id` | CASCADE |
| `applications.live_revision_id`、`application_deployments.previous_revision_id` | SET NULL |
| `applications.project_id` | NO ACTION（專案要先清空才能刪） |
| `runs.agent_id`、`runs.agent_version_id`、`agent_containers.agent_version_id` | NO ACTION |
| `runs.api_key_id` / `mcp_key_id` / `container_id`、`egress_calls.rule_id` | SET NULL |
| `run_events` / `llm_calls` / `egress_calls` 的 `run_id` | CASCADE |

所以刪 Agent（`services/agents.py::delete_agent`）要由下往上：稽核、規則、寄件者、機密、設定 → `llm_calls` / `run_events` / `runs` → `agent_containers` → `agent_versions` → `agents`。

### 維運

- `postgres`（`pgvector/pgvector:pg16`），volume `pgdata`。備份 `pgdata` + `registrydata`，`ZENTRA_SECRET_KEY` 另存。
- 從主機連可能連錯庫，用 `docker compose exec postgres psql -U zentra -d zentra`。

## Redis

`redis:7-alpine`，db 0，只掛 `zentra-net`。key 格式定義在對應的函式裡，不在呼叫端手拼。

| Key | 型別 | 有效期 | 用途 | 定義在 |
|---|---|---|---|---|
| `run:{run_id}` | Stream | 3600 秒 | 事件通知（真相在 `run_events`） | `services/events.py` |
| `run_token:{token}` / `run_tokens:{run_id}` | String / Set | = `timeout_seconds` | run token → run_id；撤銷索引 | `services/runtoken.py` |
| `validation_token:{token}` / `validation_tokens:{version_id}` | String / Set | ≤ 600 秒 | 驗證 token | `services/validationtoken.py` |
| `container_token:{token}` / `container_tokens:{agent_id}` / `container_tokens_of:{uuid}` | String / Set / Set | 30 天 | container token；撤銷以容器為單位（`container_tokens_of`） | `services/containertoken.py` |
| `agent_work:{agent_id}:{version_id}` | List | 無 | 常駐容器工作佇列（一個版本一條，LPUSH / BRPOP） | `services/work.py` |
| `k3s:resident:{uuid}` | String（JSON） | 180 秒 | k3s 模式一組常駐容器的 Pod 清單快照（含 `observed_at`）。worker 寫，api 只讀（api 沒有 kubeconfig） | `services/containers.py` |
| `k3s:resident-refresh:{agent_id}` | String | 5 秒 | `SET NX`：Console 查容器時，同一個 Agent 5 秒內只派一次快照更新 | `services/containers.py` |
| `app_deploy:{deployment_id}` | String | 上線上限 + 300 秒 | 「有一個任務正在處理這筆部署」，值是 Celery task id；同一筆被派好幾次時只有一個做 | `apps/worker/tasks/applications.py` |
| `sandbox:inflight` | Sorted Set | 2400 秒 | 一次性沙盒併發租約（1200 秒過期，上限 `SANDBOX_MAX_CONCURRENT`） | `apps/sandbox/manager.py` |
| `q.run` / `q.build` / `q.inspect` | List | 無 | Celery 佇列（`q.inspect` 只放查 Application 實況，worker 容器裡另一個行程吃，見 `apps/worker/start.sh`） | `apps/worker/celery_app.py` |
| `unacked*`、`_kombu.binding.*`、`celery-task-meta-*` | — | meta 1 天 | Celery / kombu 內部 | |

- 事件：先 commit `run_events` 再 `XADD`；SSE 從 DB 依 `seq` 讀，`XREAD BLOCK 1000` 只用來被叫醒。
- 工作項：`run_id`、`entrypoint`、`input`、`manifest`、`default_model`、`config`、`secret_names`，用 `ensure_ascii=False`。**commit 之後才 LPUSH。** 版本最後一個容器停止時 `DEL`。
- Redis 清空或主機時鐘往前跳之後，container token 會一起消失；worker 每分鐘的存活檢查發現就重發（k3s 模式會把 Pod 逐一換新）。
- `maxmemory-policy noeviction`；AOF 關、RDB 預設；`/data` 是匿名 volume（`docker compose down` 後會換新的）。不需要備份。
- 除錯：`docker compose exec redis redis-cli`，用 `SCAN` 不要 `KEYS *`。
