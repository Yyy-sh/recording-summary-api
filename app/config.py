from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """集中读取环境变量；本地开发可从 .env 读取（.env 不入库）。"""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "recording-summary-api"


@lru_cache
def get_settings() -> Settings:
    return Settings()
