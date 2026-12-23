from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import Settings, get_settings


class Base(DeclarativeBase):
    pass


def build_database_url(settings: Settings) -> URL:
    # URL.create 负责转义用户名/密码，避免拼接字符串时被特殊字符破坏。
    return URL.create(
        "mysql+pymysql",
        username=settings.db_user,
        password=settings.db_password,
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
    )


def build_engine(settings: Settings | None = None):
    return create_engine(build_database_url(settings or get_settings()), pool_pre_ping=True)


engine = build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# Worker 使用 READ COMMITTED：SKIP LOCKED 的锁定读不会留下间隙锁阻塞其他事务，
# 也保证每条短事务读到其他事务已提交的最新任务状态。
worker_engine = engine.execution_options(isolation_level="READ COMMITTED")
WorkerSessionLocal = sessionmaker(bind=worker_engine, autoflush=False, expire_on_commit=False)
