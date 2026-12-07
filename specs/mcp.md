# MCP 接口

平台只有一個 MCP 接口 `/mcp`。Agent 被勾選進某把 MCP key，成為那把 key 看得到的 tools。
key 開了 `manage_applications`，還多出管理 Application 的工具（見〈管理 Application〉）。

程式：協定 `apps/api/mcp.py` · 管理工具 `apps/api/mcp_app_tools.py` · key 與勾選 `apps/api/services/mcp_keys.py` · REST `apps/api/routers/mcp_keys.py`。

## 端點

`http://<host>/mcp`（`/mcp` 與 `/mcp/` 都接，直接掛 ASGI，不用 Mount 以免 307）。Streamable HTTP，無狀態，不需要 `initialize`。

```
Authorization: Bearer zmcp_live_…
Content-Type: application/json
Accept: application/json, text/event-stream
```

| 方法 | 做什麼 |
|---|---|
| `tools/list` | 列出這把 key 勾選的每個 Agent、最新 `PUBLISHED` 版本的每個 entrypoint（一個 entrypoint = 一個 tool） |
| `tools/call` | 建 Run 並等結果（最多 60 秒）；`arguments` 帶 `"_async": true` 則立刻回 `{run_id, status, agent_version}` |

不實作 `resources/*`、`prompts/*`。

```bash
curl -s -X POST http://localhost:8000/mcp \
  -H "authorization: Bearer $KEY" -H 'content-type: application/json' \
  -H 'accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## Tool 怎麼生成

| 欄位 | 來源 |
|---|---|
| `name` | `{agent.name}__{entrypoint.name}`，`[A-Za-z0-9_-]` 以外換成 `_` |
| `description` | `[{agent.name}] ` + entrypoint 的 `description` |
| `inputSchema` / `outputSchema` | 版本的 `entrypoints[].input_schema` / `output_schema`，原封不動 |

- 只用最新 `PUBLISHED` 版本，不能指定版本。
- 沒有已發布版本或已刪除的 Agent 不列出；勾選保留，發布後自動出現。
- 換字後名稱撞到 → 後者不列，log warning。
- 每個請求都重建一個 FastMCP server（驗 key → 讀勾選與版本 → 建 server → 處理完就收），沒有跨請求快取。

## 錯誤

MCP 錯誤是 HTTP `200` + `"isError": true`，只有認證錯是 HTTP `401`。

| 情況 | 結果 |
|---|---|
| 沒帶 key、無效、已撤銷 | HTTP `401`（REST 錯誤格式） |
| 不在清單的 tool | `isError`，`Unknown tool`（不透露 Agent 存不存在） |
| Run 失敗 | `isError`，`<error.code>: <message> (run_id=…)` |
| 版本被放棄 | 同上，`AGENT_NOT_RUNNING` |
| 同步超過 60 秒 | `isError`，`SANDBOX_TIMEOUT`，Run 繼續跑 |

成功時 `structuredContent` = Run 的 `output`。`_async` 在建 Run 前移除，不傳給 Agent。

## 與 REST 共用

REST 和 MCP 共用同一份 entrypoints schema、同一個 `services.runs.create_run`（MCP 時 `trigger = MCP`、寫 `runs.mcp_key_id`）、同一條派工路徑、同樣 60 秒同步上限。改一邊要檢查另一邊。

## MCP key

- 格式 `zmcp_live_…`，明文只在建立時出現一次；DB 只存 SHA-256 與前綴。
- 綁一組 Agent（多對多），勾選立刻生效。軟撤銷，已撤銷的不能改勾選（`409`）。
- `/mcp` 只認 `zmcp_live_…`；`zk_live_…` → `401`。
- MCP 建的 Run：`api_key_id = NULL`、`mcp_key_id = <key>`，所以在 `usage.by_key` 裡歸到 `key_id: null`。
- 管理端點看 [api.md](api.md) §MCP key。

## 管理 Application

讓 AI（Claude Code、Cursor…）透過同一個 `/mcp` 查狀態、看 log、部署、回滾 Application（`specs/application.md`）。
MCP key 開了 `manage_applications` 才有（建立時帶，或 `PUT /v1/mcp-keys/{id}/permissions`；Console 的 MCP 頁有開關），預設關。
下一次 `tools/list` 就生效。同一把 key 可以同時勾 Agent 又能管理。
可以再限定只碰幾個專案（`application_projects`，`specs/application.md`〈Project〉）：清單只列那些專案的 Application，
其他專案的 Application 一律當作不存在（`NOT_FOUND`，不透露有什麼）；`app_create` 帶 `project`，只能建在限定的專案（省略 = `default`，或限定只有一個專案時就是那個）。

| tool | 做什麼 |
|---|---|
| `app_list` · `app_get` | 清單（摘要）/ 一個 Application 的完整樣子（含 spec、線上版本、待處理的刪除申請） |
| `app_status` · `app_logs` | k3s 實況、每個 Pod 最後幾行 log（`previous` 看當掉的那次） |
| `app_metrics` | 每個 Pod 現在的 CPU / 記憶體（占上限幾 %），加上最近 1 小時經過入口的請求數、5xx 比例、P95（同 `GET …/metrics`，沒接監控時 `traffic` 是 null） |
| `app_deployments` · `app_deployment` · `app_revisions` | 部署紀錄 / 單筆（部署後輪詢這個）/ 版本 |
| `app_create` · `app_update` | 建立（不部署，可帶 `project`）/ 改說明或**下一次部署**的 spec（整份取代） |
| `app_deploy` · `app_rollback` | 部署 image / 回滾。立刻回 `PENDING` 的部署，用 `app_deployment` 輪詢 |
| `app_runs` · `app_run` · `app_run_start` · `app_run_rerun` | 排程工作的執行紀錄、單筆（含 log）、立刻跑、重跑 |
| `app_pause_schedule` · `app_resume_schedule` | 暫停 / 恢復排程 |
| `app_secrets` | 機密的**名稱**與誰在用，沒有值 |
| `app_request_delete` | **申請**刪除，不會刪任何東西 |

- 規則和 REST 完全一樣：流程都在 `apps/api/services/application_ops.py`，REST 路由與 MCP 工具共用。
- 稽核欄位（部署、執行的 `actor`）記成 `mcp:<key 名稱>`；Console 顯示「MCP：<key 名稱>」。
- 錯誤一樣是 `isError`，內容 `<code>: <message> {details}`，例 `VALIDATION_ERROR: apps/x:v1 does not exist in the registry {'field': 'image_ref', 'reason': 'NOT_FOUND'}`。
- 工具名稱沒有 `__`，不會和 Agent 的 `{agent}__{entrypoint}` 撞名。

**刻意做不到的事**
- **刪除**：`app_request_delete` 只建一筆申請（`application_delete_requests`），Application 照常跑。人在 Console 的 Applications 頁（或詳細頁）按「同意刪除」才真的刪，按「拒絕」或 **24 小時**沒處理就作廢。同一個 Application 同時只有一筆待處理的申請，AI 重複申請拿回同一筆。同意 / 拒絕的 REST（`/v1/application-delete-requests/…`）要管理者憑證，MCP key 打不進去（`401`），所以 AI 沒辦法自己同意。
- **機密的值**：讀不到、也寫不了；AI 只能在 spec 的 `secrets` 引用名稱，值由人在 Console 填。
- MCP key、registry 憑證、Agent、專案的管理：沒有工具。
- 這些限制只管 MCP key。管理者 token 本身什麼都能做（含直接刪除），只給人，不要給 AI；CI 用限定權限的 `deploy` token（`specs/api.md`〈認證〉）。
- 每次呼叫修改類工具（成功、失敗都算）記一筆操作紀錄，`source = mcp`、`actor = mcp:<key 名稱>`、`action` = 工具名（`specs/api.md`〈操作紀錄〉）；只讀的工具不記。

實測（2026-12-07）：
- 沒開權限的 key：`tools/list` 沒有任何 `app_*`；開了的有 19 個；勾了 Agent 又開權限的 key 兩種都有。關掉權限後再呼叫 → `Unknown tool`。
- 整段只靠 MCP：建立 worker → 部署（輪詢到 `SUCCEEDED`，`actor = mcp:test-manage`）→ 狀態、log → 改 spec 再部署 → 回滾 → 版本清單；排程工作立刻跑、讀 log、暫停 / 恢復。
- 錯誤：不存在的 app、名稱格式錯、worker 帶 `port`、對 worker 跑 `app_run_start`、registry 裡沒有的 image，都回看得懂的 `isError`。
- 刪除申請：申請後 app 照跑；重複申請拿回同一筆；用 MCP key 打同意 → `401`；拒絕後再同意 → `409`；過期後同意 → `409` 且清單顯示 `EXPIRED`；新申請按同意 → DB 與 k3s 都收乾淨。Console 列表頁與詳細頁的申請卡片實際按過。
- 原本的 REST 端點（清單、狀態、log、部署紀錄、版本、機密、執行、回滾、刪除）行為不變。
