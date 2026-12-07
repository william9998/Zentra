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
