"""Legacy generic Nano HTTP adapter (non-Grsai). Use provider_mode_nano=http_legacy."""

import httpx

from app.config import get_settings
from app.models.job import Job, ProviderKind
from app.services.providers.base import ImageProvider, PollResult, SubmitResult


class NanoHttpProvider(ImageProvider):
    """Generic JSON API: POST {base}/tasks -> {id}; GET {base}/tasks/{id} -> {status,progress,result_url|image_base64,error}."""

    kind = ProviderKind.nano

    def submit(self, job: Job) -> SubmitResult:
        s = get_settings()
        base = s.nano_base_url.rstrip("/")
        if not base:
            raise RuntimeError("NANO_BASE_URL not set")
        url = f"{base}/tasks"
        headers = {"Authorization": f"Bearer {s.nano_api_key}"} if s.nano_api_key else {}
        body = self.build_request_body(job)
        with httpx.Client(timeout=60.0) as client:
            r = client.post(url, json=body, headers=headers)
            r.raise_for_status()
            data = r.json()
        ext_id = str(data.get("id") or data.get("task_id") or data.get("job_id"))
        return SubmitResult(external_job_id=ext_id)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        s = get_settings()
        base = s.nano_base_url.rstrip("/")
        url = f"{base}/tasks/{external_job_id}"
        headers = {"Authorization": f"Bearer {s.nano_api_key}"} if s.nano_api_key else {}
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
                import base64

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
        base = s.nano_base_url.rstrip("/")
        if not base:
            return False
        url = f"{base}/tasks/{external_job_id}/cancel"
        headers = {"Authorization": f"Bearer {s.nano_api_key}"} if s.nano_api_key else {}
        try:
            with httpx.Client(timeout=30.0) as client:
                r = client.post(url, headers=headers)
                return r.status_code < 400
        except Exception:
            return False
