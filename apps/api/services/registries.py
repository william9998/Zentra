"""私有 registry 的唯讀憑證（BYOR，specs/application.md §私有 registry）。

一個 registry 主機一組。部署時依 image 的主機自動套用：app 用它把 tag 換成 digest，
worker 用它建 k3s 的 pull secret。密碼只寫不讀：沒有任何端點回傳它，只有尾四碼。

加密用 `ZENTRA_REGISTRY_SECRET_KEY`，不是 `ZENTRA_SECRET_KEY`（理由見 config.py）。
這個模組不 import asyncpg 以外的 driver，worker 也用它的 `decrypt` 與 `credential_for`。
"""

from __future__ import annotations

import uuid
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from apps.api.config import get_settings
from apps.api.enums import ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import RegistryCredential
from apps.api.services import oci

_HOWTO = ('set ZENTRA_REGISTRY_SECRET_KEY on the app and worker services; generate one with: '
          'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"')


class RegistryKeyMissing(Exception):
    pass


@lru_cache
def _cipher() -> Fernet:
    key = get_settings().registry_secret_key
    if not key:
        raise RegistryKeyMissing(_HOWTO)
    return Fernet(key.encode())


def encrypt(plaintext: str) -> str:
    try:
        return _cipher().encrypt(plaintext.encode()).decode()
    except RegistryKeyMissing:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "the platform cannot store registry credentials: " + _HOWTO,
                          422, details={"field": "password"}) from None


def decrypt(ciphertext: str) -> str:
    """解不開 → RegistryKeyMissing（沒設）或 InvalidToken（換過鑰匙）。呼叫端決定怎麼回報。"""
    return _cipher().decrypt(ciphertext.encode()).decode()


def host_or_422(value: str) -> str:
    host = oci.normalize_host(value)
    if not oci.valid_host(host):
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"{value!r} is not a registry host such as ghcr.io",
                          422, details={"field": "host"})
    return host


# ── asyncpg（app）─────────────────────────────────────────────────────


async def list_all(conn) -> list[RegistryCredential]:
    recs = await conn.fetch(f"SELECT {RegistryCredential.returning()} FROM registry_credentials ORDER BY host")
    return [RegistryCredential.from_row(r) for r in recs]


async def load(conn, registry_id: str) -> RegistryCredential:
    try:
        key = uuid.UUID(registry_id)
    except ValueError:
        raise not_found("registry") from None
    rec = await conn.fetchrow(
        f"SELECT {RegistryCredential.returning()} FROM registry_credentials WHERE id = $1", key)
    if rec is None:
        raise not_found("registry")
    return RegistryCredential.from_row(rec)


async def by_host(conn, host: str) -> RegistryCredential | None:
    rec = await conn.fetchrow(
        f"SELECT {RegistryCredential.returning()} FROM registry_credentials WHERE host = $1", host)
    return RegistryCredential.from_row(rec) if rec else None


async def create(conn, host: str, username: str, password: str) -> RegistryCredential:
    host = host_or_422(host)
    ciphertext = encrypt(password)
    rec = await conn.fetchrow(
        "INSERT INTO registry_credentials (id, host, username, ciphertext, last_four) "
        f"VALUES ($1, $2, $3, $4, $5) ON CONFLICT (host) DO NOTHING RETURNING {RegistryCredential.returning()}",
        uuid7(), host, username, ciphertext, password[-4:])
    if rec is None:
        raise ZentraError(ErrorCode.VERSION_CONFLICT,
                          f"credentials for {host} already exist; replace them with PUT /v1/registries/{{id}}",
                          409, details={"field": "host"})
    return RegistryCredential.from_row(rec)


async def replace(conn, row: RegistryCredential, username: str, password: str) -> RegistryCredential:
    rec = await conn.fetchrow(
        "UPDATE registry_credentials SET username = $2, ciphertext = $3, last_four = $4, updated_at = now() "
        f"WHERE id = $1 RETURNING {RegistryCredential.returning()}",
        row.id, username, encrypt(password), password[-4:])
    return RegistryCredential.from_row(rec)


async def delete(conn, row: RegistryCredential) -> None:
    await conn.execute("DELETE FROM registry_credentials WHERE id = $1", row.id)


async def login_for(conn, host: str) -> tuple[str, str] | None:
    """部署時用：這個主機的 (帳號, 密碼)。沒存 → None（當公開 image 打）。"""
    row = await by_host(conn, host)
    if row is None:
        return None
    try:
        return row.username, decrypt(row.ciphertext)
    except (RegistryKeyMissing, InvalidToken):
        raise ZentraError(
            ErrorCode.VALIDATION_ERROR,
            f"credentials for {host} are stored but cannot be decrypted: ZENTRA_REGISTRY_SECRET_KEY is not set "
            "or has changed since they were saved; save them again", 422, details={"field": "image_ref"}) from None
