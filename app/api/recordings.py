import uuid
from pathlib import Path

from fastapi import APIRouter, File, Query, Response, UploadFile
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from app.api.tasks import build_task_error
from app.config import get_settings
from app.db import SessionLocal
from app.errors import ApiError
from app.models import Recording, Task, new_uuid, utcnow
from app.services.jobs import delete_recording_data
from app.schemas import (
    ErrorResponse,
    RecordingDetailResponse,
    RecordingListItem,
    RecordingListResponse,
    SummaryResult,
    UploadResponse,
    iso_utc,
)
from app.services.storage import delete_stored_file, normalize_original_name, save_upload

router = APIRouter(prefix="/v1/recordings", tags=["recordings"])

_UPLOAD_RESPONSES = {
    400: {"model": ErrorResponse, "description": "缺字段、空文件或非法后缀"},
    413: {"model": ErrorResponse, "description": "文件超过大小上限"},
    500: {"model": ErrorResponse, "description": "磁盘写入失败"},
    503: {"model": ErrorResponse, "description": "数据库不可用"},
}

_READ_RESPONSES = {
    400: {"model": ErrorResponse, "description": "ID 或分页参数不合法"},
    404: {"model": ErrorResponse, "description": "录音不存在"},
}

_DELETE_RESPONSES = {
    **_READ_RESPONSES,
    500: {"model": ErrorResponse, "description": "文件暂存或残留清理失败"},
    503: {"model": ErrorResponse, "description": "数据库不可用"},
}


def _recording_exists(recording_id: str) -> bool | None:
    """复查记录是否已提交；None 表示无法确认（数据库仍不可用）。"""
    try:
        with SessionLocal() as check:
            return check.get(Recording, recording_id) is not None
    except Exception:
        return None


@router.post("", status_code=202, response_model=UploadResponse, responses=_UPLOAD_RESPONSES)
def upload_recording(file: UploadFile = File(...)) -> UploadResponse:
    settings = get_settings()
    upload_dir = Path(settings.upload_dir)

    try:
        original_name, ext = normalize_original_name(file.filename)
        saved = save_upload(file, ext, upload_dir, settings.max_upload_bytes)
    finally:
        file.file.close()  # 任何出口都关闭上传句柄

    recording_id = new_uuid()
    task_id = new_uuid()
    now = utcnow()

    try:
        # 录音与 pending 任务在同一事务内插入：要么两行都在，要么都不在。
        with SessionLocal() as session:
            session.add(
                Recording(
                    id=recording_id,
                    original_name=original_name,
                    storage_key=saved.storage_key,
                    size_bytes=saved.size_bytes,
                    created_at=now,
                )
            )
            session.add(
                Task(
                    id=task_id,
                    recording_id=recording_id,
                    status="pending",
                    attempt=1,
                    created_at=now,
                    updated_at=now,
                    queued_at=now,
                )
            )
            session.commit()
    except SQLAlchemyError as exc:
        # 提交时断线结果未知：先按录音 ID 复查，避免误删已提交记录的文件。
        committed = _recording_exists(recording_id)
        if committed is True:
            return UploadResponse(recording_id=recording_id, task_id=task_id, status="pending")
        if committed is False:
            delete_stored_file(upload_dir, saved.storage_key)
        # committed is None：无法确认，保留文件（宁可留孤儿文件，也不误删已提交记录的文件）。
        raise ApiError(503, "DATABASE_UNAVAILABLE", "数据库暂不可用，请稍后重试") from exc

    return UploadResponse(recording_id=recording_id, task_id=task_id, status="pending")


@router.get("", response_model=RecordingListResponse, responses=_READ_RESPONSES)
def list_recordings(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> RecordingListResponse:
    with SessionLocal() as session:
        total = session.scalar(select(func.count()).select_from(Recording)) or 0
        # 只选元数据与状态，不取 transcript / summary_result 等长文本。
        rows = session.execute(
            select(
                Recording.id,
                Recording.original_name,
                Recording.size_bytes,
                Recording.created_at,
                Task.id,
                Task.status,
            )
            .join(Task, Task.recording_id == Recording.id)
            .order_by(Recording.created_at.desc(), Recording.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()

    items = [
        RecordingListItem(
            recording_id=rec_id,
            original_name=original_name,
            size_bytes=size_bytes,
            created_at=iso_utc(created_at),
            task_id=task_id,
            status=status,
        )
        for rec_id, original_name, size_bytes, created_at, task_id, status in rows
    ]
    return RecordingListResponse(items=items, page=page, page_size=page_size, total=total)


@router.get("/{recording_id}", response_model=RecordingDetailResponse, responses=_READ_RESPONSES)
def get_recording_detail(recording_id: uuid.UUID) -> RecordingDetailResponse:
    with SessionLocal() as session:
        row = session.execute(
            select(Recording, Task)
            .join(Task, Task.recording_id == Recording.id)
            .where(Recording.id == str(recording_id))
        ).first()
        if row is None:
            raise ApiError(404, "RECORDING_NOT_FOUND", "录音不存在")
        rec, task = row
        result = SummaryResult.model_validate(task.summary_result) if task.summary_result is not None else None

        return RecordingDetailResponse(
            recording_id=rec.id,
            original_name=rec.original_name,
            size_bytes=rec.size_bytes,
            created_at=iso_utc(rec.created_at),
            task_id=task.id,
            status=task.status,
            attempt=task.attempt,
            transcript=task.transcript,
            result=result,
            error=build_task_error(task),
        )


@router.delete("/{recording_id}", status_code=204, responses=_DELETE_RESPONSES)
def delete_recording(recording_id: uuid.UUID) -> Response:
    delete_recording_data(str(recording_id))
    return Response(status_code=204)
