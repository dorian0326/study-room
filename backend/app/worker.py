"""独立 Worker 进程入口（ADR-13）：python -m app.worker。

承担 Outbox 事件投递、预约扫尾、候补顺延、违规归档、备份与日志清理。
Web 进程不再默认启动后台任务，可独立重启与多开；所有任务幂等，
重复执行不产生重复违规与重复通知。
"""

import argparse
import logging
import signal
import time

from app.config import get_settings
from app.db import SessionLocal, engine
from app.services.backup import create_backup
from app.services.logs import purge_expired
from app.services.outbox import dispatch_pending
from app.services.reservations import sweep_reservations

logger = logging.getLogger(__name__)
_stop = False


def run_once() -> dict:
    """执行一轮投递与扫尾，返回计数（供测试与 --once 使用）。"""
    with SessionLocal() as session:
        dispatched = dispatch_pending(session)
    with SessionLocal() as session:
        swept = sweep_reservations(session)
    # 扫尾可能产生新通知事件，同一轮再投递一次降低延迟。
    with SessionLocal() as session:
        dispatched_again = dispatch_pending(session)
    return {"outbox": dispatched, "sweep": swept, "outbox_after_sweep": dispatched_again}


def _handle_signal(signum, _frame) -> None:  # noqa: ANN001
    global _stop
    _stop = True
    logger.info("收到信号 %s，Worker 将在本轮结束后退出", signum)


def main() -> None:
    parser = argparse.ArgumentParser(description="study-room 后台 Worker")
    parser.add_argument("--once", action="store_true", help="只执行一轮后退出")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.once:
        print(run_once())
        return
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    settings = get_settings()
    last_backup = 0.0
    last_purge = 0.0
    logger.info("Worker 启动，间隔 %s 秒", settings.worker_interval_seconds)
    while not _stop:
        started = time.monotonic()
        try:
            result = run_once()
            logger.info("Worker 一轮完成：%s", result)
            now_mono = time.monotonic()
            if settings.backup_interval_seconds > 0 and (
                now_mono - last_backup >= settings.backup_interval_seconds
            ):
                logger.info("定时备份完成：%s", create_backup(engine))
                last_backup = now_mono
            if settings.log_purge_interval_seconds > 0 and (
                now_mono - last_purge >= settings.log_purge_interval_seconds
            ):
                with SessionLocal() as session:
                    logger.info("日志清理完成：%s", purge_expired(session))
                last_purge = now_mono
        except Exception:  # noqa: BLE001 - 单轮失败不能杀死 Worker，下一轮补做
            logger.exception("Worker 本轮失败，将在下一轮重试")
        elapsed = time.monotonic() - started
        time.sleep(max(0.0, settings.worker_interval_seconds - elapsed))
    logger.info("Worker 已退出")


if __name__ == "__main__":
    main()
