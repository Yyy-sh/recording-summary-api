import json
import logging
import sys
from datetime import datetime, timezone

# 只输出白名单诊断字段，避免把转写、提示词、密钥、连接串写进日志。
_LOG_FIELDS = (
    "request_id",
    "recording_id",
    "task_id",
    "attempt",
    "from_status",
    "to_status",
    "duration_ms",
    "error_code",
    "stage",
    "model",
    "http_status",
    "recovered",
    "key_configured",
    "concurrency",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        for key in _LOG_FIELDS:
            value = getattr(record, key, None)
            if value is not None:
                data[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            data["exc_type"] = record.exc_info[0].__name__
        return json.dumps(data, ensure_ascii=False, default=str)


def configure_logging(level: int = logging.INFO) -> None:
    """Worker 进程入口调用：标准输出单行 JSON 日志。"""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
