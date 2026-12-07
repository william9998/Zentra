"""Application 這側的加密（私有 registry 憑證、Application 的機密）。

鑰匙是 `ZENTRA_APPS_SECRET_KEY`（舊名 `ZENTRA_REGISTRY_SECRET_KEY`），不是 `ZENTRA_SECRET_KEY`：
worker 要拿明文建 k3s 的 Secret，但不該解得開 Agent 的 LLM 金鑰，所以兩把分開（config.py）。
app 與 worker 都 import 這個模組。
"""

from __future__ import annotations

from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from apps.api.config import get_settings
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError

HOWTO = ('set ZENTRA_APPS_SECRET_KEY on the app and worker services; generate one with: '
         'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"')

__all__ = ["HOWTO", "InvalidToken", "KeyMissing", "decrypt", "encrypt"]


class KeyMissing(Exception):
    pass


@lru_cache
def _cipher() -> Fernet:
    key = get_settings().apps_secret_key
    if not key:
        raise KeyMissing(HOWTO)
    return Fernet(key.encode())


def encrypt(plaintext: str, *, what: str, field: str) -> str:
    """沒設鑰匙 → 422（`what` 例 "registry credentials"，`field` 是請求裡的欄位）。"""
    try:
        return _cipher().encrypt(plaintext.encode()).decode()
    except KeyMissing:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"the platform cannot store {what}: " + HOWTO,
                          422, details={"field": field}) from None


def decrypt(ciphertext: str) -> str:
    """解不開 → KeyMissing（沒設）或 InvalidToken（換過鑰匙）。呼叫端決定怎麼回報。"""
    return _cipher().decrypt(ciphertext.encode()).decode()
