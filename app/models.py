import uuid
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, ForeignKey, Index, JSON, String, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

TASK_STATUSES = ("pending", "transcribing", "summarizing", "done", "failed")


def new_uuid() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    # 数据库统一存 UTC 的 naive DATETIME，API 输出时再补 Z。
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Recording(Base):
    __tablename__ = "recordings"
    __table_args__ = (
        Index("ix_recordings_created_at_id", "created_at", "id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = mapped_column(mysql.CHAR(36), primary_key=True, default=new_uuid)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    size_bytes: Mapped[int] = mapped_column(mysql.BIGINT(unsigned=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        mysql.DATETIME(fsp=6), nullable=False, default=utcnow
    )

    task: Mapped["Task"] = relationship(
        back_populates="recording",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','transcribing','summarizing','done','failed')",
            name="ck_tasks_status",
        ),
        Index("ix_tasks_status_queued_at_id", "status", "queued_at", "id"),
        {"mysql_engine": "InnoDB", "mysql_charset": "utf8mb4"},
    )

    id: Mapped[str] = mapped_column(mysql.CHAR(36), primary_key=True, default=new_uuid)
    recording_id: Mapped[str] = mapped_column(
        mysql.CHAR(36),
        ForeignKey("recordings.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", server_default="pending"
    )
    attempt: Mapped[int] = mapped_column(
        mysql.INTEGER(unsigned=True), nullable=False, default=1, server_default="1"
    )
    transcript: Mapped[str | None] = mapped_column(Text, nullable=True)
    # none_as_null=True：Python None 存成 SQL NULL，而不是 JSON 的 'null'。
    summary_result: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    failed_stage: Mapped[str | None] = mapped_column(String(20), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        mysql.DATETIME(fsp=6), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        mysql.DATETIME(fsp=6), nullable=False, default=utcnow, onupdate=utcnow
    )
    queued_at: Mapped[datetime] = mapped_column(
        mysql.DATETIME(fsp=6), nullable=False, default=utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(mysql.DATETIME(fsp=6), nullable=True)

    recording: Mapped[Recording] = relationship(back_populates="task")
