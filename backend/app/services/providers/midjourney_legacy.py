"""Legacy generic MJ HTTP adapter (custom base paths)."""

from __future__ import annotations

import base64

import httpx

from app.config import get_settings
from app.models.job import Job, JobType, ProviderKind
from app.services.credential_pool import next_mj_api_key
from app.services.providers.base import ImageProvider, PollResult, SubmitResult


class MidjourneyLegacyHttpProvider(ImageProvider):
    kind = ProviderKind.midjourney

    def submit(self, job: Job) -> SubmitResult:
        if job.job_type in (JobType.blend, JobType.mj_change):
            raise RuntimeError(
                "混图 / 宫格 Change 需使用 LconAI 线路：请将 PROVIDER_MODE_MJ 设为 mock 或 midapi（勿用 http_legacy）"
            )
        s = get_settings()
        base = s.mj_base_url.rstrip("/")
        if not base:
            raise RuntimeError("MJ_BASE_URL not set")
        url = f"{base}/tasks"
        api_key = next_mj_api_key()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        body = self.build_request_body(job)
        body["model"] = "midjourney-v7"
        with httpx.Client(timeout=60.0) as client:
            r = client.post(url, json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
        ext_id = str(data.get("id") or data.get("task_id") or data.get("job_id"))
        return SubmitResult(external_job_id=ext_id)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        s = get_settings()
        base = s.mj_base_url.rstrip("/")
        url = f"{base}/tasks/{external_job_id}"
        api_key = next_mj_api_key()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        with httpx.Client(timeout=60.0) as client:
            r = client.get(url, headers=headers)
            r.raise_for_status()
            data = r.json()
        status = str(data.get("status", "")).lower()
        progress = float(data.get("progress", 0) or 0)
        err = data.get("error") or data.get("message")
        if status in ("failed", "error"):
            return PollResult(True, progress, None, None, None, str(err or "failed"))
        if status in ("succeeded", "completed", "success") or data.get("done"):
            b64 = data.get("image_base64")
            if b64:
                raw = base64.b64decode(b64)
                return PollResult(True, 1.0, raw, data.get("mime") or "image/png", None, None)
            url_img = data.get("result_url") or data.get("image_url")
            if url_img:
                with httpx.Client(timeout=120.0) as c2:
                    ir = c2.get(url_img)
                    ir.raise_for_status()
                    return PollResult(True, 1.0, ir.content, ir.headers.get("content-type", "image/png"), None, None)
            return PollResult(True, 1.0, None, None, None, "no image in response")
        return PollResult(False, progress, None, None, None, None)

    def cancel(self, external_job_id: str) -> bool:
        s = get_settings()
        base = s.mj_base_url.rstrip("/")
        if not base:
            return False
        url = f"{base}/tasks/{external_job_id}/cancel"
        api_key = next_mj_api_key()
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        try:
            with httpx.Client(timeout=30.0) as client:
                r = client.post(url, headers=headers)
                return r.status_code < 400
        except Exception:
            return False
