# 安裝、升級、備份

正式環境是**一台 Linux 主機**（Ubuntu 22.04 / 24.04）：5 個服務用 `docker compose` 跑，k3s 直接裝在同一台主機上跑 Application。
macOS 是開發環境：k3s 在 Lima VM 裡（`deploy/k3s/`），腳本一樣能用。

| 腳本 | 做什麼 |
|---|---|
| `deploy/install.sh` | 第一次安裝；重跑沒關係 |
| `deploy/upgrade.sh [VERSION]` | 升級：先備份，再換新版 |
| `deploy/backup.sh` | 備份成一個資料夾 |
| `deploy/restore.sh DIR` | 從備份還原（同一台或新的一台） |

共用的小工具在 `deploy/lib.sh`。前面放 Caddy 拿 HTTPS 的設定在 `deploy/caddy/`（〈HTTPS〉）。

## 安裝

主機要先有：Docker（含 `docker compose` v2，跑安裝的人要能用 docker）、git、python3、curl、sudo。k3s 由腳本裝。

```bash
git clone <repo> zentra && cd zentra
deploy/install.sh --domain apps.example.com --backup-daily
```

| 選項 | |
|---|---|
| `--domain D` | Application 的網址是 `<名稱>.D`。DNS 要把 `*.D` 指到這台主機。省略 = `apps.localhost`（只有這台自己連得到） |
| `--no-k3s` | 不裝 k3s（只跑 Agent，不能用 Application） |
| `--backup-daily` / `--no-backup-daily` | 每天 03:15 備份、留 7 份（crontab）。都沒給時會問 |

它會：

1. 檢查需要的軟體。
2. **沒有 `.env` 就產生一份**：`ZENTRA_ENV=production`，管理者 token、`ZENTRA_SECRET_KEY`、`ZENTRA_APPS_SECRET_KEY`、資料庫密碼都是亂數，檔案只有擁有者能讀。已經有 `.env` 就沿用，只補上缺的金鑰。
   沒有 `.env` 但資料庫已經存在 → 停下來（舊的密碼和金鑰在舊的 `.env` 裡，見〈備份與還原〉）。
3. 建 image → 資料庫遷移 → 啟動 5 個服務。
4. 架 k3s（`deploy/k3s/up.sh`）並把 worker 接上；Linux 上另外寫入跟著機器走的設定（見下面）。
5. 印出 Console 網址與管理者 token。用 token 登入 → 存取 → 邀請自己當管理者 → 之後用 email 登入。

**重開機**：5 個服務都是 `restart: unless-stopped`、k3s 是系統服務，主機重開後全部自己起來（實測約 2 分鐘，含開機）；Application 在平台起來之前就已經在回應。

**正式環境的保護**（`ZENTRA_ENV=production`）：缺管理者 token、加密金鑰，或資料庫還是預設密碼 → app / worker 拒絕啟動，log 寫明缺什麼（`apps/api/config.py` 的 `check_production`）。
PostgreSQL（5432）、Redis（6379）、內建 registry（6000）、容器入口（8001）只綁 `127.0.0.1`；對外只有 `8000`（Console、`/v1`、`/mcp`）和 Application 的入口 `18080`。

**Linux 上跟著機器走的設定**（寫在 `.env`，還原到另一台時會重算）：

| 變數 | 值 | 為什麼 |
|---|---|---|
| `K3S_ISOLATION_PROBE` | `<主機 IP>:8000` | Pod 啟動前確認「連不到 app 的 8000」，網路規則生效了才放程式跑 |
| `APPS_EGRESS_DENY_CIDRS` | 主機 IP、`172.16.0.0/12`（Docker 的網段）、k3s 的 Pod / Service 網段、metadata | Application 怎麼開連外都碰不到平台 |

**防火牆**：Ubuntu 的 `ufw` 開著時，要放行 `8000`、`18080`，以及 Docker 網段連主機的 `16443`（worker 連 k3s API）：
`sudo ufw allow 8000/tcp && sudo ufw allow 18080/tcp && sudo ufw allow from 172.16.0.0/12 to any port 16443 proto tcp`。
要 HTTPS 或 80 / 443：見下面〈HTTPS〉。

## HTTPS

在前面放 Caddy（`deploy/caddy/`），對外只開 80 / 443，憑證自動向 Let's Encrypt 申請、自動續：

```bash
cd deploy/caddy
CONSOLE_HOST=zentra.example.com APPS_DOMAIN=apps.example.com ACME_EMAIL=ops@example.com docker compose up -d
```

- DNS：`zentra.example.com` 與 `*.apps.example.com` 都指到這台；`APPS_DOMAIN` 和平台 `.env` 的一樣。
  **Console 的網址不要放在 `APPS_DOMAIN` 底下**（例 `zentra.apps.example.com`）：Caddy 會把它算進 Application 那一區，拿不到憑證。
- 平台的 `.env` 設 `APPS_PUBLIC_SCHEME=https`、`APPS_PUBLIC_PORT=0`，`docker compose up -d`：Console 顯示的網址才是 `https://<名稱>.apps.example.com`。
- Application 一個名稱一張憑證，**第一次有人連的時候才申請**（多等 1～3 秒）。申請前 Caddy 先問平台 `GET /tls-ask?domain=…`：
  只有存在、有網址的 Application（api / mcp / agent）回 200，亂取的名字不申請，不會撞到 Let's Encrypt 的申請上限。
- 防火牆：開 80、443；`8000`、`18080` 改成不對外（Caddy 從本機連）。
- 萬用憑證（`*.apps.example.com` 一張）要 DNS 驗證，各家 DNS 做法不同，範例沒用；需要時改 Caddyfile 並換成含 DNS 外掛的 Caddy。

實測（2026-12-08，VM、沒有公開網域，改用 Caddy 自己的 CA，其他設定相同）：Console、`/v1`、Application 都走 https；
`http://` 自動轉 `https://`；不存在的名稱、排程工作拿不到憑證；Console 顯示的網址是 https。**向 Let's Encrypt 申請正式憑證待真機驗證。**


## 升級

```bash
deploy/upgrade.sh            # 升到最新的正式版標記（還沒有標記就是 origin/main 的最新版）
deploy/upgrade.sh v0.4.0     # 升到指定版本（測試版 v0.5.0-rc.1 要指名，省略時不會挑到）
```

1. 先備份到 `backups/zentra-<時間>-before-upgrade`（`--no-backup` 可以跳過，不建議）。
2. `git fetch`，換到那個版本。工作目錄有沒提交的修改就停下來：例如照 `monitoring/README.md` 改過的 `prometheus.yml`，先 `git stash`，升級完 `git stash pop`。
3. 建新 image → **用新 image 先跑資料庫遷移** → 換上新版的 app、worker。
4. 有用 k3s 就重跑 `deploy/k3s/up.sh`（新的權限、manifests）。
5. 確認 `/healthz` 的版本是新的。任何一步失敗都會印出退回的方法：`git checkout <原本的版本>` + `deploy/restore.sh <剛剛的備份> --yes`。
   遷移只會往前，所以退回 = 還原升級前的備份。

版本：repo 根目錄的 `VERSION`（`0.3.0`），git 標記 `v0.3.0`。`/healthz` 回 `{"status": "ok", "version": "…"}`，Console 側欄最下面也顯示。

## 備份與還原

```bash
deploy/backup.sh                   # → backups/zentra-<UTC 時間>/
deploy/backup.sh --keep 7          # 備份完只留最新 7 份（每天的排程就是這樣）
deploy/backup.sh --dest /mnt/nas/zentra-today
deploy/restore.sh backups/zentra-20261208-031500
```

一份備份是一個資料夾（`700`，裡面的檔案 `600`）：

| 檔案 | 內容 |
|---|---|
| `env` | `.env`：加密金鑰、資料庫密碼、管理者 token。**金鑰掉了，存著的機密就永遠解不開** |
| `db.dump` | PostgreSQL（`pg_dump -Fc`）：Agent、Application、帳號、紀錄 |
| `roles.sql` | 平台以外的資料庫帳號（例 監控用的 `zentra_monitor`）與密碼雜湊：`db.dump` 裡有授權給它們，還原時先建回來。舊的備份沒有這個檔 → 還原時略過這些授權 |
| `registry.tar` | 平台內建的 image 倉庫（Agent 與 Application 的 image）。只有資料庫沒有它，還原後拉不到 image |
| `volumes/<app>.tar` | 每個 Application 的硬碟（`/data`，`specs/application.md`〈硬碟〉） |
| `info.json` | 版本、時間、內容 |
| `SHA256SUMS` | 每個檔的雜湊；還原前先檢查 |

不備份：Redis（只是暫存）、監控資料、k3s 本身（還原時重新架、重新部署）。

- **不會先停服務。** 資料庫是一致的快照；硬碟是「當下複製」：Application 正在寫的檔（例 SQLite）有很小的機率是寫到一半的。要完全一致，讓程式自己定期匯出（例 SQLite 的 `.backup`）到 `/data` 底下，或把排程避開寫入高峰。
- **備份裡有金鑰。** 放到別的地方時（NAS、雲端）也要當機密對待；只放在同一台主機上，主機壞掉就一起沒了。
- 硬碟用暫時的 Pod 搬（`zentra-copy-<app>`，同 namespace、Pod Security `restricted`、uid 65534、不連網路）。

**還原**可以在原本的機器，也可以在一台全新的機器（`git clone` 之後直接跑，不用先 `install.sh`）：

1. 檢查 `SHA256SUMS`。
2. 這台已經有資料 → 要確認（`--yes`），然後**全部清掉**：`docker compose down -v`、k3s 上 Application 的東西。
3. 放回 `.env`（原本的留成 `.env.before-restore-<時間>`）；有用 k3s 就架好，並重算跟著機器走的設定。
4. 還原 image 倉庫、資料庫 → 跑遷移（備份可能是舊版）→ 啟動。
5. 每個 Application 的硬碟放回去。
6. 每個 Application 的**線上版本**重新部署到 k3s（等同回滾到同一個版本），列出結果。

還原後帳號、管理者 token、金鑰都是備份裡的；排程暫停、機密、專案上限都照舊。

實測（2026-12-08，Mac 上的 Ubuntu 24.04 VM 模擬一台全新的主機：4 核、6 GB，只先裝好 Docker）：

- `install.sh --domain apps.test.internal --backup-daily`：7 分 44 秒（第一次下載 image、裝 k3s），沒有任何手動步驟。
  之後用管理者 token 邀請帳號、發布 Agent 並執行成功、部署有硬碟又有機密的 Application（專案 `team-a`）。
- 從這個 Application（連外開 `0.0.0.0/0`）連 postgres 容器 IP:5432、主機 IP 的 5432 / 6379 / 8000 / 16443：全部連不到；`1.1.1.1:443` 連得到。
- `ZENTRA_ENV=production` 拿掉管理者 token：app 拒絕啟動，log 寫明缺什麼。
- `backup.sh`：72 MB。然後**整台清空**：`docker compose down -v`、移除 k3s、刪掉程式目錄與管理者 kubeconfig、刪掉所有 image。
- 重新放上程式、`restore.sh <備份>`：6 分 32 秒。帳號用原本的密碼登入、專案與機密還在、Application 回到線上且硬碟裡的計數接著加、Agent 執行成功、每天備份的排程還在。
- `upgrade.sh`（v0.3.0 → v0.3.1，多一個遷移）：1 分 9 秒，先備份、遷移有跑、資料都在。
- 退回：`git checkout v0.3.0` + `restore.sh <升級前的備份> --yes`：1 分 35 秒，版本回到 0.3.0、新版的表不見、資料回到升級前。
