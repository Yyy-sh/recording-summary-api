# recording-summary-api

录音转写与智能摘要 API：上传录音后异步完成 Mock 转写与 DeepSeek 摘要。

> 当前进度：第 04 步。已完成最小 FastAPI 应用、`/healthz`（含数据库探测）、MySQL 两表与 Alembic 迁移、Docker Compose 骨架（db / migrate / api）、`POST /v1/recordings` 上传入队，以及任务状态、录音列表、录音详情三个查询接口。转写与摘要处理接口尚未实现。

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

## 上传录音

```powershell
uv run python examples/make_sample.py          # 生成 examples/sample.wav（1 秒静音）
curl.exe -i -F "file=@examples/sample.wav" http://127.0.0.1:8000/v1/recordings
```

- 成功返回 `202`：`{"recording_id","task_id","status":"pending"}`，录音文件写入 `api` 的 `uploads` 持久卷（容器内 `/data/recordings`），同一事务插入 recording 与 pending task。
- 只校验最后一个后缀（忽略大小写）：`.wav .mp3 .m4a .aac`；不检查 MIME、采样率或能否解码。
- 大小上限 `50 × 1024 × 1024 = 52,428,800` 字节，超过 1 字节即返回 413 并清理；按实际读取字节计数，不信任 multipart 的 Content-Length。FastAPI 解析 multipart 时可能先使用临时磁盘，分块上限只针对文件内容。
- 错误统一为 `{"error":{"code","message","request_id"}}`，响应头带 `X-Request-ID`。
- 当前无 Worker，任务会保持 `pending`。

## 查询接口

```powershell
curl.exe http://127.0.0.1:8000/v1/recordings?page=1&page_size=20   # 列表：items/page/page_size/total，不含长文本
curl.exe http://127.0.0.1:8000/v1/recordings/<recording_id>        # 详情：含 attempt/transcript/result/error
curl.exe http://127.0.0.1:8000/v1/tasks/<task_id>                  # 任务状态：含 status/attempt/error/updated_at
```

- 列表按 `created_at DESC, id DESC` 稳定排序；`page >= 1`、`1 <= page_size <= 100`，越界页返回空数组且 `total` 不变。
- 详情：完成前 `result=null`；`done` 时 `result={summary,key_points,todos}`；摘要失败时保留 `transcript` 并给出 `error={stage,code,message}`。
- UUID 格式错误返回 400，格式正确但不存在返回 404；`failed` 任务查询本身仍返回 200。

## 测试（独立测试库）

```powershell
docker compose --profile test up -d db-test
uv run pytest -q
```

- 测试默认连接 `127.0.0.1:3307` 上的 `recordings_test`，可用 `TEST_DB_*` 环境变量覆盖；库名不以 `_test` 结尾会直接拒绝运行。
- 测试覆盖迁移升/降/升、唯一与 CHECK 约束、级联删除、健康检查、上传成功、后缀/空文件/缺字段/路径片段、50 MiB 边界、写盘与数据库失败清理、统一错误格式、任务状态/列表/详情三种查询的五种状态与分页边界。

## 本地开发（原生路径，备用）

```powershell
uv sync --frozen
# 需要本机 MySQL，并通过 DB_*、UPLOAD_DIR 指向自己的库与目录
uv run alembic upgrade head
uv run uvicorn app.main:app --port 8000
```
