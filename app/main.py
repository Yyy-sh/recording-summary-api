import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.recordings import router as recordings_router
from app.api.tasks import router as tasks_router
from app.config import get_settings
from app.db import engine
from app.errors import ApiError
from app.logging_setup import configure_logging

# 让 Alembic autogenerate 与导入 app.models 时能发现全部模型。
from app import models  # noqa: F401

logger = logging.getLogger("app")
REQUEST_ID_HEADER = "X-Request-ID"


def _error_response(
    request: Request,
    status_code: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    rid = getattr(request.state, "request_id", None) or f"req-{uuid.uuid4().hex[:12]}"
    all_headers = {"X-Request-ID": rid}
    if headers:
        all_headers.update(headers)
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "request_id": rid}},
        headers=all_headers,
    )


def create_app() -> FastAPI:
    # API 进程同样输出单行 JSON 日志（retried/deleted 等事件）。
    configure_logging()
    app = FastAPI(title=get_settings().app_name, version="0.1.0")

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        rid = f"req-{uuid.uuid4().hex[:12]}"
        request.state.request_id = rid
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = rid
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError):
        return _error_response(request, exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        # 把 FastAPI 默认 422 统一映射为 400。
        return _error_response(request, 400, "VALIDATION_ERROR", "请求参数不合法")

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        code_map = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
        code = code_map.get(exc.status_code, "HTTP_ERROR")
        detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
        return _error_response(request, exc.status_code, code, detail, headers=exc.headers)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception("unhandled_error")
        return _error_response(request, 500, "INTERNAL_ERROR", "服务器内部错误")

    @app.get("/healthz", tags=["health"])
    def healthz():
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except SQLAlchemyError:
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return {"status": "ok"}

    app.include_router(recordings_router)
    app.include_router(tasks_router)

    return app


app = create_app()
