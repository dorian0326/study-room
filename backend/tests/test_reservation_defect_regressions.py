"""四项缺陷的数据库回归：入口一致性、边界、处罚与持久化通知重试。"""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.models import (
    Notification,
    NotificationRetry,
    Reservation,
    Restriction,
    Role,
    Seat,
    StudyRoom,
    User,
    ViolationRecord,
)
from app.models import enums as E
from app.schemas.reservations import CheckInIn
from app.services import notifications, reservation_worker
from app.services import reservations as service
from app.services.availability import BookingError
from app.timeutil import tz


@pytest.fixture
def scenario(api_db, monkeypatch):
    at = datetime(2026, 11, 26, 9, tzinfo=tz())
    monkeypatch.setattr(service, "now", lambda: at)
    monkeypatch.setattr(notifications, "now", lambda: at)
    with api_db() as session:
        role = session.scalar(select(Role).where(Role.name == E.RoleName.USER))
        user = User(
            student_no="regression01", name="回归用户", password_hash="unused", roles=[role]
        )
        room = StudyRoom(name="回归自习室", capacity=1)
        seat = Seat(room=room, code="A01", zone_type=E.ZoneType.QUIET, status=E.SeatStatus.RESERVED)
        session.add_all([user, room, seat])
        session.flush()
        booking = Reservation(
            reservation_no="REGRESSION-001",
            user_id=user.id,
            room_id=room.id,
            seat=seat,
            start_time=at,
            end_time=at + timedelta(hours=2),
            status=E.ReservationStatus.RESERVED,
        )
        session.add(booking)
        session.commit()
        return SimpleNamespace(at=at, uid=user.id, rid=booking.id, sid=seat.id)


def run_expiry(api_db, path, at, monkeypatch):
    monkeypatch.setattr(service, "now", lambda: at)
    with api_db() as session:
        if path == "request":
            return service.expire_due(session)
        return service.sweep_reservations(session, at)["no_show"]


@pytest.mark.parametrize("path", ["request", "background"])
@pytest.mark.parametrize("seconds", [899, 900, 901])
def test_expiry_paths_share_inclusive_checkin_deadline(
    api_db, scenario, path, seconds, monkeypatch
):
    at = scenario.at + timedelta(seconds=seconds)
    expired = run_expiry(api_db, path, at, monkeypatch)
    with api_db() as session:
        saved = session.get(Reservation, scenario.rid)
        assert expired == int(seconds > 900)
        if seconds <= 900:
            assert saved.status == E.ReservationStatus.RESERVED
            # 隔离与此缺陷无关的开放日历，仅验证真实签到窗口与事务提交。
            monkeypatch.setattr(service, "_seat", lambda s, sid: s.get(Seat, sid))
            result = service.check_in(
                session, scenario.uid, scenario.rid, CheckInIn(seat_id=scenario.sid)
            )
            assert result.status == E.ReservationStatus.ACTIVE
        else:
            assert saved.status == E.ReservationStatus.EXPIRED
            assert session.get(Seat, scenario.sid).status == E.SeatStatus.AVAILABLE
            assert session.scalar(select(func.count(ViolationRecord.id))) == 1


@pytest.mark.parametrize("path", ["request", "background"])
@pytest.mark.parametrize("warning_count, ban_days", [(3, 1), (5, 2), (7, 3)])
def test_no_show_penalty_and_notifications_are_once_across_paths(
    api_db,
    scenario,
    path,
    warning_count,
    ban_days,
    monkeypatch,
):
    start = scenario.at - timedelta(days=1)
    with api_db() as session:
        for index in range(warning_count - 1):
            session.add(
                ViolationRecord(
                    user_id=scenario.uid,
                    violation_type=E.ViolationType.NO_SHOW,
                    occurred_at=start + timedelta(seconds=index),
                    period_start=start,
                    period_seq=index + 1,
                    state=E.ViolationState.ACTIVE,
                    is_offset=False,
                )
            )
        session.commit()
    at = scenario.at + timedelta(minutes=16)

    assert run_expiry(api_db, path, at, monkeypatch) == 1
    # 另一入口再次处理同一事件不得重复处罚或发通知。
    other_path = "background" if path == "request" else "request"
    assert run_expiry(api_db, other_path, at, monkeypatch) == 0

    with api_db() as session:
        assert session.scalar(select(func.count(ViolationRecord.id))) == warning_count
        ban = session.scalar(select(Restriction))
        assert session.scalar(select(func.count(Restriction.id))) == 1
        assert (ban.warning_count, ban.ban_days) == (warning_count, ban_days)
        assert ban.end_at == at + timedelta(days=ban_days)
        assert ban.status == E.RestrictionStatus.ACTIVE
        notices = list(session.scalars(select(Notification)))
        assert len(notices) == 2  # 一条违规通知、一条释放通知，各自事件键唯一。
        assert len({item.idempotency_key for item in notices}) == 2
        assert any(item.idempotency_key.endswith(":no-show-released") for item in notices)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("failure_kind", ["before_write", "flush_error"])
def test_cancel_commits_and_retries_failed_notifications(
    api_db,
    scenario,
    monkeypatch,
    late,
    failure_kind,
):
    at = scenario.at - timedelta(minutes=10 if late else 60)
    monkeypatch.setattr(service, "now", lambda: at)
    original = notifications.create_notification

    def fail(session, **payload):
        if failure_kind == "flush_error":
            # 真正触发 SQLite CHECK 约束失败，验证保存点恢复会话而非仅捕获 Python 异常。
            session.add(
                Notification(
                    user_id=payload["user_id"],
                    type=payload["notification_type"],
                    content=payload["content"],
                    sent_at=at,
                    channel="email",
                )
            )
            session.flush()
        raise RuntimeError("通知暂时不可用")

    monkeypatch.setattr(service, "create_notification", fail)
    monkeypatch.setattr(notifications, "create_notification", fail)
    with api_db() as source:
        result = service.cancel(source, scenario.uid, scenario.rid)
        assert result.status == E.ReservationStatus.CANCELLED
        # 重复取消不会创建第二份通知任务或违规。
        service.cancel(source, scenario.uid, scenario.rid)

    with api_db() as check:
        assert check.get(Reservation, scenario.rid).status == E.ReservationStatus.CANCELLED
        assert check.get(Seat, scenario.sid).status == E.SeatStatus.AVAILABLE
        assert check.scalar(select(func.count(ViolationRecord.id))) == int(late)
        assert check.scalar(select(func.count(Notification.id))) == 0
        assert check.scalar(select(func.count(NotificationRetry.id))) == 1 + int(late)

    # 换新会话，模拟进程重启后重试；故障未恢复时任务仍在且有退避。
    retry_at = scenario.at + timedelta(hours=1)
    with api_db() as session:
        assert notifications.retry_pending(session, at=retry_at) == 0
    with api_db() as check:
        jobs = list(check.scalars(select(NotificationRetry)))
        assert all(item.attempts == 2 and item.next_attempt_at > retry_at for item in jobs)
    monkeypatch.setattr(notifications, "create_notification", original)
    with api_db() as session:
        assert notifications.retry_pending(session, at=retry_at + timedelta(minutes=5)) == 1 + int(
            late
        )
    with api_db() as session:
        assert notifications.retry_pending(session, at=retry_at + timedelta(minutes=10)) == 0
        assert session.scalar(select(func.count(NotificationRetry.id))) == 0
        assert session.scalar(select(func.count(Notification.id))) == 1 + int(late)


def test_audit_failure_rolls_back_business_and_queued_notifications(api_db, scenario, monkeypatch):
    monkeypatch.setattr(service, "now", lambda: scenario.at - timedelta(minutes=10))

    def fail_notification(*_args, **_kwargs):
        raise RuntimeError("notification unavailable")

    def fail_audit(*_args, **_kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(service, "create_notification", fail_notification)
    monkeypatch.setattr(service.audit, "record", fail_audit)
    with api_db() as source, pytest.raises(RuntimeError, match="audit unavailable"):
        service.cancel(source, scenario.uid, scenario.rid)
    with api_db() as session:
        assert session.get(Reservation, scenario.rid).status == E.ReservationStatus.RESERVED
        assert session.scalar(select(func.count(NotificationRetry.id))) == 0
        assert session.scalar(select(func.count(Notification.id))) == 0
        assert session.scalar(select(func.count(ViolationRecord.id))) == 0


def test_retry_queue_failure_is_not_silently_ignored(api_db, scenario, monkeypatch):
    monkeypatch.setattr(service, "now", lambda: scenario.at - timedelta(hours=1))

    def fail_notification(*_args, **_kwargs):
        raise RuntimeError("notification unavailable")

    def fail_queue(_session, _context, _instances):
        if any(isinstance(item, NotificationRetry) for item in _session.new):
            raise RuntimeError("retry queue unavailable")

    from sqlalchemy import event
    from sqlalchemy.orm import Session

    monkeypatch.setattr(service, "create_notification", fail_notification)
    event.listen(Session, "before_flush", fail_queue)
    try:
        with api_db() as source, pytest.raises(RuntimeError, match="retry queue unavailable"):
            service.cancel(source, scenario.uid, scenario.rid)
    finally:
        event.remove(Session, "before_flush", fail_queue)
    with api_db() as session:
        assert session.get(Reservation, scenario.rid).status == E.ReservationStatus.RESERVED
        assert session.scalar(select(func.count(NotificationRetry.id))) == 0


def test_worker_retries_after_committed_business(api_db, scenario, monkeypatch):
    at = scenario.at - timedelta(hours=1)
    with api_db() as session:
        session.add(
            NotificationRetry(
                user_id=scenario.uid,
                type=E.NotificationType.SYSTEM,
                content="持久化待重试",
                idempotency_key="retry:worker",
                attempts=1,
                next_attempt_at=at,
            )
        )
        session.commit()
    monkeypatch.setattr(reservation_worker, "SessionLocal", api_db)
    monkeypatch.setattr(service, "now", lambda: at)
    reservation_worker.full_sweep()
    with api_db() as session:
        assert session.scalar(select(func.count(NotificationRetry.id))) == 0
        assert session.scalar(select(func.count(Notification.id))) == 1


def test_late_checkin_error_preserves_committed_expiry(api_db, scenario, monkeypatch):
    monkeypatch.setattr(service, "now", lambda: scenario.at + timedelta(minutes=16))
    with api_db() as source, pytest.raises(BookingError) as error:
        service.check_in(source, scenario.uid, scenario.rid, CheckInIn(seat_id=scenario.sid))
    assert error.value.status_code == 409
    with api_db() as session:
        assert session.get(Reservation, scenario.rid).status == E.ReservationStatus.EXPIRED
        assert session.scalar(select(func.count(ViolationRecord.id))) == 1
        assert session.scalar(select(func.count(Notification.id))) == 2
