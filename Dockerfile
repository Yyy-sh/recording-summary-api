FROM ghcr.io/astral-sh/uv:0.11.6 AS uv

FROM python:3.12-slim

COPY --from=uv /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 先只装依赖，利用镜像层缓存；依赖版本由 uv.lock 锁定。
# 包含开发依赖（pytest），供 Compose 的 tests 服务复用同一镜像运行回归测试。
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

COPY . .

ENV PATH="/app/.venv/bin:$PATH"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
