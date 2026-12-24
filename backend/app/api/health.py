"""健康与就绪检查：存活、数据库可达、迁移版本与 Outbox 积压。"""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import get_session
from app.metrics import METRICS
from app.services.outbox import outbox_stats
from app.timeutil import now

router = APIRouter(tags=["health"])


def _migration_version(session: Session) -> str | None:
    try:
        row = session.execute(text("SELECT version_num FROM alembic_version")).first()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - 未迁移环境下就绪检查应报告而非崩溃
        session.rollback()
        return None


def _outbox(session: Session) -> dict:
    try:
        return outbox_stats(session)
    except Exception:  # noqa: BLE001 - 未迁移环境下健康检查仍应可用
        session.rollback()
        return {}


@router.get("/health")
def health(session: Annotated[Session, Depends(get_session)]) -> dict:
    session.execute(text("SELECT 1"))
    return {
        "status": "ok",
        "database": "sqlite",
        "timezone": get_settings().timezone,
        "server_time": now().isoformat(),
        "migration_version": _migration_version(session),
        "outbox": _outbox(session),
    }


@router.get("/health/ready")
def readiness(session: Annotated[Session, Depends(get_session)]) -> dict:
    """就绪检查：数据库可达且迁移已执行；Outbox 死信不阻断就绪但可见。"""
    session.execute(text("SELECT 1"))
    version = _migration_version(session)
    return {
        "ready": version is not None,
        "migration_version": version,
        "outbox": _outbox(session),
        "metrics": METRICS.snapshot(),
    }


@router.get("/metrics")
def metrics() -> dict:
    return METRICS.snapshot()
