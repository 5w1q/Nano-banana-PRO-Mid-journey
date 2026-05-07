import io
import time
from typing import ClassVar

from PIL import Image, ImageDraw

from app.models.job import Job, JobType, ProviderKind
from app.services.providers.base import ImageProvider, PollResult, SubmitResult


class MockProvider(ImageProvider):
    _tick: ClassVar[dict[str, int]] = {}

    def __init__(self, kind: ProviderKind) -> None:
        self.kind = kind

    def submit(self, job: Job) -> SubmitResult:
        eid = f"mock-{job.id}-{int(time.time() * 1000)}"
        self._tick[eid] = 0
        return SubmitResult(external_job_id=eid)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        n = self._tick.get(external_job_id, 0) + 1
        self._tick[external_job_id] = n
        if job.job_type == JobType.reverse_image:
            return PollResult(
                done=True,
                progress=1.0,
                image_bytes=None,
                mime=None,
                image_url=None,
                error=None,
            )
        if n < 2:
            return PollResult(done=False, progress=min(0.15 * n, 0.9), image_bytes=None, mime=None, image_url=None, error=None)
        w, h = 512, 512
        if job.aspect_ratio:
            try:
                a, b = job.aspect_ratio.split(":")
                aw, ah = int(a), int(b)
                h = int(w * ah / aw)
            except Exception:
                pass
        im = Image.new("RGB", (w, h), color=(40, 80, 120))
        d = ImageDraw.Draw(im)
        d.text((20, 20), f"mock-{self.kind.value}", fill=(255, 255, 0))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        data = buf.getvalue()
        return PollResult(done=True, progress=1.0, image_bytes=data, mime="image/png", image_url=None, error=None)
