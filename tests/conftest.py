import os
import shutil
import tempfile
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]

# 测试只允许连接独立测试库：所有 DB_* 在导入 app 前被指向测试环境。
TEST_DB_NAME = os.getenv("TEST_DB_NAME", "recordings_test")
if not TEST_DB_NAME.endswith("_test"):
    raise RuntimeError(f"拒绝在非测试库上运行测试: {TEST_DB_NAME}")

os.environ["DB_HOST"] = os.getenv("TEST_DB_HOST", "127.0.0.1")
os.environ["DB_PORT"] = os.getenv("TEST_DB_PORT", "3307")
os.environ["DB_NAME"] = TEST_DB_NAME
os.environ["DB_USER"] = os.getenv("TEST_DB_USER", "recording_test")
os.environ["DB_PASSWORD"] = os.getenv("TEST_DB_PASSWORD", "recording_test")

# 测试上传目录独立临时目录，不触碰真实录音卷。
TEST_UPLOAD_DIR = Path(tempfile.mkdtemp(prefix="recording-test-uploads-"))
os.environ["UPLOAD_DIR"] = str(TEST_UPLOAD_DIR)


def alembic_config() -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return cfg


@pytest.fixture(scope="session", autouse=True)
def _migrated_db():
    command.upgrade(alembic_config(), "head")


@pytest.fixture()
def session():
    from app.db import SessionLocal

    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _clean_tables(_migrated_db):
    yield
    from sqlalchemy import text
    from app.db import engine

    with engine.begin() as conn:
        conn.execute(text("DELETE FROM tasks"))
        conn.execute(text("DELETE FROM recordings"))
    if TEST_UPLOAD_DIR.exists():
        for child in TEST_UPLOAD_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
