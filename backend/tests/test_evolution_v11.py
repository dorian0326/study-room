"""v1.1 架构演化验收：候补、Outbox、API v1、规则版本、乐观锁、门禁适配器。"""

import json
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app import timeutil
from app.models import (
    Notification,
    OpeningSchedule,
    OutboxEvent,
    PolicyVersion,
    Reservation,
    Restriction,
    Seat,
    StudyRoom,
    User,
    WaitlistEntry,
)
from app.models import enums as E
from app.schemas.admin import BusinessSettings
from app.schemas.workflows import GateEventIn
from app.services import outbox as outbox_service
from app.services.gate_port import HttpGateAdapter, MockGateAdapter
from app.services.settings import save_business_settings

SLOT = {"start_time": "2026-11-02T09:00:00+08:00", "end_time": "2026-11-02T10:00:00+08:00"}


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(at=datetime(2026, 11, 2, 8, tzinfo=timeutil.tz()))
    monkeypatch.setattr(timeutil, "now", lambda: clock.at)
    return clock


@pytest.fixture
def seat(api_db, clock):
    with api_db() as s:
        room = StudyRoom(name="自习室1", location="图书馆", floor="1层", capacity=1)
        row = Seat(room=room, code="A01", zone_type=E.ZoneType.QUIET)
        s.add_all([room, row])
        s.flush()
        for kind in E.DayType:
            s.add(
                OpeningSchedule(
                    room_id=room.id, day_type=kind, open_time=time(6), close_time=time(23, 30)
                )
            )
        s.commit()
        return SimpleNamespace(room=room.id, seat=row.id)


@pytest.fixture
def actors(client, make_user, login, api_db):
    a = login(*make_user())
    b = login(*make_user(student_no="20260002"))
    c = login(*make_user(student_no="20260003"))
    with api_db() as s:
        users = list(s.scalars(select(User).order_by(User.id)))
    return SimpleNamespace(a=a, b=b, c=c, ids=[u.id for u in users])


def reserve(client, headers, seat_id):
    return client.post(
        "/api/v1/reservations",
        headers={**headers, "Idempotency-Key": uuid4().hex},
        json={"seat_id": seat_id, **SLOT},
    )


def join(client, headers, seat_id):
    return client.post("/api/v1/waitlist", headers=headers, json={"seat_id": seat_id, **SLOT})


def dispatch(api_db):
    with api_db() as s:
        return outbox_service.dispatch_pending(s)


def test_waitlist_full_flow_offer_confirm(client, actors, seat, api_db):
    booked = reserve(client, actors.a, seat.seat)
    assert booked.status_code == 201, booked.text
    assert booked.json()["policy_version_id"] is not None

    joined_b = join(client, actors.b, seat.seat)
    assert joined_b.status_code == 201, joined_b.text
    assert joined_b.json()["status"] == "WAITING"
    assert joined_b.json()["position"] == 1
    joined_c = join(client, actors.c, seat.seat)
    assert joined_c.json()["position"] == 2
    # 重复加入被拒绝
    assert join(client, actors.b, seat.seat).status_code == 409

    cancelled = client.post(
        f"/api/v1/reservations/{booked.json()['id']}/cancel?confirm=true", headers=actors.a
    )
    assert cancelled.status_code == 200, cancelled.text

    mine_b = client.get("/api/v1/waitlist/mine", headers=actors.b).json()
    assert mine_b[0]["status"] == "OFFERED"
    assert mine_b[0]["offer_expires_at"] is not None
    # OFFERED 持有期间他人不可直接预约
    assert reserve(client, actors.c, seat.seat).status_code == 409

    confirmed = client.post(f"/api/v1/waitlist/{mine_b[0]['id']}/confirm", headers=actors.b)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["seat_id"] == seat.seat
    mine_b = client.get("/api/v1/waitlist/mine", headers=actors.b).json()
    assert mine_b[0]["status"] == "CONFIRMED"

    dispatch(api_db)
    with api_db() as s:
        notes = list(s.scalars(select(Notification).where(Notification.user_id == actors.ids[1])))
        assert any("候补轮到你了" in n.content for n in notes)
        assert any("转正成功" in n.content for n in notes)


def test_waitlist_offer_expiry_promotes_next(client, actors, seat, api_db, clock):
    booked = reserve(client, actors.a, seat.seat)
    join(client, actors.b, seat.seat)
    join(client, actors.c, seat.seat)
    client.post(f"/api/v1/reservations/{booked.json()['id']}/cancel?confirm=true", headers=actors.a)
    assert client.get("/api/v1/waitlist/mine", headers=actors.b).json()[0]["status"] == "OFFERED"

    clock.at += timedelta(minutes=6)  # 超过 5 分钟确认窗口
    from app.services.reservations import sweep_reservations

    with api_db() as s:
        counts = sweep_reservations(s, clock.at)
    assert counts["waitlist_expired"] >= 1
    assert client.get("/api/v1/waitlist/mine", headers=actors.b).json()[0]["status"] == "EXPIRED"
    assert client.get("/api/v1/waitlist/mine", headers=actors.c).json()[0]["status"] == "OFFERED"


def test_waitlist_join_rejected_when_free_or_banned(client, actors, seat, api_db, clock):
    assert join(client, actors.b, seat.seat).status_code == 409  # 可直接预约
    reserve(client, actors.a, seat.seat)
    with api_db() as s:
        s.add(
            Restriction(
                user_id=actors.ids[1],
                ban_days=1,
                warning_count=3,
                trigger_condition="满3次",
                start_at=clock.at,
                end_at=clock.at + timedelta(days=1),
                status=E.RestrictionStatus.ACTIVE,
            )
        )
        s.commit()
    assert join(client, actors.b, seat.seat).status_code == 403


def test_outbox_retry_backoff_and_dead_letter(api_db, actors, clock):
    with api_db() as s:
        event = outbox_service.publish(
            s,
            event_type="unknown.event",
            aggregate_type="test",
            aggregate_id=1,
            payload={},
            idempotency_key="test:dead",
        )
        s.commit()
        event_id = event.id
    for attempt in range(outbox_service.MAX_ATTEMPTS):
        with api_db() as s:
            row = s.get(OutboxEvent, event_id)
            row.next_attempt_at = clock.at - timedelta(seconds=1)
            s.commit()
        dispatch(api_db)
        with api_db() as s:
            row = s.get(OutboxEvent, event_id)
            assert row.attempts == attempt + 1
    with api_db() as s:
        row = s.get(OutboxEvent, event_id)
        assert row.status == E.OutboxStatus.DEAD
        assert row.last_error


def test_outbox_notification_idempotent(api_db, actors):
    from app.services.notifications import create_notification

    with api_db() as s:
        for _ in range(2):
            create_notification(
                s,
                user_id=actors.ids[0],
                notification_type=E.NotificationType.SYSTEM,
                content="幂等通知",
                idempotency_key="test:idempotent",
            )
        s.commit()
    dispatch(api_db)
    dispatch(api_db)
    with api_db() as s:
        count = s.scalar(
            select(func.count(Notification.id)).where(
                Notification.idempotency_key == "test:idempotent"
            )
        )
        assert count == 1


def test_api_v1_and_legacy_alias(client, actors):
    v1 = client.get("/api/v1/health")
    assert v1.status_code == 200
    assert v1.json()["outbox"] is not None
    legacy = client.get("/api/health")
    assert legacy.status_code == 200
    assert legacy.headers.get("Deprecation") == "true"
    assert legacy.headers.get("X-Request-Id")
    ready = client.get("/api/v1/health/ready")
    assert ready.json()["ready"] is True
    metrics = client.get("/api/v1/metrics")
    assert "p95_ms" in metrics.json()


def test_policy_version_snapshot_on_settings_change(api_db, actors):
    with api_db() as s:
        operator = s.get(User, actors.ids[0])
        changed = save_business_settings(s, BusinessSettings(late_cancel_minutes=30), operator)
        s.commit()
        assert "late_cancel_minutes" in changed
        versions = list(s.scalars(select(PolicyVersion).order_by(PolicyVersion.version)))
        assert versions[-1].version >= 2
        snapshot = json.loads(versions[-1].settings_json)
        assert snapshot["late_cancel_minutes"] == 30


def test_optimistic_lock_seat_and_reservation(client, actors, seat, api_db, make_user, login):
    admin = login(*make_user(student_no="20260009", roles=("admin",)))
    seats = client.get(f"/api/v1/admin/rooms/{seat.room}/seats", headers=admin).json()
    current = seats[0]
    fields = ("code", "zone_type", "has_power", "by_window", "accessible", "status")
    body = {k: current[k] for k in fields}
    stale = client.put(
        f"/api/v1/admin/rooms/{seat.room}/seats/{seat.seat}",
        headers=admin,
        json={**body, "version": current["version"] + 99},
    )
    assert stale.status_code == 409
    ok = client.put(
        f"/api/v1/admin/rooms/{seat.room}/seats/{seat.seat}",
        headers=admin,
        json={**body, "version": current["version"]},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == current["version"] + 1

    booked = reserve(client, actors.a, seat.seat).json()
    with api_db() as s:
        other = Seat(room_id=seat.room, code="A02", zone_type=E.ZoneType.QUIET)
        s.add(other)
        s.commit()
        other_id = other.id
    conflict = client.patch(
        f"/api/v1/reservations/{booked['id']}/seat",
        headers=actors.a,
        json={"seat_id": other_id, "expected_version": booked["version"] + 99},
    )
    assert conflict.status_code == 409


def test_gate_adapters_translate_and_verify(clock):
    body = GateEventIn(
        external_id="evt-1",
        source_system="mock-gate",
        masked_user_key="a" * 64,
        record_type="entry",
        recorded_at=clock.at,
    )
    evidence = MockGateAdapter([body]).fetch_events()[0]
    assert evidence.external_id == "evt-1"
    assert evidence.record_type == E.EntryExitType.ENTRY

    payload = json.dumps([body.model_dump(mode="json")]).encode()
    adapter = HttpGateAdapter("http://gate.local", "secret", opener=lambda url: payload)
    fetched = adapter.fetch_events()
    assert fetched[0].masked_user_key == "a" * 64
    import hashlib
    import hmac

    signature = hmac.new(b"secret", payload, hashlib.sha256).hexdigest()
    assert adapter.verify_source(payload, signature)
    assert not adapter.verify_source(payload, "bad")


def test_worker_run_once_dispatches(api_db, actors, monkeypatch):
    from app import worker
    from app.services.notifications import create_notification

    with api_db() as s:
        create_notification(
            s,
            user_id=actors.ids[0],
            notification_type=E.NotificationType.SYSTEM,
            content="Worker 投递",
            idempotency_key="test:worker",
        )
        s.commit()
    monkeypatch.setattr(worker, "SessionLocal", api_db)
    result = worker.run_once()
    assert result["outbox"]["sent"] >= 1
    with api_db() as s:
        assert (
            s.scalar(select(Notification.id).where(Notification.idempotency_key == "test:worker"))
            is not None
        )
        assert s.scalar(select(func.count(WaitlistEntry.id))) == 0
        assert s.scalar(select(func.count(Reservation.id))) == 0
