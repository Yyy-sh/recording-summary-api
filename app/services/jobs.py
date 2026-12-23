import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import text, update
from sqlalchemy.exc import SQLAlchemyError

from app.db import WorkerSessionLocal
from app.errors import StageError
from app.models import Task, utcnow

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
