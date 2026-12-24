import logging
import signal
import threading
from collections.abc import Callable

from app.config import get_settings
from app.db import WorkerSessionLocal
from app.logging_setup import configure_logging
from app.services.asr import MockAsr
from app.services.jobs import FatalWorkerError, process_next_job
from app.services.summary import DeepSeekSummarizer

logger = logging.getLogger("app.worker")


def consume_loop(
    asr,
    summarize: Callable[[str], dict],
    stop_event: threading.Event,
    poll_seconds: float = 0.5,
    session_factory: Callable = WorkerSessionLocal,
) -> None:
    """单消费循环：有任务就处理，没有就等待 poll_seconds。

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

    if not key_configured:
        logger.warning(
            "deepseek_key_missing",
            extra={"model": summarizer.model, "key_configured": False},
        )
    logger.info(
        "worker_ready",
        extra={"model": summarizer.model, "key_configured": key_configured},
    )

    consume_loop(asr, summarizer, stop_event, settings.poll_seconds)
    logger.info("worker_exited")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
