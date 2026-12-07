"""操作紀錄（specs/api.md〈操作紀錄〉）。

寫入的兩個地方：`apps/api/auth.py` 的 middleware（REST 的每個修改動作、被擋下的請求）與
`mcp_app_tools.py`（AI 透過 MCP 做的修改）。寫紀錄失敗不能讓原本的操作失敗：只記 log。
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from apps.api import db
from apps.api.enums import AuditOutcome
from apps.api.ids import uuid7
from apps.api.rows import AuditEvent
from apps.api.services import pagination

log = logging.getLogger(__name__)

RETENTION = timedelta(days=90)
#: 刪過期紀錄最多多久做一次（每個 app 程序各自計時）。
_PURGE_EVERY_SECONDS = 3600
_last_purge = 0.0


async def record(*, source: str, actor: str, action: str, outcome: AuditOutcome,
                 access_token_id: uuid.UUID | None = None, mcp_key_id: uuid.UUID | None = None,
                 method: str | None = None, path: str | None = None, application_name: str | None = None,
                 status_code: int | None = None, error_code: str | None = None) -> None:
    global _last_purge
    try:
        async with db.connection() as conn:
            await conn.execute(
                f"INSERT INTO audit_events ({AuditEvent.returning()}) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)",
                uuid7(), datetime.now(UTC), source, actor[:64], access_token_id, mcp_key_id, action[:128],
                method, path[:512] if path else None, application_name[:64] if application_name else None,
                status_code, outcome.value, error_code[:64] if error_code else None,
            )
            if time.monotonic() - _last_purge >= _PURGE_EVERY_SECONDS:
                _last_purge = time.monotonic()
                await conn.execute("DELETE FROM audit_events WHERE created_at < $1", datetime.now(UTC) - RETENTION)
    except Exception:  # noqa: BLE001 —— 紀錄寫不進去不能拖垮原本的操作
        log.exception("could not write an audit event for %s %s", action, path or "")


async def list_events(conn: asyncpg.Connection, *, limit: int, cursor: str | None, application: str | None,
                      actor: str | None, outcome: AuditOutcome | None,
                      source: str | None) -> tuple[list[AuditEvent], str | None]:
    args: list[Any] = []
    where = ["created_at >= $1"]
    args.append(datetime.now(UTC) - RETENTION)
    for column, value in (("application_name", application), ("actor", actor),
                          ("outcome", outcome.value if outcome else None), ("source", source)):
        if value:
            args.append(value)
            where.append(f"{column} = ${len(args)}")
    if cursor:
        created_at, row_id = pagination.decode(cursor)
        args.extend([created_at, row_id])
        where.append(f"(created_at < ${len(args) - 1} OR (created_at = ${len(args) - 1} AND id < ${len(args)}))")
    args.append(limit + 1)
    recs = list(await conn.fetch(
        f"SELECT {AuditEvent.returning()} FROM audit_events WHERE {' AND '.join(where)} "
        f"ORDER BY created_at DESC, id DESC LIMIT ${len(args)}", *args))
    has_more = len(recs) > limit
    recs = recs[:limit]
    next_cursor = pagination.encode(recs[-1]["created_at"], recs[-1]["id"]) if has_more and recs else None
    return [AuditEvent.from_row(rec) for rec in recs], next_cursor
