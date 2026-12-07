# zentra CLI

從終端機或 CI 管理 Application：建立、部署、回滾、看狀態和 log、跑排程工作、設機密、刪除。
走的是平台的 REST API（`/v1`），規則和 Console、MCP 同一套（`specs/application.md`〈CLI〉）。

一個檔案（`zentra.py`），只用 Python 標準函式庫（3.9+），不依賴 `zentra-sdk`。

## 安裝

```bash
pipx install ./packages/cli       # 裝成 zentra 指令
python3 packages/cli/zentra.py …  # 或不裝，直接跑（CI 可把這個檔案複製進自己的 repo）
```

## 登入

```bash
zentra login --url https://zentra.example.com   # 問 token（不顯示），驗證過才存
zentra logout
```

- 存在 `~/.config/zentra/config.json`（有設 `XDG_CONFIG_HOME` 就放那裡），檔案權限 `600`。
- CI 用環境變數：`ZENTRA_URL`、`ZENTRA_TOKEN`（`ZENTRA_ADMIN_TOKEN` 也認得）。環境變數優先於設定檔。
- 存下來的 token 只會送給存下來的那個網址：`--url` / `ZENTRA_URL` 指到別的平台時不會帶上它。
- token 不收指令參數（會留在 shell 歷史與 CI log）。用 `http://` 連非本機平台時會警告 token 沒加密。
- token 可以是管理者 token，或管理者發的限定權限 token（`zt_…`：`read` / `deploy` / `admin`，可只限幾個 Application，見 `specs/api.md`〈認證〉）。
  CI 用只限那個 Application 的 `deploy` token；權限不夠的指令會得到 `PERMISSION_DENIED`。

## 指令

| 指令 | 做什麼 |
|---|---|
| `zentra apps list [--project P]` | 全部 Application：類型、專案、線上版本、最近一次部署、網址 |
| `zentra apps get APP` | 一個 Application，含下一次部署會用的 spec、排程、專案內網址與誰能呼叫它、AI 送來的刪除申請 |
| `zentra apps create NAME --type api\|mcp\|agent\|cronjob\|worker [--project P] [--description D] [--spec FILE]` | 建立（不會部署）。`--project` 省略 = `default`，建立後不能換 |
| `zentra apps update APP [--description D] [--spec FILE]` | 改**下一次部署**用的設定，不會自己重新部署；`--spec` 是整份 spec |
| `zentra apps delete APP [--yes]` | 刪除（k3s 資源、版本、紀錄、機密一起），要打一次名稱確認；沒有終端機（CI）要 `--yes` |
| `zentra apps status APP` | k3s 上**現在**在跑什麼：每個 Pod 的版本、就緒、重啟次數、上次結束原因、最近警告 |
| `zentra apps metrics APP` | 每個 Pod **現在**用了多少 CPU / 記憶體（占上限幾 %），加上最近 1 小時經過入口的請求數、5xx 比例、回應時間 P95（平台要接監控才有，沒接時說明原因） |
| `zentra apps logs APP [--tail N] [--previous] [--since SEC] [--pod P]` | 每個 Pod 最後幾行；`--previous` 看當掉的那個容器 |
| `zentra apps deployments APP` · `zentra apps revisions APP` | 部署紀錄（含失敗在哪一關）· 可以回滾的版本 |
| `zentra apps runs APP [RUN_ID]` | 排程工作的執行紀錄；給 `RUN_ID` 看那一筆和它的 log |
| `zentra deploy APP IMAGE [--spec FILE] [--idempotency-key K]` | 部署並**等結果** |
| `zentra rollback APP [--revision N]` | 回到之前的版本（預設上一個上線過的），並等結果 |
| `zentra deployment ID [--wait]` | 看一筆部署；`--wait` 等它結束 |
| `zentra run APP [--rerun RUN_ID]` | 排程工作立刻跑一次（或重跑某一筆，用現在線上的版本），等它跑完並印出 log |
| `zentra pause APP` · `zentra resume APP` | 暫停 / 恢復排程（手動執行不受影響） |
| `zentra secrets list APP` | 機密名稱、哪些環境變數在用；**沒有值** |
| `zentra secrets set APP NAME [--from-file FILE]` | 存值：終端機會問兩次（不顯示）；或從檔案、stdin 讀（結尾一個換行會去掉）。下一次部署起生效 |
| `zentra secrets unset APP NAME` | 刪除；spec 還在用的不能刪 |
| `zentra tokens create NAME --role read\|deploy\|admin [--app APP]… \| [--project P]… [--expires-days N]` | 發限定權限的 token，**只印這一次**（印到 stdout，說明在 stderr，可直接 `> file`）。`--app` 和 `--project` 二選一；`--project` 包含之後在那個專案新建的 |
| `zentra tokens list` · `zentra tokens revoke ID` | token 清單（狀態、最後使用時間，沒有 token 本身）· 撤銷，立刻失效 |
| `zentra projects list` · `zentra projects get P` | 專案：用量 / 上限（CPU、記憶體、Application 數）。admin |
| `zentra projects create NAME [--cpu C] [--memory M] [--max-apps N] [--storage S] [--description D]` | 建立；沒給的上限用預設（4、8Gi、20、硬碟 20Gi），`none` = 不限 |
| `zentra projects update P [--cpu C] [--memory M] [--max-apps N] [--storage S] [--description D]` | 改上限（沒給的沿用）；調低不影響已經在跑的，之後的部署會被擋 |
| `zentra projects delete P [--yes]` | 刪空的專案（還有 Application 會被拒絕） |
| `zentra audit [--app APP] [--actor WHO] [--outcome OK\|DENIED\|FAILED] [--source rest\|mcp]` | 操作紀錄：誰在什麼時候改了什麼，新的在前、90 天 |

`--spec FILE` 是 JSON 檔（`-` = stdin），格式見 `specs/application.md`〈spec〉，或看 `zentra apps get APP --json` 的 `spec`。

每個查詢 / 修改指令都可加：

- `--json`：印平台回的原始 JSON（給腳本或 AI 接著處理）。
- `--url URL`：這一次用別的平台。

## 等結果

`deploy`、`rollback`、`run` 預設等到有結果；進度印在 stderr。

- 部署 `SUCCEEDED` → exit 0，印出網址；`SUPERSEDED`（排隊時被更新的部署取代）也算 0。
- 部署 `FAILED` → exit 1，印出失敗在哪一關（`CONFIG` / `IMAGE` / `APPLY` / `ROLLOUT` / `MCP`）、原因、每個 Pod 的狀態和最後幾行 log，並說明線上版本沒變。
- 執行 `FAILED` → exit 1，log 照樣印出來。
- `--timeout SEC`（部署預設 600、執行預設 3600）到了還沒結束 → exit 1，平台那邊繼續跑；之後用 `zentra deployment ID --wait` 或 `zentra apps runs APP RUN_ID` 再看。
- `--no-wait`：平台收下就結束，印出部署 / 執行的 id。
- Ctrl-C 只是不等了，平台那邊照跑（exit 130）。
- 在 GitHub Actions 裡（`GITHUB_ACTIONS=true`）錯誤行用 `::error::` 開頭，會變成紅色註記。

結束代碼：`0` 成功 · `1` 失敗（平台拒絕、部署 / 執行失敗、等太久、連不上）· `2` 指令用錯 · `130` 按了 Ctrl-C。

## 和 MCP 管理工具的差別

CLI 是給人和 CI 用的：拿管理者 token（或 admin token）可以直接刪除、可以存機密的值；`deploy` token 不行。
AI 透過 MCP 管理（`specs/mcp.md`〈管理 Application〉）只能**申請**刪除、碰不到機密的值。
