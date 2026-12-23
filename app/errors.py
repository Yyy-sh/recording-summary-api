class ApiError(Exception):
    """业务异常：由路由或服务抛出，统一转换成 {"error": {...}} 响应。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class StageError(Exception):
    """Worker 某个处理阶段的预期失败：code/message 会写入任务失败字段。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class AsrError(StageError):
    def __init__(self, message: str = "转写失败，可稍后重试"):
        super().__init__("ASR_FAILED", message)
