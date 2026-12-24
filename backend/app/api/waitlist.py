"""候补队列接口（v1.1 演化）：加入、退出、我的候补、确认转正。"""

from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.deps import SessionDep, require_permission
from app.models import User, WaitlistEntry
from app.schemas.reservations import WaitlistIn, WaitlistOut
from app.services import reservations as reservation_service
from app.services import waitlist as service

router = APIRouter(tags=["waitlist"])
Owner = Annotated[User, Depends(require_permission("reservation:own"))]


def _out(session: Session, entry: WaitlistEntry) -> WaitlistOut:
    return WaitlistOut(
        id=entry.id,
        user_id=entry.user_id,
        room_id=entry.room_id,
        room_name=entry.seat.room.name,
        seat_id=entry.seat_id,
        seat_code=entry.seat.code,
        start_time=entry.start_time,
        end_time=entry.end_time,
        status=entry.status.value,
        position=service.position_of(session, entry),
        offer_expires_at=entry.offer_expires_at,
        reservation_id=entry.reservation_id,
        created_at=entry.created_at,
    )


@router.post("/waitlist", response_model=WaitlistOut, status_code=status.HTTP_201_CREATED)
def join_waitlist(body: WaitlistIn, user: Owner, session: SessionDep):
    with reservation_service.write_transaction(session) as write:
        entry = service.join(write, user.id, body.seat_id, body.start_time, body.end_time)
        return _out(write, entry)


@router.get("/waitlist/mine", response_model=list[WaitlistOut])
def my_waitlist(user: Owner, session: SessionDep):
    reservation_service.expire_due(session)
    with Session(session.get_bind()) as read:
        entries = list(
            read.scalars(
                select(WaitlistEntry)
                .where(WaitlistEntry.user_id == user.id)
                .order_by(WaitlistEntry.created_at.desc(), WaitlistEntry.id.desc())
                .limit(50)
            )
        )
        return [_out(read, entry) for entry in entries]


@router.post("/waitlist/{entry_id}/confirm")
def confirm_waitlist(entry_id: int, user: Owner, session: SessionDep):
    with reservation_service.write_transaction(session) as write:
        reservation = service.confirm(write, user.id, entry_id)
        return reservation_service.reservation_out(write, reservation)


@router.post("/waitlist/{entry_id}/leave", response_model=WaitlistOut)
def leave_waitlist(entry_id: int, user: Owner, session: SessionDep):
    with reservation_service.write_transaction(session) as write:
        entry = service.leave(write, user.id, entry_id)
        return _out(write, entry)
