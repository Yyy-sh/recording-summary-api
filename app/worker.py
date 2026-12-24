import logging
import signal
import threading
from collections.abc import Callable

from app.config import get_settings
from app.db import WorkerSessionLocal
from app.logging_setup import configure_logging
from app.services.asr import MockAsr
from app.services.jobs import (
    FatalWorkerError,
    process_next_job,
    recover_interrupted_jobs,
)
from app.services.summary import DeepSeekSummarizer

logger = logging.getLogger("app.worker")


def consume_loop(
    asr,
    summarize: Callable[[str], dict],
    stop_event: threading.Event,
    poll_seconds: float = 0.5,
    session_factory: Callable = WorkerSessionLocal,
) -> None:
    """单个消费循环：有任务就处理，没有就等待 poll_seconds。

    FatalWorkerError 不在这里吞掉：直接向上抛出，由线程监督器让进程非零退出，
    交给容器重启与启动恢复处理。
    """
    while not stop_event.is_set():
        try:
            processed = process_next_job(asr, summarize, session_factory)
        except FatalWorkerError:
            logger.exception("worker_fatal")
            raise
        if not processed:
            stop_event.wait(poll_seconds)


def start_consumer_threads(
    asr,
    summarize: Callable[[str], dict],
    stop_event: threading.Event,
    concurrency: int,
    poll_seconds: float,
    session_factory: Callable = WorkerSessionLocal,
) -> tuple[list[threading.Thread], list[BaseException]]:
    """启动固定数量的消费线程并监督：任一消费线程异常退出就停止全部并记录错误。"""
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def target(index: int) -> None:
        try:
            consume_loop(asr, summarize, stop_event, poll_seconds, session_factory)
        except BaseException as exc:  # noqa: BLE001 - 监督器需要捕获线程内任何致命错误
            with errors_lock:
                errors.append(exc)
            logger.exception("worker_thread_fatal")
            stop_event.set()

    threads = [
        threading.Thread(target=target, args=(i,), name=f"worker-{i}", daemon=True)
        for i in range(concurrency)
    ]
    for thread in threads:
        thread.start()
    return threads, errors


def main() -> int:
    configure_logging()
    settings = get_settings()
    key_configured = bool(settings.deepseek_api_key.get_secret_value().strip())

    asr = MockAsr(
        min_seconds=settings.asr_min_seconds,
        max_seconds=settings.asr_max_seconds,
        failure_rate=settings.asr_failure_rate,
    )
    summarizer = DeepSeekSummarizer.from_settings(settings)

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("worker_signal_received")
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # 启动线程之前集中恢复上次进程中断遗留的处理中任务（单 Worker 部署约束）。
    recovered = recover_interrupted_jobs()

    if not key_configured:
        logger.warning(
            "deepseek_key_missing",
            extra={"model": summarizer.model, "key_configured": False},
        )
    threads, errors = start_consumer_threads(
        asr,
        summarizer,
        stop_event,
        settings.worker_concurrency,
        settings.poll_seconds,
    )
    logger.info(
        "worker_ready",
        extra={
            "model": summarizer.model,
            "key_configured": key_configured,
            "recovered": recovered,
            "concurrency": len(threads),
        },
    )

    while not stop_event.is_set():
        stop_event.wait(0.5)

    for thread in threads:
        thread.join()

    if errors:
        # 线程致命错误：以非零退出码结束进程，由容器 on-failure 重启并触发恢复。
        raise errors[0]

    logger.info("worker_exited")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
