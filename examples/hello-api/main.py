"""最小的 Application 範例：一個 FastAPI 服務（specs/application.md）。

不需要任何 Zentra SDK：平台只要求容器聽 spec 裡的 port（預設 8080），可以用 uid 65534 執行、只寫 /tmp。
"""

import os
import sys

from fastapi import FastAPI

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
