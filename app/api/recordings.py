from pathlib import Path

from fastapi import APIRouter, File, UploadFile
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import SessionLocal
from app.errors import ApiError
from app.models import Recording, Task, new_uuid, utcnow
from app.schemas import ErrorResponse, UploadResponse
from app.services.storage import delete_stored_file, normalize_original_name, save_upload

router = APIRouter(prefix="/v1/recordings", tags=["recordings"])

_UPLOAD_RESPONSES = {
    400: {"model": ErrorResponse, "description": "缺字段、空文件或非法后缀"},
    413: {"model": ErrorResponse, "description": "文件超过大小上限"},
    500: {"model": ErrorResponse, "description": "磁盘写入失败"},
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
