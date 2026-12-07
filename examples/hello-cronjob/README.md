# hello-cronjob：最小的排程工作

一支 Python 程式：印幾行「處理資料」的 log 就結束。示範 `specs/application.md`〈排程工作〉：照排程或手動觸發、每次執行留紀錄（結果、原因、log 最後 64 KB）。

```bash
# 1. build 並推到 registry
docker build -t localhost:6000/apps/hello-cronjob:v1 examples/hello-cronjob
docker push localhost:6000/apps/hello-cronjob:v1

# 2. 建 Application（type = cronjob，每天台北時間 02:00）、部署（部署不會執行）
AUTH="Authorization: Bearer $ZENTRA_ADMIN_TOKEN"
curl -s -X POST localhost:8000/v1/applications -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"hello-cronjob","type":"cronjob","spec":{"job":{"schedule":"0 2 * * *","timezone":"Asia/Taipei"}}}'
curl -s -X POST localhost:8000/v1/applications/hello-cronjob/deployments -H "$AUTH" \
  -H 'content-type: application/json' -d '{"image_ref":"localhost:6000/apps/hello-cronjob:v1"}'

# 3. 不想等排程：立刻跑一次，再看紀錄（約 10 秒內出現結果）
curl -s -X POST localhost:8000/v1/applications/hello-cronjob/runs -H "$AUTH"
curl -s localhost:8000/v1/applications/hello-cronjob/runs -H "$AUTH"
curl -s localhost:8000/v1/applications/hello-cronjob/runs/<run_id> -H "$AUTH"   # 含 log
```

用 `spec.env` 模擬各種結果：

| env | 結果 |
|---|---|
| `FAIL=1` | 結束代碼 3 → `FAILED`，reason `Error` |
| `OOM=1`（配 `resources.memory: 64Mi`） | `OOMKilled` |
| `ROWS=20`、`SLEEP=3`（配 `job.timeout_seconds: 15`） | `DeadlineExceeded`，log 留到被停掉前 |
| `NOISY=3000` | log 超過 64 KB，`log_truncated: true` |
| `PROBE=redis:6379` | 印出連不連得到（平台內部服務應該是 blocked） |
