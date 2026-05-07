from dataclasses import dataclass
from typing import Any

from app.models.job import Job, JobType, ProviderKind


@dataclass
class SubmitResult:
    external_job_id: str
    # Midjourney 扩图等：/mj/submit/modal 未 HTTP 200 时给前端的可展示说明（由 Worker 写入 job.payload.mj_user_notice）
    user_notice: str | None = None


@dataclass
class PollResult:
    done: bool
    progress: float
    image_bytes: bytes | None
    mime: str | None
    image_url: str | None
    error: str | None
    # 多张结果（如 MJ 四宫格各一张）；非空时 worker 优先写多条 result/thumb，忽略单张 image_bytes
    images: list[tuple[bytes, str]] | None = None


class ImageProvider:
    kind: ProviderKind

    def submit(self, job: Job) -> SubmitResult:
        raise NotImplementedError

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        raise NotImplementedError

    def cancel(self, external_job_id: str) -> bool:
        return False

    def build_request_body(self, job: Job) -> dict[str, Any]:
        uploads = job.payload.get("upload_keys") or []
        return {
            "prompt": job.prompt_submitted or "",
            "aspect_ratio": job.aspect_ratio,
            "resolution": job.resolution,
            "job_type": job.job_type.value,
            "upload_keys": uploads,
            "no_watermark": True,
        }
