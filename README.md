# recording-summary-api

录音转写与智能摘要 API：上传录音后异步完成 Mock 转写与 DeepSeek 摘要。

> 当前进度：第 01 步，仅有最小 FastAPI 应用与 `/healthz` 进程健康检查（尚未接入数据库）。

## 环境要求

- Python 3.12
- uv

## 本地启动（开发路径）

```powershell
uv sync --frozen
uv run uvicorn app.main:app --port 8000
```

- 健康检查：`curl.exe http://127.0.0.1:8000/healthz` → `{"status":"ok"}`
- Swagger：`http://127.0.0.1:8000/docs`

## 测试

```powershell
uv run pytest -q
```
