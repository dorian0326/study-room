"""v1.1 架构演化：候补队列、事务性 Outbox、规则版本快照与乐观锁版本列。

修订编号：0009
依赖编号：0008
"""

import json
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_NOTI = (
    "reservation_confirmed",
    "checkin_reminder",
    "violation",
    "maintenance",
    "system",
    "temp_leave",
)
_NEW_NOTI = (*_OLD_NOTI, "waitlist")


def _enum(name: str, values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def upgrade() -> None:
    op.create_table(
        "policy_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("settings_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("created_by", sa.Integer()),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("version", name="uq_policy_versions_version"),
    )
    # 初始规则版本：以迁移时已存储的业务参数覆盖值生成快照（其余取默认值）。
    bind = op.get_bind()
    stored = {
        row[0]: json.loads(row[1])
        for row in bind.execute(sa.text("SELECT key, value FROM system_settings"))
    }
    bind.execute(
        sa.text(
            "INSERT INTO policy_versions (version, settings_json, created_at) "
            "VALUES (1, :settings, :created)"
        ),
        {"settings": json.dumps(stored), "created": datetime.now()},
    )

    op.create_table(
        "waitlist_entries",
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("room_id", sa.Integer(), nullable=False),
        sa.Column("seat_id", sa.Integer(), nullable=False),
        sa.Column("start_time", sa.DateTime(), nullable=False),
        sa.Column("end_time", sa.DateTime(), nullable=False),
        sa.Column(
            "status",
            _enum("waitlist_status", ("WAITING", "OFFERED", "CONFIRMED", "EXPIRED", "CANCELLED")),
            nullable=False,
        ),
        sa.Column("offered_at", sa.DateTime()),
        sa.Column("offer_expires_at", sa.DateTime()),
        sa.Column("reservation_id", sa.Integer()),
        sa.Column("cancel_reason", sa.String(128)),
        sa.CheckConstraint("start_time < end_time", name="ck_waitlist_entries_start_before_end"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["room_id"], ["study_rooms.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["seat_id"], ["seats.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["reservation_id"], ["reservations.id"], ondelete="SET NULL"),
    )
    op.create_index(
        "uq_waitlist_active_user_seat_start",
        "waitlist_entries",
        ["user_id", "seat_id", "start_time"],
        unique=True,
        sqlite_where=sa.text("status IN ('WAITING', 'OFFERED')"),
    )
    op.create_index(
        "ix_waitlist_seat_slot_status", "waitlist_entries", ["seat_id", "start_time", "status"]
    )

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("aggregate_type", sa.String(32), nullable=False),
        sa.Column("aggregate_id", sa.String(64)),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column(
            "status",
            _enum("outbox_status", ("PENDING", "PROCESSING", "SENT", "FAILED", "DEAD")),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime()),
        sa.Column("locked_until", sa.DateTime()),
        sa.Column("last_error", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("processed_at", sa.DateTime()),
        sa.UniqueConstraint("idempotency_key", name="uq_outbox_events_idempotency_key"),
    )
    op.create_index("ix_outbox_status_next", "outbox_events", ["status", "next_attempt_at"])

    with op.batch_alter_table("seats") as batch:
        batch.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
    with op.batch_alter_table("reservations") as batch:
        batch.add_column(sa.Column("policy_version_id", sa.Integer()))
        batch.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
        batch.create_foreign_key(
            "fk_reservations_policy_version_id",
            "policy_versions",
            ["policy_version_id"],
            ["id"],
            ondelete="SET NULL",
        )
    bind.execute(sa.text("UPDATE reservations SET policy_version_id = 1"))

    with op.batch_alter_table("notifications") as batch:
        batch.alter_column(
            "type",
            existing_type=_enum("notification_type", _OLD_NOTI),
            type_=_enum("notification_type", _NEW_NOTI),
            existing_nullable=False,
        )


def downgrade() -> None:
    op.execute("UPDATE notifications SET type = 'system' WHERE type = 'waitlist'")
    with op.batch_alter_table("notifications") as batch:
        batch.alter_column(
            "type",
            existing_type=_enum("notification_type", _NEW_NOTI),
            type_=_enum("notification_type", _OLD_NOTI),
            existing_nullable=False,
        )
    with op.batch_alter_table("reservations") as batch:
        batch.drop_constraint("fk_reservations_policy_version_id", type_="foreignkey")
        batch.drop_column("version")
        batch.drop_column("policy_version_id")
    with op.batch_alter_table("seats") as batch:
        batch.drop_column("version")
    op.drop_index("ix_outbox_status_next", table_name="outbox_events")
    op.drop_table("outbox_events")
    op.drop_index("ix_waitlist_seat_slot_status", table_name="waitlist_entries")
    op.drop_index("uq_waitlist_active_user_seat_start", table_name="waitlist_entries")
    op.drop_table("waitlist_entries")
    op.drop_table("policy_versions")
