from functools import lru_cache

from pydantic import Field, SecretStr, model_validator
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

    asr_min_seconds: float = Field(default=5.0, ge=0)
    asr_max_seconds: float = Field(default=15.0, ge=0)
    asr_failure_rate: float = Field(default=0.20, ge=0, le=1)
    poll_seconds: float = Field(default=0.5, gt=0)
    # 单 Worker 固定并发消费线程数，上限 3。
    worker_concurrency: int = Field(default=3, ge=1, le=3)

    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_model: str = "deepseek-flash"
    llm_connect_timeout: float = Field(default=5.0, gt=0)
    llm_read_timeout: float = Field(default=120.0, gt=0)
    llm_write_timeout: float = Field(default=10.0, gt=0)
    llm_pool_timeout: float = Field(default=5.0, gt=0)

    @model_validator(mode="after")
    def _check_asr_range(self) -> "Settings":
        if self.asr_min_seconds > self.asr_max_seconds:
            raise ValueError("ASR_MIN_SECONDS 不能大于 ASR_MAX_SECONDS")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
