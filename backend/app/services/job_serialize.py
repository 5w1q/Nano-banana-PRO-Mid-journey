from datetime import datetime

from app.models.job import Job
from app.models.job_asset import JobAsset
from app.schemas.jobs import JobAssetOut, JobOut


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        return dt.isoformat() + "Z"
    return dt.isoformat()


def asset_out(job_id: int, a: JobAsset) -> JobAssetOut:
    # 同源 API 拉流，避免浏览器直连 MinIO 预签名（跨域 / 端口 / 防火墙问题）；<img> 用 ?token= 见 deps
    url = f"/api/jobs/{job_id}/assets/{a.id}/file"
    return JobAssetOut(
        id=a.id,
        kind=a.kind.value,
        storage_key=a.storage_key,
        mime=a.mime,
        width=a.width,
        height=a.height,
        bytes_size=a.bytes_size,
        download_url=url,
    )


def job_out(job: Job) -> JobOut:
    assets = [asset_out(job.id, a) for a in sorted(job.assets, key=lambda x: x.id)]
    return JobOut(
        id=job.id,
        provider=job.provider,
        job_type=job.job_type,
        status=job.status,
        progress=job.progress,
        external_job_id=job.external_job_id,
        prompt_original=job.prompt_original,
        prompt_submitted=job.prompt_submitted,
        optimize_prompt=job.optimize_prompt,
        aspect_ratio=job.aspect_ratio,
        resolution=job.resolution,
        actual_width=job.actual_width,
        actual_height=job.actual_height,
        result_text=job.result_text,
        error_message=job.error_message,
        payload=job.payload or {},
        created_at=_iso(job.created_at),
        updated_at=_iso(job.updated_at),
        assets=assets,
    )
