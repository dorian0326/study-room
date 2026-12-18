"""仅站内通知的创建、去重及持久化重试。"""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import transaction
from app.models import Notification, NotificationRetry
from app.models.enums import NotificationType
from app.timeutil import now


def create_notification(
    session: Session,
    *,
    user_id: int,
    notification_type: NotificationType,
    content: str,
    idempotency_key: str | None = None,
) -> Notification:
    """创建站内通知；事件键已存在时返回原记录以保持任务幂等。"""
    # 重复任务和重复回调共用稳定事件键，避免用户收到重复消息。
    if idempotency_key:
        existing = session.scalar(
            select(Notification).where(Notification.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return existing

    # 通知只写入数据库，模型约束和此处固定 channel 均禁止邮件或短信外发。
    notification = Notification(
        user_id=user_id,
        type=notification_type,
        content=content,
        sent_at=now(),
        channel="in_app",
        idempotency_key=idempotency_key,
    )
    session.add(notification)
    session.flush()
    return notification


def notify(
    session: Session,
    *,
    user_id: int,
    notification_type: NotificationType,
    content: str,
    idempotency_key: str,
    sender=None,
) -> Notification | None:
    """通知失败仅回滚保存点；重试消息与主业务原子提交。

    不能提交到持久队列的数据库故障仍须传播，避免业务成功却永久丢消息。
    sender 用于故障注入；生产默认使用本站内通知写入函数。
    """
    # begin_nested 会先 flush 主业务，其错误不属于通知故障，直接传播。
    savepoint = session.begin_nested()
    try:
        with savepoint:
            return (sender or create_notification)(
                session,
                user_id=user_id,
                notification_type=notification_type,
                content=content,
                idempotency_key=idempotency_key,
            )
    except Exception as exc:
        # 主业务 flush 失败时会话不可继续，不能改走重试队列。
        if not session.is_active:
            raise
        existing = session.scalar(
            select(NotificationRetry).where(NotificationRetry.idempotency_key == idempotency_key)
        )
        if existing is None:
            session.add(
                NotificationRetry(
                    user_id=user_id,
                    type=notification_type,
                    content=content,
                    idempotency_key=idempotency_key,
                    attempts=1,
                    next_attempt_at=now() + timedelta(seconds=1),
                    last_error=type(exc).__name__,
                )
            )
            session.flush()
        return None


def retry_pending(session: Session, *, at=None, limit: int = 100) -> int:
    """写锁串行消费；事件键防重，失败项保留并延后重试（最多间隔 5 分钟）。"""
    at = at or now()
    delivered = 0
    with transaction(session, immediate=True):
        pending = list(
            session.scalars(
                select(NotificationRetry)
                .where(NotificationRetry.next_attempt_at <= at)
                .order_by(NotificationRetry.next_attempt_at, NotificationRetry.id)
                .limit(limit)
            )
        )
        for item in pending:
            try:
                with session.begin_nested():
                    create_notification(
                        session,
                        user_id=item.user_id,
                        notification_type=item.type,
                        content=item.content,
                        idempotency_key=item.idempotency_key,
                    )
            except Exception as exc:
                if not session.is_active:
                    raise
                item.attempts += 1
                item.last_error = type(exc).__name__
                item.next_attempt_at = at + timedelta(seconds=min(300, 2 ** min(item.attempts, 9)))
            else:
                session.delete(item)
                delivered += 1
    return delivered
