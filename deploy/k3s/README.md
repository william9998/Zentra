# 開發用 k3s（`SANDBOX_DRIVER=k3s`）

agent 容器改由 k3s 管：健康檢查、重啟、擴縮（KEDA，0 到 N）、清理。平台本身仍用 `docker compose` 起。
開發環境是一台 Lima VM `zentra-k3s`；正式環境換成 Linux 主機上的 k3s，manifests 照用。

```bash
deploy/k3s/up.sh                                                   # 建立或啟動，重跑沒關係
export KUBECONFIG=~/.lima/zentra-k3s/copied-from-guest/kubeconfig.yaml   # 管理者
kubectl -n zentra-agents get pods
limactl stop zentra-k3s                                            # 關機
```

| 檔案 | 內容 |
|---|---|
| `lima.yaml` | VM：k3s `v1.31.4+k3s1`、API 在主機 `127.0.0.1:16443`、每個 Pod 最多 256 個行程、`localhost:6000` 導到主機的 registry |
| `manifests/00-namespace.yaml` | `zentra-agents`，Pod Security `restricted`（擋 root、特權、提權） |
| `manifests/10-rbac.yaml` | worker 的身分，權限只到 `zentra-agents` |
| `manifests/20-network.yaml` | 全部拒絕，只准連出到 `192.168.5.2:8000`（app） |
| `kubeconfig.worker` | `up.sh` 產生，gitignore；worker 用它連 k3s |

## 網路

VM 裡的 `192.168.5.2` 是主機的 `127.0.0.1`，所以 compose 發布的 port（app、postgres、redis、registry）在 VM 裡都連得到，VM 本身也通外網。
**主機的 `127.0.0.1:8000` 必須是 app。** 別的程式（例如 VS Code 的連接埠轉送）在主機上佔了 `127.0.0.1:8000`，
VM 連 `192.168.5.2:8000` 就會連到那個程式而不是 app。這時 Pod 會一直印 `taking work failed: ... 404`，Run 全部停在排隊。
在 VM 裡跑 `curl http://192.168.5.2:8000/healthz`，應該回 `{"status":"ok"}`；回別的就是被佔了（主機上用 `lsof -nP -iTCP:8000 -sTCP:LISTEN` 查是誰）。

「容器只能連 app」**只靠 NetworkPolicy 這一層**（Docker 模式另有「內部網路沒有對外路由」那一層）。

**啟動空檔**：k3s 在 Pod 拿到 IP 之後才套上它的網路規則，中間約一秒沒有保護。實測一啟動就連線，postgres、redis、registry、外網全部連得到。
所以每個 agent Pod 前面都有平台自己的 init container `netguard`（固定 digest 的 busybox，不跑使用者 image 的任何東西）：
確認「`192.168.5.2:6379` 連不到、`192.168.5.2:8000` 連得到」才放行，60 秒內做不到就讓 Pod 失敗。

實測（2026-11-29，有 `netguard`，agent 程式一啟動就測）：

| 目的 | 結果 |
|---|---|
| app `192.168.5.2:8000` | 連得到 |
| postgres `:5432`、redis `:6379`、registry `:6000` | 擋 |
| 外網 `1.1.1.1:443`、DNS | 擋 |
| k3s API `10.43.0.1:443` | 擋 |
| ServiceAccount token | 沒有掛進容器 |

env 除了平台給的 `ZENTRA_*`，還有 image 自己的（`PATH`、`HOME`…）、`HOSTNAME`，以及 k3s 一定會塞、關不掉的 `KUBERNETES_SERVICE_*` / `KUBERNETES_PORT*`（`enableServiceLinks: false` 已關掉其他的）。

## 已知比 Docker 模式弱的地方

- 網路隔離只有一層（見上）。正式環境在主機防火牆再補一層。
- `/workspace` 是記憶體型暫存空間，k3s 不能設 `noexec`，裡面的檔案可以執行。根目錄照樣唯讀。
