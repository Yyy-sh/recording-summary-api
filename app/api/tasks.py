import uuid

from fastapi import APIRouter

from app.db import SessionLocal
from app.errors import ApiError
from app.models import Task
from app.schemas import (
    ErrorResponse,
    RetryResponse,
    TaskError,
    TaskStatusResponse,
    iso_utc,
)
from app.services.jobs import retry_failed_task

router = APIRouter(prefix="/v1/tasks", tags=["tasks"])

_RESPONSES = {
    400: {"model": ErrorResponse, "description": "任务 ID 不是合法 UUID"},
    404: {"model": ErrorResponse, "description": "任务不存在"},
}

_RETRY_RESPONSES = {
    **_RESPONSES,
    409: {"model": ErrorResponse, "description": "仅失败任务可重试"},
    503: {"model": ErrorResponse, "description": "数据库不可用"},
}


def build_task_error(task: Task) -> TaskError | None:
    """把失败任务的三个字段组装成可读 error 对象；未失败为 None。"""
    if task.failed_stage is None and task.error_code is None and task.error_message is None:
        return None
    return TaskError(
        stage=task.failed_stage,
        code=task.error_code,
        message=task.error_message,
    )


def _status_response(task: Task) -> TaskStatusResponse:
    return TaskStatusResponse(
        recording_id=task.recording_id,
        task_id=task.id,
        status=task.status,
        attempt=task.attempt,
        updated_at=iso_utc(task.updated_at),
        error=build_task_error(task),
    )


@router.get("/{task_id}", response_model=TaskStatusResponse, responses=_RESPONSES)
def get_task_status(task_id: uuid.UUID) -> TaskStatusResponse:
    with SessionLocal() as session:
        task = session.get(Task, str(task_id))
        if task is None:
            raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
        # failed 也是正常查询结果，返回 200 并附带 error 详情。
        return _status_response(task)


@router.post("/{task_id}/retry", status_code=202, response_model=RetryResponse, responses=_RETRY_RESPONSES)
def retry_task(task_id: uuid.UUID) -> RetryResponse:
    result = retry_failed_task(str(task_id))
    return RetryResponse(**result)
