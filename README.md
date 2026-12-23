# recording-summary-api

录音转写与智能摘要 API：上传录音后异步完成 Mock 转写与 DeepSeek 摘要。

> 当前进度：第 02 步。已完成最小 FastAPI 应用、`/healthz`（含数据库探测）、MySQL 两表模型、Alembic 初始迁移与 Docker Compose 骨架（db / migrate / api）。上传等业务接口尚未实现。

## 环境要求

- Docker Desktop（Linux 容器引擎）+ Docker Compose v2
- 本地开发路径：Python 3.12、uv

## 一键启动（Compose）

```powershell
Copy-Item .env.example .env   # 已有 .env 则跳过；数据库默认值仅用于本地演示
docker compose up -d --build db migrate api
docker compose ps -a
curl.exe http://127.0.0.1:8000/healthz
```

- `migrate` 是一次性容器，成功退出码为 0；`api` 等它成功后启动。
- 健康检查：`curl.exe http://127.0.0.1:8000/healthz` → `{"status":"ok"}`；数据库不可达时返回 503。
- Swagger：`http://127.0.0.1:8000/docs`
- 如构建时报 `failed to dial gRPC ... x-docker-expose-session-sharedkey`，在命令前加 `COMPOSE_BAKE=false` 即可（本机已复现，见验收记录）。

## 测试（独立测试库）

```powershell
docker compose --profile test up -d db-test
uv run pytest -q
```

- 测试默认连接 `127.0.0.1:3307` 上的 `recordings_test`，可用 `TEST_DB_*` 环境变量覆盖；库名不以 `_test` 结尾会直接拒绝运行。
- 测试会执行迁移升/降/升、唯一约束、CHECK 约束、级联删除与健康检查。

## 本地开发（原生路径，备用）

```powershell
uv sync --frozen
# 需要本机 MySQL，并通过 DB_HOST / DB_PORT / DB_NAME / DB_USER / DB_PASSWORD 指向自己的库
uv run alembic upgrade head
uv run uvicorn app.main:app --port 8000
```
