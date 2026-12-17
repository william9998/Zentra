# 開發用 k3s（`SANDBOX_DRIVER=k3s`）

agent 容器改由 k3s 管：健康檢查、重啟、擴縮（KEDA，0 到 N）、清理。平台本身仍用 `docker compose` 起。
開發環境（macOS）是一台 Lima VM `zentra-k3s`；正式環境（Linux）`up.sh` 把 k3s 直接裝在主機上，manifests 照用，
兩邊的管理者 kubeconfig 都在 `~/.kube/zentra-admin.yaml`（只有跑安裝的人讀得到）。一般由 `deploy/install.sh` 呼叫（`deploy/README.md`）。

```bash
deploy/k3s/up.sh                                                   # 建立或啟動，重跑沒關係
export KUBECONFIG=~/.kube/zentra-admin.yaml                       # 管理者（up.sh 產生）
kubectl -n zentra-agents get pods
limactl stop zentra-k3s                                            # 關機
```

| 檔案 | 內容 |
|---|---|
| `lima.yaml` | VM：k3s `v1.31.4+k3s1`、API 在 VM 裡是 `16443`、轉到主機 `127.0.0.1:26443`（Mac 上 16443 有別的專案在用）、每個 Pod 最多 256 個行程、`localhost:6000` 導到主機的 registry |
| `manifests/00-namespace.yaml` | `zentra-agents`，Pod Security `restricted`（擋 root、特權、提權） |
| `manifests/10-rbac.yaml` | worker 的身分，權限只到 `zentra-agents` |
| `manifests/20-network.yaml` | 全部拒絕，只准連出到 `192.168.5.2:8001`（app 的容器入口，只有 `/internal/*`） |
| `manifests/30-apps.yaml` | Application 的 `zentra-apps`（`default` 專案）：Pod Security `restricted`、預設全擋、只准入口連進來（同專案互連的規則由 worker 照 `spec.callers` 建）、worker 的權限 ClusterRole `zentra-app-manager`（含 MCP 檢查用的 `pods/proxy`、`pods/status`，硬碟的 `persistentvolumeclaims`；只用 RoleBinding 綁，每個專案的 namespace 各一份；`specs/application.md`） |
| `manifests/35-projects.yaml` | 專案：worker 能建 `zentra-apps-*` namespace 並綁 `zentra-app-manager`；兩條准入規則（ValidatingAdmissionPolicy）把它收窄成只能碰 `zentra-apps-*`、一定帶 `restricted`、只能綁給自己（`specs/application.md`〈Project〉） |
| `manifests/40-ingress.yaml` | Application 的入口：Traefik（hostNetwork，聽 VM 的 `:18080`，轉到主機 `127.0.0.1:18080`） |
| `manifests/60-storage.yaml` | Application 硬碟的用量：`zentra-storage` namespace 的 disk-meter（DaemonSet，唯讀掛節點的 `/var/lib/rancher/k3s/storage`，每 5 分鐘 `du` 一次印在 log），worker 只能列它的 Pod、讀 log（`specs/application.md`〈硬碟〉）。沒套用時硬碟照樣能用，只是量不到用量（不能縮小） |
| `manifests/50-monitoring.yaml` | 監控（`monitoring/README.md`〈k3s 上的 Application〉）：kube-state-metrics、Traefik 數字的 Service、把 Application 的 log 推到監控主機 Loki 的 Alloy，以及監控主機用的唯讀憑證 `zentra-metrics-reader`（只有 `nodes/metrics` 與兩個指定 Service 的 `services/proxy`）。平台不依賴它 |
| `kubeconfig.worker` | `up.sh` 產生，gitignore；worker 用它連 k3s |
| `../../monitoring/server/k3s/` | `up.sh` 產生，gitignore；監控主機的 Prometheus 讀 k3s 數字用的唯讀 token 與 CA |

Application 不看 `SANDBOX_DRIVER`：Agent 跑 Docker 模式時，Application 照樣部署到這台 k3s，只要 worker 拿得到 kubeconfig ——
`.env` 設 `ZENTRA_KUBECONFIG_FILE=deploy/k3s/kubeconfig.worker`。舊的 VM 第一次跑新版 `up.sh` 會重開一次（加入 `18080` 與 `10250` 轉出；`10250` 是 kubelet，給監控讀容器用量，只轉到主機的 `127.0.0.1`）。
加入專案之前建的叢集：重跑 `up.sh`（會刪掉 `zentra-apps` 裡舊的 Role / RoleBinding `zentra-worker`，換成 `zentra-app-manager`）。

## 網路

VM 裡的 `192.168.5.2` 是主機的 `127.0.0.1`，所以 compose 發布的 port（app、postgres、redis、registry）在 VM 裡都連得到，VM 本身也通外網。
app 有兩個入口：`:8000` 給人和外部程式（`/v1`、`/mcp`、Console），`:8001` 只有 `/internal/*`，給容器。
Pod 只准連 `:8001`；`:8000` 是管理介面（沒設 `ZENTRA_ADMIN_TOKEN` 時沒有認證），所以在網路層就不讓 Pod 碰（`apps/api/portsplit.py`）。

**主機的 `127.0.0.1:8001` 必須是 app。** 別的程式（例如 VS Code 的連接埠轉送）在主機上佔了那個 port，
VM 連 `192.168.5.2:8001` 就會連到那個程式而不是 app。這時 Pod 會一直印 `taking work failed: ... 404`，Run 全部停在排隊。
在 VM 裡跑 `curl http://192.168.5.2:8001/healthz`，應該回 `{"status":"ok"}`；回別的就是被佔了（主機上用 `lsof -nP -iTCP:8001 -sTCP:LISTEN` 查是誰）。

「容器只能連 app」**只靠 NetworkPolicy 這一層**（Docker 模式另有「內部網路沒有對外路由」那一層）。

**啟動空檔**：k3s 在 Pod 拿到 IP 之後才套上它的網路規則，中間約一秒沒有保護。實測一啟動就連線，postgres、redis、registry、外網全部連得到。
所以每個 agent Pod 前面都有平台自己的 init container `netguard`（固定 digest 的 busybox，不跑使用者 image 的任何東西）：
確認「`192.168.5.2:6379` 連不到、`192.168.5.2:8001` 連得到」才放行，60 秒內做不到就讓 Pod 失敗。

實測（2026-11-29，有 `netguard`，agent 程式一啟動就測）：

| 目的 | 結果 |
|---|---|
| app `192.168.5.2:8000`（當時容器入口還是 8000） | 連得到 |
| postgres `:5432`、redis `:6379`、registry `:6000` | 擋 |
| 外網 `1.1.1.1:443`、DNS | 擋 |
| k3s API `10.43.0.1:443` | 擋 |
| ServiceAccount token | 沒有掛進容器 |

再測一次（2026-12-06，從已經在服務中的常駐 Pod 裡面測，不是啟動那一刻）：

| 項目 | 結果 |
|---|---|
| app `192.168.5.2:8000` | 連得到 |
| postgres、redis、registry、主機上的 k3s API `:16443` | 擋 |
| k3s API（`10.43.0.1:443`、VM 的 `:6443`）、kubelet `:10250`、CoreDNS、KEDA | 擋 |
| 外網、外部 DNS 解析、雲端 metadata `169.254.169.254` | 擋 |
| ServiceAccount token | 沒有掛 |
| 身分 | uid / gid 65534 |
| 寫檔 | 只有 `/workspace` 可寫；`/`、`/tmp` 唯讀 |
| 自己的 token 問別的 Agent 的 `/internal` | 403 |
| 不帶 token 打 `/internal` | 401 |
| 不帶任何憑證打 `/v1`（公開 REST） | 當時 200 —— 連得到。已修，見下方「容器碰不到 `/v1`」 |

發布時擋 image（k3s 模式，經 API 實際發布）：沒有 `io.zentra.image-contract` 標籤、外部 registry、registry 裡不存在的 digest，三種都是 `BUILD_FAILED`（stage `INSPECT`）。

env 除了平台給的 `ZENTRA_*`，還有 image 自己的（`PATH`、`HOME`…）、`HOSTNAME`，以及 k3s 一定會塞、關不掉的 `KUBERNETES_SERVICE_*` / `KUBERNETES_PORT*`（`enableServiceLinks: false` 已關掉其他的）。

## 電腦休眠、重開機之後

`colima` 的時鐘曾在喚醒時跳到 2122 年，Redis 裡有到期時間的東西（包括每組容器的 token）一次全部過期。
Pod 取工作和 KEDA 問數量都會變成 401，Run 一直排隊。worker 每分鐘的檢查會發現 token 不見了，
自動重發並把 Pod 逐一換新（log 會有 `lost its token; issuing a new one`），最多等一分鐘就會恢復。

## 容器碰不到 `/v1`

`/v1` 在沒設 `ZENTRA_ADMIN_TOKEN` 時沒有平台層認證（`specs/api.md`）。以前容器的入口和 `/v1` 是同一個 port，容器裡的程式不帶憑證就能
列出所有 Agent、讀別人的 Run、啟停容器（兩種模式都是）。現在 app 開兩個入口，容器只連 `:8001`：

| 從哪裡 | `:8000/v1` | `:8001/v1` | `:8001/internal/*` |
|---|---|---|---|
| k3s Pod（2026-12-06 實測） | 連不到（NetworkPolicy） | 404 | 驗 token |
| Docker 沙盒網段（2026-12-06 實測） | 404（`SANDBOX_SUBNET`） | 404 | 驗 token |
| 主機 | 200 | 404 | 驗 token |

## 已知比 Docker 模式弱的地方

- 網路隔離只有一層（見上）。正式環境在主機防火牆再補一層。
- `/workspace` 是記憶體型暫存空間，k3s 不能設 `noexec`，裡面的檔案可以執行。根目錄照樣唯讀。

已經架好的叢集更新 manifests 後重跑 `./up.sh`（或 `kubectl apply -f deploy/k3s/manifests/`）：例 MCP 檢查需要新加的權限，沒套用會失敗在 stage `MCP`；硬碟需要 `persistentvolumeclaims` 權限，沒套用會失敗在 stage `APPLY`。
