# 用 GitHub Actions 部署 Application

每次 push 到 main 就自動上線：建 image → 推到 GHCR → 呼叫 Zentra 部署 → 等結果。新版本沒通過健康檢查時，job 會失敗並印出原因，線上留在原本的版本。

| 檔案 | 用途 |
|---|---|
| `deploy-application.yml` | workflow，放到你 repo 的 `.github/workflows/` |
| [`packages/cli/zentra.py`](../../packages/cli/) | `zentra` CLI。複製到你 repo 的 `.github/scripts/`：一個檔案、只用 Python 標準函式庫，GitHub 的 runner 內建 python3 就能跑；任何 CI 或本機也都能用 |

## 一次性準備

1. 在 Zentra 建好 Application（Console → Applications → 建立，或 `POST /v1/applications`）。
2. image 是私有的（GHCR 預設就是）→ Console 的 Applications 頁「私有 registry」存一組 `ghcr.io` 的唯讀帳密（只勾 `read:packages` 的 token）。
3. GitHub repo 的 Settings → Secrets and variables → Actions：
   - secret `ZENTRA_URL`：平台位址。**GitHub 的 runner 要連得到它**；平台只在你自己的電腦上時，用 self-hosted runner。
   - secret `ZENTRA_ADMIN_TOKEN`：**不要放管理者 token**，放一把只能部署這個 Application 的 token：
     Console 的「存取」頁發（權限選「可以部署」、只勾這個 Application），或 `zentra tokens create "GitHub Actions: my-api" --role deploy --app my-api`。
     這把 token 外洩，最多被拿去部署 / 回滾這一個 Application，刪不掉、也讀不到機密的值；撤銷後立刻失效。
     （secret 名稱沿用 `ZENTRA_ADMIN_TOKEN`，workflow 把它交給 CLI 的 `ZENTRA_TOKEN`。）
   - variable `ZENTRA_APP`：Application 名稱。

## 做了什麼

- 同時建 `linux/amd64` 與 `linux/arm64`：k3s 節點是哪種都能跑。
- 用 **digest** 部署（`ghcr.io/me/app@sha256:…`），不是 tag：部署的一定是剛建好的那一個。
- commit SHA 當 `Idempotency-Key`：重跑同一個 job 不會重複部署，只會拿回同一筆的結果。
- 連推好幾次時，平台只部署最新的；被取代的那筆 job 會正常結束（`SUPERSEDED`）。

- 部署失敗（新版當掉、健康檢查沒過、image 不存在、token 錯）→ 這一步紅掉，log 裡有原因與 Pod 的最後幾行；在 GitHub 上錯誤行會變成紅色註記。

## 本機試

```bash
pipx install ./packages/cli          # 或不裝：python3 packages/cli/zentra.py …
zentra login --url http://localhost:8000
zentra deploy hello-api localhost:6000/apps/hello-api:v1
```

回滾不用 CI：`zentra rollback hello-api`，或 Console 的版本清單按「回到這版」。其他指令見 [`packages/cli/README.md`](../../packages/cli/README.md)。
