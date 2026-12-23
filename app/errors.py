class ApiError(Exception):
    """业务异常：由路由或服务抛出，统一转换成 {"error": {...}} 响应。"""

    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
