"""事务性 Outbox（ADR-13）：领域事件与业务数据同库同事务写入，Worker 异步投递。

投递语义为至少一次：失败按指数退避重试，超过上限进入 DEAD 死信；
消费方以事件幂等键去重，重复投递不产生重复副作用。领取使用状态条件
更新加租约，Worker 崩溃后租约过期事件可被重新领取。
"""

import json
import logging
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import Notification, OutboxEvent
from app.models.enums import NotificationType, OutboxStatus
from app.timeutil import now

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
LEASE_SECONDS = 120
NOTIFICATION_EVENT = "notification.requested"


def publish(
    session: Session,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str | int | None,
    payload: dict,
    idempotency_key: str | None = None,
) -> OutboxEvent:
    """在调用方事务内写入事件；幂等键已存在时返回原事件。"""
    key = idempotency_key or f"{event_type}:{uuid4().hex}"
    existing = session.scalar(select(OutboxEvent).where(OutboxEvent.idempotency_key == key))
    if existing is not None:
        return existing
    event = OutboxEvent(
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=str(aggregate_id) if aggregate_id is not None else None,
        payload=json.dumps(payload, ensure_ascii=False),
        idempotency_key=key,
        status=OutboxStatus.PENDING,
        attempts=0,
        next_attempt_at=now(),
        created_at=now(),
    )
    session.add(event)
    session.flush()
    return event


def _deliver_notification(session: Session, event: OutboxEvent) -> None:
    payload = json.loads(event.payload)
    # 通知以事件幂等键去重：重复投递直接视为成功。
    existing = session.scalar(
        select(Notification).where(Notification.idempotency_key == event.idempotency_key)
    )
    if existing is not None:
        return
    session.add(
        Notification(
            user_id=int(payload["user_id"]),
            type=NotificationType(payload["notification_type"]),
            content=str(payload["content"]),
            sent_at=now(),
            channel="in_app",
            idempotency_key=event.idempotency_key,
        )
    )
    session.flush()


_HANDLERS = {NOTIFICATION_EVENT: _deliver_notification}


def dispatch_pending(session: Session, *, limit: int = 100) -> dict[str, int]:
    """领取并投递到期事件。调用方负责事务边界；本函数逐事件提交结果。

    每个事件独立事务：单个事件投递失败不影响其他事件，失败事件按
    指数退避安排下次重试，达到上限进入 DEAD。
    """
    moment = now()
    due_ids = list(
        session.scalars(
            select(OutboxEvent.id)
            .where(
                OutboxEvent.status.in_((OutboxStatus.PENDING, OutboxStatus.FAILED)),
                (OutboxEvent.next_attempt_at.is_(None)) | (OutboxEvent.next_attempt_at <= moment),
                (OutboxEvent.locked_until.is_(None)) | (OutboxEvent.locked_until <= moment),
            )
            .order_by(OutboxEvent.id)
            .limit(limit)
        )
    )
    session.rollback()  # 结束只读事务，后续逐事件以写事务领取
    counts = {"sent": 0, "failed": 0, "dead": 0, "skipped": 0}
    for event_id in due_ids:
        outcome = _dispatch_one(session, event_id)
        counts[outcome] += 1
    return counts


def _dispatch_one(session: Session, event_id: int) -> str:
    from app.db import transaction

    moment = now()
    # 状态条件领取：只有仍处于待投递且租约过期的事件能被本 Worker 领取。
    with transaction(session, immediate=True):
        claimed = session.execute(
            update(OutboxEvent)
            .where(
                OutboxEvent.id == event_id,
                OutboxEvent.status.in_((OutboxStatus.PENDING, OutboxStatus.FAILED)),
                (OutboxEvent.locked_until.is_(None)) | (OutboxEvent.locked_until <= moment),
            )
            .values(
                status=OutboxStatus.PROCESSING,
                locked_until=moment + timedelta(seconds=LEASE_SECONDS),
            )
        ).rowcount
    if not claimed:
        return "skipped"
    try:
        with transaction(session, immediate=True):
            event = session.get(OutboxEvent, event_id)
            handler = _HANDLERS.get(event.event_type)
            if handler is None:
                raise ValueError(f"未知事件类型：{event.event_type}")
            handler(session, event)
            event.status = OutboxStatus.SENT
            event.processed_at = now()
            event.locked_until = None
            event.last_error = None
        return "sent"
    except Exception as exc:  # noqa: BLE001 - 投递失败须记录并安排重试，不能杀死 Worker
        logger.exception("Outbox 事件 %s 投递失败", event_id)
        with transaction(session, immediate=True):
            event = session.get(OutboxEvent, event_id)
            event.attempts += 1
            event.last_error = f"{type(exc).__name__}: {exc}"[:2000]
            event.locked_until = None
            if event.attempts >= MAX_ATTEMPTS:
                event.status = OutboxStatus.DEAD
                event.processed_at = now()
                return "dead"
            event.status = OutboxStatus.FAILED
            backoff = min(2**event.attempts, 300)
            event.next_attempt_at = now() + timedelta(seconds=backoff)
            return "failed"


def outbox_stats(session: Session) -> dict[str, int]:
    """运维可见的积压与死信计数。"""
    from sqlalchemy import func

    return {
        status.value.lower(): int(
            session.scalar(select(func.count(OutboxEvent.id)).where(OutboxEvent.status == status))
            or 0
        )
        for status in OutboxStatus
    }
