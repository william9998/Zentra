# 效能測試（Locust）

對本機跑起來的 Zentra（`docker compose up -d`）做壓力測試。腳本是 [`locustfile.py`](locustfile.py)，預設值在 [`locust.conf`](locust.conf)。

壓的是**你正在用的那套服務**，不是另外起一套：Run 會寫進同一個資料庫，跑完記得收尾（見最後一節）。

這份是 **Agent** 的壓測。**Application**（k3s 上自己開 port 的服務）的容量測試、結果與重跑方式見 [`CAPACITY.md`](CAPACITY.md)（腳本 `apps_capacity.py`、`apps_locustfile.py`）。

## 第一次：建 venv、準備測試 Agent

```bash
cd test/performance
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cd ../..
docker build -t zentra/agent-base:1.0 -f docker/agent-base.Dockerfile .
docker build -t localhost:6000/probe-agent:1.1.0 examples/probe-agent
docker push localhost:6000/probe-agent:1.1.0   # push 就是註冊；Console 看到 PUBLISHED 再開始
```

`.venv/` 已經在 `.gitignore` 裡，不會被提交。

## 跑

**有網頁介面（建議）**：開 http://localhost:8089 ，自己調人數、看即時圖表。

```bash
cd test/performance
.venv/bin/locust
```

**不開網頁、跑固定時間**（適合比較改動前後）：

```bash
.venv/bin/locust --headless -u 20 -r 5 -t 2m --csv results/run --html results/report.html
```

`-u` 同時幾個使用者 · `-r` 每秒加幾個 · `-t` 跑多久 · `--csv` / `--html` 把結果存下來（不加就只印在終端機）。

**只壓某一種**：在指令最後加類別名稱。

```bash
.venv/bin/locust --headless -u 50 -r 10 -t 1m InvokeUser    # 只壓 REST 呼叫 Agent
.venv/bin/locust --headless -u 50 -r 10 -t 1m McpUser       # 只壓 MCP
```

## 三種使用者

| 類別 | 權重 | 打什麼 | 量的是什麼 |
|---|---|---|---|
| `ApiReadUser` | 1 | `/healthz`、`GET /v1/agents`、`GET /v1/runs` | app 和 Postgres 的讀取，不碰容器 |
| `InvokeUser` | 3 | `POST /v1/agents/{id}/runs:invoke` | 一次完整 Run：派工 → 常駐容器 → 回結果 |
| `McpUser` | 3 | `/mcp` 的 `tools/list`、`tools/call` | MCP 接口；`tools/call` 一樣是完整 Run |

權重 1:3:3 的意思是：開 70 個使用者時，大約 10 個在讀 API、30 個在用 REST 呼叫 Agent、30 個在打 MCP。

## 打哪些 Agent：`targets.toml`

**要壓哪些 Agent，寫在 [`targets.toml`](targets.toml)。** 每個 `[[agent]]` 一個，想加幾個就加幾個：

```toml
[[agent]]
name = "probe-agent"     # Agent 名稱（Console 上看到的），要已經發布
weight = 3               # 被挑中的比重，預設 1。這裡是下面那個的三倍

[[agent]]
name = "my-agent"
weight = 1
entrypoint = "default"   # 呼叫哪個入口，預設 default
input = { text = "Zentra 是一個 Agent 平台", top_n = 3 }   # 要符合這個 Agent 的 input_schema
```

- 每次呼叫前依 `weight` 隨機挑一個 Agent。結果表**按 Agent 分開列**（`runs:invoke [my-agent]`、`mcp tools/call [my-agent]`），看得出是哪一個慢。
- 只有 `probe-agent` 可以不寫 `input`，改用下面的 `ZENTRA_WORK_MS` 等環境變數組出來。
- 同一個 Agent 可以列好幾次、給不同的 `input`，例如短問題和長問題各佔多少。
- 清單寫錯（Agent 不存在、少了 `input`）會在開始前就停下來，不會壓出一堆失敗。
- 想準備好幾份清單輪流用：`ZENTRA_TARGETS=heavy.toml .venv/bin/locust`。
- ⚠️ **會呼叫 LLM 的 Agent，壓測時要配假 LLM**（見下面），不然每一筆都是真的錢。

### 預設的 probe-agent

預設只有測試 Agent **`probe-agent`**（[`examples/probe-agent`](../../examples/probe-agent)）。它和使用者寫的 Agent 走一模一樣的路：
`FROM zentra/agent-base` + SDK、push 註冊、驗證、發布、跑在**常駐容器**裡。

- 它不打 LLM，所以不花錢、結果固定。
- 每筆 Run 預設等 **1 秒**（`ZENTRA_WORK_MS`），模擬「等 LLM 回應」—— 真實 Agent 的時間大多花在這裡。
  設成 `0` 量的是平台本身的開銷；設成 `5000` 模擬比較慢的 Agent。

## 量記憶體：讓每筆 Run 像真的一樣重

光是「等 1 秒」量不出記憶體壓力 —— 一筆只帶幾個字的 Run 幾乎不佔記憶體。
真實 Agent 會佔記憶體的每個來源都有一個旋鈕：

| 真實 Agent | 怎麼模擬 | 記憶體佔在哪裡 |
|---|---|---|
| 使用者貼一大段文字 | `ZENTRA_QUESTION_CHARS=100000` | app（解析、驗證）、排隊時的 Redis、Postgres |
| 文件、對話歷史、工具結果放在 state 裡 | `ZENTRA_CONTEXT_KB=10240` | 常駐容器（等待期間一直留著） |
| LLM 回來的長文字 | `ZENTRA_REPLY_KB=64` | 容器、回應、Postgres 的 output |
| 等 LLM 時連線掛著 | `ZENTRA_MODE=llm` + 假 LLM（下面） | 容器 + app（Gateway 收完整段回覆才轉回容器） |

壓測時另開一個終端機跑 `bash memwatch.sh`，每隔幾秒記一次容器、app、Redis 的記憶體與排隊筆數，存到 `results/mem.csv`。

### 走真的 LLM 連線（假 LLM）

```bash
docker run -d --rm --name zentra-mock-llm --network zentra-net \
  -v "$PWD/mock_llm.py:/mock_llm.py:ro" python:3.12-slim \
  python /mock_llm.py --bind 0.0.0.0 --delay-ms 2000 --reply-kb 32

ZENTRA_MODE=llm ZENTRA_MOCK_LLM_URL=http://zentra-mock-llm:8090/v1 ZENTRA_CONTEXT_KB=1024 .venv/bin/locust

docker stop zentra-mock-llm      # 用完關掉
```

- 假 LLM 要**跑在 Docker 網路裡**，不要跑在主機上經 `host.docker.internal` 連回來：在 Colima 上實測會有一成的呼叫卡在剛好 70 秒。
- 有給 `ZENTRA_MOCK_LLM_URL` 時，壓測開始會把 **`targets.toml` 裡每一個 Agent** 的 LLM 憑證指向假 LLM，
  **等它們的 Run 全部跑完才撤掉**。提早撤掉的話，排隊中的 Run 會退回平台預設的真金鑰、打到真的供應商。
  等超過 3 分鐘還沒跑完就不撤，會印出手動刪的指令。
- 清單裡有任何 Agent 已經設了自己的 LLM 憑證，壓測會拒絕開始並列出是哪幾個（API 讀不回原本的金鑰，蓋掉就還原不了）。

### 不要拿這個壓到正式環境

`ZENTRA_CONTEXT_KB` 夠大時（例如 `61440`，50 筆 × 60 MB > 2 GB）**會把常駐容器撐爆**：
跑到一半的 Run 全部失敗，10 分鐘內死 4 次平台就放棄這個版本，之後的 Run 一律 `AGENT_NOT_RUNNING`。
要恢復：Console 的容器頁按「重啟」，或 `POST /v1/agents/{id}/containers/{container_id}/restart`。

## 設定（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `ZENTRA_TARGETS` | `targets.toml` | 用哪份 Agent 清單 |
| `ZENTRA_WORK_MS` | `1000` | probe-agent 每筆 Run 模擬等待幾毫秒 |
| `ZENTRA_QUESTION_CHARS` | `0` | 問題有多少字（`0` = 固定送 `"locust"`） |
| `ZENTRA_CONTEXT_KB` | `0` | 每筆 Run 在 state 裡留多少 KB 的資料 |
| `ZENTRA_REPLY_KB` | `0` | 回答多少 KB（`simulate` 模式） |
| `ZENTRA_MODE` | `simulate` | `llm` = 真的呼叫 `ctx.llm()`，要配 `ZENTRA_MOCK_LLM_URL` |
| `ZENTRA_MOCK_LLM_URL` | （空） | 假 LLM 的位址（從 app 容器看出去的）。有給，清單裡每個 Agent 都改用假 LLM |
| `ZENTRA_MCP_KEY` | 自動發一把 | 沒給的話，開始時發一把勾選清單裡所有 Agent 的 key，結束時撤銷 |

`ZENTRA_WORK_MS` 到 `ZENTRA_MODE` 這幾個只作用在**沒寫 `input` 的 probe-agent**。

例：`ZENTRA_WORK_MS=3000 .venv/bin/locust`　換主機：`.venv/bin/locust --host http://其他主機:8000`

## 看結果時要知道的

- **一個版本只有一個常駐容器，同時最多跑 50 筆**（`SANDBOX_RUNS_PER_CONTAINER`）。
  超過的在 Redis 排隊、等容器空出位子，所以人數拉高時你會看到**回應時間變長，而不是馬上失敗**。
  估算：每筆等 1 秒、同時 50 筆，大約每秒 50 筆就是上限，再多就開始排隊。
- **同步呼叫最多等 60 秒**。排隊加執行超過 60 秒會回 `SANDBOX_TIMEOUT`（Run 本身會繼續跑完）。
- **第一筆會慢幾秒**：容器是第一筆 Run 進來時才啟動的（冷啟動）。閒置 30 分鐘沒人用，平台會把容器收掉，下一次又是冷啟動。
- 目標：API 額外延遲 P95 < 100ms。

## 跑完收尾

壓測會在平台上留下大量 Run。最簡單的清法是刪掉 probe-agent（硬刪，連同它的 Run），下次再 push 一次：

```bash
AID=$(curl -s 'localhost:8000/v1/agents?limit=100' | python3 -c "import sys,json;print(next(a['agent_id'] for a in json.load(sys.stdin)['items'] if a['name']=='probe-agent'))")
curl -X DELETE localhost:8000/v1/agents/$AID
```
