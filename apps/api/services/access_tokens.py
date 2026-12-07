"""限定權限的 token（specs/api.md〈認證〉）。

管理者發給 CI、腳本、其他人用；權限分 read / deploy / admin，可以限定只能碰哪幾個 Application。
保存方式同 MCP key：只存 SHA-256，明文只在發放當下出現一次；撤銷是軟的。
誰能碰哪條路由由 `apps/api/auth.py` 判斷，這裡只管 token 本身。
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import asyncpg

from apps.api.enums import AccessTokenRole, ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import AccessToken

#: 和 Agent 的 `zk_live_`、MCP 的 `zmcp_live_` 不同前綴，貼到 log 裡一眼分得出是哪一種。
TOKEN_PREFIX = "zt_"
_SECRET_BYTES = 32
#: 最後使用時間最多這麼久寫一次（每個請求都寫太浪費）。
TOUCH_INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True)
class IssuedToken:
    """建立時回傳一次。**明文只在這裡出現過一次**。"""

    row: AccessToken
    plaintext: str


def hash_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


def looks_like_token(value: str) -> bool:
    return value.startswith(TOKEN_PREFIX)


def state(row: AccessToken, now: datetime | None = None) -> str:
    """`active` / `revoked` / `expired`。"""
    if row.revoked_at is not None:
        return "revoked"
    if row.expires_at is not None and row.expires_at <= (now or datetime.now(UTC)):
        return "expired"
    return "active"


async def _existing(conn: asyncpg.Connection, table: str, field: str, wanted: list[str] | None) -> list[str] | None:
    """名稱都要存在（打錯字當場發現），回傳排序過的。"""
    if not wanted:
        return None
    names = sorted(set(wanted))
    found = await conn.fetch(f"SELECT name FROM {table} WHERE name = ANY($1::text[])", names)
    missing = sorted(set(names) - {rec["name"] for rec in found})
    if missing:
        what = "application" if table == "applications" else "project"
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"no such {what}: {', '.join(missing)}", 422,
                          details={"field": field, "missing": missing})
    return names


async def issue(conn: asyncpg.Connection, *, name: str, role: AccessTokenRole, applications: list[str] | None,
                expires_in_days: int | None, created_by: str, projects: list[str] | None = None) -> IssuedToken:
    if role is AccessTokenRole.ADMIN and (applications or projects):
        raise ZentraError(ErrorCode.VALIDATION_ERROR,
                          "an admin token can do everything; it cannot be limited to applications or projects",
                          422, details={"field": "applications" if applications else "projects"})
    if applications and projects:
        raise ZentraError(ErrorCode.VALIDATION_ERROR,
                          "limit a token to applications or to projects, not both", 422,
                          details={"field": "projects"})
    names = await _existing(conn, "applications", "applications", applications)
    project_names = await _existing(conn, "projects", "projects", projects)
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=expires_in_days) if expires_in_days else None
    plaintext = TOKEN_PREFIX + secrets.token_urlsafe(_SECRET_BYTES)
    rec = await conn.fetchrow(
        f"""
        INSERT INTO access_tokens (id, name, role, applications, token_hash, token_prefix,
                                   created_by, created_at, expires_at, projects)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        RETURNING {AccessToken.returning()}
        """,
        uuid7(), name, role.value, names, hash_token(plaintext), plaintext[:len(TOKEN_PREFIX) + 6],
        created_by[:64], now, expires_at, project_names,
    )
    return IssuedToken(row=AccessToken.from_row(rec), plaintext=plaintext)


async def list_tokens(conn: asyncpg.Connection) -> list[AccessToken]:
    """含已撤銷、已過期的 —— 操作紀錄還指得到它們。"""
    rows = await conn.fetch(f"SELECT {AccessToken.returning()} FROM access_tokens ORDER BY created_at DESC")
    return [AccessToken.from_row(row) for row in rows]


async def load(conn: asyncpg.Connection, token_id: str) -> AccessToken:
    try:
        tid = uuid.UUID(token_id)
    except ValueError:
        raise not_found("access token") from None
    rec = await conn.fetchrow(f"SELECT {AccessToken.returning()} FROM access_tokens WHERE id = $1", tid)
    if rec is None:
        raise not_found("access token")
    return AccessToken.from_row(rec)


async def revoke(conn: asyncpg.Connection, row: AccessToken) -> AccessToken:
    """立即失效；重複撤銷冪等。"""
    if row.revoked_at is not None:
        return row
    rec = await conn.fetchrow(
        f"UPDATE access_tokens SET revoked_at = $1 WHERE id = $2 RETURNING {AccessToken.returning()}",
        datetime.now(UTC), row.id)
    return AccessToken.from_row(rec)


async def resolve(conn: asyncpg.Connection, plaintext: str) -> AccessToken | None:
    """用明文找 token（不論狀態；呼叫端用 `state()` 判斷）。"""
    rec = await conn.fetchrow(
        f"SELECT {AccessToken.returning()} FROM access_tokens WHERE token_hash = $1", hash_token(plaintext))
    return AccessToken.from_row(rec) if rec else None


async def touch(conn: asyncpg.Connection, row: AccessToken) -> None:
    now = datetime.now(UTC)
    if row.last_used_at is None or now - row.last_used_at >= TOUCH_INTERVAL:
        await conn.execute("UPDATE access_tokens SET last_used_at = $1 WHERE id = $2", now, row.id)
