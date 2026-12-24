import logging
import threading
import uuid
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import models
from app.db import SessionLocal
from app.main import app
from app.services.jobs import process_next_job
from tests.conftest import TEST_UPLOAD_DIR

client = TestClient(app)

BASE_TIME = datetime(2026, 1, 1, 10, 0, 0)
RESULT = {"summary": "s", "key_points": ["k"], "todos": ["t"]}
TRANSCRIPT = "会议转写文本"


def make_record(
    status="pending",
    *,
    transcript=None,
    summary_result=None,
    failed_stage=None,
    error_code=None,
    error_message=None,
    attempt=1,
    create_file=True,
    storage_key=None,
):
    rec_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    storage_key = storage_key or f"{uuid.uuid4()}.wav"
    if create_file:
        TEST_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        (TEST_UPLOAD_DIR / storage_key).write_bytes(b"audio-bytes")
    with SessionLocal() as s:
        s.add(
            models.Recording(
                id=rec_id,
                original_name="meeting.wav",
                storage_key=storage_key,
                size_bytes=11,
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
                queued_at=BASE_TIME,
                finished_at=BASE_TIME if status in ("done", "failed") else None,
            )
        )
        s.commit()
    return rec_id, task_id, storage_key


def get_task(task_id):
    with SessionLocal() as s:
        t = s.get(models.Task, task_id)
        if t is None:
            return None
        return {c.name: getattr(t, c.name) for c in models.Task.__table__.columns}


def db_counts():
    with SessionLocal() as s:
        recs = len(s.execute(select(models.Recording.id)).all())
        tasks = len(s.execute(select(models.Task.id)).all())
        return recs, tasks


class FakeAsr:
    def __init__(self, text="转写文本", on_call=None):
        self.text = text
        self.on_call = on_call

    def transcribe(self, recording_id):
        if self.on_call:
            self.on_call(recording_id)
        return self.text


def make_failed_task(**kwargs):
    defaults = dict(
        status="failed",
        transcript=TRANSCRIPT,
        failed_stage="summarizing",
        error_code="LLM_TIMEOUT",
        error_message="摘要生成超时，可稍后重试",
    )
    defaults.update(kwargs)
    return make_record(**defaults)


# ---------- 手动重试 ----------


def test_retry_failed_resets_fields_and_keeps_task_id(caplog):
    rec_id, task_id, _ = make_failed_task()
    caplog.set_level(logging.INFO, logger="app.worker")
    resp = client.post(f"/v1/tasks/{task_id}/retry")
    assert resp.status_code == 202
    retried = [r for r in caplog.records if r.getMessage() == "retried"]
    assert len(retried) == 1
    assert retried[0].task_id == task_id
    assert retried[0].attempt == 2
    assert retried[0].from_status == "failed" and retried[0].to_status == "pending"
    body = resp.json()
    assert body == {
        "recording_id": rec_id,
        "task_id": task_id,
        "status": "pending",
        "attempt": 2,
    }
    row = get_task(task_id)
    assert row["status"] == "pending"
    assert row["attempt"] == 2
    assert row["transcript"] is None
    assert row["summary_result"] is None
    assert row["failed_stage"] is None
    assert row["error_code"] is None
    assert row["error_message"] is None
    assert row["finished_at"] is None
    assert row["queued_at"] > BASE_TIME

    # 原 task_id 仍可查询，录音详情同步显示新一轮 pending
    status_resp = client.get(f"/v1/tasks/{task_id}")
    assert status_resp.status_code == 200
    assert status_resp.json()["status"] == "pending"
    assert status_resp.json()["attempt"] == 2
    assert status_resp.json()["error"] is None
    detail = client.get(f"/v1/recordings/{rec_id}").json()
    assert detail["status"] == "pending"
    assert detail["attempt"] == 2
    assert detail["transcript"] is None and detail["result"] is None and detail["error"] is None


def test_retried_task_can_be_processed_again():
    _, task_id, _ = make_failed_task()
    assert client.post(f"/v1/tasks/{task_id}/retry").status_code == 202
    called = []

    def summarize(tx):
        called.append(tx)
        return RESULT

    assert process_next_job(FakeAsr("新一轮转写"), summarize) is True
    assert called == ["新一轮转写"]
    row = get_task(task_id)
    assert row["status"] == "done"
    assert row["attempt"] == 2
    assert row["transcript"] == "新一轮转写"
    assert row["summary_result"] == RESULT
    assert row["error_code"] is None


@pytest.mark.parametrize("status", ["pending", "transcribing", "summarizing", "done"])
def test_retry_non_failed_returns_409(status):
    rec_id, task_id, _ = make_record(status=status)
    resp = client.post(f"/v1/tasks/{task_id}/retry")
    assert resp.status_code == 409
    err = resp.json()["error"]
    assert err["code"] == "TASK_NOT_FAILED"
    assert err["message"] == "仅失败任务可重试"
    assert err["request_id"] == resp.headers["X-Request-ID"]
    row = get_task(task_id)
    assert row["status"] == status and row["attempt"] == 1


def test_retry_missing_task_404_and_invalid_uuid_400():
    missing = client.post(f"/v1/tasks/{uuid.uuid4()}/retry")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TASK_NOT_FOUND"

    invalid = client.post("/v1/tasks/not-a-uuid/retry")
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"


def test_concurrent_retry_only_one_succeeds():
    for _ in range(3):
        rec_before, task_before = db_counts()
        _, task_id, _ = make_failed_task()
        barrier = threading.Barrier(2)
        results = []
        results_lock = threading.Lock()

        def do_retry():
            local_client = TestClient(app)
            barrier.wait(timeout=5)
            resp = local_client.post(f"/v1/tasks/{task_id}/retry")
            with results_lock:
                results.append((resp.status_code, resp.json()))

        threads = [threading.Thread(target=do_retry) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
            assert not t.is_alive()

        statuses = sorted(code for code, _ in results)
        assert statuses == [202, 409], results
        conflict = next(body for code, body in results if code == 409)
        assert conflict["error"]["code"] == "TASK_NOT_FAILED"

        row = get_task(task_id)
        assert row["attempt"] == 2  # 只递增 1
        assert row["status"] == "pending"
        rec_count, task_count = db_counts()
        assert (rec_count, task_count) == (rec_before + 1, task_before + 1)  # 任务行总数不变


# ---------- 删除 ----------


@pytest.mark.parametrize("status", ["pending", "transcribing", "summarizing", "done", "failed"])
def test_delete_any_status_removes_rows_and_file(status, caplog):
    kwargs = {}
    if status in ("summarizing", "done", "failed"):
        kwargs["transcript"] = TRANSCRIPT
    if status == "done":
        kwargs["summary_result"] = RESULT
    if status == "failed":
        kwargs.update(failed_stage="transcribing", error_code="ASR_FAILED", error_message="x")
    rec_id, task_id, storage_key = make_record(status=status, **kwargs)

    caplog.set_level(logging.INFO, logger="app.worker")
    resp = client.delete(f"/v1/recordings/{rec_id}")
    assert resp.status_code == 204
    assert resp.content == b""
    assert resp.headers["X-Request-ID"].startswith("req-")
    deleted = [r for r in caplog.records if r.getMessage() == "deleted"]
    assert len(deleted) == 1 and deleted[0].recording_id == rec_id

    assert not (TEST_UPLOAD_DIR / storage_key).exists()
    assert not (TEST_UPLOAD_DIR / ".trash" / storage_key).exists()
    assert db_counts() == (0, 0)

    assert client.get(f"/v1/recordings/{rec_id}").status_code == 404
    assert client.get(f"/v1/tasks/{task_id}").status_code == 404
    again = client.delete(f"/v1/recordings/{rec_id}")
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "RECORDING_NOT_FOUND"


def test_delete_missing_and_invalid_uuid():
    missing = client.delete(f"/v1/recordings/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RECORDING_NOT_FOUND"
    invalid = client.delete("/v1/recordings/abc")
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"


def test_delete_when_file_missing_still_succeeds(caplog):
    rec_id, task_id, _ = make_record(create_file=False)
    caplog.set_level(logging.INFO, logger="app.worker")
    resp = client.delete(f"/v1/recordings/{rec_id}")
    assert resp.status_code == 204
    assert db_counts() == (0, 0)
    assert get_task(task_id) is None
    events = [r.getMessage() for r in caplog.records if r.name == "app.worker"]
    assert "delete_file_missing" in events


def test_delete_stage_failure_returns_500_and_keeps_data(monkeypatch):
    rec_id, task_id, storage_key = make_record(status="done", transcript=TRANSCRIPT, summary_result=RESULT)

    def boom(upload_dir, key):
        raise OSError("permission denied")

    monkeypatch.setattr("app.services.jobs.stage_file_for_delete", boom)
    resp = client.delete(f"/v1/recordings/{rec_id}")
    monkeypatch.undo()

    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "STORAGE_ERROR"
    assert db_counts() == (1, 1)
    assert get_task(task_id)["status"] == "done"
    assert (TEST_UPLOAD_DIR / storage_key).exists()


def test_delete_cleanup_failure_returns_500_after_db_commit(monkeypatch):
    rec_id, task_id, storage_key = make_record(status="failed", transcript=TRANSCRIPT)

    def boom(path):
        raise OSError("file busy")

    monkeypatch.setattr("app.services.jobs.remove_staged_file", boom)
    resp = client.delete(f"/v1/recordings/{rec_id}")
    monkeypatch.undo()

    assert resp.status_code == 500
    err = resp.json()["error"]
    assert err["code"] == "STORAGE_ERROR"
    assert "数据库记录已删除" in err["message"]

    # 数据库已提交删除；残留暂存文件仍在同卷 .trash 中，可追踪清理
    assert db_counts() == (0, 0)
    assert (TEST_UPLOAD_DIR / ".trash" / storage_key).exists()
    assert not (TEST_UPLOAD_DIR / storage_key).exists()
    assert client.get(f"/v1/recordings/{rec_id}").status_code == 404
    assert client.delete(f"/v1/recordings/{rec_id}").status_code == 404


def test_delete_commit_failure_restores_staged_file(monkeypatch):
    rec_id, task_id, storage_key = make_record(status="done", transcript=TRANSCRIPT, summary_result=RESULT)

    def boom(self):
        raise OperationalError("DELETE ...", {}, Exception("db down"))

    monkeypatch.setattr(Session, "commit", boom)
    resp = client.delete(f"/v1/recordings/{rec_id}")
    monkeypatch.undo()

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    # 确认回滚：两表数据仍在，暂存文件已还原到正式路径
    assert db_counts() == (1, 1)
    assert (TEST_UPLOAD_DIR / storage_key).exists()
    assert not (TEST_UPLOAD_DIR / ".trash" / storage_key).exists()


def test_delete_while_summarizing_discards_blocked_result(caplog):
    rec_id, task_id, storage_key = make_record(status="pending")
    entered, release = threading.Event(), threading.Event()

    def summarize(_tx):
        entered.set()
        assert release.wait(5)
        return RESULT

    t = threading.Thread(
        target=process_next_job,
        args=(FakeAsr(TRANSCRIPT), summarize),
        daemon=True,
    )
    caplog.set_level(logging.INFO, logger="app.worker")
    t.start()
    try:
        assert entered.wait(5)
        assert get_task(task_id)["status"] == "summarizing"

        # 正在摘要时删除：204，文件与两表记录都被清理
        resp = client.delete(f"/v1/recordings/{rec_id}")
        assert resp.status_code == 204
        assert db_counts() == (0, 0)
        assert not (TEST_UPLOAD_DIR / storage_key).exists()

        release.set()
        t.join(5)
        assert not t.is_alive()
    finally:
        release.set()

    # 被阻塞的模型响应返回后，条件 UPDATE 影响 0 行，不会让任务复活
    assert db_counts() == (0, 0)
    assert get_task(task_id) is None
    assert client.get(f"/v1/recordings/{rec_id}").status_code == 404
    assert client.delete(f"/v1/recordings/{rec_id}").status_code == 404
    events = [r.getMessage() for r in caplog.records if r.name == "app.worker"]
    assert "stale_result_discarded" in events
    assert "summarized" not in events
