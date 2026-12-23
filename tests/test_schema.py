from sqlalchemy import inspect, text
from sqlalchemy.exc import DatabaseError, IntegrityError

from app import models
from app.db import SessionLocal, engine
from tests.conftest import alembic_config


def test_healthz_reports_database_ok():
    from fastapi.testclient import TestClient
    from app.main import app

    resp = TestClient(app).get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_tables_and_indexes_exist():
    insp = inspect(engine)
    assert {"recordings", "tasks"} <= set(insp.get_table_names())
    rec_idx = {i["name"] for i in insp.get_indexes("recordings")}
    task_idx = {i["name"] for i in insp.get_indexes("tasks")}
    assert "ix_recordings_created_at_id" in rec_idx
    assert "ix_tasks_status_queued_at_id" in task_idx


def test_duplicate_recording_id_rejected(session):
    rec = models.Recording(
        id="dup-1", original_name="a.wav", storage_key="k1.wav", size_bytes=1
    )
    session.add(rec)
    session.commit()
    session.expunge(rec)

    session.add(
        models.Recording(
            id="dup-1", original_name="b.wav", storage_key="k2.wav", size_bytes=1
        )
    )
    try:
        session.commit()
        raise AssertionError("重复主键应被拒绝")
    except IntegrityError:
        session.rollback()


def test_invalid_task_status_rejected(session):
    rec = models.Recording(original_name="a.wav", storage_key="k1.wav", size_bytes=1)
    task = models.Task(status="unknown")
    rec.task = task
    session.add(rec)
    try:
        session.commit()
        raise AssertionError("非法状态应被 CHECK 约束拒绝")
    except DatabaseError:
        # MySQL CHECK 约束违反在 PyMySQL 中表现为 OperationalError(3819)。
        session.rollback()


def test_delete_recording_cascades_task(session):
    rec = models.Recording(original_name="a.wav", storage_key="k1.wav", size_bytes=1)
    rec.task = models.Task()
    session.add(rec)
    session.commit()
    rec_id = rec.id

    # 走数据库层面的 DELETE，验证外键 ON DELETE CASCADE，而不是靠 ORM 级联。
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM recordings WHERE id = :id"), {"id": rec_id})

    with SessionLocal() as s:
        assert s.query(models.Task).filter_by(recording_id=rec_id).count() == 0


def test_migration_downgrade_and_upgrade_roundtrip():
    from alembic import command

    cfg = alembic_config()
    command.downgrade(cfg, "base")
    assert "recordings" not in inspect(engine).get_table_names()
    command.upgrade(cfg, "head")
    names = set(inspect(engine).get_table_names())
    assert {"recordings", "tasks"} <= names
