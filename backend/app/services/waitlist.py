"""只管理队列规则；由预约服务传入创建预约的函数，避免反向依赖和循环导入。

所有写操作复用调用方的 BEGIN IMMEDIATE 事务，释放、递补与通知一起提交。
"""

from collections.abc import Callable
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import WaitlistEntry
from app.models import enums as E
from app.schemas.reservations import WaitlistOut
from app.services.availability import BookingError, overlapping
from app.services.notifications import notify


def entry_out(session: Session, entry: WaitlistEntry) -> WaitlistOut:
    position = None
    if entry.status == E.WaitlistStatus.WAITING:
        # 创建时间相同时以主键决定先后；只统计与本人时段相交的同座位队列。
        position = 1 + len(
            list(
                session.scalars(
                    select(WaitlistEntry.id).where(
                        WaitlistEntry.status == E.WaitlistStatus.WAITING,
                        WaitlistEntry.seat_id == entry.seat_id,
                        WaitlistEntry.start_time < entry.end_time,
                        WaitlistEntry.end_time > entry.start_time,
                        (WaitlistEntry.created_at < entry.created_at)
                        | (
                            (WaitlistEntry.created_at == entry.created_at)
                            & (WaitlistEntry.id < entry.id)
                        ),
                    )
                )
            )
        )
    return WaitlistOut(
        id=entry.id,
        seat_id=entry.seat_id,
        room_name=entry.seat.room.name,
        seat_code=entry.seat.code,
        start_time=entry.start_time,
        end_time=entry.end_time,
        created_at=entry.created_at,
        status=entry.status,
        reservation_id=entry.reservation_id,
        resolved_at=entry.resolved_at,
        reason=entry.reason,
        position=position,
    )


def enqueue(session: Session, user_id: int, body, at: datetime) -> WaitlistOut:
    existing = session.scalar(
        select(WaitlistEntry).where(
            WaitlistEntry.user_id == user_id,
            WaitlistEntry.seat_id == body.seat_id,
            WaitlistEntry.start_time == body.start_time,
            WaitlistEntry.end_time == body.end_time,
            WaitlistEntry.status == E.WaitlistStatus.WAITING,
        )
    )
    if existing is not None:
        return entry_out(session, existing)  # 重复点击不重复入队，也不重置排队顺序
    if not list(overlapping(session, body.seat_id, body.start_time, body.end_time)):
        raise BookingError(409, "该时段有空位，请直接预约")
    entry = WaitlistEntry(
        user_id=user_id,
        seat_id=body.seat_id,
        start_time=body.start_time,
        end_time=body.end_time,
        created_at=at,
    )
    session.add(entry)
    session.flush()
    return entry_out(session, entry)


def withdraw(session: Session, user_id: int, entry_id: int, at: datetime) -> WaitlistOut:
    entry = session.scalar(
        select(WaitlistEntry).where(
            WaitlistEntry.id == entry_id,
            WaitlistEntry.user_id == user_id,
        )
    )
    if entry is None:
        raise BookingError(404, "候补记录不存在")
    if entry.status == E.WaitlistStatus.CANCELLED:
        return entry_out(session, entry)
    if entry.status != E.WaitlistStatus.WAITING:
        raise BookingError(409, "该候补已处理；如已递补，请在我的预约中操作")
    entry.status, entry.resolved_at, entry.reason = E.WaitlistStatus.CANCELLED, at, "本人退出候补"
    session.flush()
    return entry_out(session, entry)


def promote(
    session: Session,
    at: datetime,
    reserve: Callable[[WaitlistEntry, datetime], int],
) -> int:
    """按 FIFO 尝试递补。只能完整容纳剩余需求时段，不能抢占仍有效的预约。"""
    session.flush()  # autoflush=False：必须先让取消/换座结果对冲突查询可见
    entries = list(
        session.scalars(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.status == E.WaitlistStatus.WAITING,
            )
            .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
        )
    )
    promoted = 0
    for entry in entries:
        if entry.end_time <= at:
            entry.status, entry.resolved_at = E.WaitlistStatus.EXPIRED, at
            entry.reason = "候补时段已结束"
            continue
        start = max(entry.start_time, at)
        if list(overlapping(session, entry.seat_id, start, entry.end_time)):
            continue
        try:
            # 由预约服务复用其账号、禁约、开放时间、用户冲突校验及正式建单逻辑。
            entry.reservation_id = reserve(entry, start)
        except BookingError as exc:
            if exc.status_code not in (403, 404, 409, 422):
                raise
            entry.status, entry.reason = E.WaitlistStatus.SKIPPED, exc.message
            notify(
                session,
                user_id=entry.user_id,
                notification_type=E.NotificationType.SYSTEM,
                content=f"候补未递补：{exc.message}。",
                idempotency_key=f"waitlist:{entry.id}:skipped",
            )
        else:
            entry.status = E.WaitlistStatus.PROMOTED
            entry.reason = "空位自动递补成功"
            promoted += 1
        entry.resolved_at = at
        session.flush()  # 下一位必须看到本次递补生成的占座记录
    return promoted
