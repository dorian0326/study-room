"""FastAPI 应用入口：路由、中间件、预约扫尾与业务异常处理。"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api import (
    admin_config,
    admin_seats,
    admin_users,
    admin_violations,
    auth,
    gate,
    health,
    ops_logs,
    ops_system,
    reports,
    reservations,
    waitlist,
)
from app.config import get_settings
from app.metrics import MetricsMiddleware
from app.services import ops_worker, reservation_worker
from app.services.availability import BookingError

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """管理预约扫尾、备份与日志清理后台任务；interval=0 时不启动（测试默认）。"""
    settings = get_settings()
    stop = asyncio.Event()
    tasks = []
    # v1.1 演化：后台工作默认由独立 Worker 进程承担；仅本地开发开关开启时内嵌。
    if not settings.run_background_in_web:
        yield
        return
    if settings.reservation_sweep_interval_seconds > 0:
        tasks.append(asyncio.create_task(reservation_worker.run(stop)))
    if settings.backup_interval_seconds > 0 or settings.log_purge_interval_seconds > 0:
        tasks.append(asyncio.create_task(ops_worker.run(stop)))
    try:
        yield
    finally:
        stop.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def create_app() -> FastAPI:
    """组装 API 路由、中间件、BookingError 映射与预约自动任务。"""
    app = FastAPI(title=get_settings().app_name, lifespan=lifespan)

    @app.exception_handler(BookingError)
    async def booking_error(_: Request, exc: BookingError):
        headers = {"Retry-After": "1"} if exc.status_code == 503 else None
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.message}, headers=headers
        )

    app.add_middleware(MetricsMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    routers = [
        health.router,
        auth.router,
        admin_users.router,
        admin_config.router,
        ops_logs.router,
        ops_system.router,
        reservations.router,
        waitlist.router,
        gate.router,
        admin_seats.router,
        admin_violations.router,
        reports.router,
    ]
    # 接口版本化（ADR-15）：/api/v1 为正式路径，/api 过渡期保留为别名。
    for router in routers:
        app.include_router(router, prefix="/api/v1")
    for router in routers:
        app.include_router(router, prefix="/api", include_in_schema=False)
    return app


app = create_app()
