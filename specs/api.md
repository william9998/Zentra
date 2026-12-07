# REST API（`/v1`）

前後端唯一的約定。Console 的欄位名只出現在 `apps/console/static/js/api.js`。
容器用的 `/internal/*` 看 [gateway.md](gateway.md)；MCP 看 [mcp.md](mcp.md)；Application（自己開 port 的服務）與私有 registry 憑證（`/v1/registries`）看 [application.md](application.md)。

## 通則

| 項目 | 規則 |
|---|---|
| Base | `http://<host>/v1`，Console 同源 |
| 認證 | 管理者 token（見下方〈認證〉）；建 Run、查 Run 用 Agent 的下游 API key |
| 時間 | RFC 3339 UTC |
| ID | UUID v7 |
| 分頁 | `?limit=50&cursor=…`，回應一定有 `next_cursor`（沒下一頁 = `null`） |
| 金額 | `cost_usd` 是字串（`"0.0182"`） |
| 多餘欄位 | request 帶未定義欄位 → `422 VALIDATION_ERROR` |
| OpenAPI | `/openapi.json`（不含 Console 與 `/internal/*`） |

### 認證

`ZENTRA_ADMIN_TOKEN`（只放在 app 的環境變數）有設時，`/v1` 都要帶憑證，**除了**給下游呼叫 Agent 的路徑：

| 不需要憑證 | 用什麼 |
|---|---|
| `POST /v1/agents/{id}/runs`、`POST /v1/agents/{id}/runs:invoke` | Agent 的 `zk_live_…`（見〈下游 API key〉） |
| `GET /v1/runs/{run_id}`、`GET /v1/runs/{run_id}/events`、`GET /v1/agents/{id}/openapi.json` | 不用 |
| `/v1/session` | 登入本身 |
| `POST /v1/user-links/check`、`POST /v1/user-links/use` | 邀請 / 重設密碼的一次性連結本身（見〈使用者〉） |

四種憑證，都放在 `Authorization: Bearer <…>`（Console 用 cookie）：

| 憑證 | 誰用 | 能做什麼 | 稽核欄位 `actor` |
|---|---|---|---|
| 管理者 token（`ZENTRA_ADMIN_TOKEN`） | 平台管理者 | 全部 | `admin-token` |
| 使用者（Console，email + 密碼，見〈使用者〉） | 人 | 管理者 = 全部；其他人照每個專案的 `read` / `deploy` | `user:<email>` |
| Console 用管理者 token 登入 | 平台管理者（備用入口：第一次安裝、所有管理者都進不去時） | 全部。`POST /v1/session` `{token}` → 設 cookie（值是 token 的 HMAC；換 token 全部失效，7 天過期） | `console` |
| 限定權限的 token（`zt_…`，見〈Token〉） | CI、腳本、其他人 | 依權限 | `token:<名稱>` |

權限（`apps/api/enums.py::AccessTokenRole`；路由對照在 `apps/api/auth.py` 的 `_ROUTES`）：

| 權限 | 能做 |
|---|---|
| `read` | Application 的讀取：清單、單一、狀態、log、用量與流量、部署 / 版本 / 執行紀錄、機密名稱（沒有值）、`GET /v1/deployments/{id}` |
| `deploy` | `read` 全部，加上部署、回滾、手動執行 / 重跑、暫停 / 恢復排程、改 spec（`PATCH`） |
| `admin` | 全部，等於管理者 token：建立 / 刪除 Application、機密的值、registry 憑證、刪除申請、專案、Agent、MCP key、發 token、操作紀錄 |

- **沒列在 `_ROUTES` 的路由只有 admin 能用**：新加的路由預設受保護，不必每條記得加檢查。
- token 可以限定 Application（`applications`，名稱）**或**專案（`projects`，名稱；含之後在那些專案新建的 Application），二選一：其他 Application 一律 `403`（UUID 也一樣，訊息只回呼叫端送的字），清單只列得到那些。admin 不能限定。專案見 `specs/application.md`〈Project〉。
- 已知限制：`deploy` 能改 spec，所以能改 `egress`（開對外連線）和引用**已存在的**機密名稱；讀不到、也設不了機密的值。
- 使用者的權限是**每個專案各自的** `read` / `deploy`（同上表），看的是 Application 所在的專案；沒被加進的專案完全看不到。管理者帳號等於 `admin`。權限每個請求重讀，改了下一個請求就生效。
- 沒帶或錯、token 已撤銷 / 已過期、登入過期或帳號被停用 → `401 UNAUTHENTICATED`（Console 收到就導到 `/console/login`）；權限不夠 → `403 PERMISSION_DENIED`，`details.role`（使用者另帶 `details.projects`）。
- **沒設管理者 token = `/v1` 全開**（`anonymous`，啟動時 log 警告）；主機對外可連、或 CI 要從別台呼叫時一定要設。帶了 `zt_…` 照樣依它的權限檢查。

### 錯誤格式（全平台唯一）

```json
{ "error": { "code": "SANDBOX_TIMEOUT", "message": "…", "run_id": "…", "retryable": true, "details": {} } }
```

`code` 只能用 `apps/api/enums.py::ErrorCode`：

| code | HTTP | 可重試 | 何時 |
|---|---|---|---|
| `UNAUTHENTICATED` | 401 | 否 | token / key 無效、過期、已撤銷 |
| `PERMISSION_DENIED` | 403 | 否 | 拿 A 的 token / key 打 B；限定權限的 token 或使用者權限不夠、碰了沒開放的 Application |
| `RATE_LIMITED` | 429 | 是 | 短時間試太多次：同一個 email 登入密碼錯 5 次，鎖 15 分鐘。`details.retry_after_seconds` |
| `NOT_FOUND` | 404 | 否 | |
| `VALIDATION_ERROR` | 422 | 否 | `details` 指出欄位 |
| `QUOTA_EXCEEDED` | 429 | 是 | 一次性沙盒滿了 |
| `AGENT_NOT_PUBLISHED` | 409 | 否 | 沒有 `PUBLISHED` 版本 |
| `AGENT_NOT_RUNNING` | 409 | 否 | 常駐容器 10 分鐘內死 4 次被放棄。Run 仍建立（直接 `FAILED`），回應帶 `run_id` |
| `VERSION_CONFLICT` | 409 | 否 | 同版號驗證中；刪仍被引用的機密；出口規則 host 重複；改已撤銷的 MCP key；Application 刪除中；Idempotency-Key 內容不同 |
| `BUILD_FAILED` | — | 否 | 版本驗證失敗 |
| `SANDBOX_TIMEOUT` | — | 是 | Run 逾時；同步呼叫等超過 60 秒 |
| `SANDBOX_ERROR` | — | 是 | 容器啟動失敗或崩潰 |
| `LLM_ERROR` | — | 是 | Gateway 打供應商失敗 |
| `EGRESS_BLOCKED` | 403 | 否 | 對外請求被政策擋，原因在 `details.reason` |
| `EGRESS_FAILED` | 502 | 是 | 政策放行但打不通 |
| `USER_CODE_ERROR` | — | 否 | Agent 程式拋例外，或 output 不符合 `output_schema`（`details.stage = "OUTPUT"`） |
| `DEPLOYMENT_FAILED` | — | 否 | Application 的新版本沒能上線（`details.stage` ∈ `CONFIG` / `IMAGE` / `APPLY` / `ROLLOUT` / `MCP`，見 [application.md](application.md)） |
| `INTERNAL_ERROR` | 500 | 是 | |

HTTP 是 `—` 的只出現在 Run / 版本的 `error` 物件裡。

## Runs

### `POST /v1/agents/{agent_id}/runs` → `202`

```json
{ "entrypoint": "default", "input": {}, "version": "1.2.0", "config": { "timeout_seconds": 900, "metadata": {} } }
```

- `input` 必填，用該 entrypoint 的 `input_schema` 驗證。`entrypoint` 預設 `default`。
- `version` 省略 = 最新 `PUBLISHED`（semver 最大）；指定則用該版號現役那筆。
- `timeout_seconds` 預設 900，上限 900。
- 回應：`{run_id, agent_id, agent_version, status: "QUEUED", created_at, events_url}`。
- `trigger` 由伺服器決定：REST / Console = `API`，MCP = `MCP`。

### `POST /v1/agents/{agent_id}/runs:invoke` → `200`

同上，但等到結束才回（最多 60 秒），回完整 Run 物件。超時回 `SANDBOX_TIMEOUT`，Run 繼續跑。

### `GET /v1/runs/{run_id}`

```json
{ "run_id": "…", "agent_id": "…", "agent_version": "1.2.0", "status": "SUCCEEDED", "trigger": "API",
  "input": {}, "output": {}, "error": null,
  "usage": { "input_tokens": 1520, "output_tokens": 340, "llm_calls": 3, "duration_ms": 8420, "cost_usd": "0.0182" },
  "created_at": "…", "started_at": "…", "finished_at": "…" }
```

- `status`：`QUEUED` · `SCHEDULING` · `RUNNING` · `SUCCEEDED` · `FAILED` · `CANCELLED`（`apps/api/enums.py::RunStatus`）。
  在常駐容器佇列排隊時是 `SCHEDULING`；`started_at` 是被容器取走的時間。
- 沒值的欄位是 `null`，但 key 一定在。`usage` 由平台從 `llm_calls` 加總。

### `GET /v1/runs/{run_id}/events`（SSE）

`id` = `run_events.seq`，支援 `Last-Event-ID` 續傳。型別：`run.status` · `node.start` · `node.end` · `token` · `log` · `custom` · `error`。
`run.status` 只有平台產生；收到終態的 `run.status` 後串流關閉。

### `GET /v1/runs`

Query：`agent_id` · `api_key_id` · `status` · `trigger` · `created_after` · `created_before` · `limit` · `cursor`。精簡列（無 input / output），含 `agent_name`。

### `POST /v1/runs/{run_id}/cancel` —— 未實作（404）

## Agents

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `POST` | `/v1/agents` | `201` | `{name, description}`。`name` 唯一，重複 → `422` |
| `GET` | `/v1/agents` | `200` | `agent_id` · `name` · `description` · `latest_published_version` · `updated_at` |
| `GET` | `/v1/agents/{id}` | `200` | 上面 + `created_at` + `endpoints: {rest, openapi}` |
| `PATCH` | `/v1/agents/{id}` | `200` | 只能改 `name` / `description` |
| `DELETE` | `/v1/agents/{id}` | `204` | 硬刪，連帶所有版本、Run、稽核、key、設定（見 [agent.md](agent.md)） |
| `GET` | `/v1/agents/{id}/openapi.json` | `200` | 由 entrypoints 生成的 OpenAPI 3.1 |

`name`：英數字、`.`、`_`、`-`，首字英數，最長 255。

## 版本

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `POST` | `/v1/agents/{id}/versions` | `202` | `{semver, image_ref}`，背景驗證 |
| `GET` | `/v1/agents/{id}/versions` | `200` | 列表（含 `manifest` / `entrypoints`），不含被取代的 |
| `GET` | `/v1/agents/{id}/versions/{semver}` | `200` | 該版號最近一次註冊的那筆 |

```json
{ "agent_version_id": "…", "semver": "1.2.0", "version_id": "0123456789ab", "source_type": "OCI_IMAGE",
  "artifact": { "image_ref": "…@sha256:<64hex>", "digest": "sha256:<64hex>",
                "platform": null, "size_bytes": null, "runtime_contract": null },
  "status": "BUILDING", "error": null, "created_at": "…" }
```

- `image_ref` 只接受 `repository@sha256:<64hex>`，tag-only → `422`。
- `status`：`BUILDING` · `PUBLISHED` · `FAILED`（`SUPERSEDED` 只在 DB）。
- 失敗：`error.code = BUILD_FAILED`，`details.stage` ∈ `PULL` / `INSPECT` / `VALIDATE`。
- 同版號再送 = 取代。已有 `BUILDING` → `409`；`image_ref` 與現役相同 → `202` 回現役那筆。

## 常駐容器

| Method | Path | 回應 |
|---|---|---|
| `GET` | `/v1/agents/{id}/containers` | `200` |
| `POST` | `/v1/agents/{id}/containers`（body 可省略或 `{version}`） | `202` 預熱 |
| `POST` | `/v1/agents/{id}/containers/{cid}/restart` | `202` |
| `DELETE` | `/v1/agents/{id}/containers/{cid}` | `202` |

```json
{ "container_id": "…", "agent_id": "…", "agent_version": "1.2.0", "status": "READY",
  "inflight_runs": 3, "max_concurrent_runs": 50, "restart_count": 0,
  "started_at": "…", "last_health_at": "…", "error": null }
```

`status`：`STARTING` · `READY` · `UNHEALTHY` · `STOPPED` · `FAILED`。寫入類只登記想要的狀態，由 worker 執行。

## 下游 API key（REST 用）

| Method | Path | 回應 |
|---|---|---|
| `POST` | `/v1/agents/{id}/api-keys`，`{name}`（1–128） | `201`，明文 `key` 只出現這次 |
| `GET` | `/v1/agents/{id}/api-keys` | `200`，含已撤銷，不含 key |
| `DELETE` | `/v1/agents/{id}/api-keys/{key_id}` | `200`，帶 `revoked_at`（軟撤銷） |

```json
{ "key_id": "…", "agent_id": "…", "name": "…", "key": "zk_live_…", "key_prefix": "zk_live_a1b2",
  "created_at": "…", "last_used_at": null, "revoked_at": null }
```

建 Run 時 `Authorization: Bearer zk_live_…`：

| 請求 | 結果 |
|---|---|
| 沒帶 | 放行，`api_key_id = NULL` |
| 有效 key | 放行，記 `api_key_id` |
| 無效 / 已撤銷 | `401` |
| 別的 Agent 的 key | `403` |
| `ZENTRA_REQUIRE_AGENT_API_KEY=true` 且沒帶 | `401` |

## MCP key

| Method | Path | 回應 |
|---|---|---|
| `POST` | `/v1/mcp-keys`，`{name, agent_ids, manage_applications?, application_projects?}` | `201`，明文 `key` 只出現這次；不存在的 Agent → `404`。`manage_applications` 預設 `false`；`application_projects` 限定管理工具只碰那些專案（省略 = 全部；不存在的專案 `422`） |
| `GET` | `/v1/mcp-keys` | `200`，`{endpoint, items}`，含已撤銷 |
| `PUT` | `/v1/mcp-keys/{key_id}/agents`，`{agent_ids}` | `200`，整份取代；已撤銷 → `409` |
| `PUT` | `/v1/mcp-keys/{key_id}/permissions`，`{manage_applications, application_projects?}` | `200`；已撤銷 → `409`。兩個欄位整份取代（省略 `application_projects` = 全部專案）。開了這把 key 多出管理 Application 的工具（`specs/mcp.md`〈管理 Application〉） |
| `DELETE` | `/v1/mcp-keys/{key_id}` | `200`，帶 `revoked_at` |

```json
{ "key_id": "…", "name": "…", "key": "zmcp_live_…", "key_prefix": "zmcp_live_a1b2",
  "agent_ids": ["…"], "manage_applications": false, "application_projects": null,
  "created_at": "…", "last_used_at": null, "revoked_at": null }
```

## Token

限定權限的 token（見〈認證〉）。只有 admin 能管。明文只在建立時出現一次，DB 只存 SHA-256；撤銷是軟的（操作紀錄還指得到）。

| Method | Path | 回應 |
|---|---|---|
| `POST` | `/v1/access-tokens`，`{name, role, applications?, projects?, expires_in_days?}` | `201`，明文 `token` 只出現這次。`applications` / `projects` 必須都存在（`422`，`details.missing`），兩個不能一起給，admin 都不能帶；`expires_in_days` 1–3650，省略 = 不過期 |
| `GET` | `/v1/access-tokens` | `200`，`{items}`，含已撤銷、已過期 |
| `DELETE` | `/v1/access-tokens/{token_id}` | `200`，立即失效，重複撤銷冪等 |

```json
{ "token_id": "…", "name": "GitHub Actions: my-api", "role": "deploy", "applications": ["my-api"], "projects": null,
  "token": "zt_…", "token_prefix": "zt_AbC123", "state": "active", "created_by": "console",
  "created_at": "…", "expires_at": null, "last_used_at": null, "revoked_at": null }
```

`state` ∈ `active` / `revoked` / `expired`。`last_used_at` 最多每 60 秒更新一次。

## 使用者

Console 的人（`apps/api/services/users.py`，表見 [db.md](db.md)）。只有一個組織，人用專案分組；**邀請制，不開放自己註冊**；平台不寄信。

- **權限**：平台管理者（`is_admin`，全部）或每個專案 `read` / `deploy`（規則同〈認證〉的權限表）。建立 / 刪除 Application、機密的值、registry 憑證、專案、Agent、MCP key、token、使用者 —— 只有管理者。
- **邀請**：管理者產生一次性連結（7 天、用一次），自己傳給對方；對方設名字和密碼（至少 10 字）帳號才建立，並直接登入。同一個 email 只有最新那條有效。
- **忘記密碼**：管理者產生「重設密碼」連結（同一套，7 天、用一次）；用了之後他其他地方的登入全部登出，打錯密碼的鎖一起解掉。
- **登入**：`POST /v1/session` `{email, password}` → 設 HttpOnly、SameSite=Strict 的 cookie `zentra_session`（伺服器端登入狀態，7 天）。email 不分大小寫。錯了一律 `401 "the email or password is wrong"`（不透露有沒有這個人）；同一個 email 錯 5 次 → `429 RATE_LIMITED`，15 分鐘。
- **立即生效**：停用 → 他的登入全部刪掉，下一個請求 `401`；改權限 → 下一個請求就照新的；自己改密碼 → 其他瀏覽器登出、這個保留。
- 自己不能停用自己、不能拿掉自己的管理者。
- 密碼只存 scrypt 結果；連結、登入狀態只存 SHA-256，明文只在產生時出現一次。連結的 token 放在網址 `#` 後面（`/console/link#zl_…`），不會送到伺服器、不進存取紀錄；公開端點把它放在 body。

| Method | Path | 誰 | 回應 |
|---|---|---|---|
| `GET` | `/v1/session` | 任何人 | `{auth_required, authenticated, access, user}`；`access` ∈ `admin` / `user` / `none`；`user` = `{user_id, email, name, is_admin, projects: [{project, role}]}`，用管理者 token 登入是 `null` |
| `POST` | `/v1/session`，`{email, password}` 或 `{token}` | 任何人 | 同上並設 cookie |
| `DELETE` | `/v1/session` | 任何人 | `204`，伺服器端登入狀態一起刪 |
| `POST` | `/v1/session/password`，`{current_password, new_password}` | 用 email 登入的人 | `204`；舊密碼錯 → `422` |
| `POST` | `/v1/user-invites`，`{email, is_admin?, projects?: [{project, role}]}` | 管理者 | `201 {invite_id, kind: "invite", email, expires_at, url}`，`url` 只出現這次。已經有帳號 → `409`；管理者不能帶 projects、專案要存在（`422`） |
| `GET` | `/v1/user-invites` | 管理者 | `{items}`：還沒用的，和 30 天內用過 / 作廢 / 過期的；`state` ∈ `pending` / `used` / `revoked` / `expired` |
| `DELETE` | `/v1/user-invites/{invite_id}` | 管理者 | `200`，作廢；用過的不變 |
| `GET` | `/v1/users` | 管理者 | `{items}`：`{user_id, email, name, is_admin, projects, state: active / disabled, created_by, created_at, last_login_at, disabled_at}` |
| `PATCH` | `/v1/users/{user_id}`，`{name?, is_admin?, disabled?, projects?}` | 管理者 | `200`；`projects` 整份取代 |
| `POST` | `/v1/users/{user_id}/reset-link` | 管理者 | `201`，同邀請的回應（`kind: "reset"`、`invite_id: null`）；停用的帳號 → `422` |
| `POST` | `/v1/user-links/check`，`{token}` | 公開 | `{kind, email, is_admin, projects, expires_at}`；不能用（用過、作廢、過期、不認得）一律 `404` |
| `POST` | `/v1/user-links/use`，`{token, name?, password}` | 公開 | 同 `GET /v1/session` 並設 cookie（邀請要 `name`） |

操作紀錄：登入（含失敗、被鎖）、登出、改密碼、邀請、作廢、改權限、停用、產生重設連結、用連結，`actor` 是 `user:<email>`（用管理者 token 登入的是 `console`）。

## 操作紀錄

`GET /v1/audit?application=&actor=&outcome=&source=&limit=50&cursor=`（只有 admin）：新的在前，篩選都是完全相同才算，`limit` ≤ 200。

- **記什麼**：REST 每個修改動作（非 GET，含登入 / 登出、Console、CLI、CI）；被擋下（`401` / `403`）的請求，讀取也記；
  MCP 管理工具（`specs/mcp.md`〈管理 Application〉）的修改。**只看資料的不記**；沒帶任何憑證的 `401` 不記（掃描器會灌爆）。
- 回應送出後才寫，寫不進去只記 log，不影響原本的操作。留 90 天（寫入時每小時刪一次更舊的）。
- `actor`：同〈認證〉；MCP 是 `mcp:<key 名稱>`；認不得的 token 是 `token:<開頭幾個字>…`，錯的管理者 token / cookie 是 `unknown-bearer` / `unknown-cookie`，登入失敗是 `unknown-console`。
- `action`：Application 與 token 的路由有名字（`application.deploy`、`access_token.create`…，見 `_ROUTES`）；其他是「方法 路徑」（UUID 換成 `{id}`）；MCP 是工具名（`app_deploy`）。
- `outcome`：`OK`（< 400）· `DENIED`（401 / 403）· `FAILED`（其他錯誤、MCP 工具回錯誤）；`error_code` 是回應的錯誤 code。

```json
{ "event_id": "…", "created_at": "…", "source": "rest", "actor": "token:GitHub Actions: my-api",
  "access_token_id": "…", "mcp_key_id": null, "action": "application.deploy",
  "method": "POST", "path": "/v1/applications/my-api/deployments", "application_name": "my-api",
  "status_code": 202, "outcome": "OK", "error_code": null }
```

實測（2026-12-07）：
- 權限：`read` 部署 / 讀 Agent / 發 token / 存機密 → `403`；限 `hello-api` 的 `deploy` token：清單只有 `hello-api`，用名稱、UUID 讀別的 Application、或不存在的名稱 → `403`，`GET /v1/deployments/{hello-api 的}` → `200`，
  用 CLI 真的部署成功（部署紀錄 `actor = token:ci hello-api`），刪除 / 建立 → `403`；admin token 讀 Agent → `200`。
- 撤銷、過期（DB 改時間）→ `401` 並說明原因；`last_used_at` 有更新；admin 帶 `applications`、不存在的 Application → `422`。
- 紀錄：成功、`403`、`422`、撤銷 / 過期 token 的 `401`（記 token 名稱）都有；MCP 的 `app_update` 成功、`app_pause_schedule` 失敗都記成 `mcp:<key>`；篩選 `source`、`application` + `outcome` 正確。
- Console「存取」頁：發 token（明文一次）、限定 Application、撤銷、紀錄篩選，瀏覽器實跑沒有錯誤。

## 用量

| Method | Path | 說明 |
|---|---|---|
| `GET` | `/v1/agents/{id}/usage` | `totals` · `by_key` · `by_model`。`by_key` 一定有 `key_id: null` 列 |
| `GET` | `/v1/agents/{id}/llm-calls` | 逐筆，可翻頁 |

共用 query：`api_key_id` · `since` · `until` · `model` · `credential_source`；`llm-calls` 另有 `status_code` · `errors_only` · `limit` · `cursor`。

```json
{ "call_id": "…", "run_id": "…", "run_status": "SUCCEEDED", "api_key_id": "…", "model": "gpt-4o",
  "input_tokens": 10, "output_tokens": 0, "cost_usd": "0", "latency_ms": 120, "status_code": 429,
  "error": "rate limited", "credential_source": "AGENT", "created_at": "…" }
```

## 每個 Agent 的憑證、設定、機密、白名單、寄件者

全部綁 Agent、不綁版本，改了下一筆 Run 生效。行為看 [gateway.md](gateway.md)。

### LLM 憑證 `/v1/agents/{id}/llm-credential`

- `PUT` `{api_key (8–512), base_url?, default_model?}`
- `GET` → `{configured, last_four, base_url, default_model, updated_at}`
- `DELETE` → `204`，退回平台預設金鑰
- 沒有端點能讀回金鑰。沒設 `ZENTRA_SECRET_KEY` → `PUT` 回 `422`。

### 設定 `GET` / `PUT /v1/agents/{id}/config`

`{config: {...}, updated_at}`，整份取代。鍵名 `^[A-Za-z_][A-Za-z0-9_]{0,63}$`，≤ 100 個頂層鍵，≤ 64 KiB。明文，會進容器。

### 機密 `/v1/agents/{id}/secrets`

- `GET` → `{items: [{name, last_four, created_at, updated_at}]}`
- `PUT /{name}` `{value}`（1–4096）→ `200`
- `DELETE /{name}` → `204`；被出口規則或寄件者引用 → `409`，`details.referenced_by`
- 名字規則同設定鍵名，每個 Agent ≤ 50。Fernet 加密，沒設 `ZENTRA_SECRET_KEY` → `422`。

### 對外白名單 `/v1/agents/{id}/egress-rules`

`GET` / `POST`（`201`）/ `PUT /{rule_id}`（整條取代）/ `DELETE /{rule_id}`（`204`）。

```json
{ "host": "api.binance.com", "methods": ["GET"], "path_prefix": "/api/v3/",
  "auth_secret_name": null, "auth_header": null, "description": "…" }
```

`422` 條件：
- `host` 要是小寫主機名或 IP；不能有 `*`、scheme、port、路徑。放行該主機所有 port。
- `host` 不能是 `postgres`、`redis`、`registry`、`app`、`worker`、`localhost`、`127.0.0.0/8`、`::1`。
- `methods` 只能 `GET` / `POST`，非空。
- `auth_secret_name` 與 `auth_header` 成對，機密要存在；`auth_header` 不能是 `Accept` / `Content-Type` / `Host` / `Content-Length`。
- 每個 Agent ≤ 20 條。同 Agent `host` 重複 → `409`。

### 寄件者 `GET` / `PUT` / `DELETE /v1/agents/{id}/email-sender`

```json
{ "smtp_host": "smtp.gmail.com", "smtp_port": 587, "username": "…", "from_address": "…",
  "password_secret_name": "SMTP_PASSWORD", "allowed_recipients": ["…"] }
```

回應多 `configured`、`updated_at`。帶 `password` → `422`。`allowed_recipients` 1–10 個完整地址。`smtp_port` ∈ 587 / 465 / 25。

### 對外請求稽核 `GET /v1/agents/{id}/egress-calls`

Query：`kind`（`HTTP` / `EMAIL`）· `run_id` · `since` · `until` · `host` · `status_code` · `errors_only` · `limit` · `cursor`。

```json
{ "call_id": "…", "run_id": "…", "kind": "HTTP", "rule_id": "…", "method": "GET",
  "host": "api.binance.com", "path": "/api/v3/klines", "status_code": 200,
  "request_bytes": 0, "response_bytes": 18422, "latency_ms": 310, "error": null, "created_at": "…" }
```

`path` 不含 query string。`kind=EMAIL` 時 `host` = SMTP 主機、`path` = 收件人。
