"""hello-worker：最小的背景工作。一直跑、每隔幾秒印一行「處理了一筆」，收到停止訊號就收尾結束。見 README.md。

用環境變數模擬各種情況（測試平台換版用）：
  INTERVAL=2       每幾秒處理一筆
  CRASH_AFTER=N    跑 N 秒後以結束代碼 1 結束（N 小於 10 = 換版失敗；0 = 一啟動就當掉）
  PROBE=host:port  啟動時試著連這個位址並印出結果（確認連不到平台內部服務）
"""

import os
import signal
import socket
import sys
import time
from datetime import UTC, datetime

stopping = False


def _stop(signum, _frame) -> None:
    global stopping
    stopping = True
    print(f"got signal {signum}, finishing the current item", flush=True)


def main() -> int:
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    interval = float(os.environ.get("INTERVAL", "2"))
    crash_after = os.environ.get("CRASH_AFTER")
    version = os.environ.get("APP_VERSION", "1")
    started = time.monotonic()
    print(f"[{datetime.now(UTC).isoformat()}] hello-worker v{version} started (pid {os.getpid()})", flush=True)
    if os.environ.get("PROBE"):
        host, _, port = os.environ["PROBE"].rpartition(":")
        try:
            socket.create_connection((host, int(port)), timeout=3).close()
            print(f"PROBE {host}:{port} reachable", flush=True)
        except OSError as exc:
            print(f"PROBE {host}:{port} blocked ({type(exc).__name__})", flush=True)
    done = 0
    while not stopping:
        if crash_after is not None and time.monotonic() - started >= float(crash_after):
            print(f"CRASH_AFTER={crash_after}: exiting with code 1", flush=True)
            return 1
        done += 1
        print(f"[{datetime.now(UTC).isoformat()}] v{version} processed item {done}", flush=True)
        time.sleep(interval)
    print(f"v{version} stopped cleanly after {done} items", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
