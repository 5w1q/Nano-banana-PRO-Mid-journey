"""按用户统计对象存储占用（JobAsset 含成图 + 缩略图），并与配额对比。"""

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.job import Job
from app.models.job_asset import JobAsset


def storage_quota_bytes() -> int:
    return int(get_settings().storage_quota_bytes)


def user_storage_used_bytes(db: Session, user_id: int) -> int:
    q = (
        db.query(func.coalesce(func.sum(JobAsset.bytes_size), 0))
        .join(Job, Job.id == JobAsset.job_id)
        .filter(Job.user_id == user_id)
    )
    return int(q.scalar() or 0)


def thumb_storage_key_for_result(result_key: str) -> str:
    return result_key.rsplit(".", 1)[0] + "_thumb.webp"
