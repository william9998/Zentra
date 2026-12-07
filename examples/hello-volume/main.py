"""有硬碟的 Application 範例（specs/application.md〈硬碟〉）：計數存在 /data 的 SQLite，換版、重啟都接著數。

- GET /         計數 +1，回 {"count": N, "version": APP_VERSION}
- GET /healthz  健康檢查
- POST /fill?mb=N  在 /data 寫一個 N MB 的檔（試硬碟用量）
- POST /clear      刪掉那個檔
只用標準函式庫。
"""

import json
import os
import signal
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DATA = os.environ.get("DATA_DIR", "/data")
DB = os.path.join(DATA, "counter.db")
FILLER = os.path.join(DATA, "filler.bin")


def bump() -> int:
    with sqlite3.connect(DB) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS counter (id INTEGER PRIMARY KEY CHECK (id = 1), n INTEGER)")
        conn.execute("INSERT INTO counter (id, n) VALUES (1, 1) ON CONFLICT (id) DO UPDATE SET n = n + 1")
        return conn.execute("SELECT n FROM counter WHERE id = 1").fetchone()[0]


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send(200, {"ok": True})
        elif path == "/":
            self._send(200, {"count": bump(), "version": os.environ.get("APP_VERSION", "")})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        url = urlparse(self.path)
        if url.path == "/fill":
            mb = int(parse_qs(url.query).get("mb", ["10"])[0])
            with open(FILLER, "wb") as f:
                for _ in range(mb):
                    f.write(os.urandom(1024 * 1024))
            self._send(200, {"written_mb": mb})
        elif url.path == "/clear":
            if os.path.exists(FILLER):
                os.remove(FILLER)
            self._send(200, {"cleared": True})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, *args) -> None:
        pass


if __name__ == "__main__":
    # 收到 SIGTERM 立刻結束。容器裡的 PID 1 沒處理 SIGTERM 的話訊號會被忽略，平台要等滿 30 秒才強制結束；
    # 有硬碟的 Application 換版是先停舊的，這 30 秒全算進中斷時間。
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
