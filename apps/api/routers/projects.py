"""Project 管理（specs/application.md〈Project〉）。只有 admin 能用（`apps/api/auth.py` 的 `_ROUTES`）。

建立 / 修改後請 worker 在 k3s 建好或更新 namespace 與上限（`zentra.project.sync`）；
刪除只能刪空的專案，DB 列刪掉後請 worker 收掉 namespace（`zentra.project.delete`）。
"""

from fastapi import APIRouter

from apps.api import db, tasks
from apps.api.schemas import CreateProjectRequest, ProjectListResponse, ProjectResponse, UpdateProjectRequest
from apps.api.services import projects

router = APIRouter(prefix="/v1/projects", tags=["projects"])


@router.get("", response_model=ProjectListResponse)
async def list_projects() -> ProjectListResponse:
    async with db.connection() as conn:
        rows = await projects.list_projects(conn)
        return ProjectListResponse(items=[await projects.view(conn, row) for row in rows])


@router.get("/{project}", response_model=ProjectResponse)
async def get_project(project: str) -> ProjectResponse:
    async with db.connection() as conn:
        return await projects.view(conn, await projects.load(conn, project))


@router.post("", status_code=201, response_model=ProjectResponse)
async def create_project(body: CreateProjectRequest) -> ProjectResponse:
    async with db.transaction() as conn:
        row = await projects.create(conn, body)
        view = await projects.view(conn, row)
    tasks.dispatch_project_sync(view.project_id)
    return view


@router.patch("/{project}", response_model=ProjectResponse)
async def update_project(project: str, body: UpdateProjectRequest) -> ProjectResponse:
    async with db.transaction() as conn:
        row = await projects.update(conn, await projects.load(conn, project, for_update=True), body)
        view = await projects.view(conn, row)
    tasks.dispatch_project_sync(view.project_id)
    return view


@router.delete("/{project}", status_code=204)
async def delete_project(project: str) -> None:
    async with db.transaction() as conn:
        row = await projects.load(conn, project, for_update=True)
        await projects.delete(conn, row)
    if row.namespace:
        tasks.dispatch_project_delete(row.namespace)
