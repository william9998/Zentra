# 用 GitHub Actions 部署 Application

每次 push 到 main 就自動上線：建 image → 推到 GHCR → 呼叫 Zentra 部署 → 等結果。新版本沒通過健康檢查時，job 會失敗並印出原因，線上留在原本的版本。

| 檔案 | 用途 |
|---|---|
| `deploy-application.yml` | workflow，放到你 repo 的 `.github/workflows/` |
| `zentra-deploy.sh` | 呼叫部署 API 並等結果，放到 `.github/scripts/`。也能在任何 CI 或本機用（要 `curl`、`jq`） |

## 一次性準備

1. 在 Zentra 建好 Application（Console → Applications → 建立，或 `POST /v1/applications`）。
2. image 是私有的（GHCR 預設就是）→ Console 的 Applications 頁「私有 registry」存一組 `ghcr.io` 的唯讀帳密（只勾 `read:packages` 的 token）。
3. GitHub repo 的 Settings → Secrets and variables → Actions：
   - secret `ZENTRA_URL`：平台位址。**GitHub 的 runner 要連得到它**；平台只在你自己的電腦上時，用 self-hosted runner。
   - secret `ZENTRA_ADMIN_TOKEN`：平台的管理者 token。
   - variable `ZENTRA_APP`：Application 名稱。

## 做了什麼

- 同時建 `linux/amd64` 與 `linux/arm64`：k3s 節點是哪種都能跑。
- 用 **digest** 部署（`ghcr.io/me/app@sha256:…`），不是 tag：部署的一定是剛建好的那一個。
- commit SHA 當 `Idempotency-Key`：重跑同一個 job 不會重複部署，只會拿回同一筆的結果。
- 連推好幾次時，平台只部署最新的；被取代的那筆 job 會正常結束（`SUPERSEDED`）。

## 本機試

```bash
ZENTRA_URL=http://localhost:8000 ZENTRA_ADMIN_TOKEN=… \
  ./zentra-deploy.sh hello-api localhost:6000/apps/hello-api:latest
```

回滾不用 CI：Console 的版本清單按「回到這版」，或 `POST /v1/applications/{name}/rollback`。
