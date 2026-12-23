from fastapi import FastAPI

from app.config import get_settings


def create_app() -> FastAPI:
    app = FastAPI(title=get_settings().app_name, version="0.1.0")

    @app.get("/healthz", tags=["health"])
    def healthz() -> dict[str, str]:
        # 第 01 步只确认 API 进程可用，数据库探测在后续步骤加入。
        return {"status": "ok"}

    return app


app = create_app()
