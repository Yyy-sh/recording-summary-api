from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, field_validator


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


class RetryResponse(BaseModel):
    recording_id: str
    task_id: str
    status: str = "pending"
    attempt: int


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
    """模型摘要的严格契约：三个必填字段，禁止多余字段，去空白后不得为空。"""

    model_config = ConfigDict(extra="forbid")

    summary: str
    key_points: list[str]
    todos: list[str]

    @field_validator("summary")
    @classmethod
    def _summary_non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("summary 不能为空")
        return value

    @field_validator("key_points", "todos")
    @classmethod
    def _items_non_empty(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("列表元素必须是非空字符串")
            cleaned.append(item.strip())
        return cleaned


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
