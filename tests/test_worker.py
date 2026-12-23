import logging
import threading
import time
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text, update

from app import models
from app.config import get_settings
from app.db import SessionLocal, WorkerSessionLocal
from app.errors import AsrError, StageError
from app.main import app
from app.services.asr import SAMPLE_TEXTS, MockAsr
from app.services.jobs import ClaimedJob, claim_next_job, process_next_job

client = TestClient(app)

SAMPLE_RESULT = {
    "summary": "团队计划周五发布录音服务。",
    "key_points": ["发布时间为周五"],
    "todos": ["小林周四前补齐接口测试"],
}
BASE_TIME = datetime(2026, 1, 1, 10, 0, 0)


def enqueue(queued_at=BASE_TIME):
    rec_id = str(uuid.uuid4())
    task_id = str(uuid.uuid4())
    with SessionLocal() as s:
        s.add(
            models.Recording(
                id=rec_id,
                original_name="meeting.wav",
                storage_key=f"{uuid.uuid4()}.wav",
                size_bytes=100,
                created_at=queued_at,
            )
        )
        s.add(
            models.Task(
                id=task_id,
                recording_id=rec_id,
                status="pending",
                attempt=1,
                created_at=queued_at,
                updated_at=queued_at,
                queued_at=queued_at,
            )
        )
        s.commit()
    return rec_id, task_id


def get_task(task_id):
    with SessionLocal() as s:
        t = s.get(models.Task, task_id)
        return {c.name: getattr(t, c.name) for c in models.Task.__table__.columns}


class FakeAsr:
    def __init__(self, transcript="转写文本", error=None, on_call=None):
        self.transcript = transcript
        self.error = error
        self.on_call = on_call
        self.calls = []

    def transcribe(self, recording_id):
        self.calls.append(recording_id)
        if self.on_call:
            self.on_call(recording_id)
        if self.error is not None:
            raise self.error
        return self.transcript


# ---------- Mock ASR：时长与概率边界 ----------


class StubRng:
    def __init__(self, uniform_value, random_value):
        self.uniform_value = uniform_value
        self.random_value = random_value
        self.uniform_calls = []
        self.random_calls = 0

    def uniform(self, a, b):
        self.uniform_calls.append((a, b))
        return self.uniform_value

    def random(self):
        self.random_calls += 1
        return self.random_value


def test_asr_waits_uniform_5_to_15_and_fails_below_0_20():
    rng = StubRng(7.5, 0.1999)
    slept = []
    asr = MockAsr(rng=rng, sleep=slept.append)
    with pytest.raises(AsrError) as ei:
        asr.transcribe(str(uuid.uuid4()))
    assert rng.uniform_calls == [(5.0, 15.0)]
    assert slept == [7.5]
    assert ei.value.code == "ASR_FAILED"


def test_asr_failure_threshold_0_20_succeeds():
    rng = StubRng(15.0, 0.20)
    slept = []
    asr = MockAsr(rng=rng, sleep=slept.append)
    result = asr.transcribe(str(uuid.uuid4()))
    assert result in SAMPLE_TEXTS
    assert slept == [15.0]


def test_asr_failure_rate_can_be_overridden_to_0_or_1():
    rng = StubRng(5.0, 0.0)
    assert MockAsr(failure_rate=0, rng=rng, sleep=lambda s: None).transcribe(str(uuid.uuid4()))
    with pytest.raises(AsrError):
        MockAsr(failure_rate=1, rng=StubRng(5.0, 0.9999), sleep=lambda s: None).transcribe(
            str(uuid.uuid4())
        )


def test_asr_deterministic_sample_mapping():
    # 同一 recording_id 每次映射到同一段文本；两段样本一段有待办、一段没有。
    rng = StubRng(5.0, 0.9999)
    asr = MockAsr(rng=rng, sleep=lambda s: None)
    even_id = str(uuid.UUID(int=0))  # int % 2 == 0
    odd_id = str(uuid.UUID(int=1))  # int % 2 == 1
    text_even = asr.transcribe(even_id)
    assert text_even == asr.transcribe(even_id)
    assert text_even == SAMPLE_TEXTS[0]
    assert "小林" in text_even and "周四前" in text_even
    text_odd = asr.transcribe(odd_id)
    assert text_odd == SAMPLE_TEXTS[1]
    assert "暂无新增安排" in text_odd


def test_default_asr_settings():
    s = get_settings()
    assert (s.asr_min_seconds, s.asr_max_seconds, s.asr_failure_rate, s.poll_seconds) == (
        5.0,
        15.0,
        0.20,
        0.5,
    )


# ---------- 领取与并发 ----------


def test_claim_marks_transcribing_and_is_fifo():
    _, task1 = enqueue(BASE_TIME)
    _, task2 = enqueue(BASE_TIME.replace(minute=1))
    job = claim_next_job()
    assert job is not None and job.task_id == task1
    assert get_task(task1)["status"] == "transcribing"
    assert get_task(task2)["status"] == "pending"
    job2 = claim_next_job()
    assert job2 is not None and job2.task_id == task2
    assert claim_next_job() is None


def test_two_sessions_compete_for_single_task_with_skip_locked():
    _, task_id = enqueue()
    claim_sql = text(
        "SELECT id, recording_id, attempt FROM tasks WHERE status='pending' "
        "ORDER BY queued_at, id LIMIT 1 FOR UPDATE SKIP LOCKED"
    )
    s1 = WorkerSessionLocal()
    s2 = WorkerSessionLocal()
    try:
        row1 = s1.execute(claim_sql).first()
        assert row1 is not None and row1[0] == task_id

        # s1 持有行锁时，s2 用 SKIP LOCKED 直接跳过该行，不会重复领取。
        row2 = s2.execute(claim_sql).first()
        assert row2 is None

        s1.execute(
            update(models.Task)
            .where(models.Task.id == task_id, models.Task.status == "pending", models.Task.attempt == 1)
            .values(status="transcribing", updated_at=models.utcnow())
        )
        s1.commit()
        s2.rollback()
    finally:
        s1.close()
        s2.close()

    assert get_task(task_id)["status"] == "transcribing"
    # 已被领取的任务不会再被任何会话领取
    assert claim_next_job() is None


# ---------- 阶段推进（屏障）与失败路径 ----------


def test_stage_progression_with_barriers_and_api_responsive():
    rec_id, task_id = enqueue()
    asr_entered, asr_release = threading.Event(), threading.Event()
    sum_entered, sum_release = threading.Event(), threading.Event()

    def on_asr(_recording_id):
        asr_entered.set()
        assert asr_release.wait(5)

    summarizer_seen = []

    def summarize(transcript):
        summarizer_seen.append(transcript)
        sum_entered.set()
        assert sum_release.wait(5)
        return SAMPLE_RESULT

    asr = FakeAsr("例会上决定周五发布。", on_call=on_asr)
    t = threading.Thread(target=process_next_job, args=(asr, summarize), daemon=True)
    t.start()
    try:
        assert asr_entered.wait(5)
        # 转写等待期间：状态为 transcribing，且 API 仍可响应
        detail = client.get(f"/v1/recordings/{rec_id}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "transcribing"
        assert get_task(task_id)["status"] == "transcribing"

        asr_release.set()
        assert sum_entered.wait(5)
        # 摘要等待期间：先看到 summarizing + 已保存的 transcript，result 仍为 null
        body = client.get(f"/v1/recordings/{rec_id}").json()
        assert body["status"] == "summarizing"
        assert body["transcript"] == "例会上决定周五发布。"
        assert body["result"] is None

        sum_release.set()
        t.join(5)
        assert not t.is_alive()
    finally:
        asr_release.set()
        sum_release.set()

    assert summarizer_seen == ["例会上决定周五发布。"]
    body = client.get(f"/v1/recordings/{rec_id}").json()
    assert body["status"] == "done"
    assert body["transcript"] == "例会上决定周五发布。"
    assert body["result"] == SAMPLE_RESULT
    assert body["error"] is None
    row = get_task(task_id)
    assert row["finished_at"] is not None


def test_asr_failure_marks_failed_and_does_not_call_summarize():
    rec_id, task_id = enqueue()
    called = []

    def summarize(transcript):
        called.append(transcript)
        return SAMPLE_RESULT

    assert process_next_job(FakeAsr(error=AsrError()), summarize) is True
    assert called == []

    row = get_task(task_id)
    assert row["status"] == "failed"
    assert row["failed_stage"] == "transcribing"
    assert row["error_code"] == "ASR_FAILED"
    assert row["error_message"] == "转写失败，可稍后重试"
    assert row["transcript"] is None
    assert row["summary_result"] is None
    assert row["finished_at"] is not None

    detail = client.get(f"/v1/recordings/{rec_id}").json()
    assert detail["error"] == {
        "stage": "transcribing",
        "code": "ASR_FAILED",
        "message": "转写失败，可稍后重试",
    }
    task_resp = client.get(f"/v1/tasks/{task_id}")
    assert task_resp.status_code == 200
    assert task_resp.json()["status"] == "failed"


def test_summary_failure_keeps_transcript():
    rec_id, task_id = enqueue()

    def summarize(_transcript):
        raise StageError("LLM_TIMEOUT", "摘要生成超时，可稍后重试")

    assert process_next_job(FakeAsr("会议转写文本"), summarize) is True
    row = get_task(task_id)
    assert row["status"] == "failed"
    assert row["failed_stage"] == "summarizing"
    assert row["error_code"] == "LLM_TIMEOUT"
    assert row["transcript"] == "会议转写文本"
    assert row["summary_result"] is None

    body = client.get(f"/v1/recordings/{rec_id}").json()
    assert body["status"] == "failed"
    assert body["transcript"] == "会议转写文本"
    assert body["result"] is None
    assert body["error"]["stage"] == "summarizing"


def test_unexpected_exception_maps_to_internal_error_and_next_job_still_runs():
    rec1, task1 = enqueue(BASE_TIME)
    rec2, task2 = enqueue(BASE_TIME.replace(minute=1))
    called = []

    def summarize(transcript):
        called.append(transcript)
        return SAMPLE_RESULT

    assert process_next_job(FakeAsr(error=RuntimeError("boom")), summarize) is True
    assert called == []  # 第一单转写异常，不调用摘要
    row1 = get_task(task1)
    assert row1["status"] == "failed"
    assert row1["failed_stage"] == "transcribing"
    assert row1["error_code"] == "INTERNAL_ERROR"
    assert row1["error_message"] == "处理失败，可稍后重试"

    # 消费循环继续处理下一单
    assert process_next_job(FakeAsr("第二单文本"), summarize) is True
    assert called == ["第二单文本"]
    assert get_task(task2)["status"] == "done"
    assert client.get(f"/v1/recordings/{rec2}").json()["result"] == SAMPLE_RESULT

    assert process_next_job(FakeAsr(), summarize) is False  # 队列已空


def test_stale_transcript_update_skips_summary_stage():
    rec_id, task_id = enqueue()
    entered, release = threading.Event(), threading.Event()

    def on_asr(_):
        entered.set()
        assert release.wait(5)

    called = []
    t = threading.Thread(
        target=process_next_job,
        args=(FakeAsr("旧结果", on_call=on_asr), lambda tx: called.append(tx) or SAMPLE_RESULT),
        daemon=True,
    )
    t.start()
    try:
        assert entered.wait(5)
        # 模拟处理中被重置为下一轮（例如重试或恢复）：attempt+1、回到 pending、清空旧结果
        with SessionLocal() as s:
            s.execute(
                update(models.Task)
                .where(models.Task.id == task_id)
                .values(status="pending", attempt=2, transcript=None, updated_at=models.utcnow())
            )
            s.commit()
        release.set()
        t.join(5)
        assert not t.is_alive()
    finally:
        release.set()

    # 旧结果的写回影响 0 行被丢弃，且不会继续调用摘要
    assert called == []
    row = get_task(task_id)
    assert row["status"] == "pending"
    assert row["attempt"] == 2
    assert row["transcript"] is None


def test_stale_summary_result_discarded_and_logged(caplog):
    rec_id, task_id = enqueue()
    entered, release = threading.Event(), threading.Event()

    def summarize(_tx):
        entered.set()
        assert release.wait(5)
        return SAMPLE_RESULT

    t = threading.Thread(
        target=process_next_job,
        args=(FakeAsr("文本"), summarize),
        daemon=True,
    )
    caplog.set_level(logging.INFO, logger="app.worker")
    t.start()
    try:
        assert entered.wait(5)
        assert get_task(task_id)["status"] == "summarizing"
        with SessionLocal() as s:
            s.execute(
                update(models.Task)
                .where(models.Task.id == task_id)
                .values(status="pending", attempt=2, transcript=None, updated_at=models.utcnow())
            )
            s.commit()
        release.set()
        t.join(5)
        assert not t.is_alive()
    finally:
        release.set()

    row = get_task(task_id)
    assert row["status"] == "pending"
    assert row["attempt"] == 2
    assert row["summary_result"] is None
    assert row["transcript"] is None
    events = [r.getMessage() for r in caplog.records if r.name == "app.worker"]
    assert "stale_result_discarded" in events
    assert "summarized" not in events
