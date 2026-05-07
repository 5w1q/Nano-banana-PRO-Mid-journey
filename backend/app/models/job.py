import enum
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import DateTime, Enum, Float, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class JobStatus(str, enum.Enum):
    queued = "queued"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"
    paused = "paused"


class JobType(str, enum.Enum):
    text_to_image = "text_to_image"
    image_to_image = "image_to_image"
    multi_image = "multi_image"
    reverse_image = "reverse_image"
    # Midjourney：Lcon ``POST /mj/submit/blend``（与 Imagine 垫图/多垫图不同）
    blend = "blend"
    # Midjourney：Lcon ``POST /mj/submit/shorten``（提示词精简）
    shorten = "shorten"
    # Midjourney：Lcon ``POST /mj/submit/modal``（局部重绘：mask + prompt + 上游 taskId）
    inpaint = "inpaint"
    # Midjourney：宫格后续；优先 ``POST /mj/submit/action``（customId），否则 ``POST /mj/submit/change``
    mj_change = "mj_change"


class ProviderKind(str, enum.Enum):
    nano = "nano"
    nano_max = "nano_max"
    midjourney = "midjourney"
    gpt_image_2 = "gpt_image_2"
    gpt_image_2_max = "gpt_image_2_max"


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    provider: Mapped[ProviderKind] = mapped_column(Enum(ProviderKind, name="provider_kind"))
    job_type: Mapped[JobType] = mapped_column(Enum(JobType, name="job_type"))
    status: Mapped[JobStatus] = mapped_column(Enum(JobStatus, name="job_status"), index=True)
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    external_job_id: Mapped[str | None] = mapped_column(String(512), nullable=True)

    prompt_original: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_submitted: Mapped[str | None] = mapped_column(Text, nullable=True)
    optimize_prompt: Mapped[bool] = mapped_column(default=False)

    aspect_ratio: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(16), nullable=True)

    actual_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_height: Mapped[int | None] = mapped_column(Integer, nullable=True)

    result_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=lambda: {})

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    user = relationship("User", back_populates="jobs")
    assets = relationship("JobAsset", back_populates="job", cascade="all, delete-orphan")
