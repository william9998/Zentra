# hello-api：最小的 Application

一個 FastAPI 服務，示範 `specs/application.md`：不用 Zentra SDK，平台給它一個網址。

```bash
# 1. build 並推到 registry（內部 registry 只在本機；正式流程是推到你自己的 GHCR，由 CI 做）
docker build -t localhost:6000/apps/hello-api:v1 examples/hello-api
docker push localhost:6000/apps/hello-api:v1
DIGEST=$(docker inspect --format '{{index .RepoDigests 0}}' localhost:6000/apps/hello-api:v1)   # localhost:6000/apps/hello-api@sha256:…

# 2. 建 Application、部署（有設 ZENTRA_ADMIN_TOKEN 就帶上）
AUTH="Authorization: Bearer $ZENTRA_ADMIN_TOKEN"
curl -s -X POST localhost:8000/v1/applications -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"hello-api","type":"api","spec":{"port":8080,"health_path":"/healthz","env":{"APP_VERSION":"1"}}}'
curl -s -X POST localhost:8000/v1/applications/hello-api/deployments -H "$AUTH" \
  -H 'content-type: application/json' -H "Idempotency-Key: demo-1" -d "{\"image_ref\":\"$DIGEST\"}"

# 3. 看進度（SUCCEEDED 之後）打網址
curl -s localhost:8000/v1/applications/hello-api -H "$AUTH"
curl -s http://hello-api.apps.localhost:18080/
```

`spec.env.CRASH_ON_START = "1"` 會讓程式一啟動就結束，用來看「新版本壞掉時線上留在舊版」。
`spec.env.TEST_ENDPOINTS = "1"` 多開兩個測監控用的網址：`/status/503` 回那個狀態碼（看 5xx 比例與告警），
`/eat/300` 再多吃 300 MiB 記憶體不放（超過 `spec.resources.memory` 會被殺掉 → OOMKilled），
`/fetch?url=http://app-orders/` 從容器裡連那個網址、回報連得到或被擋（測專案內互連與網路隔離）。

repository 用兩層路徑（`apps/hello-api`）是刻意的：內部 registry 的單層 repository 會被當成 Agent 自動註冊（`specs/agent.md`）。
