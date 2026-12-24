import json
import logging
import uuid
from datetime import datetime

import httpx
import pytest
from sqlalchemy import select

from app import models
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.errors import StageError
from app.logging_setup import JsonFormatter
from app.schemas import SummaryResult
from app.services.jobs import process_next_job
from app.services.summary import DEEPSEEK_CHAT_URL, DeepSeekSummarizer

VALID_CONTENT = json.dumps(
    {
        "summary": "团队计划周五发布录音服务。",
        "key_points": ["发布时间为周五", "发布前需补齐测试和部署文档"],
        "todos": ["小林周四前补齐接口测试", "小周更新部署文档"],
    },
    ensure_ascii=False,
)
TRANSCRIPT = "例会上决定周五发布录音服务。小林周四前补齐接口测试，小周负责更新部署文档。"
SECRET_KEY = "sk-test-secret-should-never-appear"


def ok_body(content=VALID_CONTENT, finish_reason="stop"):
    return {
        "choices": [
            {
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content},
            }
        ]
    }


def make_summarizer(handler, api_key=SECRET_KEY, model="deepseek-flash"):
    return DeepSeekSummarizer(
        api_key=api_key,
        model=model,
        transport=httpx.MockTransport(handler),
    )


def capture_transport(response: httpx.Response):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["request"] = request
        seen["body"] = json.loads(request.content.decode("utf-8"))
        return response

    return handler, seen


# ---------- 请求构造 ----------


def test_request_payload_headers_and_url():
    handler, seen = capture_transport(httpx.Response(200, json=ok_body()))
    result = make_summarizer(handler)(TRANSCRIPT)

    req = seen["request"]
    assert req.method == "POST"
    assert str(req.url) == DEEPSEEK_CHAT_URL == "https://api.deepseek.com/chat/completions"
    assert req.headers["authorization"] == f"Bearer {SECRET_KEY}"
    assert req.headers["content-type"] == "application/json"

    body = seen["body"]
    assert body["model"] == "deepseek-flash"
    assert body["thinking"] == {"type": "disabled"}
    assert body["stream"] is False
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_tokens"] == 1024
    assert body["messages"][0]["role"] == "system"
    assert "json" in body["messages"][0]["content"]
    assert "summary" in body["messages"][0]["content"]
    assert body["messages"][1] == {"role": "user", "content": TRANSCRIPT}
    assert len(body["messages"]) == 2

    assert result == json.loads(VALID_CONTENT)


def test_model_can_be_overridden():
    handler, seen = capture_transport(httpx.Response(200, json=ok_body()))
    make_summarizer(handler, model="deepseek-v4-pro")(TRANSCRIPT)
    assert seen["body"]["model"] == "deepseek-v4-pro"


def test_no_key_skips_network_and_raises_not_configured():
    called = []

    def handler(request):
        called.append(request)
        return httpx.Response(200, json=ok_body())

    summarizer = DeepSeekSummarizer(api_key="   ", transport=httpx.MockTransport(handler))
    with pytest.raises(StageError) as ei:
        summarizer.summarize(TRANSCRIPT)
    assert ei.value.code == "LLM_NOT_CONFIGURED"
    assert called == []


# ---------- HTTP 状态与网络错误 ----------


@pytest.mark.parametrize(
    "status,code",
    [
        (401, "LLM_AUTH_FAILED"),
        (402, "LLM_INSUFFICIENT_BALANCE"),
        (429, "LLM_RATE_LIMITED"),
        (400, "LLM_BAD_REQUEST"),
        (422, "LLM_BAD_REQUEST"),
        (408, "LLM_TIMEOUT"),
        (504, "LLM_TIMEOUT"),
        (500, "LLM_UNAVAILABLE"),
        (503, "LLM_UNAVAILABLE"),
        (418, "LLM_UNAVAILABLE"),
    ],
)
def test_http_error_status_mapping(status, code):
    summarizer = make_summarizer(lambda req: httpx.Response(status, json={"error": "x"}))
    with pytest.raises(StageError) as ei:
        summarizer.summarize(TRANSCRIPT)
    assert ei.value.code == code
    assert ei.value.message  # 面向前端可读


@pytest.mark.parametrize(
    "exc_factory,code",
    [
        (lambda req: httpx.ConnectTimeout("connect timeout", request=req), "LLM_TIMEOUT"),
        (lambda req: httpx.ReadTimeout("read timeout", request=req), "LLM_TIMEOUT"),
        (lambda req: httpx.RemoteProtocolError("disconnected", request=req), "LLM_UNAVAILABLE"),
        (lambda req: httpx.ConnectError("refused", request=req), "LLM_UNAVAILABLE"),
    ],
)
def test_network_errors_mapping(exc_factory, code):
    def handler(request):
        raise exc_factory(request)

    with pytest.raises(StageError) as ei:
        make_summarizer(handler).summarize(TRANSCRIPT)
    assert ei.value.code == code


# ---------- 响应内容校验 ----------


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"choices": [{"finish_reason": "stop"}]}),
        httpx.Response(200, json=ok_body(content="   \n\t ")),
        httpx.Response(200, json=ok_body(content=None)),
        httpx.Response(200, json=ok_body(finish_reason="content_filter")),
        httpx.Response(200, content=b"<html>not json</html>"),
        httpx.Response(200, json=ok_body(content="{bad json")),
        httpx.Response(200, json=ok_body(content=json.dumps({"summary": "只有摘要"}))),
        httpx.Response(
            200,
            json=ok_body(content=json.dumps({"summary": "s", "key_points": "不是数组", "todos": []})),
        ),
        httpx.Response(
            200,
            json=ok_body(
                content=json.dumps(
                    {"summary": "s", "key_points": [], "todos": [], "extra": "不该出现"}
                )
            ),
        ),
        httpx.Response(
            200,
            json=ok_body(content=json.dumps({"summary": "s", "key_points": [" "], "todos": []})),
        ),
        httpx.Response(
            200,
            json=ok_body(content=json.dumps({"summary": "   ", "key_points": [], "todos": []})),
        ),
        httpx.Response(
            200,
            json=ok_body(content=json.dumps({"summary": "s", "key_points": [], "todos": [123]})),
        ),
    ],
)
def test_invalid_outputs_map_to_invalid_output(response):
    summarizer = make_summarizer(lambda req: response)
    with pytest.raises(StageError) as ei:
        summarizer.summarize(TRANSCRIPT)
    assert ei.value.code == "LLM_INVALID_OUTPUT"


def test_finish_reason_length_maps_to_truncated():
    summarizer = make_summarizer(
        lambda req: httpx.Response(200, json=ok_body(finish_reason="length"))
    )
    with pytest.raises(StageError) as ei:
        summarizer.summarize(TRANSCRIPT)
    assert ei.value.code == "LLM_TRUNCATED"


def test_result_is_stripped_and_empty_arrays_allowed():
    content = json.dumps(
        {"summary": "  只有信息同步。 ", "key_points": [" 事实一 "], "todos": []},
        ensure_ascii=False,
    )
    result = make_summarizer(lambda req: httpx.Response(200, json=ok_body(content)))(TRANSCRIPT)
    assert result == {"summary": "只有信息同步。", "key_points": ["事实一"], "todos": []}


def test_summary_result_schema_strictness():
    with pytest.raises(Exception):
        SummaryResult.model_validate({"summary": "s", "key_points": [], "todos": [], "x": 1})
    with pytest.raises(Exception):
        SummaryResult.model_validate({"summary": "", "key_points": [], "todos": []})
    assert SummaryResult.model_validate(
        {"summary": "s", "key_points": [], "todos": []}
    ).todos == []


# ---------- 与 Worker 阶段连接 ----------


class FakeAsr:
    def transcribe(self, recording_id):
        return TRANSCRIPT


def enqueue():
    rec_id, task_id = str(uuid.uuid4()), str(uuid.uuid4())
    now = datetime(2026, 1, 1, 10, 0, 0)
    with SessionLocal() as s:
        s.add(
            models.Recording(
                id=rec_id,
                original_name="meeting.wav",
                storage_key=f"{uuid.uuid4()}.wav",
                size_bytes=10,
                created_at=now,
            )
        )
        s.add(
            models.Task(
                id=task_id,
                recording_id=rec_id,
                status="pending",
                attempt=1,
                created_at=now,
                updated_at=now,
                queued_at=now,
            )
        )
        s.commit()
    return rec_id, task_id


def get_task(task_id):
    with SessionLocal() as s:
        t = s.get(models.Task, task_id)
        return {c.name: getattr(t, c.name) for c in models.Task.__table__.columns}


def test_worker_success_end_to_end_offline():
    _, task_id = enqueue()
    summarizer = make_summarizer(lambda req: httpx.Response(200, json=ok_body()))
    assert process_next_job(FakeAsr(), summarizer) is True
    row = get_task(task_id)
    assert row["status"] == "done"
    assert row["transcript"] == TRANSCRIPT
    assert row["summary_result"] == json.loads(VALID_CONTENT)
    assert row["finished_at"] is not None
    assert row["error_code"] is None


@pytest.mark.parametrize(
    "handler,expected_code",
    [
        (lambda req: httpx.Response(401, json={}), "LLM_AUTH_FAILED"),
        (lambda req: httpx.Response(402, json={}), "LLM_INSUFFICIENT_BALANCE"),
        (lambda req: httpx.Response(429, json={}), "LLM_RATE_LIMITED"),
        (
            lambda req: (_ for _ in ()).throw(
                httpx.ReadTimeout("timeout", request=req)
            ),
            "LLM_TIMEOUT",
        ),
        (lambda req: httpx.Response(200, json=ok_body(content="  ")), "LLM_INVALID_OUTPUT"),
        (lambda req: httpx.Response(200, json=ok_body(finish_reason="length")), "LLM_TRUNCATED"),
        (lambda req: httpx.Response(200, json=ok_body(content='{"summary":"x"}')), "LLM_INVALID_OUTPUT"),
    ],
)
def test_worker_failure_keeps_transcript_and_sets_error(handler, expected_code):
    _, task_id = enqueue()
    summarizer = make_summarizer(handler)
    assert process_next_job(FakeAsr(), summarizer) is True
    row = get_task(task_id)
    assert row["status"] == "failed"
    assert row["failed_stage"] == "summarizing"
    assert row["error_code"] == expected_code
    assert row["error_message"]
    assert row["transcript"] == TRANSCRIPT  # 摘要失败保留转写
    assert row["summary_result"] is None


def test_worker_without_key_fails_with_not_configured_and_keeps_transcript():
    _, task_id = enqueue()
    called = []
    summarizer = DeepSeekSummarizer(
        api_key="",
        transport=httpx.MockTransport(lambda req: called.append(req) or httpx.Response(200)),
    )
    assert process_next_job(FakeAsr(), summarizer) is True
    assert called == []
    row = get_task(task_id)
    assert row["status"] == "failed"
    assert row["error_code"] == "LLM_NOT_CONFIGURED"
    assert row["transcript"] == TRANSCRIPT


def test_logs_never_contain_key_or_transcript_or_model_content(caplog):
    caplog.set_level(logging.INFO)
    summarizer = make_summarizer(lambda req: httpx.Response(200, json=ok_body()))
    summarizer.summarize(TRANSCRIPT)
    with pytest.raises(StageError):
        make_summarizer(lambda req: httpx.Response(401, json={"error": "bad key"})).summarize(
            TRANSCRIPT
        )

    formatter = JsonFormatter()
    text = "\n".join(formatter.format(r) for r in caplog.records)
    assert "llm_response" in text
    assert SECRET_KEY not in text
    assert "Bearer" not in text
    assert TRANSCRIPT not in text
    assert "团队计划周五发布" not in text
    assert "bad key" not in text  # 响应体不进入日志


def test_settings_defaults_and_secret_hidden():
    s = get_settings()
    assert s.deepseek_model == "deepseek-flash"
    assert (s.llm_connect_timeout, s.llm_read_timeout) == (5.0, 120.0)
    with_key = Settings(deepseek_api_key=SECRET_KEY)
    assert with_key.deepseek_api_key.get_secret_value() == SECRET_KEY
    assert SECRET_KEY not in str(with_key)
    assert SECRET_KEY not in repr(with_key)
