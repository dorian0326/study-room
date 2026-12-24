"""候补队列（v1.1 演化，HD-41 重新纳入）：业务队列，状态保存在数据库表中。

候补不是消息队列：排队顺序、确认窗口与转正都必须与预约占用保持事务
一致，因此加入、顺延、转正均在立即写事务内完成；座位释放与给队首
发放确认资格在同一事务内发生，避免座位短暂空出被他人抢走。通知经
Outbox 异步投递（ADR-13）。
"""

import logging
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import timeutil
from app.models import ArrivalRecord, Reservation, Restriction, Seat, User, WaitlistEntry
from app.models import enums as E
from app.services.availability import BLOCKED_SEAT_STATUSES, BookingError, covers, overlapping
from app.services.notifications import create_notification
from app.services.settings import current_policy_version, get_business_settings

logger = logging.getLogger(__name__)


def now():
    return timeutil.now()


def _active_restriction(session: Session, user_id: int, at: datetime) -> Restriction | None:
    return session.scalar(
        select(Restriction)
        .where(
            Restriction.user_id == user_id,
            Restriction.status == E.RestrictionStatus.ACTIVE,
            Restriction.start_at <= at,
            Restriction.end_at > at,
        )
        .order_by(Restriction.end_at.desc())
        .limit(1)
    )


def _own_overlapping_reservation(
    session: Session, user_id: int, start: datetime, end: datetime
) -> bool:
    return (
        session.scalar(
            select(Reservation.id)
            .where(
                Reservation.user_id == user_id,
                Reservation.status.in_(E.ACTIVE_RESERVATION_STATUSES),
                Reservation.start_time < end,
                Reservation.end_time > start,
            )
            .limit(1)
        )
        is not None
    )


def offered_hold_overlaps(
    session: Session,
    seat_id: int,
    start: datetime,
    end: datetime,
    *,
    excluding_entry_id: int | None = None,
) -> bool:
    """占用检查包含 OFFERED 持有：确认窗口内该时段对他人不可约。"""
    statement = select(WaitlistEntry.id).where(
        WaitlistEntry.seat_id == seat_id,
        WaitlistEntry.status == E.WaitlistStatus.OFFERED,
        WaitlistEntry.start_time < end,
        WaitlistEntry.end_time > start,
    )
    if excluding_entry_id is not None:
        statement = statement.where(WaitlistEntry.id != excluding_entry_id)
    return session.scalar(statement.limit(1)) is not None


def _slot_occupied(session: Session, seat_id: int, start: datetime, end: datetime) -> bool:
    return bool(list(overlapping(session, seat_id, start, end))) or offered_hold_overlaps(
        session, seat_id, start, end
    )


def join(
    session: Session, user_id: int, seat_id: int, start: datetime, end: datetime
) -> WaitlistEntry:
    """加入候补。调用方须持有立即写事务。"""
    at = now()
    user = session.get(User, user_id)
    if user is None or user.status != E.AccountStatus.NORMAL:
        raise BookingError(403, "账户不可用")
    seat = session.get(Seat, seat_id)
    if seat is None:
        raise BookingError(404, "座位不存在")
    if seat.status in BLOCKED_SEAT_STATUSES or seat.room.status != E.RoomStatus.OPEN:
        raise BookingError(409, "座位维护中或已关闭，无法加入候补")
    if start < at:
        raise BookingError(422, "候补开始时间不能早于当前时间")
    settings = get_business_settings(session)
    advance = min(settings.advance_booking_days, 1)
    if start.date() > at.date() + timedelta(days=advance):
        raise BookingError(422, "最多提前1天候补，请调整日期")
    if not covers(session, seat.room_id, start, end):
        raise BookingError(422, "时段须完整落在自习室开放时间内（06:00–23:30，不跨零点）")
    ban = _active_restriction(session, user_id, at)
    if ban is not None:
        raise BookingError(403, f"当前处于禁约期，无法加入候补，解除时间：{ban.end_at.isoformat()}")
    if _own_overlapping_reservation(session, user_id, start, end):
        raise BookingError(409, "你在该时段已有有效预约，无需候补")
    duplicate = session.scalar(
        select(WaitlistEntry.id)
        .where(
            WaitlistEntry.user_id == user_id,
            WaitlistEntry.seat_id == seat_id,
            WaitlistEntry.start_time == start,
            WaitlistEntry.status.in_(E.ACTIVE_WAITLIST_STATUSES),
        )
        .limit(1)
    )
    if duplicate is not None:
        raise BookingError(409, "你已在该座位时段的候补队列中")
    if not _slot_occupied(session, seat_id, start, end):
        raise BookingError(409, "该座位时段当前可直接预约，无需候补")
    entry = WaitlistEntry(
        user_id=user_id,
        room_id=seat.room_id,
        seat_id=seat_id,
        start_time=start,
        end_time=end,
        status=E.WaitlistStatus.WAITING,
    )
    session.add(entry)
    session.flush()
    return entry


def promote_next(
    session: Session, seat_id: int, start: datetime, end: datetime, at: datetime
) -> WaitlistEntry | None:
    """座位时段释放后同事务顺延队首；时段仍被占用或已有持有时不发放资格。"""
    if _slot_occupied(session, seat_id, start, end):
        return None
    seat = session.get(Seat, seat_id)
    if (
        seat is None
        or seat.status in BLOCKED_SEAT_STATUSES
        or seat.room.status != E.RoomStatus.OPEN
    ):
        return None
    settings = get_business_settings(session)
    candidates = list(
        session.scalars(
            select(WaitlistEntry)
            .where(
                WaitlistEntry.seat_id == seat_id,
                WaitlistEntry.status == E.WaitlistStatus.WAITING,
                WaitlistEntry.start_time < end,
                WaitlistEntry.end_time > start,
                WaitlistEntry.end_time > at,
            )
            .order_by(WaitlistEntry.created_at, WaitlistEntry.id)
        )
    )
    for entry in candidates:
        # 队首若已禁约或已有重叠预约，取消其候补并顺延下一位，保持队列公平推进。
        if _active_restriction(session, entry.user_id, at) is not None:
            entry.status = E.WaitlistStatus.CANCELLED
            entry.cancel_reason = "禁约期间候补自动取消"
            continue
        if _own_overlapping_reservation(session, entry.user_id, entry.start_time, entry.end_time):
            entry.status = E.WaitlistStatus.CANCELLED
            entry.cancel_reason = "已有重叠预约，候补自动取消"
            continue
        if _slot_occupied(session, seat_id, entry.start_time, entry.end_time):
            return None
        entry.status = E.WaitlistStatus.OFFERED
        entry.offered_at = at
        entry.offer_expires_at = at + timedelta(minutes=settings.waitlist_offer_minutes)
        create_notification(
            session,
            user_id=entry.user_id,
            notification_type=E.NotificationType.WAITLIST,
            content=(
                f"候补轮到你了：{seat.room.name} {seat.code}，"
                f"{entry.start_time:%Y-%m-%d %H:%M}–{entry.end_time:%H:%M}，"
                f"请在 {settings.waitlist_offer_minutes} 分钟内确认转正，超时将顺延下一位。"
            ),
            idempotency_key=f"waitlist:{entry.id}:offered",
        )
        return entry
    return None


def expire_offers(session: Session, at: datetime) -> int:
    """确认窗口超时置 EXPIRED 并顺延；开始时间已过的 WAITING 一并过期。"""
    count = 0
    expired = list(
        session.scalars(
            select(WaitlistEntry).where(
                WaitlistEntry.status == E.WaitlistStatus.OFFERED,
                WaitlistEntry.offer_expires_at <= at,
            )
        )
    )
    for entry in expired:
        entry.status = E.WaitlistStatus.EXPIRED
        count += 1
        create_notification(
            session,
            user_id=entry.user_id,
            notification_type=E.NotificationType.WAITLIST,
            content="候补确认窗口已超时，资格已顺延给下一位同学。",
            idempotency_key=f"waitlist:{entry.id}:offer-expired",
        )
        session.flush()
        promote_next(session, entry.seat_id, entry.start_time, entry.end_time, at)
    stale = list(
        session.scalars(
            select(WaitlistEntry).where(
                WaitlistEntry.status == E.WaitlistStatus.WAITING,
                WaitlistEntry.start_time <= at,
            )
        )
    )
    for entry in stale:
        entry.status = E.WaitlistStatus.EXPIRED
        count += 1
    return count


def cancel_for_seat(session: Session, seat_id: int, reason: str) -> int:
    """座位维护或房间关闭时取消相关有效候补并通知。"""
    entries = list(
        session.scalars(
            select(WaitlistEntry).where(
                WaitlistEntry.seat_id == seat_id,
                WaitlistEntry.status.in_(E.ACTIVE_WAITLIST_STATUSES),
            )
        )
    )
    for entry in entries:
        entry.status = E.WaitlistStatus.CANCELLED
        entry.cancel_reason = reason
        create_notification(
            session,
            user_id=entry.user_id,
            notification_type=E.NotificationType.WAITLIST,
            content=f"你的候补已取消：{reason}。",
            idempotency_key=f"waitlist:{entry.id}:cancelled:{reason}",
        )
    return len(entries)


def confirm(session: Session, user_id: int, entry_id: int) -> Reservation:
    """确认转正：同一事务内重查冲突并创建预约。调用方须持有立即写事务。"""
    at = now()
    entry = session.scalar(
        select(WaitlistEntry).where(WaitlistEntry.id == entry_id, WaitlistEntry.user_id == user_id)
    )
    if entry is None:
        raise BookingError(404, "候补记录不存在")
    if entry.status == E.WaitlistStatus.CONFIRMED and entry.reservation_id is not None:
        existing = session.get(Reservation, entry.reservation_id)
        if existing is not None:
            return existing
    if entry.status != E.WaitlistStatus.OFFERED:
        raise BookingError(409, "该候补尚未轮到或已失效，无法确认")
    if entry.offer_expires_at is not None and at > entry.offer_expires_at:
        entry.status = E.WaitlistStatus.EXPIRED
        session.flush()
        promote_next(session, entry.seat_id, entry.start_time, entry.end_time, at)
        raise BookingError(409, "候补确认窗口已超时，资格已顺延下一位")
    seat = session.get(Seat, entry.seat_id)
    if (
        seat is None
        or seat.status in BLOCKED_SEAT_STATUSES
        or seat.room.status != E.RoomStatus.OPEN
    ):
        raise BookingError(409, "座位维护中或已关闭，无法转正")
    ban = _active_restriction(session, user_id, at)
    if ban is not None:
        raise BookingError(403, f"当前处于禁约期，无法转正，解除时间：{ban.end_at.isoformat()}")
    if _own_overlapping_reservation(session, user_id, entry.start_time, entry.end_time):
        raise BookingError(409, "你在该时段已有有效预约")
    if list(overlapping(session, entry.seat_id, entry.start_time, entry.end_time)):
        raise BookingError(409, "该座位时段已被预约，请重新选择")
    reservation = Reservation(
        reservation_no=f"SR{at:%Y%m%d%H%M%S}{uuid4().hex[:6].upper()}",
        user_id=user_id,
        room_id=entry.room_id,
        seat_id=entry.seat_id,
        start_time=entry.start_time,
        end_time=entry.end_time,
        policy_version_id=current_policy_version(session).id,
    )
    session.add(reservation)
    session.flush()
    session.add(
        ArrivalRecord(
            reservation_id=reservation.id,
            user_id=user_id,
            seat_id=entry.seat_id,
            arrival_status=E.ArrivalStatus.ABSENT,
        )
    )
    entry.status = E.WaitlistStatus.CONFIRMED
    entry.reservation_id = reservation.id
    create_notification(
        session,
        user_id=user_id,
        notification_type=E.NotificationType.WAITLIST,
        content=(
            f"候补转正成功：{seat.room.name} {seat.code}，"
            f"{entry.start_time:%Y-%m-%d %H:%M}–{entry.end_time:%H:%M}。"
        ),
        idempotency_key=f"waitlist:{entry.id}:confirmed",
    )
    return reservation


def leave(session: Session, user_id: int, entry_id: int) -> WaitlistEntry:
    """主动退出候补；若正持有确认资格，退出后同事务顺延下一位。"""
    at = now()
    entry = session.scalar(
        select(WaitlistEntry).where(WaitlistEntry.id == entry_id, WaitlistEntry.user_id == user_id)
    )
    if entry is None:
        raise BookingError(404, "候补记录不存在")
    if entry.status not in E.ACTIVE_WAITLIST_STATUSES:
        raise BookingError(409, "该候补已结束，无法退出")
    was_offered = entry.status == E.WaitlistStatus.OFFERED
    entry.status = E.WaitlistStatus.CANCELLED
    entry.cancel_reason = "本人退出候补"
    session.flush()
    if was_offered:
        promote_next(session, entry.seat_id, entry.start_time, entry.end_time, at)
    return entry


def position_of(session: Session, entry: WaitlistEntry) -> int | None:
    """有效候补在同座位重叠时段队列中的位置（1 起）；已结束返回 None。"""
    if entry.status == E.WaitlistStatus.OFFERED:
        return 0
    if entry.status != E.WaitlistStatus.WAITING:
        return None
    from sqlalchemy import func

    count = session.scalar(
        select(func.count(WaitlistEntry.id)).where(
            WaitlistEntry.seat_id == entry.seat_id,
            WaitlistEntry.status == E.WaitlistStatus.WAITING,
            WaitlistEntry.start_time < entry.end_time,
            WaitlistEntry.end_time > entry.start_time,
            (WaitlistEntry.created_at < entry.created_at)
            | ((WaitlistEntry.created_at == entry.created_at) & (WaitlistEntry.id < entry.id)),
        )
    )
    return int(count or 0) + 1
