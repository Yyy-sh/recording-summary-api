import logging
import threading
import time
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from app import models
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.logging_setup import JsonFormatter
from app.main import app
from app.services.jobs import (
    FatalWorkerError,
    claim_next_job,
    mark_summarizing,
    process_next_job,
    recover_interrupted_jobs,
)
from app.worker import start_consumer_threads

client = TestClient(app)

BASE_TIME = datetime(2026, 1, 1, 10, 0, 0)
RESULT = {"summary": "s", "key_points": ["k"], "todos": ["t"]}


def enqueue(
    *,
    status="pending",
    attempt=1,
    transcript=None,
    summary_result=None,
    failed_stage=None,
    error_code=None,
    error_message=None,
    finished_at=None,
    queued_at=BASE_TIME,
):
    rec_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    with SessionLocal() as s:
        s.add(
            models.Recording(
                id=rec_id,
                original_name="meeting.wav",
                storage_key=f"{uuid.uuid4()}.wav",
                size_bytes=10,
                created_at=BASE_TIME,
            )
        )
        s.add(
            models.Task(
                id=task_id,
                recording_id=rec_id,
                status=status,
                attempt=attempt,
                transcript=transcript,
                summary_result=summary_result,
                failed_stage=failed_stage,
                error_code=error_code,
                error_message=error_message,
                created_at=BASE_TIME,
                updated_at=BASE_TIME,
                queued_at=queued_at,
                finished_at=finished_at,
            )
        )
        s.commit()
    return rec_id, task_id


def get_task(task_id):
    with SessionLocal() as s:
        t = s.get(models.Task, task_id)
        return {c.name: getattr(t, c.name) for c in models.Task.__table__.columns}


class FakeAsr:
    def __init__(self, text="转写文本"):
        self.text = text

    def transcribe(self, recording_id):
        return self.text


# ---------- 启动恢复 ----------


def test_recover_resets_only_processing_tasks_and_logs(caplog):
    _, t_transcribing = enqueue(status="transcribing", attempt=1)
    _, t_summarizing = enqueue(
        status="summarizing", attempt=2, transcript="旧转写", queued_at=BASE_TIME + timedelta(seconds=1)
    )
    _, t_pending = enqueue(status="pending", attempt=1)
    _, t_done = enqueue(
        status="done",
        attempt=1,
        transcript="完成转写",
        summary_result=RESULT,
        finished_at=BASE_TIME,
    )
    _, t_failed = enqueue(
        status="failed",
        attempt=1,
        transcript="失败转写",
        failed_stage="summarizing",
        error_code="LLM_TIMEOUT",
        error_message="超时",
        finished_at=BASE_TIME,
    )

    caplog.set_level(logging.INFO, logger="app.worker")
    count = recover_interrupted_jobs()
    assert count == 2

    row1 = get_task(t_transcribing)
    assert row1["status"] == "pending"
    assert row1["attempt"] == 2
    assert row1["transcript"] is None and row1["summary_result"] is None
    assert row1["failed_stage"] is None and row1["error_code"] is None
    assert row1["finished_at"] is None
    assert row1["queued_at"] > BASE_TIME

    row2 = get_task(t_summarizing)
    assert row2["status"] == "pending"
    assert row2["attempt"] == 3
    assert row2["transcript"] is None and row2["summary_result"] is None

    # pending / done / failed 保持原样
    pending_row = get_task(t_pending)
    assert pending_row["status"] == "pending" and pending_row["attempt"] == 1
    assert pending_row["queued_at"] == BASE_TIME
    done_row = get_task(t_done)
    assert done_row["status"] == "done" and done_row["attempt"] == 1
    assert done_row["transcript"] == "完成转写" and done_row["summary_result"] == RESULT
    failed_row = get_task(t_failed)
    assert failed_row["status"] == "failed" and failed_row["attempt"] == 1
    assert failed_row["error_code"] == "LLM_TIMEOUT" and failed_row["transcript"] == "失败转写"

    recovered_logs = [r for r in caplog.records if r.getMessage() == "recovered"]
    assert {r.task_id for r in recovered_logs} == {t_transcribing, t_summarizing}
    by_task = {r.task_id: r for r in recovered_logs}
    assert by_task[t_transcribing].from_status == "transcribing"
    assert by_task[t_transcribing].attempt == 2
    assert by_task[t_summarizing].from_status == "summarizing"
    assert by_task[t_summarizing].attempt == 3
    assert all(r.to_status == "pending" and r.recovered is True for r in recovered_logs)

    # 恢复日志格式化后包含 recovered 标记
    formatter = JsonFormatter()
    rendered = "\n".join(formatter.format(r) for r in recovered_logs)
    assert '"recovered": true' in rendered


def test_exactly_one_recovery_idempotent_after_second_call():
    enqueue(status="transcribing", attempt=1)
    assert recover_interrupted_jobs() == 1
    # 再次调用没有处理中任务，不再恢复、不重复递增 attempt
    assert recover_interrupted_jobs() == 0


def test_crash_during_transcribing_recovers_and_completes_with_lifecycle_logs(caplog):
    rec_id, task_id = enqueue()
    caplog.set_level(logging.INFO, logger="app.worker")

    # 模拟进程在 transcribing 阶段硬中断：已领取，但没写回任何结果
    job = claim_next_job()
    assert job is not None and job.task_id == task_id and job.attempt == 1
    assert get_task(task_id)["status"] == "transcribing"

    # 重启后的启动恢复
    assert recover_interrupted_jobs() == 1
    row = get_task(task_id)
    assert row["status"] == "pending" and row["attempt"] == 2

    # 新进程重新消费成功
    assert process_next_job(FakeAsr("转写文本"), lambda tx: RESULT) is True
    row = get_task(task_id)
    assert row["status"] == "done" and row["attempt"] == 2
    assert row["transcript"] == "转写文本" and row["summary_result"] == RESULT

    # 原 task_id 查询仍可用
    status = client.get(f"/v1/tasks/{task_id}").json()
    assert status["status"] == "done" and status["attempt"] == 2 and status["error"] is None
    detail = client.get(f"/v1/recordings/{rec_id}").json()
    assert detail["result"] == RESULT

    # 一条 task_id 串联全生命周期日志：queued 态领取 -> 恢复 -> 再次领取 -> 转写 -> 摘要
    events = [
        r.getMessage()
        for r in caplog.records
        if r.name == "app.worker" and getattr(r, "task_id", None) == task_id
    ]
    assert events == ["job_claimed", "recovered", "job_claimed", "transcribed", "summarized"]
    recovered_record = next(r for r in caplog.records if r.getMessage() == "recovered")
    assert recovered_record.from_status == "transcribing"
    assert recovered_record.attempt == 2


def test_crash_during_summarizing_recovers_clears_old_transcript_and_completes(caplog):
    rec_id, task_id = enqueue()
    caplog.set_level(logging.INFO, logger="app.worker")

    job = claim_next_job()
    assert mark_summarizing(job, "第一次的转写") is True
    row = get_task(task_id)
    assert row["status"] == "summarizing" and row["transcript"] == "第一次的转写"

    assert recover_interrupted_jobs() == 1
    row = get_task(task_id)
    assert row["status"] == "pending"
    assert row["attempt"] == 2
    assert row["transcript"] is None  # 按重试规则清空旧结果

    assert process_next_job(FakeAsr("第二次的转写"), lambda tx: RESULT) is True
    row = get_task(task_id)
    assert row["status"] == "done" and row["attempt"] == 2
    assert row["transcript"] == "第二次的转写"

    recovered = next(r for r in caplog.records if r.getMessage() == "recovered")
    assert recovered.from_status == "summarizing"
    assert recovered.attempt == 2


def test_api_reads_and_retry_do_not_requeue_processing_tasks():
    rec1, t1 = enqueue(status="transcribing", attempt=1)
    rec2, t2 = enqueue(status="summarizing", attempt=1, transcript="转写")

    assert client.get("/v1/recordings").status_code == 200
    assert client.get(f"/v1/recordings/{rec1}").status_code == 200
    assert client.get(f"/v1/tasks/{t1}").status_code == 200
    assert client.get(f"/v1/recordings/{rec2}").status_code == 200
    # 非 failed 重试返回 409，不会重置
    assert client.post(f"/v1/tasks/{t1}/retry").status_code == 409
    assert client.post(f"/v1/tasks/{t2}/retry").status_code == 409

    row1 = get_task(t1)
    row2 = get_task(t2)
    assert row1["status"] == "transcribing" and row1["attempt"] == 1
    assert row2["status"] == "summarizing" and row2["attempt"] == 1
    assert row2["transcript"] == "转写"


# ---------- A11：三线程并发 ----------


def test_three_threads_process_three_and_two_stay_pending():
    for i in range(5):
        enqueue(queued_at=BASE_TIME + timedelta(seconds=i))

    class BlockingAsr:
        def __init__(self):
            self.lock = threading.Lock()
            self.seen = []
            self.entered = threading.Event()
            self.release = threading.Event()

        def transcribe(self, recording_id):
            with self.lock:
                self.seen.append(recording_id)
                if len(self.seen) >= 3:
                    self.entered.set()
            assert self.release.wait(5)
            return "转写文本"

    asr = BlockingAsr()
    summarized = []
    summarize_lock = threading.Lock()

    def summarize(tx):
        with summarize_lock:
            summarized.append(tx)
        return RESULT

    stop_event = threading.Event()
    threads, errors = start_consumer_threads(asr, summarize, stop_event, 3, 0.05)
    try:
        assert asr.entered.wait(5)
        with SessionLocal() as s:
            statuses = [t.status for t in s.execute(select(models.Task)).scalars()]
        # 恰好 3 个处理中、2 个排队
        assert statuses.count("transcribing") == 3
        assert statuses.count("pending") == 2
        assert len(asr.seen) == 3 and len(set(asr.seen)) == 3  # 无重复领取

        asr.release.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            with SessionLocal() as s:
                statuses = [t.status for t in s.execute(select(models.Task)).scalars()]
            if statuses == ["done"] * 5:
                break
            time.sleep(0.05)
        assert statuses == ["done"] * 5
    finally:
        asr.release.set()
        stop_event.set()
        for t in threads:
            t.join(5)

    assert errors == []
    assert all(not t.is_alive() for t in threads)
    assert len(summarized) == 5
    assert len(set(asr.seen)) == 5  # 5 个任务各被领取一次


# ---------- 线程监督与配置 ----------


def test_thread_supervision_stops_worker_on_fatal_error(monkeypatch):
    def boom(*args, **kwargs):
        raise FatalWorkerError("database gone")

    monkeypatch.setattr("app.worker.process_next_job", boom)
    stop_event = threading.Event()
    threads, errors = start_consumer_threads(None, None, stop_event, 3, 0.01)
    assert stop_event.wait(3)
    for t in threads:
        t.join(5)
        assert not t.is_alive()
    assert errors and isinstance(errors[0], FatalWorkerError)


def test_worker_concurrency_setting_bounds():
    assert get_settings().worker_concurrency == 3
    assert Settings(worker_concurrency=1).worker_concurrency == 1
    with pytest.raises(ValidationError):
        Settings(worker_concurrency=0)
    with pytest.raises(ValidationError):
        Settings(worker_concurrency=4)
