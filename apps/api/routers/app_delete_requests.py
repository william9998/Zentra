"""刪除 Application 的申請（specs/mcp.md〈管理 Application〉）：AI 透過 MCP 申請，人在這裡同意或拒絕。

和其他 `/v1` 一樣要管理者憑證；MCP key 碰不到這裡，所以 AI 沒辦法自己同意自己的申請。
"""

from fastapi import APIRouter, Query, Request

from apps.api.auth import actor
from apps.api.config import get_settings
from apps.api.enums import DeleteRequestStatus
from apps.api.schemas import DeleteRequestListResponse, DeleteRequestResponse
from apps.api.services import app_delete_requests as requests

router = APIRouter(prefix="/v1/application-delete-requests", tags=["applications"])


def _actor(request: Request) -> str:
    return actor(request.scope.get("headers") or [], get_settings().admin_token)


@router.get("", response_model=DeleteRequestListResponse)
async def list_delete_requests(status: DeleteRequestStatus | None = Query(default=None)) -> DeleteRequestListResponse:
    """新的在前，最多 100 筆。`status=PENDING` = 還在等人處理的。"""
    return DeleteRequestListResponse(items=await requests.list_requests(status))


@router.post("/{request_id}/approve", response_model=DeleteRequestResponse)
async def approve_delete_request(request_id: str, request: Request) -> DeleteRequestResponse:
    """同意：和直接 `DELETE /v1/applications/{app}` 一樣登記刪除，k3s 資源與紀錄一起收掉。
    已處理過或過期 → 409。"""
    view, _ = await requests.approve(request_id, decided_by=_actor(request))
    return view


@router.post("/{request_id}/reject", response_model=DeleteRequestResponse)
async def reject_delete_request(request_id: str, request: Request) -> DeleteRequestResponse:
    """拒絕：Application 不動。已處理過或過期 → 409。"""
    return await requests.reject(request_id, decided_by=_actor(request))
