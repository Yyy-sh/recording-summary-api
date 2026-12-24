# recording-summary-api

录音转写与智能摘要 API：上传录音后异步完成 Mock 转写与 DeepSeek 摘要。

> 当前进度：第 09 步。六个业务接口、3 线程 Worker、中断恢复、Mock ASR 与 DeepSeek 结构化摘要全部完成；已提供一条命令的容器回归测试（`docker compose --profile test run --rm --build tests`）与 Postman Collection v2.1 调试集合。第 10 步完成 README 与干净环境验收。

## 环境要求

- Docker Desktop（Linux 容器引擎）+ Docker Compose v2
- 本地开发路径：Python 3.12、uv

## 一键启动（Compose）

```powershell
Copy-Item .env.example .env   # 已有 .env 则跳过；在 .env 中自行填写 DEEPSEEK_API_KEY
docker compose up -d --build
docker compose ps -a
curl.exe http://127.0.0.1:8000/healthz
```

- `migrate` 是一次性容器，成功退出码为 0；`api` 与 `worker` 等它成功后启动。
- 真实摘要需要联网；`DEEPSEEK_API_KEY` 仅注入 `worker` 容器，`.env` 已被 git 与 Docker 忽略，禁止提交。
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
- Compose 启动后 Worker 会自动领取 `pending` 任务并完成转写与摘要。

## 摘要（DeepSeek 官方云端 API）

- Worker 通过 HTTPX 调用 `POST https://api.deepseek.com/chat/completions`，Bearer 使用 `DEEPSEEK_API_KEY`；仅外发提示词、生成参数与转写文本，不发送原始录音、文件名或用户标识。
- 模型：默认 `DEEPSEEK_MODEL=deepseek-flash`，可显式改为 `deepseek-v4-pro`（官方 `/models` 可用 ID 为 `deepseek-flash`、`deepseek-v4-pro`；不会自动切换模型）。
- 请求：`thinking: {"type": "disabled"}`、`stream: false`、`response_format: {"type": "json_object"}`、`max_tokens: 1024`；系统提示词要求仅返回 json 对象，含 `summary / key_points / todos` 示例。
- 响应校验：先检查 HTTP 状态 → `choices` 非空 → `finish_reason == "stop"` → `content` 为非空白字符串 → `SummaryResult` 严格校验（三字段必填、禁止多余字段、去空白后非空、`key_points/todos` 允许空数组）；校验通过才写入 `done`。
- 失败保留 `transcript`，任务写 `failed/failed_stage=summarizing/error_code/error_message`；未配置 Key 时不发请求直接失败 `LLM_NOT_CONFIGURED`。错误码：`LLM_AUTH_FAILED`(401)、`LLM_INSUFFICIENT_BALANCE`(402)、`LLM_RATE_LIMITED`(429)、`LLM_BAD_REQUEST`(400/422)、`LLM_TIMEOUT`(超时/408/504)、`LLM_UNAVAILABLE`(断连/5xx/其他非 2xx)、`LLM_TRUNCATED`(`finish_reason=length`)、`LLM_INVALID_OUTPUT`(结构异常/空白/坏 JSON/字段错误)。
- 超时：连接 5 秒、读取 120 秒，写入 10 秒、连接池等待 5 秒；关闭隐式重试。
- 日志只记录模型 ID、HTTP 状态、耗时、错误码等诊断字段，不记录 Authorization、原始请求/响应体、转写文本或摘要内容。
- 真实调用计费：离线测试全部使用 `httpx.MockTransport`，不会发起真实请求，也不需要 Key；真实 API 验收需显式配置 Key 后手动执行。

## 任务处理逻辑

- 领取：每个消费循环用短事务执行 `SELECT ... WHERE status='pending' ORDER BY queued_at, id LIMIT 1 FOR UPDATE SKIP LOCKED`，同一事务改为 `transcribing` 后提交，再执行耗时工作；Worker 连接使用 `READ COMMITTED`。
- 状态推进全部是条件更新：`WHERE id=? AND attempt=? AND status=预期状态`；影响 0 行说明任务已被删除或重置，立即丢弃结果、不进入下一阶段。
- 转写成功后 `transcript` 与 `summarizing` 一次 UPDATE 提交；摘要成功后 `summary_result` 与 `done` 原子提交；任一阶段失败写 `failed/failed_stage/error_code/error_message/finished_at`，摘要失败保留 `transcript`；未预料异常记为 `INTERNAL_ERROR`，不会让消费循环停止。
- Mock ASR（`app/services/asr.py`）：默认等待 5～15 秒均匀随机时长，之后以 0.20 概率抛 `ASR_FAILED`；返回两段自制中文会议文本之一（按 `recording_id` 固定映射，一段有待办、一段无待办），与真实音频内容无关。`ASR_FAILURE_RATE` 可临时调成 0 或 1 演示；随机源与 sleep 可注入以便测试。
- 日志：Worker 输出单行 JSON 到 stdout，事件如 `job_claimed`、`transcribed`、`summarized`、`failed`、`stale_result_discarded`，按 `task_id` 可串联。
- 说明：本步没有生产环境的摘要替身；测试通过注入 `summarize` 函数连接转写与摘要阶段。

## 并发、重启与恢复（第 08 步）

- 单 Worker 进程固定启动 `WORKER_CONCURRENCY`（默认 3，上限 3）个消费线程；每个线程一次只领取一个任务，空闲等待 `POLL_SECONDS`。
- **部署约束**：恰好一个 Worker 进程、最多 3 个消费线程；禁止横向扩展 Worker 或滚动重叠启动（扩容前须改为带过期时间的任务租约，`SKIP LOCKED` 只保护领取，无法替代恢复时的所有权判断）。
- **启动恢复**：Worker 启动时、启动线程前，集中把所有遗留的 `transcribing` / `summarizing` 任务重置为 `pending`、`attempt+1`、刷新 `queued_at`、清空旧结果与错误，并逐条记录 `recovered` 日志（含 `from_status`、新 `attempt`）。`pending`/`done`/`failed` 不动。`docker compose restart api` 或重启 API 不会触发恢复，也不会重新入队任务。
- **至少一次执行**：恢复后从头重新执行，可能重复调用模型或再次遇到 ASR 随机失败；已完成 (`done`) 与失败 (`failed`) 的记录不会重跑，因为恢复只匹配处理中的两种状态。
- **异常退出**：消费线程遇到致命错误（数据库状态写回重试后仍失败）会通知全部线程停止，进程以非零码退出，`restart: on-failure` 让容器重启并触发启动恢复；单个任务的未预料异常仍映射为 `INTERNAL_ERROR`，不会让线程退出。
- 优雅退出：SIGTERM/SIGINT 设置停止事件，线程完成当前任务后退出；若在 Docker 停止宽限期内未完成，容器被强制终止，由下次启动恢复处理。

## 查询接口

```powershell
curl.exe http://127.0.0.1:8000/v1/recordings?page=1&page_size=20   # 列表：items/page/page_size/total，不含长文本
curl.exe http://127.0.0.1:8000/v1/recordings/<recording_id>        # 详情：含 attempt/transcript/result/error
curl.exe http://127.0.0.1:8000/v1/tasks/<task_id>                  # 任务状态：含 status/attempt/error/updated_at
```

- 列表按 `created_at DESC, id DESC` 稳定排序；`page >= 1`、`1 <= page_size <= 100`，越界页返回空数组且 `total` 不变。
- 详情：完成前 `result=null`；`done` 时 `result={summary,key_points,todos}`；摘要失败时保留 `transcript` 并给出 `error={stage,code,message}`。
- UUID 格式错误返回 400，格式正确但不存在返回 404；`failed` 任务查询本身仍返回 200。

## 手动重试（`POST /v1/tasks/{task_id}/retry`）

- 仅 `failed` 任务可重试：成功返回 `202` + 原 `recording_id`/`task_id`/`status=pending`/递增后的 `attempt`；缺失 404 `TASK_NOT_FOUND`；非 failed 或重复请求 409 `TASK_NOT_FAILED`。
- 事务内先 `SELECT ... FOR UPDATE` 锁住任务行再校验并条件更新：`status=pending`、`attempt+1`、`queued_at` 更新，清空 `transcript/summary_result/failed_stage/error_code/error_message/finished_at`。
- 两个并发重试只有一个能重置该轮失败（202），另一个看到非 failed 返回 409；同一失败轮次只递增一次 `attempt`。若新一轮再次失败，可再次重试。
- 重试复用原 `task_id`，成功后仍用原 `task_id` 查询状态。

## 删除（`DELETE /v1/recordings/{recording_id}`）

- 任意状态均可删除；成功 `204` 无响应体，录音文件与关联任务一并删除；重复删除或不存在返回 404。
- 顺序：事务内 `FOR UPDATE` 锁住录音行 → 把正式文件改名到同卷暂存区 `.trash/`（保留原文件名）→ 删除 recording（外键级联删除 task）并提交 → 删除暂存文件 → 返回 204。
  - 文件本就不存在：记 `delete_file_missing` 警告，继续清理数据库。
  - 文件暂存失败：回滚并返回 500 `STORAGE_ERROR`，数据不改动。
  - 数据库确认回滚：把暂存文件还原到正式路径并返回 503。
  - 数据库删除已提交但暂存文件清理失败：返回 500 `STORAGE_ERROR`，消息注明数据库记录已删除、需人工清理残留。
  - 提交结果未知：用新会话按录音 ID 复查；仍未确认时返回 503 并保留暂存文件。
- Worker 的所有写回都是条件 UPDATE（`attempt` + 预期状态），任务被删除后旧结果影响 0 行即丢弃，不会重建任务。
- 文件系统与 MySQL 无法共享事务，异常断电可能留下 `.tmp-*` 临时文件、孤立正式文件或 `.trash` 暂存文件。

### 停写后的对账步骤（人工）

1. 停止 `api` 与 `worker`，确认不再有请求写入上传卷。
2. 列出上传卷与数据库：`ls /data/recordings`、`ls /data/recordings/.trash` 与 `SELECT id, storage_key FROM recordings;`。
3. 对 `.trash/<storage_key>`：
   - 数据库中仍有该 `storage_key` 记录且正式路径缺文件 → 移回 `/data/recordings/<storage_key>` 恢复；
   - 数据库已无该记录 → 删除暂存文件。
4. 对正式路径中的文件：数据库无对应记录且非当前处理中的上传，确认无引用后删除（孤立文件）。
5. 对 `.tmp-*` 临时文件：确认没有正在进行的上传后删除。
6. 核对完成后重新启动服务。

## 测试（独立测试库）

### 一条命令（推荐，容器内回归）

```powershell
docker compose --profile test run --rm --build tests
```

- 自动启动 `db-test`（独立 `recordings_test` 库、独立用户、无持久卷），在独立临时上传目录运行全部测试。
- 不向测试服务注入 `DEEPSEEK_API_KEY`；DeepSeek 响应全部由 `httpx.MockTransport` 注入，不发真实请求、不产生费用。
- 结果：**124 passed**（第 09 步实测约 2.4 秒）。

### 本地开发路径

```powershell
docker compose --profile test up -d db-test
uv run pytest -q
```

- 本地测试默认连接 `127.0.0.1:3307` 上的 `recordings_test`，可用 `TEST_DB_*` 环境变量覆盖；库名不以 `_test` 结尾会直接拒绝运行。

### 测试覆盖

- 测试覆盖迁移升/降/升、唯一与 CHECK 约束、级联删除、健康检查、上传成功、后缀/空文件/缺字段/路径片段、50 MiB 边界、写盘与数据库失败清理、统一错误格式、任务状态/列表/详情三种查询的五种状态与分页边界、Mock ASR 时长与概率边界、`SKIP LOCKED` 并发领取、阶段屏障推进、失败与过期结果丢弃。
- DeepSeek 请求构造、HTTP/网络错误码映射、响应内容与字段校验、日志不含密钥/转写。
- 手动重试（并发 202/409、字段重置、再次处理）、删除（各状态、文件缺失、暂存/清理/提交失败、处理中删除后旧结果丢弃）。
- 启动恢复（两阶段中断、代次递增、全生命周期日志、API 重启不入队）、三线程并发（3 处理 / 2 排队、无重复领取）与线程错误监督。

## Postman 调试集合

- 文件：[examples/recordings.postman_collection.json](examples/recordings.postman_collection.json)（Collection v2.1）。
- 集合变量：`base_url` 默认 `http://127.0.0.1:8000`；`recording_id`、`task_id` 初始为空，上传成功后自动保存。
- 使用步骤：
  1. Postman → Import → 选择该 JSON 文件。
  2. `uv run python examples/make_sample.py` 生成 `examples/sample.wav`。
  3. 打开「01 上传录音」，在 form-data 的 `file` 字段手动选择 `sample.wav`（集合不写死本机绝对路径）。
  4. 依次运行：01 上传 → 02 任务状态轮询 → 03 详情 → 04 重试（仅 `failed` 可重试：202 成功 / 409 非 failed）→ 05 列表 → 06 删除（放最后；204 后清空变量）。
- 六个请求均可独立使用（手工填写 `recording_id` / `task_id` 变量即可）。
- 无图形客户端时可用 Newman 运行：集合结构已校验；用临时副本把上传文件指向 `examples/sample.wav` 后 `npx newman run`，6 个请求、7 个断言全部通过。

## 本地开发（原生路径，备用）

```powershell
uv sync --frozen
# 需要本机 MySQL，并通过 DB_*、UPLOAD_DIR 指向自己的库与目录
uv run alembic upgrade head
uv run uvicorn app.main:app --port 8000
```
