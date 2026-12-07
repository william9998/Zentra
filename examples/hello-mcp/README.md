# hello-mcp：最小的 MCP Application

用官方 MCP Python SDK 寫的 MCP 服務（Streamable HTTP，`/mcp`），兩個工具 `greet`、`add`。示範 `specs/application.md`〈MCP 檢查〉：`type = mcp` 的新版本要真的回得了 `initialize` / `tools/list` 才會接流量。

```bash
# 1. build 並推到 registry（內部 registry 只在本機；正式流程是推到你自己的 GHCR，由 CI 做）
docker build -t localhost:6000/apps/hello-mcp:v1 examples/hello-mcp
docker push localhost:6000/apps/hello-mcp:v1

# 2. 建 Application（type = mcp）、部署
AUTH="Authorization: Bearer $ZENTRA_ADMIN_TOKEN"
curl -s -X POST localhost:8000/v1/applications -H "$AUTH" -H 'content-type: application/json' \
  -d '{"name":"hello-mcp","type":"mcp","spec":{"port":8080,"health_path":"/healthz"}}'
curl -s -X POST localhost:8000/v1/applications/hello-mcp/deployments -H "$AUTH" \
  -H 'content-type: application/json' -d '{"image_ref":"localhost:6000/apps/hello-mcp:v1"}'

# 3. SUCCEEDED 之後看檢查結果，MCP client 連 http://hello-mcp.apps.localhost:18080/mcp
curl -s localhost:8000/v1/applications/hello-mcp -H "$AUTH" | jq .latest_deployment.mcp_check
```

要注意的兩件事（自己寫 MCP 服務時也一樣）：

- **聽 `0.0.0.0`，關掉只認 localhost 的 DNS rebinding 防護**（`main.py`）。SDK 預設只接受 `Host: localhost`，平台給的網址和平台檢查時的連線都不是。
- 路徑不是 `/mcp` 就在 spec 設 `mcp_path`。

`spec.env.CRASH_ON_START = "1"` 會讓程式一啟動就結束。把 `examples/hello-api` 的 image 部署到 `type = mcp` 的 app，可以看到「健康檢查過了但不是 MCP → 失敗在 stage `MCP`，線上留在舊版」。
