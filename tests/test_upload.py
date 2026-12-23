import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import models
from app.db import SessionLocal
from app.main import app
from tests.conftest import TEST_UPLOAD_DIR

client = TestClient(app)

WAV_BYTES = b"RIFF\x24\x00\x00\x00WAVEfmt "


def upload(name="meeting.wav", data=WAV_BYTES, content_type="audio/wav"):
    return client.post("/v1/recordings", files={"file": (name, data, content_type)})


def stored_files():
    return list(TEST_UPLOAD_DIR.iterdir()) if TEST_UPLOAD_DIR.exists() else []


def test_upload_creates_recording_task_and_file():
    resp = upload()
    assert resp.status_code == 202
    body = resp.json()
    assert set(body) == {"recording_id", "task_id", "status"}
    assert body["status"] == "pending"
    uuid.UUID(body["recording_id"])
    uuid.UUID(body["task_id"])
    assert resp.headers["X-Request-ID"].startswith("req-")

    with SessionLocal() as s:
        rec = s.get(models.Recording, body["recording_id"])
        task = s.get(models.Task, body["task_id"])
        assert rec is not None and rec.original_name == "meeting.wav"
        assert rec.size_bytes == len(WAV_BYTES)
        assert task is not None and task.recording_id == rec.id
        assert task.status == "pending" and task.attempt == 1
        stored = TEST_UPLOAD_DIR / rec.storage_key
        assert stored.read_bytes() == WAV_BYTES
        assert rec.storage_key.endswith(".wav")  # 存储名是服务端 UUID + 后缀，不使用用户文件名

    assert len(stored_files()) == 1


@pytest.mark.parametrize("name", ["a.wav", "a.mp3", "a.m4a", "a.aac", "A.WAV", "a.Mp3"])
def test_allowed_extensions_case_insensitive(name):
    resp = upload(name=name)
    assert resp.status_code == 202
    body = resp.json()
    with SessionLocal() as s:
        rec = s.get(models.Recording, body["recording_id"])
        assert rec.storage_key.endswith("." + name.rsplit(".", 1)[1].lower())


@pytest.mark.parametrize("name", ["a.exe", "a.wav.exe", "noext", "a.txt"])
def test_bad_extension_rejected_without_residue(name):
    resp = upload(name=name)
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "INVALID_FILE_TYPE"
    assert err["request_id"] == resp.headers["X-Request-ID"]
    with SessionLocal() as s:
        assert s.query(models.Recording).count() == 0
        assert s.query(models.Task).count() == 0
    assert stored_files() == []


def test_missing_file_field_returns_400():
    resp = client.post("/v1/recordings")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "VALIDATION_ERROR"


def test_empty_file_returns_400_without_residue():
    resp = upload(data=b"")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "EMPTY_FILE"
    with SessionLocal() as s:
        assert s.query(models.Recording).count() == 0
    assert stored_files() == []


@pytest.mark.parametrize("raw", ["../../evil.wav", r"C:\temp\evil.wav", "dir/../evil.wav"])
def test_path_fragments_stripped(raw):
    resp = upload(name=raw)
    assert resp.status_code == 202
    with SessionLocal() as s:
        rec = s.get(models.Recording, resp.json()["recording_id"])
        assert rec.original_name == "evil.wav"
        assert "/" not in rec.storage_key and "\\" not in rec.storage_key
        assert TEST_UPLOAD_DIR.resolve() in (TEST_UPLOAD_DIR / rec.storage_key).resolve().parents


def test_size_limit_boundary_exact_accepted_and_plus_one_rejected():
    from app.config import get_settings

    limit = get_settings().max_upload_bytes
    assert limit == 52_428_800

    ok = upload(name="big.wav", data=b"\x00" * limit)
    assert ok.status_code == 202
    rec_id = ok.json()["recording_id"]

    too_big = upload(name="toobig.wav", data=b"\x00" * (limit + 1))
    assert too_big.status_code == 413
    assert too_big.json()["error"]["code"] == "FILE_TOO_LARGE"

    with SessionLocal() as s:
        assert s.query(models.Recording).count() == 1
        assert s.get(models.Recording, rec_id) is not None
    # 只留下被接受的那一个文件，超限请求的临时文件已清理。
    assert len(stored_files()) == 1


def test_db_failure_rolls_back_and_cleans_file(monkeypatch):
    def boom(self):
        raise OperationalError("INSERT ...", {}, Exception("db down"))

    monkeypatch.setattr(Session, "commit", boom)
    resp = upload()
    monkeypatch.undo()

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    with SessionLocal() as s:
        assert s.query(models.Recording).count() == 0
        assert s.query(models.Task).count() == 0
    assert stored_files() == []


def test_storage_failure_returns_500_and_cleans_temp(monkeypatch):
    import os

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr("app.services.storage.os.replace", boom)
    resp = upload()
    monkeypatch.undo()

    assert resp.status_code == 500
    assert resp.json()["error"]["code"] == "STORAGE_ERROR"
    with SessionLocal() as s:
        assert s.query(models.Recording).count() == 0
    assert stored_files() == []


def test_http_errors_use_unified_body_and_keep_headers():
    not_found = client.get("/no-such-route")
    assert not_found.status_code == 404
    body = not_found.json()["error"]
    assert body["code"] == "NOT_FOUND"
    assert body["request_id"] == not_found.headers["X-Request-ID"]

    method_not_allowed = client.delete("/v1/recordings")
    assert method_not_allowed.status_code == 405
    assert method_not_allowed.json()["error"]["code"] == "METHOD_NOT_ALLOWED"
    assert "POST" in method_not_allowed.headers["allow"]
