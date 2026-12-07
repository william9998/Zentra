"""操作紀錄（specs/api.md〈操作紀錄〉）。只有 admin 能看。"""

from typing import Literal

from fastapi import APIRouter, Query

from apps.api import db
from apps.api.enums import AuditOutcome
from apps.api.schemas import AuditEventListResponse, AuditEventResponse
from apps.api.services import audit

router = APIRouter(prefix="/v1/audit", tags=["audit"])


@router.get("", response_model=AuditEventListResponse)
async def list_audit_events(
    limit: int = Query(default=50, ge=1, le=200), cursor: str | None = None,
    application: str | None = Query(default=None, max_length=64),
    actor: str | None = Query(default=None, max_length=64),
    outcome: AuditOutcome | None = None,
    source: Literal["rest", "mcp"] | None = None,
) -> AuditEventListResponse:
    """新的在前，最多 90 天。篩選條件都是完全相同才算。"""
    async with db.connection() as conn:
        rows, next_cursor = await audit.list_events(conn, limit=limit, cursor=cursor, application=application,
                                                    actor=actor, outcome=outcome, source=source)
    return AuditEventListResponse(items=[AuditEventResponse(
        event_id=str(row.id), created_at=row.created_at, source=row.source, actor=row.actor,
        access_token_id=str(row.access_token_id) if row.access_token_id else None,
        mcp_key_id=str(row.mcp_key_id) if row.mcp_key_id else None, action=row.action, method=row.method,
        path=row.path, application_name=row.application_name, status_code=row.status_code,
        outcome=AuditOutcome(row.outcome), error_code=row.error_code) for row in rows], next_cursor=next_cursor)
