import logging
import threading
from collections.abc import Callable

from app.db import WorkerSessionLocal
from app.services.jobs import FatalWorkerError, process_next_job

logger = logging.getLogger("app.worker")


def consume_loop(
    asr,
    summarize: Callable[[str], dict],
    stop_event: threading.Event,
    poll_seconds: float = 0.5,
    session_factory: Callable = WorkerSessionLocal,
) -> None:
    """单消费循环：有任务就处理，没有就等待 poll_seconds。

    第 06 步接入真实摘要后才会作为正式 Worker 入口运行；
    FatalWorkerError 不在这里吞掉：直接向上抛出，由进程退出交给容器重启。
    """
    while not stop_event.is_set():
        try:
            processed = process_next_job(asr, summarize, session_factory)
        except FatalWorkerError:
            logger.exception("worker_fatal")
            raise
        if not processed:
            stop_event.wait(poll_seconds)
