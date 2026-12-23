from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

import app.models  # noqa: F401  注册模型到 Base.metadata
from app.config import get_settings
from app.db import Base, build_database_url

config = context.config

if config.config_file_name is not None:
    # disable_existing_loggers=False：进程内跑迁移（如测试）时不要禁掉应用日志器。
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_online() -> None:
    connectable = create_engine(build_database_url(get_settings()), poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


run_migrations_online()
