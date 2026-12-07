# hello-worker：最小的背景工作

一支 Python 程式：一直跑，每 2 秒印一行「處理了一筆」，收到停止訊號（SIGTERM）就把手上那筆做完再結束。示範 `specs/application.md`〈背景工作〉：沒有 port、沒有網址，連續跑 10 秒沒當掉就算上線成功。

```bash
# 1. build 並推到 registry
docker build -t localhost:6000/apps/hello-worker:v1 examples/hello-worker
docker push localhost:6000/apps/hello-worker:v1

# 2. 建 Application（type = worker）、部署
AUTH="Authorization: Bearer $ZENTRA_ADMIN_TOKEN"
curl -s -X POST localhost:8000/v1/applications -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"hello-worker","type":"worker"}'
curl -s -X POST localhost:8000/v1/applications/hello-worker/deployments -H "$AUTH" \
  -H 'content-type: application/json' -d '{"image_ref":"localhost:6000/apps/hello-worker:v1"}'

# 3. 看狀態和 log
curl -s localhost:8000/v1/applications/hello-worker/status -H "$AUTH"
curl -s 'localhost:8000/v1/applications/hello-worker/logs?tail=20' -H "$AUTH"
```

同時只能有一份在跑（例如聊天機器人）時，建立時帶 `"spec":{"rollout":"stop_first"}`：換版先停舊的再起新的。

用 `spec.env` 模擬各種情況：

| env | 結果 |
|---|---|
| `CRASH_AFTER=0` | 一啟動就當掉 → 部署失敗，留在原本的版本 |
| `CRASH_AFTER=5` | 跑 5 秒就當掉（撐不到 10 秒）→ 部署失敗 |
| `CRASH_AFTER=60` | 撐過 10 秒 → 部署成功；之後當掉由 k3s 重啟（平台看狀態裡的重啟次數） |
| `PROBE=redis:6379` | 印出連不連得到（平台內部服務應該是 blocked） |
