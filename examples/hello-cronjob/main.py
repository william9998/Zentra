"""hello-cronjob：最小的排程工作。印幾行「處理資料」的 log 就結束。見 README.md。

用環境變數模擬各種結果（測試平台的執行紀錄用）：
  ROWS=5        處理幾筆
  SLEEP=0       每筆停幾秒（設大一點可以測 timeout_seconds）
  FAIL=1        處理完後以結束代碼 3 結束（= 失敗）
  OOM=1         一直吃記憶體直到被 k3s 殺掉（OOMKilled）
  NOISY=N       額外印 N 行，測 log 截斷
  PROBE=host:port  試著連這個位址並印出結果（確認連不到平台內部服務）
有硬碟（spec.volume，掛在 /data）時，把執行次數記在 /data/runs.txt，印出「第幾次」（確認資料跨執行留著）。
"""

import os
import socket
import sys
import time
from datetime import UTC, datetime


def main() -> int:
    rows = int(os.environ.get("ROWS", "5"))
    pause = float(os.environ.get("SLEEP", "0"))
    print(f"[{datetime.now(UTC).isoformat()}] hello-cronjob v{os.environ.get('APP_VERSION', '1')} starting", flush=True)
    if os.environ.get("PROBE"):
        host, _, port = os.environ["PROBE"].rpartition(":")
        try:
            socket.create_connection((host, int(port)), timeout=3).close()
            print(f"PROBE {host}:{port} reachable", flush=True)
        except OSError as exc:
            print(f"PROBE {host}:{port} blocked ({type(exc).__name__})", flush=True)
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        path = "/data/runs.txt"
        runs = int(open(path).read() or 0) + 1 if os.path.exists(path) else 1
        with open(path, "w") as f:
            f.write(str(runs))
        print(f"run number {runs} (kept in /data/runs.txt)", flush=True)
    for line in range(int(os.environ.get("NOISY", "0"))):
        print(f"noise line {line:06d} " + "x" * 80)
    total = 0
    for row in range(1, rows + 1):
        total += row
        print(f"processed row {row}/{rows} (running total {total})", flush=True)
        if pause:
            time.sleep(pause)
    if os.environ.get("OOM") == "1":
        print("allocating memory until the container is killed", flush=True)
        hog = []
        while True:
            hog.append(bytearray(16 * 1024 * 1024))
    if os.environ.get("FAIL") == "1":
        print("FAIL=1: something went wrong while loading", file=sys.stderr, flush=True)
        return 3
    print(f"done: {rows} rows, total {total}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
