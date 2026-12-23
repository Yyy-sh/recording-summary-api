from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """集中读取环境变量；本地开发可从 .env 读取（.env 不入库）。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "recording-summary-api"

    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_name: str = "recordings"
    db_user: str = "recording"
    db_password: str = "recording"

    upload_dir: str = "/data/recordings"
    # 50 MiB = 50 * 1024 * 1024，README 中声明口径。
    max_upload_bytes: int = Field(default=50 * 1024 * 1024, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
