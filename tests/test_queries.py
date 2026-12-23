import uuid
from datetime import datetime, timedelta

from fastapi.testclient import TestClient

from app import models
from app.db import SessionLocal
from app.main import app

client = TestClient(app)

SAMPLE_RESULT = {
    "summary": "团队计划周五发布录音服务。",
    "key_points": ["发布时间为周五", "发布前需补齐测试和部署文档"],
    "todos": ["小林周四前补齐接口测试", "小周更新部署文档"],
}
SAMPLE_TRANSCRIPT = "例会上决定周五发布录音服务。小林周四前补齐接口测试，小周负责更新部署文档。"
BASE_TIME = datetime(2026, 1, 1, 10, 0, 0)


def make_recording(
    status="pending",
    *,
    transcript=None,
    summary_result=None,
    failed_stage=None,
    error_code=None,
    error_message=None,
    attempt=1,
    created_at=BASE_TIME,
    updated_at=BASE_TIME,
    rec_id=None,
    task_id=None,
):
    rec_id = rec_id or str(uuid.uuid4())
    task_id = task_id or str(uuid.uuid4())
    with SessionLocal() as s:
        s.add(
            models.Recording(
                id=rec_id,
                original_name="meeting.wav",
                storage_key=f"{uuid.uuid4()}.wav",
                size_bytes=32044,
                created_at=created_at,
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
                created_at=created_at,
                updated_at=updated_at,
                queued_at=created_at,
            )
        )
        s.commit()
    return rec_id, task_id


# ---------- GET /v1/tasks/{task_id} ----------


def test_task_status_attempt1_pending_error_null():
    rec_id, task_id = make_recording("pending")
    resp = client.get(f"/v1/tasks/{task_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["recording_id"] == rec_id
    assert body["task_id"] == task_id
    assert body["status"] == "pending"
    assert body["attempt"] == 1
    assert body["error"] is None
    assert body["updated_at"] == "2026-01-01T10:00:00Z"


def test_task_status_failed_returns_200_with_error_detail():
    rec_id, task_id = make_recording(
        "failed",
        failed_stage="summarizing",
        error_code="LLM_TIMEOUT",
        error_message="摘要生成超时，可稍后重试",
        attempt=2,
    )
    resp = client.get(f"/v1/tasks/{task_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["attempt"] == 2
    assert body["error"] == {
        "stage": "summarizing",
        "code": "LLM_TIMEOUT",
        "message": "摘要生成超时，可稍后重试",
    }


def test_task_status_missing_uuid_404_and_invalid_uuid_400():
    missing = client.get(f"/v1/tasks/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "TASK_NOT_FOUND"

    invalid = client.get("/v1/tasks/not-a-uuid")
    assert invalid.status_code == 400
    err = invalid.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert err["request_id"] == invalid.headers["X-Request-ID"]


# ---------- GET /v1/recordings/{id} ----------


def test_detail_pending_has_no_result_or_transcript():
    rec_id, _ = make_recording("pending")
    resp = client.get(f"/v1/recordings/{rec_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pending"
    assert body["transcript"] is None
    assert body["result"] is None
    assert body["error"] is None
    assert body["created_at"] == "2026-01-01T10:00:00Z"
    assert body["original_name"] == "meeting.wav"
    assert body["size_bytes"] == 32044


def test_detail_done_contains_full_structure():
    rec_id, task_id = make_recording(
        "done",
        transcript=SAMPLE_TRANSCRIPT,
        summary_result=SAMPLE_RESULT,
        attempt=2,
    )
    resp = client.get(f"/v1/recordings/{rec_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["task_id"] == task_id
    assert body["status"] == "done"
    assert body["attempt"] == 2
    assert body["transcript"] == SAMPLE_TRANSCRIPT
    assert body["result"] == SAMPLE_RESULT
    assert body["error"] is None


def test_detail_summary_failed_still_exposes_transcript():
    rec_id, task_id = make_recording(
        "failed",
        transcript=SAMPLE_TRANSCRIPT,
        failed_stage="summarizing",
        error_code="LLM_RATE_LIMITED",
        error_message="摘要服务限流，可稍后重试",
    )
    resp = client.get(f"/v1/recordings/{rec_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "failed"
    assert body["transcript"] == SAMPLE_TRANSCRIPT
    assert body["result"] is None
    assert body["error"]["stage"] == "summarizing"
    assert body["error"]["code"] == "LLM_RATE_LIMITED"

    # 任务接口也返回同一失败详情
    task_resp = client.get(f"/v1/tasks/{task_id}")
    assert task_resp.json()["error"]["code"] == "LLM_RATE_LIMITED"


def test_detail_five_states_are_all_exposed():
    states = ["pending", "transcribing", "summarizing", "done", "failed"]
    for state in states:
        kwargs = {}
        if state in ("summarizing", "done", "failed"):
            kwargs["transcript"] = SAMPLE_TRANSCRIPT
        if state == "done":
            kwargs["summary_result"] = SAMPLE_RESULT
        if state == "failed":
            kwargs.update(
                failed_stage="transcribing",
                error_code="ASR_FAILED",
                error_message="转写失败，可稍后重试",
            )
        rec_id, _ = make_recording(state, **kwargs)
        body = client.get(f"/v1/recordings/{rec_id}").json()
        assert body["status"] == state


def test_detail_missing_and_invalid_uuid():
    missing = client.get(f"/v1/recordings/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "RECORDING_NOT_FOUND"

    invalid = client.get("/v1/recordings/12345")
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"


# ---------- GET /v1/recordings ----------


def test_list_returns_metadata_without_long_text():
    rec_id, task_id = make_recording(
        "done", transcript=SAMPLE_TRANSCRIPT, summary_result=SAMPLE_RESULT
    )
    resp = client.get("/v1/recordings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["page"] == 1 and body["page_size"] == 20 and body["total"] == 1
    item = body["items"][0]
    assert set(item) == {
        "recording_id",
        "original_name",
        "size_bytes",
        "created_at",
        "task_id",
        "status",
    }
    assert item["recording_id"] == rec_id
    assert item["task_id"] == task_id
    assert item["status"] == "done"
    assert "transcript" not in item and "result" not in item


def test_list_order_is_stable_for_equal_created_at():
    # 三条同一时间创建的记录，按 id DESC 稳定排序；两条连续请求顺序一致。
    ids = [
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
        "00000000-0000-4000-8000-000000000003",
    ]
    for rid in ids:
        make_recording("pending", created_at=BASE_TIME, rec_id=rid)

    first = [i["recording_id"] for i in client.get("/v1/recordings").json()["items"]]
    second = [i["recording_id"] for i in client.get("/v1/recordings").json()["items"]]
    assert first == second == sorted(ids, reverse=True)


def test_list_sorted_by_created_at_desc():
    old_rec, _ = make_recording("pending", created_at=BASE_TIME - timedelta(hours=1))
    new_rec, _ = make_recording("done", created_at=BASE_TIME + timedelta(hours=1))
    items = client.get("/v1/recordings").json()["items"]
    assert [i["recording_id"] for i in items] == [new_rec, old_rec]


def test_list_pagination_boundaries_and_empty_page():
    recs = [
        make_recording("pending", created_at=BASE_TIME + timedelta(minutes=i))[0]
        for i in range(3)
    ]

    p1 = client.get("/v1/recordings?page=1&page_size=2").json()
    assert p1["total"] == 3 and len(p1["items"]) == 2
    p2 = client.get("/v1/recordings?page=2&page_size=2").json()
    assert p2["total"] == 3 and len(p2["items"]) == 1
    assert set(i["recording_id"] for i in p1["items"] + p2["items"]) == set(recs)

    # 越界页：空数组，但 total 不变
    empty = client.get("/v1/recordings?page=99&page_size=20").json()
    assert empty["items"] == [] and empty["total"] == 3 and empty["page"] == 99

    # 边界合法值
    assert client.get("/v1/recordings?page=1&page_size=1").status_code == 200
    assert client.get("/v1/recordings?page=1&page_size=100").status_code == 200

    # 非法分页参数统一 400
    for bad in ("page=0", "page=-1", "page_size=0", "page_size=101", "page=abc"):
        resp = client.get(f"/v1/recordings?{bad}")
        assert resp.status_code == 400, bad
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"
