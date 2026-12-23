from datetime import datetime, timezone

from pydantic import BaseModel


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: str


class ErrorResponse(BaseModel):
    error: ErrorDetail


class UploadResponse(BaseModel):
    recording_id: str
    task_id: str
    status: str = "pending"


class TaskError(BaseModel):
    stage: str | None
    code: str | None
    message: str | None


class TaskStatusResponse(BaseModel):
    recording_id: str
    task_id: str
    status: str
    attempt: int
    updated_at: str
    error: TaskError | None


class RecordingListItem(BaseModel):
    recording_id: str
    original_name: str
    size_bytes: int
    created_at: str
    task_id: str
    status: str


class RecordingListResponse(BaseModel):
    items: list[RecordingListItem]
    page: int
    page_size: int
    total: int


class SummaryResult(BaseModel):
    summary: str
    key_points: list[str]
    todos: list[str]


class RecordingDetailResponse(BaseModel):
    recording_id: str
    task_id: str
    original_name: str
    size_bytes: int
    created_at: str
    status: str
    attempt: int
    transcript: str | None
    result: SummaryResult | None
    error: TaskError | None


def iso_utc(dt: datetime) -> str:
    """数据库存的是 naive UTC，输出补 Z 的 ISO 8601。"""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat() + "Z"
