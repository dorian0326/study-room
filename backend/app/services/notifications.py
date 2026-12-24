"""站内通知发布（ADR-13）：业务事务内只写 Outbox 事件，Worker 异步投递。

调用方签名保持不变；通知失败不再回滚或丢失主业务，投递失败进入
重试队列，超过上限进入死信（关闭 GAP-A07）。
"""

from sqlalchemy.orm import Session

from app.models import OutboxEvent
from app.models.enums import NotificationType
from app.services.outbox import NOTIFICATION_EVENT, publish


def create_notification(
    session: Session,
    *,
    user_id: int,
    notification_type: NotificationType,
    content: str,
    idempotency_key: str | None = None,
) -> OutboxEvent:
    """发布通知事件；事件键已存在时返回原事件以保持任务幂等。"""
    return publish(
        session,
        event_type=NOTIFICATION_EVENT,
        aggregate_type="user",
        aggregate_id=user_id,
        payload={
            "user_id": user_id,
            "notification_type": notification_type.value,
            "content": content,
        },
        idempotency_key=idempotency_key,
    )
