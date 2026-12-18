"""本轮演化：独立候补队列，不修改原预约状态机。

修订编号：0010；依赖编号：0009。
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "waitlist_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "seat_id", sa.Integer(), sa.ForeignKey("seats.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("start_time", sa.DateTime(), nullable=False),
        sa.Column("end_time", sa.DateTime(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "waiting",
                "promoted",
                "cancelled",
                "expired",
                "skipped",
                name="waitlist_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column(
            "reservation_id",
            sa.Integer(),
            sa.ForeignKey("reservations.id", ondelete="SET NULL"),
            unique=True,
        ),
        sa.Column("resolved_at", sa.DateTime()),
        sa.Column("reason", sa.String(255)),
        sa.CheckConstraint("start_time < end_time", name="start_before_end"),
    )
    op.create_index("ix_waitlist_fifo", "waitlist_entries", ["status", "created_at", "id"])
    op.create_index(
        "uq_waitlist_waiting_user_slot",
        "waitlist_entries",
        ["user_id", "seat_id", "start_time", "end_time"],
        unique=True,
        sqlite_where=sa.text("status = 'waiting'"),
    )


def downgrade() -> None:
    op.drop_table("waitlist_entries")
