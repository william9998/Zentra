# Application：自己開 port 的服務（API / MCP / Agent）、排程工作（CronJob）與背景工作（Worker）

Agent（`specs/agent.md`）是「平台收請求、容器來拿工作」。Application 相反：**容器自己聽一個 port**，平台把它部署到 k3s、給一個對外網址。
排程工作（`cronjob`）則是跑完就結束的程式：照排程或手動觸發，每次執行留紀錄（見〈排程工作〉）。
背景工作（`worker`）一直跑、但不聽 port、沒有網址，例如處理佇列、聊天機器人（見〈背景工作〉）。
不需要 Zentra SDK，任何語言、任何框架都可以。只跑在 k3s（`deploy/k3s/README.md`），Docker 模式沒有 Application。

範例：`examples/hello-api/`（FastAPI）· `examples/hello-mcp/`（MCP 服務）· `examples/hello-cronjob/`（排程工作）· `examples/hello-worker/`（背景工作）· `examples/hello-volume/`（有硬碟：計數存在 `/data` 的 SQLite）· CI 自動部署：`examples/github-actions/`（GitHub Actions workflow，用 `zentra` CLI）· 指令工具：`packages/cli/`（見〈CLI 與 CI〉）。
Console：`/console/applications`（清單、專案篩選、建立、私有 registry）· `/console/applications/{name}`（部署、紀錄與失敗原因、版本與回滾、執行狀況、log、機密、設定、刪除；排程工作另有執行紀錄、立刻跑、重跑、暫停排程）。

程式：REST `apps/api/routers/applications.py` · `apps/api/routers/projects.py` · 邏輯 `apps/api/services/applications.py` · 專案與上限 `apps/api/services/projects.py` · 加密 `apps/api/services/apps_vault.py` · 部署任務 `apps/worker/tasks/applications.py` · k3s 資源 `apps/sandbox/drivers/k3s_apps.py`。

## image 要符合什麼

| 項目 | 要求 |
|---|---|
| port | 聽 `spec.port`（預設 8080，≥ 1024），`0.0.0.0` |
| 身分 | 能以 uid/gid `65534` 執行（平台一律這樣跑，image 的 `USER` 會被蓋掉） |
| 檔案系統 | 根目錄唯讀，只有 `/tmp` 可寫（256 MiB，重啟就清空）；要留資料用硬碟（`spec.volume`，掛在 `/data`，見〈硬碟〉） |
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
類型：
- 服務 `api` / `mcp` / `agent`：常駐、聽 port。`mcp` 每次部署多一道 MCP 檢查（見〈MCP 檢查〉）；`api` / `agent` 只是標示。
- 排程工作 `cronjob`：見〈排程工作〉。定時跑、只手動跑（不設排程）都是這個類型。原本另有 `etl`，和 `cronjob` 運作完全相同，已併入（migration 0018 把既有的 `etl` 改成 `cronjob`）。
- 背景工作 `worker`：見〈背景工作〉。
- 類型建立後不能改。

每個 Application 屬於一個**專案**（見〈Project〉），建立時選，之後不能換。

## Project

把 Application 分組，各自有用量上限：一組用爆不會拖垮別組。只有 admin 能建立、修改、刪除專案（Console `/console/access`、CLI `zentra projects`）。

| | |
|---|---|
| `default` | 原本的 Application 都在這裡（migration 0022），namespace 沿用 `APPS_NAMESPACE`（`zentra-apps`），預設不限。不能刪 |
| 其他專案 | 名稱規則同 Application（≤ 30）；k3s namespace `zentra-apps-<名稱>`，由 worker 建 |
| 名稱與網址 | Application 名稱仍然**全平台唯一**，網址不變（`<name>.<APPS_DOMAIN>`），不帶專案 |
| 刪除 | 只能刪空的專案（還有 Application → `409 VERSION_CONFLICT`，`details.applications`）；刪掉後 worker 收掉 namespace（k3s 要幾秒才收完；這段時間內同名專案再建回來，第一次部署會等舊的收完再建，最多 180 秒）|

**上限**（`quota`，欄位給 `null` = 不限；新專案沒給 = CPU `4`、記憶體 `8Gi`、20 個 Application、硬碟 `20Gi`）：

- `cpu` / `memory`：全部 Pod 的**上限**加總（不是實際用量）。每個 Pod 算 `max(spec.resources, netguard 的 100m / 16Mi)`；服務、背景工作 = 線上版本 × `replicas`；排程工作 = 1 個 Pod（同時只跑一個）。
- 換版時新舊版會短暫同時跑：算的是**尖峰** = max(舊版全部 + 一個新 Pod, 新版全部)。背景工作 `stop_first`、排程工作、第一次部署只算新版。
- `applications`：Application 數（含刪除中的）。
- `storage`：全部 Application 的硬碟大小加總（申請的大小，不是實際用量；含刪除中的）。整數 GiB，例 `20Gi`。`default` 專案不限；加這個上限之前就有的其他專案是 `20Gi`（migration 0024）。只在硬碟**加大或新增**時檢查，超過 `422`，`details.resource = "storage"`。k3s 那邊不再擋一次（見〈硬碟〉）。
- **部署 / 回滾前就算好**，超過當場 `422 VALIDATION_ERROR`，`details = {reason: "PROJECT_QUOTA", resource: "cpu" | "memory" | "applications", limit, in_use, needed}`，訊息寫明差多少。同一個專案的部署請求一個一個算（鎖專案列），不會兩個各自沒超、加起來超過。
- k3s 再擋一次（namespace 的 ResourceQuota `project-quota`）。上限剛被調低、平台還沒算到時，Pod 建不出來 → 部署 `FAILED`，stage `ROLLOUT`，`details.reason = "PROJECT_QUOTA"`，退回舊版。
- 調低到比現在用量還低也可以：已經在跑的不受影響，之後的部署會被擋。
- 專案上限之外，**整台機器**也有上限：每個 Pod 預留 CPU `50m`、記憶體 = `resources.memory`（`resources` 是上限，CPU 可以超賣、記憶體不行），節點預留滿了新 Pod 就排不上。排不上超過 60 秒 → 部署 `FAILED`，stage `ROLLOUT`，`details.reason = "NO_CAPACITY"`，退回舊版（不等到 300 秒逾時）。實測容量見 `test/performance/CAPACITY.md`。

**k3s 上**（`apps/sandbox/drivers/k3s_apps.py` 的 `ensure_namespace`；建立 / 修改專案時與每次部署、執行前都會確保一次）：
namespace 帶 Pod Security `restricted`；網路規則同 `zentra-apps`（全擋 + 只准入口連進來）；worker 的權限是 RoleBinding → ClusterRole `zentra-app-manager`；預設 ServiceAccount 不掛 token；ResourceQuota。
worker 能建 namespace 與綁權限，但 k3s 的准入規則（`deploy/k3s/manifests/35-projects.yaml`）限制它：只能碰 `zentra-apps-*` 的 namespace、一定帶 `restricted`；RoleBinding 只能建在 `zentra-apps-*`、只能綁 `zentra-app-manager` 給它自己。
不同專案的 Application 之間不能互連（namespace 預設全擋）；同一個專案裡，被呼叫的一方用 `spec.callers` 開放（見〈專案內互連〉）。

**權限**：限定權限的 token 可以限定專案（`specs/api.md`〈認證〉），MCP key 的管理工具也可以（`specs/mcp.md`〈管理 Application〉）；都包含之後在那些專案新建的 Application。

## spec

```json
{ "port": 8080, "health_path": "/healthz", "replicas": 1,
  "resources": { "cpu": "500m", "memory": "512Mi" },
  "env": { "APP_VERSION": "1" },
  "secrets": { "DATABASE_URL": "db-url" },
  "expose": "public",
  "egress": [{ "cidr": "203.0.113.0/24", "ports": [443] }] }
```

| 欄位 | 預設 | 規則 |
|---|---|---|
| `port` | 8080 | 1024–65535 |
| `health_path` | null | `/` 開頭 |
| `mcp_path` | null（= `/mcp`） | `/` 開頭；只有 `type = mcp` 用，見〈MCP 檢查〉。沒設不會存進 spec |
| `replicas` | 1 | 1 到 `APPS_MAX_REPLICAS`（3） |
| `resources.cpu` | `500m` | 上限，10m–2；超過被放慢 |
| `resources.memory` | `512Mi` | 上限也是保留量，32Mi–2Gi；超過容器被殺掉重啟 |
| `env` | `{}` | 明文、會進容器，也會出現在 API 回應；≤ 100 個，名稱 `^[A-Za-z_][A-Za-z0-9_]*$`，值 ≤ 4096 字。**機密放 `secrets`** |
| `secrets` | `{}` | 環境變數名 → 機密名稱（見〈機密〉）；≤ 50 個；同一個名字不能同時在 `env` 和 `secrets` |
| `expose` | `public` | `public` = 對外網址；`none` = 不開網址（加上 `callers` 就是只給專案內部用的服務） |
| `callers` | `[]` | 同專案裡哪些 Application 可以呼叫它（`["*"]` = 整個專案），見〈專案內互連〉。只有服務類型有 |
| `egress` | `[]` | 允許連出的 IPv4 網段，≤ 20 條；`ports` 空 = 所有 port。有任何一條就同時開 DNS |
| `job` | 排程工作才有 | 見〈排程工作〉。其他類型帶了 `422` |
| `rollout` | 背景工作才有，`start_first` | 見〈背景工作〉。其他類型帶了 `422`。有硬碟時預設 `stop_first`，寫 `start_first` 會 `422` |
| `volume` | null | 硬碟 `{"size": "5Gi"}`，整數 GiB、`1Gi`–`20Gi`，掛在 `/data`。見〈硬碟〉。沒設不會存進 spec |

各類型用不到的欄位：明寫了 `422`，沒寫就不存。
- 排程工作不用 `port`、`health_path`、`mcp_path`、`replicas`、`expose`、`callers`、`rollout`。
- 背景工作不用 `port`、`health_path`、`mcp_path`、`expose`、`callers`、`job`。
- `resources`、`env`、`secrets`、`egress` 每種都用。

## 私有 registry（BYOR）

image 放在哪個 registry 都可以：Docker Hub、GHCR、ECR、Harbor、內部 registry（`localhost:6000`）。

1. 私有的先存一組**唯讀**憑證：`POST /v1/registries {host, username, password}`（GHCR：只勾 `read:packages` 的 PAT）。一個主機一組，部署時依 image 的主機自動套用。
2. 部署時 app 向 registry 把 tag 換成 digest，順便讀出 image 支援的平台。找不到、沒權限、連不到 → 當下 `422`，`details.reason` ∈ `INVALID` / `NOT_FOUND` / `UNAUTHORIZED` / `UNREACHABLE` / `UNSUPPORTED`。
3. worker 部署前比對平台：image 沒有節點的平台（例 只有 `linux/amd64`、節點是 `linux/arm64`）→ `FAILED`，stage `IMAGE`，不碰線上版本。
4. 有存憑證的主機，worker 在 `zentra-apps` 建 pull secret `zentra-registry-<主機>` 給節點拉 image。容器本身拿不到（實測容器 env 裡沒有）。

- image 名稱：沒寫主機 = Docker Hub（`nginx:1.27` = `docker.io/library/nginx:1.27`）。**一定要有 tag 或 digest**，不幫你補 `latest`。主機不能是平台服務名（`postgres`、`redis`…）。
- 登入：照 registry 回的 `WWW-Authenticate`，Bearer（向 realm 換短期 token）或 Basic；外部 registry 只走 https。manifest 與 config 的內容雜湊自己算，不只信 registry 的 header。
- 密碼只寫不讀，回應只有 `password_last_four`。`PUT` 換帳密（輪替）下一次部署起生效，k3s 的 pull secret 跟著更新；已經在跑的容器不受影響。刪掉憑證不會刪 k3s 裡已建的 pull secret（下一次部署起不再引用）。
- 加密鑰匙是 `ZENTRA_APPS_SECRET_KEY`（app 與 worker 同一把；Application 的機密也用它），**不是** `ZENTRA_SECRET_KEY`：worker 要拿明文建 pull secret，但不該解得開 Agent 的 LLM 金鑰。沒設 → 存憑證 `422`；換過鑰匙 → 舊憑證解不開，要重存。
- 公開 image、內部 registry 不需要存憑證。

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `POST` | `/v1/registries` | `201` | `{host, username, password}`；`index.docker.io` 等寫法正規化成 `docker.io`；同主機已存在 `409` |
| `GET` | `/v1/registries` | `200` | `{items: [{registry_id, host, username, password_last_four, created_at, updated_at}]}` |
| `PUT` | `/v1/registries/{id}` | `200` | `{username, password}`，不能改主機 |
| `DELETE` | `/v1/registries/{id}` | `204` | |

## 機密

密碼、連線字串、API key 不放 `env`（會出現在 API 回應與 revision 裡），而是：

1. 存值：`PUT /v1/applications/{app}/secrets/{name} {"value": "…"}`。名稱：英數與 `. _ -`，最長 64；值 ≤ 16384 字；一個 Application ≤ 50 個。
2. spec 引用：`"secrets": {"DATABASE_URL": "db-url"}` → 容器裡的環境變數 `DATABASE_URL` = 機密 `db-url` 的值。

- 值只寫不讀：沒有任何端點回傳值。`GET …/secrets` 只有名稱和 `used_by`（現在的 spec 裡哪些環境變數引用它）。
- revision 只記名稱、不記值：**換值不產生新 revision，下一次部署起生效**，正在跑的容器不受影響。要立刻生效就重新部署同一個 image（同一個 revision、新的一次部署）。
- 部署時引用的機密不存在 → 當下 `422`（`details.missing`）。被現在的 spec 引用的機密不能刪（`409`，`details.used_by`）；Application 刪掉時一起刪。
- 加密鑰匙和 registry 憑證同一把 `ZENTRA_APPS_SECRET_KEY`（見〈設定〉）。沒設 → 存機密 `422`；worker 解不開 → 部署 `FAILED`，stage `CONFIG`，不碰線上版本。
- 在 k3s 上：每次部署建一份自己的 Secret `app-<name>-env-<部署 id>`，建了就不改（immutable），Deployment 只引用名稱。
  新版失敗退回舊版時，舊版拿回的是**它當時的值**；上線結束後只留線上那次部署的一份。實測（2026-12-06）：換值 → 重新部署同 image 拿到新值、revision 不變；
  換值後部署一個會當掉的版本 → `FAILED`，線上仍是舊值；k3s 上只剩一份 Secret；刪 Application 後 Secret 也清掉。

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `GET` | `/v1/applications/{app}/secrets` | `200` | `{items: [{name, used_by, created_at, updated_at}]}` |
| `PUT` | `/v1/applications/{app}/secrets/{name}` | `200` | `{value}`；建立或換值 |
| `DELETE` | `/v1/applications/{app}/secrets/{name}` | `204` | 被 spec 引用 `409`，不存在 `404` |

## 硬碟

`/tmp` 重啟就清空。要留資料（SQLite、上傳的檔、機器人的紀錄）就在 spec 加 `"volume": {"size": "5Gi"}`：容器裡多一個 `/data`（uid 65534 可寫）。服務、背景工作、排程工作都可以用。

| | 規則 |
|---|---|
| 屬於誰 | Application，不屬於某個版本。重啟、換版、回滾都留著；**刪掉 Application 才會一起刪**（資料也清掉） |
| 什麼時候建 | 第一次帶 `volume` 的部署。那是 Application 的**第一次**部署且失敗了，硬碟跟其他資源一起收掉 |
| 拿掉 | 不行。部署時明寫的 spec 沒有 `volume` → `422`（`details.current_size`），避免手滑把資料刪了。只帶 image 的部署（不帶 spec）會自動沿用現在的硬碟 |
| 回滾 | 回到沒有硬碟、或大小不同的版本：硬碟照樣掛，大小不變 |
| 份數 | 只能 1 份：`replicas` 必須是 1（`422`），回滾到 `replicas` > 1 的版本也擋。兩份同時寫同一顆硬碟容易把資料寫壞 |
| 換版 | **先停舊的、再起新的**（k3s `Recreate`），同時只有一份在寫。所以每次部署會中斷：舊版結束的時間 + 新版啟動到通過健康檢查的時間（實測約 5 秒）。程式要在收到 `SIGTERM` 後馬上結束，不然平台要等滿 30 秒才強制結束，這 30 秒也算在中斷裡 |
| 加大 | 部署時把 `size` 改大；要在專案的 `storage` 上限內 |
| 縮小 | 可以，但**最近 30 分鐘內量到的實際用量**要小於新的大小；量不到、或放不下 → `422`（訊息寫現在用了多少） |

**大小只是記帳，不是硬性限制。** 硬碟用 k3s 內建的 local-path（資料放在節點的 `/var/lib/rancher/k3s/storage/`），它不會擋住寫超過的程式，也不能改大小。所以：

- 平台自己記大小（`applications.volume_gib`）、算進專案上限；k3s 上的 PVC 維持建立時的大小，之後加大縮小都不動它。
- 實際用量：`zentra-storage` namespace 的 disk-meter 每 5 分鐘 `du` 一次每顆硬碟（`deploy/k3s/manifests/60-storage.yaml`），worker 每分鐘把結果寫回 DB。`GET /v1/applications/{app}` 的 `volume`：

```json
{ "mount_path": "/data", "size": "5Gi", "used_bytes": 314585088, "measured_at": "…", "over": false }
```

- `over = true`（用量超過大小）時 Console 標紅；平台**不會**自動刪資料或停掉 Application。
- 一直寫下去會寫滿整台機器的硬碟，所有 Application 一起受影響。這是單機的限制，要硬性擋住得換別的儲存方式。
- 備份還沒做（P3 之後的安裝 / 升級 / 備份）：VM 整台刪掉，硬碟裡的資料就沒了。

實測（2026-12-08，`examples/hello-volume`：計數存在 `/data` 的 SQLite）：
- 部署、換版、刪掉 Pod 重建、回滾：計數都接著往上加。
- 換版中斷：程式不處理 `SIGTERM` 約 36 秒；處理了約 5 秒（每 0.5 秒打一次健康檢查量的）。
- 寫 300 MB → 量到 `314585088`；寫 2.1 GB 到 2Gi 的硬碟 → `over: true`；這時縮小到 1Gi → `422`（用了 2.05Gi）；刪掉資料、重新量過之後縮小成功，資料還在。
- 有硬碟又設 `replicas: 2`、明寫 spec 拿掉 `volume`、超過專案的 `storage`、背景工作寫 `start_first`：都 `422`，訊息寫明原因。
- 背景工作加硬碟後回滾到沒有硬碟的版本：硬碟照樣掛著；之後只帶 image 的部署沿用硬碟、換版方式是 `stop_first`。
- 排程工作：兩次手動執行讀寫同一個檔，第二次讀到第一次寫的。
- 刪掉 Application：PVC 與節點上的資料目錄都不見了。

## 回滾

`POST /v1/applications/{app}/rollback {"revision": N}` → `202` + 一筆新的部署，和一般部署走同一套流程（新的先起來、通過健康檢查才換；失敗留在原本的版本）。

- 不帶 `revision`（或不帶 body）= 目前線上版本之前、最近一次上線成功的版本；沒有 → `422`。版本不存在 → `404`。
- 不重問 registry：revision 本來就用 digest 記著 image。成功後那個版本的 spec 成為 Application 的 spec（和一般部署一樣）。
- 機密用**現在的值**（換過值的話，不會回到當時的值）。
- 硬碟照舊（見〈硬碟〉）：大小不變，不會因為那個版本沒有硬碟就拿掉。
- 部署紀錄裡 `requested_image` 是 `null`（不是呼叫端送 image 來的）。可帶 `Idempotency-Key`，規則同部署。

## 狀態與 log

api 沒有 kubeconfig，這兩個端點請 worker 去讀 k3s 並等它回來（最多 15 秒）。查詢走自己的佇列 `q.inspect`、worker 容器裡另一個行程（執行緒，`INSPECT_CONCURRENCY`，預設 8），部署把 worker 名額佔滿時也不用排隊；worker 沒回應或 k3s 沒設定 → `503 SANDBOX_ERROR`。

- `GET /v1/applications/{app}/status`：k3s 上**現在實際**在跑什麼（`GET /v1/applications/{app}` 是 DB 裡的期望狀態）。
  `{application_name, live_revision, replicas, ready_replicas, updated_replicas, pods: [{pod, revision, deployment_id, phase, ready, restarts, waiting, last_exit, started_at}], events, observed_at}`。
  `events` 是最近 20 筆警告（拉不到 image、健康檢查沒過、被 OOM 殺掉、一直重啟…），已經被收掉的 Pod（例 剛才失敗那版）的也在。
- `GET /v1/applications/{app}/logs?tail=200&since_seconds=&previous=false&pod=`：每個 Pod 最後 `tail`（≤ 2000）行，每行帶時間戳；
  每個 Pod 最多 256 KiB（超過 `truncated: true`），最多 10 個 Pod。`previous=true` 看上一次（已經掛掉的）容器，查當機原因用；讀不到時該 Pod 的 `error` 有原因。`pod` 不屬於這個 Application → `404`。

## 用量與流量

`GET /v1/applications/{app}/metrics`（read 權限，限定專案的 token / MCP key 只看得到自己的專案）。兩塊同時問、各自可以缺，
缺的那塊是 `null` 並說明原因，另一塊照常回：

- **用量**（一定有）：worker 問 k3s 內建的 metrics-server，每個 Pod 的 app 容器**現在**用了多少、占上限幾 %（約每 15 秒更新）。
  `pods: [{pod, revision, phase, cpu_millicores, memory_mib, cpu_limit_millicores, memory_limit_mib, cpu_percent, memory_percent}]`；
  剛起來的 Pod 數字是 `null`。拿不到時 `usage_unavailable` ∈ `METRICS_UNAVAILABLE`（叢集沒有 metrics-server）·
  `WORKER_TIMEOUT` · `K3S_ERROR` · `NOT_CONFIGURED`。worker 權限：ClusterRole `zentra-app-manager` 的 `metrics.k8s.io/pods` get / list。
- **流量**（要接監控）：最近 1 小時**經過入口**的請求，問監控主機的 Prometheus（`PROMETHEUS_URL`），數字是 Traefik 的
  （service 標籤 `<namespace>-app-<名稱>-80@kubernetes`）。
  `traffic: {window_seconds: 3600, step_seconds: 120, requests, errors_5xx, error_ratio, p95_ms, points: [{at, requests_per_minute, error_ratio, p95_ms}]}`；
  每點是前 5 分鐘的平均，沒有請求時 `error_ratio` / `p95_ms` 是 `null`。`traffic` 是 `null` 時 `traffic_unavailable` ∈
  `NOT_CONFIGURED`（沒設 `PROMETHEUS_URL`）· `UNREACHABLE`（連不上或回錯，5 秒逾時）· `NO_INGRESS`（背景工作、排程工作、`expose = none`）。
  同一個 app 的流量 15 秒內共用一次查詢（Prometheus 本來就 15 秒抓一次），很多人同時開著頁面也只問一次；所以數字（含 `UNREACHABLE`）最多晚 15 秒。
- 平台不依賴監控：監控停了，部署、狀態、log 照常，只是流量那塊顯示不出來。

監控主機那邊（`monitoring/README.md`〈k3s 上的 Application〉）另外看得到：每個 app 的 CPU / 記憶體歷史、重啟與 OOM、
專案上限用了多少、排程工作失敗、Application 的 log（Loki 留 7 天，Pod 收掉之後還查得到），以及告警
（OOM、15 分鐘重啟 3 次、5xx 超過 5%、排程工作失敗、專案用量超過 90%）。告警目前只亮在 Prometheus / Grafana，不通知人。

## MCP 檢查（`type = mcp`）

健康檢查只知道「程式活著」，不知道它是不是真的 MCP 服務。`type = mcp` 的新版本在健康檢查之後，平台再用 MCP 協定實際打一次，**通過了才接流量**：

1. `initialize`：要回 JSON-RPC 結果，帶 `protocolVersion`、`serverInfo.name`、`capabilities`。
2. `notifications/initialized`：要回 2xx。
3. `tools/list`：有宣告 `capabilities.tools` 才打；每個工具要有 `name` 和 `inputSchema`。

- 打 `spec.mcp_path`（預設 `/mcp`），**Streamable HTTP**（回 JSON 或 SSE 都可以，有沒有 `Mcp-Session-Id` 都可以）。舊的 HTTP+SSE 傳輸不支援。
- 回 `401` 且帶 `WWW-Authenticate`（要登入的 MCP 服務，MCP 授權規格就是這樣回）→ 算通過，`auth_required: true`，不列工具。
- 怎麼做到「先不接流量」：Pod 多一道就緒條件（k3s readiness gate `zentra.io/mcp-ready`）。worker 經過 k3s API server 的 Pod proxy 打這個 Pod（使用者程式不用開任何額外的門），通過才把條件設成 True。所以新版不是 MCP 時，流量一直在舊版，舊版也不會被收掉。
- 健康檢查過了之後 30 秒內還沒通過 → `FAILED`，stage `MCP`，`details.mcp` 有卡在哪一步、HTTP 狀態、對方回的前 500 字。
- 通過 → 部署紀錄的 `mcp_check`：`{path, auth_required, protocol_version, server: {name, version}, tool_count, tools（最多 100 個名稱）, more_tools, checked_at}`。
- 之後才冒出來的 Pod（被重排、刪掉重建）也要通過才接流量：worker 每 5 秒補檢查（線上版本的 Pod 馬上檢查）。`/status` 的 `pods[].mcp_ready` 看得到（`false` = 活著但還沒通過、不接流量；非 MCP 類型是 `null`）。
- 檢查只在上線前做一次，不是持續監控；之後 MCP 壞掉不會自己下線。

實測（2026-12-07，`examples/hello-mcp`，MCP Python SDK 2.3）：
- 通過：預設 SSE + session 和 JSON + 無 session 兩種回法都通過，記下 2 個工具。
- 把 hello-api（不是 MCP）當新版部署：失敗在 `initialize`（HTTP 404），期間每 0.5 秒打一次線上網址，150/150 成功，線上留在 v1。
- `mcp_path` 填錯：失敗，訊息提示檢查 `mcp_path`。
- 刪掉線上 Pod：新 Pod 約 12 秒後通過並接回流量（含啟動時間）。
- 同 image、同設定重新部署一個早就存在的 `api` 類型 app：版本號不變（加了 `mcp_path` 欄位，舊 spec 的雜湊不受影響）。

## 排程工作（`type = cronjob`）

跑完就結束的程式，例如每天凌晨清洗資料。容器照 image 的 `ENTRYPOINT` / `CMD` 跑，結束代碼 0 = 成功。不用開 port、不用健康檢查、沒有網址。安全基線、網路規則（連出預設全擋、照 `egress` 開）、機密都和服務一樣。

```json
{ "job": { "schedule": "0 2 * * *", "timezone": "UTC", "concurrency": "forbid",
           "timeout_seconds": 3600, "retries": 0 },
  "resources": { "cpu": "500m", "memory": "512Mi" }, "secrets": { "DATABASE_URL": "db-url" } }
```

| `job` 欄位 | 預設 | 規則 |
|---|---|---|
| `schedule` | null | cron 5 欄（分 時 日 月 星期，例 `0 2 * * *`）或 `@hourly` / `@daily` / `@weekly` / `@monthly` / `@yearly`。**null = 只能手動觸發** |
| `timezone` | `UTC` | IANA 名稱（例 `Asia/Taipei`），排程照它算 |
| `concurrency` | `forbid` | 上一次還沒跑完時：`forbid` 這次跳過 / `allow` 同時跑 / `replace` 停掉舊的換新的 |
| `timeout_seconds` | 3600 | 10–86400；超過就停掉，算失敗（`DeadlineExceeded`） |
| `retries` | 0 | 0–10；程式失敗時再試幾次（每次新的容器） |

**部署不會執行**：排程工作「上線」只是換掉下次執行要用的版本（避免意外多處理一次資料）。部署當下照樣檢查 image 和架構；程式本身有沒有問題，要等下一次排程或按「立刻跑一次」。版本、回滾和服務一樣。

**執行紀錄**（`application_runs`）：每次執行一筆，觸發方式 `SCHEDULE` / `MANUAL` / `RERUN`、版本、開始與結束時間、結果。
- 狀態：`PENDING`（登記了、還沒交給 k3s）→ `RUNNING` → `SUCCEEDED` / `FAILED`（`apps/api/enums.py::JobRunStatus`）。
- 失敗的 `reason`：`Error`（結束代碼不是 0，`exit_code` 有值）· `OOMKilled`（記憶體用完。cgroup v2 的主機上 k3s 偶爾把它回報成 `Error` + `exit_code` 137，這時 `message` 會提示「多半是記憶體」）· `DeadlineExceeded`（超過 `timeout_seconds`）· `ImagePullBackOff` 等拉不到 image / 容器設定錯（不等到 timeout，立刻判失敗並停掉）· `NetworkIsolation`（netguard 確認不了隔離）· `Disappeared`（k3s 裡的 Job 被手動刪掉）。
- **log 最後 64 KB 存進資料庫**（`log_truncated` 表示前面截掉了）。k3s 的 Job 平台記完結果就刪，DB 是長期紀錄。跑的期間每 10 秒存一份快照：超時被停掉時 k3s 會立刻刪掉容器，這時留下的是最後一份快照（最多少最後 10 秒）。還在跑時也可以看 `GET …/logs`。
- 每個 Application 只留最近 100 筆。
- worker 每 10 秒同步一次，所以紀錄最多晚 10 秒出現、結束。

**操作**
- 立刻跑一次：用現在線上的版本馬上跑（暫停排程時也可以）。還有一筆在跑、且 `concurrency` 不是 `allow` → `409`。
- 重跑：對某一筆跑完的紀錄再跑一次，用的是**現在線上的版本**（修好程式部署後，重跑昨晚失敗的那次）。新紀錄的 `rerun_of` 指向原本那筆。
- 暫停 / 恢復排程：暫停期間不會自動觸發，正在跑的不受影響；暫停期間錯過的不補跑（恢復時重建 CronJob：k3s 原本會把 5 分鐘內錯過的那次立刻補跑，實測過）。暫停是 Application 的開關，不是 spec（不會產生新版本）。

**時間**
- 平台或 k3s 停機時錯過的排程：5 分鐘內恢復就補跑一次，超過就跳過（不會一次補一堆）。
- `concurrency = forbid` 跳過的那次，k3s 不留任何紀錄，執行紀錄裡也看不到。
- 失敗不會通知（告警是 roadmap P2）。

實測（2026-12-07，`examples/hello-cronjob`，當時叫 hello-etl）：
- 排程：每分鐘的排程準時跑；時區設 `Asia/Taipei` 排 13:37，在 05:37 UTC 觸發。部署當下沒有執行。
- 結果：成功；`FAIL=1` → `Error`（結束代碼 3）；記憶體 64Mi 吃爆 → `OOMKilled`（137）；跑超過 15 秒 → `DeadlineExceeded`，log 留到第 14 筆；3000 行 log → 存最後 64 KB、`log_truncated: true`；手動刪掉 k3s 的 Job → `Disappeared`。
- 操作：手動跑、重跑（部署修好的 v3 後重跑 v2 失敗的那筆，用 v3 成功，`rerun_of` 指回原本那筆）、有一筆在跑時再按 → `409`、回滾到 v3 後 CronJob 換回 v3 的設定。
- 暫停 / 恢復：暫停後不再觸發；恢復在分鐘中間，沒有補跑，下一次在整分。
- 連不到平台：job 裡連 `redis:6379` → blocked。
- 刪除 Application：CronJob、Job、執行紀錄一起收掉。

k3s：有排程 → CronJob `app-<name>`（照排程建 Job `app-<name>-<分鐘數>`）；手動 / 重跑 → worker 直接建 Job `app-<name>-r-<id>`。沒有排程就沒有 CronJob。

## 背景工作（`type = worker`）

一直跑的程式，但不聽 port、沒有網址：處理佇列、定期抓資料、Telegram / Discord 機器人。部署、版本、回滾、機密、狀態、log、連外規則都和服務一樣，只是 k3s 上沒有 Service 和 Ingress，`endpoint` 一律 `null`。

```json
{ "replicas": 1, "rollout": "start_first",
  "resources": { "cpu": "500m", "memory": "512Mi" },
  "env": { "QUEUE": "emails" }, "egress": [{ "cidr": "0.0.0.0/0" }] }
```

**怎樣算啟動成功：** 沒有 port 可以問，所以看容器有沒有撐住：**連續跑 10 秒沒結束**就算成功（k3s `minReadySeconds`）。10 秒內結束就從頭算，重啟 3 次判失敗（stage `ROLLOUT`，`details.pods` 附最後幾行 log）。
- 程式自己正常結束（結束代碼 0）也算當掉：背景工作應該一直跑。跑完就結束的用 `cronjob`。
- 上線之後當掉由 k3s 重啟，`/status` 看得到重啟次數。
- 程式卡住但沒結束（例 死結），平台看不出來；要等 P2 監控。

**換版方式（`rollout`）：**

| 值 | 做法 | 適合 |
|---|---|---|
| `start_first`（預設） | 新的先起來、穩定 10 秒後才停舊的。不中斷，但換版時新舊兩版**同時跑約 10 秒** | 一般佇列程式（同時兩份一起拿工作沒問題） |
| `stop_first` | 先停舊的、再起新的（k3s `Recreate`）。保證同時只有一份，中間停幾秒 | 同時兩份會出錯的程式，例 聊天機器人（會互搶訊息） |

- 停舊版時容器先收到 SIGTERM，有 30 秒把手上的工作做完，之後才被強制結束。
- `stop_first` 換版失敗：舊版已經停了，平台重新起舊版，所以**中間會停一分多鐘**（新版要先當掉 3 次才判失敗）。
- 換版方式記在每個版本裡：回滾到某一版就用那一版的方式。

實測（2026-12-07，`examples/hello-worker`）：
- 第一次部署約 16 秒上線（啟動幾秒＋穩定 10 秒）；k3s 只有 Deployment，沒有 Service、Ingress。
- `CRASH_AFTER=0`（一啟動就當掉）、`CRASH_AFTER=5`（撐不到 10 秒）：都判失敗，線上那個 Pod 從頭到尾沒被動過。
- `start_first`：新版 06:25:00 起來，舊版處理到 06:25:09 才收到 SIGTERM、做完手上那筆結束，重疊約 10 秒。
- `stop_first`：舊版 06:25:22 收尾結束，新版 06:25:28 才起來，沒有重疊。新版一啟動就當掉 → 失敗，舊版重新起來、線上版本不變。
- 回滾到 `start_first` 的版本：k3s 換回 RollingUpdate。
- 連外開 `0.0.0.0/0`：平台 redis（`192.168.5.2:6379`）照樣擋，`1.1.1.1:443` 連得到。
- 同 image、同設定重新部署既有的 `api`：版本號不變（`rollout` 沒設不會存進 spec）。

## 網路（和 Agent 是兩套規則）

| | Agent 容器（`zentra-agents`） | Application（`zentra-apps` 與 `zentra-apps-*`） |
|---|---|---|
| 連進來 | 不行 | 入口（Traefik），加上同專案裡 `spec.callers` 列名的 Application |
| 連出去 | 只有 app 的 `:8001` | 預設全擋（含 DNS），照 `spec.egress` 逐條開；被別人列為 callers 的，另外連得到那些 app（含 DNS） |
| 平台網段 | 擋 | **永遠擋**，不管規則怎麼寫：`APPS_EGRESS_DENY_CIDRS`（主機 `192.168.5.2`、Pod / Service 網段、metadata）+ 每個節點的 IP |

整條落在平台網段裡的規則：API 回 `422`（節點 IP 這種只有 k3s 知道的，worker 直接略過並記 log）。
比平台網段大的規則（例 `0.0.0.0/0`）會自動把平台那段挖掉。實測（2026-12-06）`0.0.0.0/0` 時：外網通，postgres / redis / app、k3s API（Service 位址與節點位址）、kubelet、metadata 都擋。

## 專案內互連

同一個專案裡，**被呼叫的一方**決定誰能連它：

```json
{ "port": 8080, "expose": "none", "callers": ["web"] }
```

- 呼叫的一方用**專案內網址** `http://app-<名稱>`（Service `app-<名稱>`:80 → 容器的 port；同一個 namespace，短名稱就解析得到）。
  Application 的回應有 `internal_url`；背景工作、排程工作是 `null`（不開 port，不能被呼叫，但可以呼叫別人）。
- `callers`：同專案、**已經存在**的 Application 名稱，≤ 50 個；`["*"]` = 整個專案（不能和名稱混寫）；空 = 誰都不行（預設，和沒有這個功能時一樣）。
  別的專案、不存在的名稱、寫自己 → `422`（`details.field = "spec.callers"`，找不到的在 `details.missing`）。
  只在寫入時檢查：之後被刪掉的名稱留著沒有作用（沒有那個 app 的 Pod）。
- 和 `egress` 一樣是 spec 的一部分：**下次部署才生效**，`deploy` 權限就能改。看的是**線上版本**的 `callers`。
- 跨專案永遠不行。平台網段照樣擋：開的只有「同 namespace、被列名的 app」這一條路。
- 流量統計（〈用量與流量〉、Grafana）只算經過入口的請求，專案內互相呼叫不算。

k3s 上兩種規則，缺一不可（namespace 預設兩個方向都擋），由 worker 的 `zentra.project.network` 照每個 Application
線上版本的 `callers` 對齊（部署成功、刪除 Application 之後各跑一次；冪等）：

| NetworkPolicy | 管什麼 |
|---|---|
| `app-<名稱>-callers`（被呼叫的一方，有 `callers` 才有） | 只准列名的 app 的 Pod 連進它的 port（`["*"]` = 這個 namespace 裡平台管的全部 Pod） |
| `internal-callers`（每個 namespace 一條，有人被列名才有） | 被列名的 app 可以連出到「有開放的 app 的 Pod」，加上 DNS（只到 CoreDNS） |

**DNS 只開給參與互連的 app**：能查 DNS 的程式可以把少量資料藏在查詢的名字裡送出去，所以沒被列為 callers 的 app
維持「連外全擋（含 DNS）」。

實測（2026-12-07，專案 `net-a`：`web`、`other`、`backend`（`expose: none`、`callers: ["web"]`），`net-b`：`outsider`）：
`web` → `http://app-backend/` 200；`other` → 同一個網址查不到名稱、直接打 Service IP 被拒；`outsider`（別的專案）→ 查不到、打 IP 被拒；
`web` → `app-other`（沒開放）、主機上的 app、k3s API（`10.43.0.1`）、外網都被拒。`callers: ["*"]` 後 `other` 連得到、`outsider` 仍然不行；
排程工作當呼叫方（`PROBE=app-backend:80`）連得到。存了 spec 但還沒部署時不生效；拿掉 `callers` 再部署、或刪掉 `backend`，兩條規則都跟著收掉。
沒寫 `callers` 的既有 Application 用同一個 image 重新部署，不會多出新版本（空的 `callers` 不進 spec）。

## 對外網址

`{APPS_PUBLIC_SCHEME}://{name}.{APPS_DOMAIN}:{APPS_PUBLIC_PORT}`，開發時是 `http://<name>.apps.localhost:18080`
（`*.localhost` 在瀏覽器與 curl 都指回本機，不用設 DNS）。入口是 `zentra-ingress` 裡的 Traefik，只看 class `zentra` 的 Ingress（每個專案的 namespace 都看；這個 class 的 Ingress 只有 worker 建得出來）。
現在沒有 TLS、沒有在入口做認證：服務自己要驗身分。

## 一次部署

```
POST …/deployments → 寫 revision + deployment(PENDING) → 202
worker：輪到它 → IN_PROGRESS → 套用 k3s 資源 → 等新版本全部就緒、舊的收完
        → SUCCEEDED：live_revision 換成它，它的 spec 成為 Application 的 spec
        → FAILED：線上留在原本的版本（第一次部署就整組收掉）
```

- **新的先起來、通過健康檢查才收舊的**，新版壞掉時舊版一直在服務（背景工作看 `rollout`，見〈背景工作〉）。實測（2026-12-06）：換版期間每 0.2 秒打一次，0 失敗；新版一啟動就掛時舊版 48/48 成功。
- 判失敗：拉不到 image、容器設定錯、節點放不下超過 60 秒（`NO_CAPACITY`）、啟動時重啟 3 次、netguard 確認不了隔離、MCP 檢查沒過（`type = mcp`）、`APPS_ROLLOUT_TIMEOUT_SECONDS`（300）內沒就緒。
  `error.code = DEPLOYMENT_FAILED`，`details.stage` ∈ `CONFIG`（k3s 沒設定、registry 憑證或機密解不開、機密被刪了、專案 namespace 建不起來）/ `IMAGE`（平台不符）/ `APPLY`（k3s 拒絕資源）/ `ROLLOUT` / `MCP`（見〈MCP 檢查〉），`details.pods` 附每個 Pod 的狀態、上次結束原因（例 `OOMKilled`）與最後 20 行 log。
- 同一個 Application 同時只有一筆 `IN_PROGRESS`。排隊時又有更新的進來，舊的變 `SUPERSEDED`（CI 連推三次只部署第一筆和最後一筆）。
- 部署帶的 `spec` 只用在那一次，**成功上線後**才成為 Application 的 spec；失敗的設定不留下來。
- `SUCCEEDED` 之後最多約 5 秒，偶爾還會打到舊版（舊版收尾等入口更新的那 5 秒）。
- worker 中途掛掉：那筆在「上線上限 + 5 分鐘」後被收成 `FAILED`，後面的才能跑。
- 狀態：`PENDING` · `IN_PROGRESS` · `SUCCEEDED` · `FAILED` · `SUPERSEDED`（`apps/api/enums.py::DeploymentStatus`）。

## REST

要管理者 token，或權限夠的限定權限 token（`specs/api.md`〈認證〉：`read` 只讀、`deploy` 再加部署 / 回滾 / 執行 / 暫停 / 改 spec，建立、刪除、機密的值、專案只有 admin）。`{app}` 可以是 UUID 或名稱，`{project}` 是名稱或 UUID。

| Method | Path | 回應 | 說明 |
|---|---|---|---|
| `POST` | `/v1/applications` | `201` | `{name, type, project?, description?, spec?}`。`project` 省略 = `default`。只建立，不部署。名稱重複、沒有這個專案、專案的 Application 數到上限 `422` |
| `GET` | `/v1/applications` | `200` | 分頁；`?project=` 只列那個專案。限定專案的 token 只看得到自己的 |
| `GET` | `/v1/applications/{app}` | `200` | 含 `endpoint`、`live_revision`、`latest_deployment`；排程工作另有 `schedule: {schedule, timezone, paused, next_run_at}`（線上版本的排程） |
| `PATCH` | `/v1/applications/{app}` | `200` | `{description?, spec?}`：改**下一次部署**的設定，不會自己重新部署 |
| `DELETE` | `/v1/applications/{app}` | `202` | 登記刪除（`deleting: true`）；worker 收掉 k3s 資源後連 revision、部署紀錄一起刪 |
| `GET` | `/v1/application-delete-requests?status=PENDING` | `200` | AI（MCP）送來的刪除申請，新的在前，最多 100 筆（見 `specs/mcp.md`〈管理 Application〉） |
| `POST` | `/v1/application-delete-requests/{id}/approve` | `200` | 同意：和 `DELETE` 一樣登記刪除。已處理過或過期 → `409` |
| `POST` | `/v1/application-delete-requests/{id}/reject` | `200` | 拒絕：Application 不動。已處理過或過期 → `409` |
| `POST` | `/v1/applications/{app}/deployments` | `202` | `{image_ref, spec?}`，`image_ref` 是 tag 或 digest；可帶 `Idempotency-Key`（≤ 128 字）。registry 問不到 `422`，刪除中 `409` |
| `GET` | `/v1/applications/{app}/deployments` | `200` | 分頁，新的在前 |
| `GET` | `/v1/applications/{app}/revisions` | `200` | 分頁，新的在前 |
| `POST` | `/v1/applications/{app}/rollback` | `202` | `{revision?}`，見〈回滾〉 |
| `GET` | `/v1/applications/{app}/status` | `200` | k3s 上的實況，見〈狀態與 log〉 |
| `GET` | `/v1/applications/{app}/logs` | `200` | 見〈狀態與 log〉 |
| `GET` | `/v1/applications/{app}/metrics` | `200` | 現在的 CPU / 記憶體與最近 1 小時的流量，見〈用量與流量〉 |
| `GET`·`PUT`·`DELETE` | `/v1/applications/{app}/secrets[/{name}]` | | 見〈機密〉 |
| `GET` | `/v1/applications/{app}/runs` | `200` | 排程工作的執行紀錄，分頁，新的在前；不含 log |
| `GET` | `/v1/applications/{app}/runs/{run_id}` | `200` | 單筆，含 `log_tail` |
| `POST` | `/v1/applications/{app}/runs` | `202` | 立刻跑一次；可帶 `Idempotency-Key`。服務類型 `422`、還沒上線 `422`、有一筆在跑 `409` |
| `POST` | `/v1/applications/{app}/runs/{run_id}/rerun` | `202` | 重跑（用現在線上的版本）；原本那筆還沒跑完 `409` |
| `POST` | `/v1/applications/{app}/pause` · `/resume` | `200` | 暫停 / 恢復排程，冪等；回 Application |
| `GET` | `/v1/deployments/{id}` | `200` | CI 輪詢用 |
| `GET` | `/v1/projects` | `200` | 全部專案（`default` 在最前），含 `namespace`、`quota`、`usage`（現在算進上限的量）。admin |
| `GET` | `/v1/projects/{project}` | `200` | admin |
| `POST` | `/v1/projects` | `201` | `{name, description?, quota?: {cpu, memory, applications}}`。名稱重複或叫 `default` `422`。admin |
| `PATCH` | `/v1/projects/{project}` | `200` | `{description?, quota?}`，`quota` 整份取代。admin |
| `DELETE` | `/v1/projects/{project}` | `204` | 只能刪空的（`409`）；`default` `422`。admin |

`Idempotency-Key`：同 key 同內容回同一筆（不重做、也不再問 registry），同 key 不同內容 `409 VERSION_CONFLICT`（`details.deployment_id`）。「同內容」比的是呼叫端送的字串：同一個 tag 重送算同內容，即使 tag 已經指到別的 digest。

```json
{ "deployment_id": "…", "application_id": "…", "application_name": "hello-api", "revision": 2,
  "image_ref": "ghcr.io/me/app@sha256:…", "requested_image": "ghcr.io/me/app:v1", "previous_revision": 1, "status": "SUCCEEDED", "error": null,
  "actor": "admin-token", "mcp_check": null, "created_at": "…", "started_at": "…", "finished_at": "…" }
```

`actor`：`admin-token`（帶 Bearer）· `console`（cookie）· `token:<名稱>`（限定權限的 token，≤ 32 字）· `anonymous`（沒設管理者 token 的平台）· `mcp:<key 名稱>`（AI 透過 MCP，見 `specs/mcp.md`〈管理 Application〉）。每個修改動作另外記在操作紀錄（`specs/api.md`〈操作紀錄〉）。
Application 的回應有 `project`（專案名稱），另有 `delete_request`：AI 送來、還在等人處理的刪除申請（沒有是 `null`）。

## 設定

| 變數 | 預設 | 用途 |
|---|---|---|
| `ZENTRA_APPS_SECRET_KEY` | 空 | 私有 registry 憑證與 Application 機密的加密鑰匙（Fernet），app 與 worker 同一把。不用私有 image、不用機密就不必設。舊名 `ZENTRA_REGISTRY_SECRET_KEY` 照樣認得 |
| `ZENTRA_KUBECONFIG_FILE` | 空 | compose 主機上 worker 的 kubeconfig（`deploy/k3s/kubeconfig.worker`）。沒給 → 部署 `FAILED`，stage `CONFIG` |
| `APPS_NAMESPACE` | `zentra-apps` | `default` 專案的 namespace。其他專案是 `zentra-apps-<名稱>` |
| `APPS_DOMAIN` | `apps.localhost` | 網址的網域；正式環境把 `*.<domain>` 的 DNS 指到入口 |
| `APPS_PUBLIC_SCHEME` / `APPS_PUBLIC_PORT` | `http` / `18080` | 網址用；port 0 = 不帶 port |
| `APPS_INGRESS_CLASS` | `zentra` | |
| `APPS_MAX_REPLICAS` | 3 | |
| `APPS_ROLLOUT_TIMEOUT_SECONDS` | 300 | 含拉 image |
| `APPS_EGRESS_DENY_CIDRS` | 見上 | 逗號分隔 |
| `PROMETHEUS_URL` | 空 | 監控主機的 Prometheus，例 `http://host.docker.internal:9090`。空 = 〈用量與流量〉只有用量 |

## CLI 與 CI

`packages/cli/zentra.py`（`zentra` 指令，用法見 `packages/cli/README.md`）：一個檔案、只用 Python 標準函式庫（3.9+），呼叫上面的 REST，不另立規則。

- 認證：管理者 token 或限定權限的 token（CI 建議用只限那個 Application 的 `deploy` token），來源依序 `ZENTRA_TOKEN` → `ZENTRA_ADMIN_TOKEN` → `zentra login` 存的設定檔（`~/.config/zentra/config.json`，`600`）。
  設定檔的 token 只送給設定檔裡那個網址；token 不收指令參數。
- `deploy` / `rollback` 預設每 3 秒查一次直到結束：`SUCCEEDED` / `SUPERSEDED` exit 0；`FAILED` exit 1，印出 stage、訊息、每個 Pod 的狀態與最後幾行 log。
  `run` 等到執行結束並印出 log，`FAILED` exit 1。平台拒絕（`4xx`）、連不上、等超過 `--timeout` 都 exit 1。`--json` 印原始回應。
- `apps delete` 直接刪（同 `DELETE`），要打名稱確認，沒有終端機要 `--yes`；`secrets set` 的值從終端機（不顯示）、檔案或 stdin 讀。
  這兩件事要 admin（管理者 token 或 admin token）；MCP 做不到（見 `specs/mcp.md`〈管理 Application〉）。
- `zentra tokens create/list/revoke` 管限定權限的 token、`zentra audit` 查操作紀錄（都要 admin，見 `specs/api.md`〈Token〉〈操作紀錄〉）。
- GitHub Actions 裡（`GITHUB_ACTIONS=true`）錯誤行用 `::error::` 開頭。

範例 workflow（`examples/github-actions/`）建 `linux/amd64` + `linux/arm64`、推 GHCR、用 **digest** 跑 `zentra.py deploy`、commit SHA 當 `--idempotency-key`；值經 `env` 傳進指令。

實測（2026-12-07，對本機平台）：
- 登入：錯的 token 不存；設定檔 `600`、目錄 `700`；換網址不帶設定檔的 token（`401`）。
- 部署：成功印網址；同 key 重送拿回同一筆；image 不存在 exit 1；worker 新版一直當掉 → exit 1，印 `ROLLOUT` 原因與 Pod log，線上仍是舊版。
- `--no-wait` 後 `deployment --wait` 接著等；`rollback`（沒有更早版本 `422`、預設回上一個上線版本）。
- 排程工作：缺機密部署被擋（`details.missing`）→ `secrets set`（stdin、檔案）→ 部署 → `run` 印出 log；`FAILED` 的執行 exit 1；`--rerun`、`pause` / `resume`。
- 被 spec 引用的機密 `unset` → `409`；`apps delete` 沒終端機又沒 `--yes` 拒絕；`--yes` 刪掉後 k3s 上不留資源。
- Python 3.9 可執行；`pip install ./packages/cli` 得到 `zentra` 指令。GitHub 上實際跑過的還沒有（runner 連不到本機平台）。
