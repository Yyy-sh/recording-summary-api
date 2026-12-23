"""initial schema: recordings and tasks

Revision ID: 0001
Revises:
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "recordings",
        sa.Column("id", mysql.CHAR(36), primary_key=True),
        sa.Column("original_name", sa.String(255), nullable=False),
        sa.Column("storage_key", sa.String(100), nullable=False),
        sa.Column("size_bytes", mysql.BIGINT(unsigned=True), nullable=False),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.UniqueConstraint("storage_key", name="uq_recordings_storage_key"),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_index("ix_recordings_created_at_id", "recordings", ["created_at", "id"])

    op.create_table(
        "tasks",
        sa.Column("id", mysql.CHAR(36), primary_key=True),
        sa.Column(
            "recording_id",
            mysql.CHAR(36),
            sa.ForeignKey("recordings.id", ondelete="CASCADE", name="fk_tasks_recording_id"),
            nullable=False,
        ),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("attempt", mysql.INTEGER(unsigned=True), nullable=False, server_default="1"),
        sa.Column("transcript", sa.Text(), nullable=True),
        sa.Column("summary_result", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("failed_stage", sa.String(20), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(255), nullable=True),
        sa.Column("created_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("updated_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("queued_at", mysql.DATETIME(fsp=6), nullable=False),
        sa.Column("finished_at", mysql.DATETIME(fsp=6), nullable=True),
        sa.UniqueConstraint("recording_id", name="uq_tasks_recording_id"),
        sa.CheckConstraint(
            "status IN ('pending','transcribing','summarizing','done','failed')",
            name="ck_tasks_status",
        ),
        mysql_engine="InnoDB",
        mysql_charset="utf8mb4",
    )
    op.create_index("ix_tasks_status_queued_at_id", "tasks", ["status", "queued_at", "id"])


def downgrade() -> None:
    op.drop_index("ix_tasks_status_queued_at_id", table_name="tasks")
    op.drop_table("tasks")
    op.drop_index("ix_recordings_created_at_id", table_name="recordings")
    op.drop_table("recordings")
