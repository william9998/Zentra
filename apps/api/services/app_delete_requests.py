"""刪除 Application 的申請（specs/mcp.md〈管理 Application〉）。

AI（MCP）不能直接刪 Application：`request_delete` 只建一筆 `PENDING` 申請。人在 Console
（`/v1/application-delete-requests/{id}/approve`）同意才真的登記刪除；拒絕或 24 小時沒處理就作廢。
同一個 Application 同時只有一筆待處理的申請，AI 重複申請拿回同一筆。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg

from apps.api import db
from apps.api.enums import DeleteRequestStatus, ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import Application, ApplicationDeleteRequest
from apps.api.schemas import ApplicationResponse, DeleteRequestResponse
from apps.api.services import applications as service
from apps.api.tasks import dispatch_app_teardown

#: 申請多久沒人處理就作廢。
REQUEST_TTL = timedelta(hours=24)


async def _expire_stale(conn: asyncpg.Connection, application_id: uuid.UUID | None = None) -> None:
    """過期的 PENDING 收成 EXPIRED（沒有排程任務在收，讀寫時順手收）。"""
    await conn.execute(
        "UPDATE application_delete_requests SET status = 'EXPIRED' "
        "WHERE status = 'PENDING' AND expires_at <= now() AND ($1::uuid IS NULL OR application_id = $1)",
        application_id)


async def request_delete(app_ref: str, *, reason: str | None, requested_by: str,
                         mcp_key_id: uuid.UUID | None) -> tuple[DeleteRequestResponse, bool]:
    """建一筆申請（已有待處理的就回那筆，`created = False`）。**不會刪任何東西。**"""
    async with db.transaction() as conn:
        app = await service.load(conn, app_ref, for_update=True)
        if app.deleting_at is not None:
            raise ZentraError(ErrorCode.VERSION_CONFLICT, f"{app.name} is already being deleted", 409)
        await _expire_stale(conn, app.id)
        rec = await conn.fetchrow(
            f"SELECT {ApplicationDeleteRequest.returning()} FROM application_delete_requests "
            "WHERE application_id = $1 AND status = 'PENDING'", app.id)
        if rec is not None:
            return service.delete_request_view(ApplicationDeleteRequest.from_row(rec), app.name), False
        now = datetime.now(UTC)
        rec = await conn.fetchrow(
            f"""
            INSERT INTO application_delete_requests
                (id, application_id, status, reason, requested_by, mcp_key_id, created_at, expires_at)
            VALUES ($1, $2, 'PENDING', $3, $4, $5, $6, $7)
            RETURNING {ApplicationDeleteRequest.returning()}
            """,
            uuid7(), app.id, reason, requested_by[:64], mcp_key_id, now, now + REQUEST_TTL)
        return service.delete_request_view(ApplicationDeleteRequest.from_row(rec), app.name), True


async def list_requests(status: DeleteRequestStatus | None) -> list[DeleteRequestResponse]:
    """新的在前，最多 100 筆。"""
    async with db.transaction() as conn:
        await _expire_stale(conn)
        rows = await conn.fetch(
            f"SELECT {', '.join('r.' + c for c in ApplicationDeleteRequest.COLUMNS)}, a.name AS application_name "
            "FROM application_delete_requests r JOIN applications a ON a.id = r.application_id "
            "WHERE ($1::text IS NULL OR r.status = $1) ORDER BY r.created_at DESC LIMIT 100",
            status.value if status else None)
    return [service.delete_request_view(ApplicationDeleteRequest.from_row(row), row["application_name"])
            for row in rows]


async def _load_for_decision(conn: asyncpg.Connection, request_id: str) -> tuple[ApplicationDeleteRequest, Application]:
    try:
        rid = uuid.UUID(request_id)
    except ValueError:
        raise not_found("delete request") from None
    rec = await conn.fetchrow(
        f"SELECT {ApplicationDeleteRequest.returning()} FROM application_delete_requests WHERE id = $1 FOR UPDATE",
        rid)
    if rec is None:
        raise not_found("delete request")
    row = ApplicationDeleteRequest.from_row(rec)
    app = await service.load(conn, str(row.application_id), for_update=True)
    view = service.delete_request_view(row, app.name)
    if view.status is not DeleteRequestStatus.PENDING:
        raise ZentraError(ErrorCode.VERSION_CONFLICT,
                          f"this request is already {view.status.value.lower()}; ask for a new one", 409,
                          details={"status": view.status.value})
    return row, app


async def _decide(conn: asyncpg.Connection, row: ApplicationDeleteRequest, status: DeleteRequestStatus,
                  decided_by: str) -> ApplicationDeleteRequest:
    rec = await conn.fetchrow(
        f"UPDATE application_delete_requests SET status = $2, decided_at = now(), decided_by = $3 "
        f"WHERE id = $1 RETURNING {ApplicationDeleteRequest.returning()}",
        row.id, status.value, decided_by[:64])
    return ApplicationDeleteRequest.from_row(rec)


async def approve(request_id: str, *, decided_by: str) -> tuple[DeleteRequestResponse, ApplicationResponse]:
    """人同意 → 登記刪除並派工收 k3s 資源（和直接刪一樣）。"""
    async with db.transaction() as conn:
        row, app = await _load_for_decision(conn, request_id)
        row = await _decide(conn, row, DeleteRequestStatus.APPROVED, decided_by)
        app = await service.mark_deleting(conn, app)
        app_view = await service.application_view(conn, app)
    await asyncio.to_thread(dispatch_app_teardown, str(app.id))
    return service.delete_request_view(row, app.name), app_view


async def reject(request_id: str, *, decided_by: str) -> DeleteRequestResponse:
    async with db.transaction() as conn:
        row, app = await _load_for_decision(conn, request_id)
        row = await _decide(conn, row, DeleteRequestStatus.REJECTED, decided_by)
    return service.delete_request_view(row, app.name)
