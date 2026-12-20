from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from application.task_commands import TaskCommandsService
from application.tasks_query import TasksQueryService

router = APIRouter(prefix="/tasks", tags=["task-commands"])
command_service = TaskCommandsService()
query_service = TasksQueryService()


class RegisterTaskRequest(BaseModel):
    platform: str
    email: Optional[str] = None
    password: Optional[str] = None
    count: int = 1
    concurrency: int = 1
    proxy: Optional[str] = None
    use_proxy_pool: bool = False
    deduplicate_active: bool = False
    executor_type: str = "protocol"
    captcha_solver: str = "auto"
    extra: dict = Field(default_factory=dict)


@router.post("/register")
def create_register_task(body: RegisterTaskRequest):
    return command_service.create_register_task(body.model_dump())


class ClearTasksRequest(BaseModel):
    scope: str = "finished"


@router.post("/clear")
def clear_tasks(body: ClearTasksRequest):
    try:
        return command_service.clear_tasks(body.scope)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.delete("/{task_id}")
def delete_task(task_id: str, force: bool = False):
    try:
        task = command_service.delete_task(task_id, force=force)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


@router.post("/{task_id}/cancel")
def cancel_task(task_id: str):
    task = command_service.cancel_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    return task


@router.get("/{task_id}/logs/stream")
async def stream_logs(task_id: str, since: int = 0):
    if not query_service.get_task(task_id):
        raise HTTPException(404, "任务不存在")
    return StreamingResponse(
        command_service.stream_task_events(task_id, since=since),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
