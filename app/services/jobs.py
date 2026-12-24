import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select, text, update
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.db import SessionLocal, WorkerSessionLocal
from app.errors import ApiError, StageError
from app.models import Recording, Task, utcnow
from app.services.storage import (
    remove_staged_file,
    restore_staged_file,
    stage_file_for_delete,
)

logger = logging.getLogger("app.worker")


class FatalWorkerError(RuntimeError):
    """数据库写回重试后仍失败：无法确认任务状态，交给进程退出/容器重启处理。"""


@dataclass(frozen=True)
class ClaimedJob:
    task_id: str
    recording_id: str
    attempt: int


_CLAIM_SQL = text(
    """
    SELECT id, recording_id, attempt
    FROM tasks
    WHERE status = 'pending'
    ORDER BY queued_at, id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
    """
)

_WRITE_RETRIES = 3
_WRITE_BACKOFF_SECONDS = 0.5


def claim_next_job(session_factory: Callable = WorkerSessionLocal) -> ClaimedJob | None:
    """短事务：锁住最早的一条 pending 任务并立即改成 transcribing，提交后才返回。"""
    try:
        with session_factory() as session:
            row = session.execute(_CLAIM_SQL).first()
            if row is None:
                return None
            task_id, recording_id, attempt = row
            result = session.execute(
                update(Task)
                .where(Task.id == task_id, Task.status == "pending", Task.attempt == attempt)
                .values(status="transcribing", updated_at=utcnow())
            )
            if result.rowcount != 1:
                session.rollback()
                return None
            session.commit()
    except SQLAlchemyError as exc:
        raise FatalWorkerError("领取任务时数据库异常") from exc

    logger.info(
        "job_claimed",
        extra={
            "task_id": task_id,
            "recording_id": recording_id,
            "attempt": attempt,
            "from_status": "pending",
            "to_status": "transcribing",
        },
    )
    return ClaimedJob(task_id=task_id, recording_id=recording_id, attempt=attempt)


def _conditional_update(
    job: ClaimedJob,
    expected_status: str,
    values: dict,
    session_factory: Callable = WorkerSessionLocal,
) -> bool:
    """带 attempt + 预期状态保护的条件 UPDATE；失败时有限退避重试。

    返回 True 表示影响 1 行；False 表示 0 行（任务已被删除或进入下一轮，结果应丢弃）。
    """
    for attempt_no in range(1, _WRITE_RETRIES + 1):
        try:
            with session_factory() as session:
                result = session.execute(
                    update(Task)
                    .where(
                        Task.id == job.task_id,
                        Task.attempt == job.attempt,
                        Task.status == expected_status,
                    )
                    .values(updated_at=utcnow(), **values)
                )
                changed = result.rowcount == 1
                session.commit()
                return changed
        except SQLAlchemyError as exc:
            if attempt_no == _WRITE_RETRIES:
                raise FatalWorkerError("状态写回重试后仍失败") from exc
            logger.warning(
                "state_write_retry",
                extra={"task_id": job.task_id, "attempt": job.attempt},
            )
            time.sleep(_WRITE_BACKOFF_SECONDS * (2 ** (attempt_no - 1)))
    return False


def _log_discarded(job: ClaimedJob, expected_status: str) -> None:
    logger.warning(
        "stale_result_discarded",
        extra={
            "task_id": job.task_id,
            "recording_id": job.recording_id,
            "attempt": job.attempt,
            "from_status": expected_status,
        },
    )


def mark_summarizing(
    job: ClaimedJob, transcript: str, session_factory: Callable = WorkerSessionLocal
) -> bool:
    """转写成功：在同一 UPDATE 中写入 transcript 并把状态推进到 summarizing。"""
    changed = _conditional_update(
        job,
        "transcribing",
        {"status": "summarizing", "transcript": transcript},
        session_factory,
    )
    if not changed:
        _log_discarded(job, "transcribing")
        return False
    logger.info(
        "transcribed",
        extra={
            "task_id": job.task_id,
            "recording_id": job.recording_id,
            "attempt": job.attempt,
            "from_status": "transcribing",
            "to_status": "summarizing",
        },
    )
    return True


def mark_done(
    job: ClaimedJob, summary_result: dict, session_factory: Callable = WorkerSessionLocal
) -> bool:
    """摘要成功：摘要对象与 done 状态原子更新。"""
    now = utcnow()
    changed = _conditional_update(
        job,
        "summarizing",
        {
            "status": "done",
            "summary_result": summary_result,
            "finished_at": now,
            "failed_stage": None,
            "error_code": None,
            "error_message": None,
        },
        session_factory,
    )
    if not changed:
        _log_discarded(job, "summarizing")
        return False
    logger.info(
        "summarized",
        extra={
            "task_id": job.task_id,
            "recording_id": job.recording_id,
            "attempt": job.attempt,
            "from_status": "summarizing",
            "to_status": "done",
        },
    )
    return True


def mark_failed(
    job: ClaimedJob,
    expected_status: str,
    stage: str,
    code: str,
    message: str,
    session_factory: Callable = WorkerSessionLocal,
) -> bool:
    """阶段失败：写 failed 与可公开错误；不清理已保存的 transcript。"""
    now = utcnow()
    changed = _conditional_update(
        job,
        expected_status,
        {
            "status": "failed",
            "failed_stage": stage,
            "error_code": code[:64],
            "error_message": message[:255],
            "finished_at": now,
        },
        session_factory,
    )
    if not changed:
        _log_discarded(job, expected_status)
        return False
    logger.info(
        "failed",
        extra={
            "task_id": job.task_id,
            "recording_id": job.recording_id,
            "attempt": job.attempt,
            "from_status": expected_status,
            "to_status": "failed",
            "stage": stage,
            "error_code": code,
        },
    )
    return True


def process_next_job(
    asr,
    summarize: Callable[[str], dict],
    session_factory: Callable = WorkerSessionLocal,
) -> bool:
    """领取并处理一条任务；没有待处理任务返回 False。

    asr 需提供 transcribe(recording_id)；summarize 在测试中注入替身，
    正式 Worker 使用第 06 步的 DeepSeek 实现。
    """
    job = claim_next_job(session_factory)
    if job is None:
        return False

    # 1) 转写阶段：数据库连接已在 claim 事务提交后释放，等待期间不占用连接/锁。
    try:
        transcript = asr.transcribe(job.recording_id)
    except StageError as exc:
        mark_failed(job, "transcribing", "transcribing", exc.code, exc.message, session_factory)
        return True
    except Exception:
        logger.exception(
            "asr_unexpected_error",
            extra={"task_id": job.task_id, "attempt": job.attempt},
        )
        mark_failed(
            job,
            "transcribing",
            "transcribing",
            "INTERNAL_ERROR",
            "处理失败，可稍后重试",
            session_factory,
        )
        return True

    # 状态写回 0 行说明任务已被删除或重置，立即结束本轮，不调用摘要。
    if not mark_summarizing(job, transcript, session_factory):
        return True

    # 2) 摘要阶段
    try:
        summary_result = summarize(transcript)
    except StageError as exc:
        mark_failed(job, "summarizing", "summarizing", exc.code, exc.message, session_factory)
        return True
    except Exception:
        logger.exception(
            "summary_unexpected_error",
            extra={"task_id": job.task_id, "attempt": job.attempt},
        )
        mark_failed(
            job,
            "summarizing",
            "summarizing",
            "INTERNAL_ERROR",
            "处理失败，可稍后重试",
            session_factory,
        )
        return True

    mark_done(job, summary_result, session_factory)
    return True


def retry_failed_task(
    task_id: str, session_factory: Callable = SessionLocal
) -> dict:
    """手动重试：事务内 FOR UPDATE 锁住任务行，仅 failed 可重置为 pending 并递增 attempt。

    并发到达的两个重试请求只有一个能重置本轮失败，另一个会看到非 failed 状态返回 409。
    """
    try:
        with session_factory() as session:
            task = session.execute(
                select(Task).where(Task.id == task_id).with_for_update()
            ).scalar_one_or_none()
            if task is None:
                raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
            if task.status != "failed":
                raise ApiError(409, "TASK_NOT_FAILED", "仅失败任务可重试")

            old_attempt = task.attempt
            recording_id = task.recording_id
            new_attempt = old_attempt + 1
            now = utcnow()
            result = session.execute(
                update(Task)
                .where(
                    Task.id == task_id,
                    Task.status == "failed",
                    Task.attempt == old_attempt,
                )
                .values(
                    status="pending",
                    attempt=new_attempt,
                    queued_at=now,
                    updated_at=now,
                    transcript=None,
                    summary_result=None,
                    failed_stage=None,
                    error_code=None,
                    error_message=None,
                    finished_at=None,
                )
            )
            if result.rowcount != 1:
                session.rollback()
                raise ApiError(409, "TASK_NOT_FAILED", "仅失败任务可重试")
            session.commit()
    except ApiError:
        raise
    except SQLAlchemyError as exc:
        raise ApiError(503, "DATABASE_UNAVAILABLE", "数据库暂不可用，请稍后重试") from exc

    logger.info(
        "retried",
        extra={
            "task_id": task_id,
            "recording_id": recording_id,
            "attempt": new_attempt,
            "from_status": "failed",
            "to_status": "pending",
        },
    )
    return {
        "recording_id": recording_id,
        "task_id": task_id,
        "status": "pending",
        "attempt": new_attempt,
    }


def _recording_exists(recording_id: str) -> bool | None:
    """用新会话复查录音是否仍在；None 表示数据库仍不可用，无法确认。"""
    try:
        with SessionLocal() as check:
            return check.get(Recording, recording_id) is not None
    except Exception:
        return None


def delete_recording_data(
    recording_id: str, session_factory: Callable = SessionLocal
) -> None:
    """删除录音：先把文件挪到同卷暂存区，再删数据库（外键级联任务），最后清理暂存文件。

    文件系统与 MySQL 无法共享事务，分三步保证异常时尽量可恢复：
    - 数据库确认回滚：把暂存文件还原回正式路径；
    - 数据库删除已提交但暂存文件删不掉：返回 500 并说明数据库删除已提交，残留需人工清理；
    - 提交结果未知且无法复查：保留暂存文件，交由对账流程处理。
    """
    settings = get_settings()
    upload_dir = Path(settings.upload_dir)

    staged = False
    final_path: Path | None = None
    trash_path: Path | None = None

    with session_factory() as session:
        recording = session.execute(
            select(Recording).where(Recording.id == recording_id).with_for_update()
        ).scalar_one_or_none()
        if recording is None:
            raise ApiError(404, "RECORDING_NOT_FOUND", "录音不存在")

        storage_key = recording.storage_key
        try:
            staged, final_path, trash_path = stage_file_for_delete(upload_dir, storage_key)
        except OSError as exc:
            session.rollback()
            logger.error(
                "delete_stage_failed",
                extra={"recording_id": recording_id, "error_code": "STORAGE_ERROR"},
            )
            raise ApiError(500, "STORAGE_ERROR", "文件删除失败，请稍后重试") from exc

        if not staged:
            logger.warning("delete_file_missing", extra={"recording_id": recording_id})

        session.delete(recording)
        try:
            session.commit()
        except Exception as exc:
            session.rollback()
            still_exists = _recording_exists(recording_id)
            if still_exists is True:
                # 记录仍在：删除没有提交成功，把暂存文件放回原处保持数据一致。
                if staged:
                    try:
                        restore_staged_file(final_path, trash_path)
                    except OSError:
                        logger.error(
                            "delete_restore_failed",
                            extra={"recording_id": recording_id, "error_code": "STORAGE_ERROR"},
                        )
                raise ApiError(503, "DATABASE_UNAVAILABLE", "数据库暂不可用，请稍后重试") from exc
            if still_exists is None:
                logger.error(
                    "delete_commit_unknown",
                    extra={"recording_id": recording_id, "error_code": "DATABASE_UNAVAILABLE"},
                )
                raise ApiError(
                    503, "DATABASE_UNAVAILABLE", "数据库暂不可用，删除结果未知，请稍后重试"
                ) from exc
            # still_exists is False：记录已不在，说明提交其实已成功，继续清理暂存文件。

    if staged:
        try:
            remove_staged_file(trash_path)
        except OSError as exc:
            logger.error(
                "delete_cleanup_failed",
                extra={"recording_id": recording_id, "error_code": "STORAGE_ERROR"},
            )
            raise ApiError(
                500,
                "STORAGE_ERROR",
                "数据库记录已删除，但残留文件清理失败，请联系管理员处理",
            ) from exc

    logger.info("deleted", extra={"recording_id": recording_id})


def recover_interrupted_jobs(session_factory: Callable = WorkerSessionLocal) -> int:
    """Worker 启动时、启动消费线程前集中恢复遗留的 transcribing/summarizing 任务。

    部署约束是恰好一个 Worker 进程：这里把所有"处理中"任务视为上一次进程中断遗留，
    重置为 pending、attempt+1、按重试规则清空旧结果并刷新 queued_at。
    pending/done/failed 不动。返回恢复条数。
    """
    now = utcnow()
    recovered_rows = []
    with session_factory() as session:
        rows = session.execute(
            select(Task.id, Task.recording_id, Task.attempt, Task.status)
            .where(Task.status.in_(("transcribing", "summarizing")))
            .order_by(Task.queued_at, Task.id)
            .with_for_update()
        ).all()
        if rows:
            ids = [row[0] for row in rows]
            session.execute(
                update(Task)
                .where(Task.id.in_(ids))
                .values(
                    status="pending",
                    attempt=Task.attempt + 1,
                    queued_at=now,
                    updated_at=now,
                    transcript=None,
                    summary_result=None,
                    failed_stage=None,
                    error_code=None,
                    error_message=None,
                    finished_at=None,
                )
            )
            session.commit()
            recovered_rows = [
                (task_id, recording_id, old_attempt, old_status)
                for task_id, recording_id, old_attempt, old_status in rows
            ]
        else:
            session.rollback()

    for task_id, recording_id, old_attempt, old_status in recovered_rows:
        logger.info(
            "recovered",
            extra={
                "task_id": task_id,
                "recording_id": recording_id,
                "attempt": old_attempt + 1,
                "from_status": old_status,
                "to_status": "pending",
                "recovered": True,
            },
        )
    return len(recovered_rows)
