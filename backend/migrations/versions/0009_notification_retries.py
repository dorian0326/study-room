"""失败站内通知的持久化重试队列。

修订编号：0009
依赖编号：0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "notification_retries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "type",
            sa.Enum(
                "reservation_confirmed",
                "checkin_reminder",
                "violation",
                "maintenance",
                "system",
                "temp_leave",
                name="retry_notification_type",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False, unique=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=False),
        sa.Column("last_error", sa.Text()),
    )
    op.create_index("ix_notification_retries_due", "notification_retries", ["next_attempt_at"])


def downgrade() -> None:
    op.drop_table("notification_retries")
