import random
import time
import uuid
from collections.abc import Callable

from app.errors import AsrError

# 两段自制中文会议文本，与真实音频内容无关：
# 第 0 段含负责人和期限（有待办），第 1 段只有信息同步（无待办）。
SAMPLE_TEXTS = (
    "例会决定周五发布录音服务。小林周四前补齐接口测试，小周负责更新部署文档。",
    "本周服务运行稳定，接口平均响应时间保持在可接受范围内，暂无新增安排。",
)


class MockAsr:
    """Mock 转写：先等待 [min_seconds, max_seconds] 的均匀随机时长，再按失败率抛错。

    rng 与 sleep 可注入，测试无需真的等待 5～15 秒。
    """

    def __init__(
        self,
        min_seconds: float = 5.0,
        max_seconds: float = 15.0,
        failure_rate: float = 0.20,
        rng: random.Random | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if min_seconds < 0 or max_seconds < min_seconds:
            raise ValueError("等待区间不合法")
        if not 0 <= failure_rate <= 1:
            raise ValueError("失败率必须在 [0, 1]")
        self.min_seconds = min_seconds
        self.max_seconds = max_seconds
        self.failure_rate = failure_rate
        self._rng = rng if rng is not None else random.Random()
        self._sleep = sleep

    def transcribe(self, recording_id: str) -> str:
        delay = self._rng.uniform(self.min_seconds, self.max_seconds)
        self._sleep(delay)
        if self._rng.random() < self.failure_rate:
            raise AsrError()
        # 按录音 ID 固定映射到某段样本，重试同一条录音结果可复测。
        return SAMPLE_TEXTS[uuid.UUID(recording_id).int % len(SAMPLE_TEXTS)]
