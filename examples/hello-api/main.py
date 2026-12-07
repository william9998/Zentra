"""最小的 Application 範例：一個 FastAPI 服務（specs/application.md）。

不需要任何 Zentra SDK：平台只要求容器聽 spec 裡的 port（預設 8080），可以用 uid 65534 執行、只寫 /tmp。
"""

import os
import sys

from fastapi import FastAPI, HTTPException

# 實測「新版本壞掉時平台留在舊版」用：部署時在 spec.env 設 CRASH_ON_START=1。
if os.environ.get("CRASH_ON_START") == "1":
    sys.exit("CRASH_ON_START=1: exiting on purpose")

app = FastAPI(title="hello-api")


@app.get("/")
def hello() -> dict:
    return {"message": os.environ.get("GREETING", "hello from zentra"),
            "version": os.environ.get("APP_VERSION", "dev")}


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


# 實測監控用（specs/application.md〈用量與流量〉）：部署時在 spec.env 設 TEST_ENDPOINTS=1 才有。
#   GET /status/503   回那個狀態碼（測 5xx 比例與告警）
#   GET /eat/600      再多吃 600 MiB 記憶體不放（超過上限會被 k3s 殺掉 → OOMKilled）
#   GET /fetch?url=http://app-orders/   從容器裡連那個網址，回狀態碼或被擋的原因（測專案內互連與網路隔離）
if os.environ.get("TEST_ENDPOINTS") == "1":
    _eaten: list[bytearray] = []

    @app.get("/status/{code}")
    def status(code: int) -> dict:
        if 400 <= code <= 599:
            raise HTTPException(status_code=code, detail=f"status {code} on purpose")
        return {"status": code}

    @app.get("/eat/{mib}")
    def eat(mib: int) -> dict:
        for _ in range(mib):
            _eaten.append(bytearray(1024 * 1024))
        return {"held_mib": len(_eaten)}

    @app.get("/fetch")
    def fetch(url: str) -> dict:
        import urllib.error
        import urllib.request

        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                return {"url": url, "reachable": True, "status": response.status,
                        "body": response.read(200).decode(errors="replace")}
        except urllib.error.HTTPError as exc:
            return {"url": url, "reachable": True, "status": exc.code}
        except Exception as exc:  # noqa: BLE001 —— 連不到的原因就是要回報的結果
            return {"url": url, "reachable": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
