# Application：自己開 port 的服務（API / MCP / Agent）

Agent（`specs/agent.md`）是「平台收請求、容器來拿工作」。Application 相反：**容器自己聽一個 port**，平台把它部署到 k3s、給一個對外網址。
不需要 Zentra SDK，任何語言、任何框架都可以。只跑在 k3s（`deploy/k3s/README.md`），Docker 模式沒有 Application。

範例：`examples/hello-api/`（FastAPI）。

程式：REST `apps/api/routers/applications.py` · 邏輯 `apps/api/services/applications.py` · 部署任務 `apps/worker/tasks/applications.py` · k3s 資源 `apps/sandbox/drivers/k3s_apps.py`。

## image 要符合什麼

| 項目 | 要求 |
|---|---|
| port | 聽 `spec.port`（預設 8080，≥ 1024），`0.0.0.0` |
| 身分 | 能以 uid/gid `65534` 執行（平台一律這樣跑，image 的 `USER` 會被蓋掉） |
| 檔案系統 | 根目錄唯讀，只有 `/tmp` 可寫（256 MiB） |
| 健康檢查 | 有 `spec.health_path` 就打它（2xx = 好），沒有就只看 port 有沒有在聽 |
| 啟動 | 120 秒內要通過健康檢查 |
| 關閉 | 收到 `SIGTERM` 後 30 秒內結束（平台先等 5 秒才送 `SIGTERM`，讓入口先停止送新請求） |
| 平台 | 和 k3s 節點同架構 |

image 的 `ENTRYPOINT` / `CMD` 照用（和 Agent 不同）。部署時給 tag（`ghcr.io/me/app:v1`）或 digest 都可以；平台當下把 tag 換成 digest，之後只認 digest（見〈私有 registry〉）。

## 三個概念

| | 是什麼 | 會變嗎 |
|---|---|---|
| Application | 一個服務：名稱、類型、**下一次部署要用的 spec** | spec 可以改（`PATCH`，或部署成功時換成那次的 spec） |
| Revision | image digest + 當時的 spec。同 Application 內編號 1、2、3… | 不可變。同 digest + 同 spec 重用同一個 |
| Deployment | 一次「把某個 revision 帶上線」的請求 | 狀態會走，結束後不變 |

名稱：小寫英數與 `-`，首字英文、尾字不能是 `-`，最長 30。名稱決定 k3s 資源名（`app-<name>`）與網址（`<name>.<APPS_DOMAIN>`），建立後不能改。
類型 `api` / `mcp` / `agent` 現在只是標示；CronJob / ETL / Worker 是下一階段。

## spec

```json
{ "port": 8080, "health_path": "/healthz", "replicas": 1,
  "resources": { "cpu": "500m", "memory": "512Mi" },
  "env": { "APP_VERSION": "1" },
  "expose": "public",
  "egress": [{ "cidr": "203.0.113.0/24", "ports": [443] }] }
```

| 欄位 | 預設 | 規則 |
|---|---|---|
| `port` | 8080 | 1024–65535 |
| `health_path` | null | `/` 開頭 |
| `replicas` | 1 | 1 到 `APPS_MAX_REPLICAS`（3） |
| `resources.cpu` | `500m` | 上限，10m–2；超過被放慢 |
| `resources.memory` | `512Mi` | 上限也是保留量，32Mi–2Gi；超過容器被殺掉重啟 |
| `env` | `{}` | 明文、會進容器；≤ 100 個，名稱 `^[A-Za-z_][A-Za-z0-9_]*$`，值 ≤ 4096 字。**不要放機密**（機密參照是下一步） |
| `expose` | `public` | `public` = 對外網址；`none` = 不開網址 |
| `egress` | `[]` | 允許連出的 IPv4 網段，≤ 20 條；`ports` 空 = 所有 port。有任何一條就同時開 DNS |

## 私有 registry（BYOR）

image 放在哪個 registry 都可以：Docker Hub、GHCR、ECR、Harbor、內部 registry（`localhost:6000`）。

1. 私有的先存一組**唯讀**憑證：`POST /v1/registries {host, username, password}`（GHCR：只勾 `read:packages` 的 PAT）。一個主機一組，部署時依 image 的主機自動套用。
2. 部署時 app 向 registry 把 tag 換成 digest，順便讀出 image 支援的平台。找不到、沒權限、連不到 → 當下 `422`，`details.reason` ∈ `INVALID` / `NOT_FOUND` / `UNAUTHORIZED` / `UNREACHABLE` / `UNSUPPORTED`。
3. worker 部署前比對平台：image 沒有節點的平台（例 只有 `linux/amd64`、節點是 `linux/arm64`）→ `FAILED`，stage `IMAGE`，不碰線上版本。
4. 有存憑證的主機，worker 在 `zentra-apps` 建 pull secret `zentra-registry-<主機>` 給節點拉 image。容器本身拿不到（實測容器 env 裡沒有）。

- image 名稱：沒寫主機 = Docker Hub（`nginx:1.27` = `docker.io/library/nginx:1.27`）。**一定要有 tag 或 digest**，不幫你補 `latest`。主機不能是平台服務名（`postgres`、`redis`…）。
- 登入：照 registry 回的 `WWW-Authenticate`，Bearer（向 realm 換短期 token）或 Basic；外部 registry 只走 https。manifest 與 config 的內容雜湊自己算，不只信 registry 的 header。
- 密碼只寫不讀，回應只有 `password_last_four`。`PUT` 換帳密（輪替）下一次部署起生效，k3s 的 pull secret 跟著更新；已經在跑的容器不受影響。刪掉憑證不會刪 k3s 裡已建的 pull secret（下一次部署起不再引用）。
- 加密鑰匙是 `ZENTRA_REGISTRY_SECRET_KEY`（app 與 worker 同一把），**不是** `ZENTRA_SECRET_KEY`：worker 要拿明文建 pull secret，但不該解得開 Agent 的 LLM 金鑰。沒設 → 存憑證 `422`；換過鑰匙 → 舊憑證解不開，要重存。
- 公開 image、內部 registry 不需要存憑證。

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `POST` | `/v1/registries` | `201` | `{host, username, password}`；`index.docker.io` 等寫法正規化成 `docker.io`；同主機已存在 `409` |
| `GET` | `/v1/registries` | `200` | `{items: [{registry_id, host, username, password_last_four, created_at, updated_at}]}` |
| `PUT` | `/v1/registries/{id}` | `200` | `{username, password}`，不能改主機 |
| `DELETE` | `/v1/registries/{id}` | `204` | |

## 網路（和 Agent 是兩套規則）

| | Agent 容器（`zentra-agents`） | Application（`zentra-apps`） |
|---|---|---|
| 連進來 | 不行 | 只有入口（Traefik）可以 |
| 連出去 | 只有 app 的 `:8001` | 預設全擋（含 DNS），照 `spec.egress` 逐條開 |
| 平台網段 | 擋 | **永遠擋**，不管規則怎麼寫：`APPS_EGRESS_DENY_CIDRS`（主機 `192.168.5.2`、Pod / Service 網段、metadata）+ 每個節點的 IP |

整條落在平台網段裡的規則：API 回 `422`（節點 IP 這種只有 k3s 知道的，worker 直接略過並記 log）。
比平台網段大的規則（例 `0.0.0.0/0`）會自動把平台那段挖掉。實測（2026-12-06）`0.0.0.0/0` 時：外網通，postgres / redis / app、k3s API（Service 位址與節點位址）、kubelet、metadata 都擋。

## 對外網址

`{APPS_PUBLIC_SCHEME}://{name}.{APPS_DOMAIN}:{APPS_PUBLIC_PORT}`，開發時是 `http://<name>.apps.localhost:18080`
（`*.localhost` 在瀏覽器與 curl 都指回本機，不用設 DNS）。入口是 `zentra-ingress` 裡的 Traefik，只看 `zentra-apps` 裡 class `zentra` 的 Ingress。
現在沒有 TLS、沒有在入口做認證：服務自己要驗身分。

## 一次部署

```
POST …/deployments → 寫 revision + deployment(PENDING) → 202
worker：輪到它 → IN_PROGRESS → 套用 k3s 資源 → 等新版本全部就緒、舊的收完
        → SUCCEEDED：live_revision 換成它，它的 spec 成為 Application 的 spec
        → FAILED：線上留在原本的版本（第一次部署就整組收掉）
```

- **新的先起來、通過健康檢查才收舊的**，新版壞掉時舊版一直在服務。實測（2026-12-06）：換版期間每 0.2 秒打一次，0 失敗；新版一啟動就掛時舊版 48/48 成功。
- 判失敗：拉不到 image、容器設定錯、啟動時重啟 3 次、netguard 確認不了隔離、`APPS_ROLLOUT_TIMEOUT_SECONDS`（300）內沒就緒。
  `error.code = DEPLOYMENT_FAILED`，`details.stage` ∈ `CONFIG`（k3s 沒設定、registry 憑證解不開）/ `IMAGE`（平台不符）/ `APPLY`（k3s 拒絕資源）/ `ROLLOUT`，`details.pods` 附每個 Pod 的狀態、上次結束原因（例 `OOMKilled`）與最後 20 行 log。
- 同一個 Application 同時只有一筆 `IN_PROGRESS`。排隊時又有更新的進來，舊的變 `SUPERSEDED`（CI 連推三次只部署第一筆和最後一筆）。
- 部署帶的 `spec` 只用在那一次，**成功上線後**才成為 Application 的 spec；失敗的設定不留下來。
- worker 中途掛掉：那筆在「上線上限 + 5 分鐘」後被收成 `FAILED`，後面的才能跑。
- 狀態：`PENDING` · `IN_PROGRESS` · `SUCCEEDED` · `FAILED` · `SUPERSEDED`（`apps/api/enums.py::DeploymentStatus`）。

## REST

全部要管理者 token（`specs/api.md` §認證）。`{app}` 可以是 UUID 或名稱。

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `POST` | `/v1/applications` | `201` | `{name, type, description?, spec?}`。只建立，不部署。名稱重複 `422` |
| `GET` | `/v1/applications` | `200` | 分頁 |
| `GET` | `/v1/applications/{app}` | `200` | 含 `endpoint`、`live_revision`、`latest_deployment` |
| `PATCH` | `/v1/applications/{app}` | `200` | `{description?, spec?}`：改**下一次部署**的設定，不會自己重新部署 |
| `DELETE` | `/v1/applications/{app}` | `202` | 登記刪除（`deleting: true`）；worker 收掉 k3s 資源後連 revision、部署紀錄一起刪 |
| `POST` | `/v1/applications/{app}/deployments` | `202` | `{image_ref, spec?}`，`image_ref` 是 tag 或 digest；可帶 `Idempotency-Key`（≤ 128 字）。registry 問不到 `422`，刪除中 `409` |
| `GET` | `/v1/applications/{app}/deployments` | `200` | 分頁，新的在前 |
| `GET` | `/v1/applications/{app}/revisions` | `200` | 分頁，新的在前 |
| `GET` | `/v1/deployments/{id}` | `200` | CI 輪詢用 |

`Idempotency-Key`：同 key 同內容回同一筆（不重做、也不再問 registry），同 key 不同內容 `409 VERSION_CONFLICT`（`details.deployment_id`）。「同內容」比的是呼叫端送的字串：同一個 tag 重送算同內容，即使 tag 已經指到別的 digest。

```json
{ "deployment_id": "…", "application_id": "…", "application_name": "hello-api", "revision": 2,
  "image_ref": "ghcr.io/me/app@sha256:…", "requested_image": "ghcr.io/me/app:v1", "previous_revision": 1, "status": "SUCCEEDED", "error": null,
  "actor": "admin-token", "created_at": "…", "started_at": "…", "finished_at": "…" }
```

`actor`：`admin-token`（帶 Bearer）· `console`（cookie）· `anonymous`（沒設管理者 token 的平台）。

## 設定

| 變數 | 預設 | 用途 |
|---|---|---|
| `ZENTRA_REGISTRY_SECRET_KEY` | 空 | 私有 registry 憑證的加密鑰匙（Fernet），app 與 worker 同一把。只用公開 image / 內部 registry 不必設 |
| `ZENTRA_KUBECONFIG_FILE` | 空 | compose 主機上 worker 的 kubeconfig（`deploy/k3s/kubeconfig.worker`）。沒給 → 部署 `FAILED`，stage `CONFIG` |
| `APPS_NAMESPACE` | `zentra-apps` | |
| `APPS_DOMAIN` | `apps.localhost` | 網址的網域；正式環境把 `*.<domain>` 的 DNS 指到入口 |
| `APPS_PUBLIC_SCHEME` / `APPS_PUBLIC_PORT` | `http` / `18080` | 網址用；port 0 = 不帶 port |
| `APPS_INGRESS_CLASS` | `zentra` | |
| `APPS_MAX_REPLICAS` | 3 | |
| `APPS_ROLLOUT_TIMEOUT_SECONDS` | 300 | 含拉 image |
| `APPS_EGRESS_DENY_CIDRS` | 見上 | 逗號分隔 |

## 還沒有（roadmap P0 剩下的）

機密參照注入 · log / 狀態查詢 API · 手動回滾 API · Console 頁面 · GitHub Actions 範例 · MCP 協定驗證（`type = mcp` 時打 `initialize` / `tools/list`）。
