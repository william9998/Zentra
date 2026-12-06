"""app 的啟動入口：同一組行程同時聽兩個 port（見 apps/api/portsplit.py）。

uvicorn 的命令列一次只能 bind 一個 port，所以這裡自己 bind 兩個 socket 交給它。
`APP_WORKERS` > 1 時用 uvicorn 的多行程管理，兩個 socket 由每個子行程共用。

    python -m apps.api.serve
"""

from __future__ import annotations

import os
import socket

import uvicorn
from uvicorn.supervisors import Multiprocess

from apps.api.config import get_settings


def _bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    sock.set_inheritable(True)
    return sock


def main() -> None:
    settings = get_settings()
    workers = int(os.environ.get("APP_WORKERS", "2"))
    config = uvicorn.Config("apps.api.main:app", host="0.0.0.0", port=settings.public_port,
                            workers=workers)
    sockets = [_bind(settings.public_port), _bind(settings.gateway_port)]
    if workers > 1:
        Multiprocess(config, sockets=sockets).run()
    else:
        uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
