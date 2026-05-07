from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.db import get_db
from app.deps import get_current_user
from app.models.job import Job
from app.models.job_asset import JobAsset, JobAssetKind
from app.models.user import User
from app.schemas.storage import StorageImageItemOut, StorageSummaryOut
from app.services.job_serialize import asset_out
from app.services.storage import delete_key
from app.services.storage_quota import storage_quota_bytes, thumb_storage_key_for_result, user_storage_used_bytes

router = APIRouter(prefix="/storage", tags=["storage"])


def _iso(dt) -> str:
    if dt is None:
        return ""
    if getattr(dt, "tzinfo", None) is None:
        return dt.isoformat() + "Z"
    return dt.isoformat()


@router.get("", response_model=StorageSummaryOut)
def get_storage_summary(
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    limit: int = Query(48, ge=0, le=200, description="每页条数；0 表示只返回用量与总数，不查成图列表"),
    offset: int = Query(0, ge=0, le=100_000),
) -> StorageSummaryOut:
    response.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
    quota = storage_quota_bytes()
    used = user_storage_used_bytes(db, user.id)
    ratio = min(1.0, used / quota) if quota > 0 else 0.0

    items_total = int(
        db.query(func.count(JobAsset.id))
        .join(Job, Job.id == JobAsset.job_id)
        .filter(Job.user_id == user.id, JobAsset.kind == JobAssetKind.result)
        .scalar()
        or 0
    )

    if limit == 0:
        return StorageSummaryOut(
            quota_bytes=quota,
            used_bytes=used,
            used_ratio=ratio,
            items=[],
            items_total=items_total,
            offset=0,
            limit=0,
            has_more=False,
        )

    results = (
        db.query(JobAsset)
        .options(joinedload(JobAsset.job))
        .join(Job, Job.id == JobAsset.job_id)
        .filter(Job.user_id == user.id, JobAsset.kind == JobAssetKind.result)
        .order_by(JobAsset.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    items: list[StorageImageItemOut] = []
    for ra in results:
        job = ra.job
        tkey = thumb_storage_key_for_result(ra.storage_key)
        ta = (
            db.query(JobAsset)
            .filter(JobAsset.job_id == ra.job_id, JobAsset.storage_key == tkey, JobAsset.kind == JobAssetKind.thumb)
            .first()
        )
        br = int(ra.bytes_size or 0)
        bt = int(ta.bytes_size or 0) if ta else 0
        ao = asset_out(ra.job_id, ra)
        thumb_url = (asset_out(ra.job_id, ta).download_url or ao.download_url or "") if ta else (ao.download_url or "")
        submitted = (job.prompt_submitted or "").strip() if job else ""
        original = (job.prompt_original or "").strip() if job else ""
        prompt_text = submitted or original or None
        items.append(
            StorageImageItemOut(
                job_id=ra.job_id,
                asset_id=ra.id,
                mime=ra.mime or "image/png",
                width=ra.width,
                height=ra.height,
                bytes_result=br,
                bytes_thumb=bt,
                bytes_total=br + bt,
                created_at=_iso(ra.created_at),
                download_url=ao.download_url or "",
                thumb_download_url=thumb_url,
                provider=job.provider.value if job else "nano",
                job_type=job.job_type.value if job else "text_to_image",
                prompt_text=prompt_text,
                resolution=job.resolution if job else None,
                aspect_ratio=job.aspect_ratio if job else None,
            )
        )

    has_more = offset + len(items) < items_total
    return StorageSummaryOut(
        quota_bytes=quota,
        used_bytes=used,
        used_ratio=ratio,
        items=items,
        items_total=items_total,
        offset=offset,
        limit=limit,
        has_more=has_more,
    )


@router.delete("/assets/{asset_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_stored_image(
    asset_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    """删除一张成图及其缩略图（仅 `kind=result` 的 asset_id）。"""
    ra = (
        db.query(JobAsset)
        .join(Job, Job.id == JobAsset.job_id)
        .filter(JobAsset.id == asset_id, Job.user_id == user.id)
        .first()
    )
    if ra is None:
        raise HTTPException(404, "asset not found")
    if ra.kind != JobAssetKind.result:
        raise HTTPException(400, "can only delete result images from storage")

    tkey = thumb_storage_key_for_result(ra.storage_key)
    ta = (
        db.query(JobAsset)
        .filter(
            JobAsset.job_id == ra.job_id,
            JobAsset.storage_key == tkey,
            JobAsset.kind == JobAssetKind.thumb,
        )
        .first()
    )

    try:
        delete_key(ra.storage_key)
    except Exception:
        pass
    if ta:
        try:
            delete_key(ta.storage_key)
        except Exception:
            pass
        db.delete(ta)
    db.delete(ra)
    db.commit()
