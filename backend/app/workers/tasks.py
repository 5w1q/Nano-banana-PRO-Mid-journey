import io
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

from PIL import Image
from sqlalchemy import update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import get_settings
from app.db import SessionLocal
from app.models.job import Job, JobStatus, JobType, ProviderKind
from app.models.job_asset import JobAsset, JobAssetKind
from app.services import events
from app.services.images import make_thumbnail_webp, read_dimensions
from app.services.openai_compat import caption_image, optimize_prompt
from app.services.providers.base import PollResult
from app.services.providers.factory import get_provider
from app.services.providers.midjourney import MidjourneyHttpProvider
from app.services.providers.gpt_image_2 import SYNC_ID_GPT_IMAGE_2, SYNC_ID_GPT_IMAGE_2_MAX
from app.services.providers.nano_lcon_gemini import SYNC_ID_LITE, SYNC_ID_MAX
from app.services.storage import get_bytes, new_result_key, put_bytes
from app.services.storage_quota import storage_quota_bytes, user_storage_used_bytes
from app.workers.celery_app import celery_app


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _queue_wait_seconds(job: Job) -> float | None:
    """Celery 实际开始处理相对任务创建时间（用于排查「入队后很久才 Task received」）。"""
    try:
        ca = job.created_at
        if ca is None:
            return None
        if ca.tzinfo is None:
            ca = ca.replace(tzinfo=timezone.utc)
        return max(0.0, (_utcnow() - ca).total_seconds())
    except Exception:
        return None


def _notify(db: Session, job: Job) -> None:
    db.refresh(job)
    events.publish_user_event(
        job.user_id,
        {
            "type": "job_update",
            "job_id": job.id,
            "status": job.status.value,
            "progress": job.progress,
        },
    )


def _guess_mime(data: bytes) -> str:
    try:
        with Image.open(io.BytesIO(data)) as im:
            fmt = im.format
            mime_map = getattr(Image, "MIME", {})
            if fmt and isinstance(mime_map, dict) and fmt in mime_map:
                return str(mime_map[fmt])
    except Exception:
        pass
    return "image/png"


def _ext_for_mime(mime: str) -> str:
    m = mime.lower()
    if "jpeg" in m or "jpg" in m:
        return "jpg"
    if "webp" in m:
        return "webp"
    if "gif" in m:
        return "gif"
    return "png"


logger = logging.getLogger(__name__)

_LCON_SYNC_POLL_IDS = frozenset({SYNC_ID_LITE, SYNC_ID_MAX, SYNC_ID_GPT_IMAGE_2, SYNC_ID_GPT_IMAGE_2_MAX})


def _lcon_poll_in_worker_thread(job_id: int, external_job_id: str, provider) -> PollResult:
    """在子线程内使用**独立** ORM Session 调用 ``poll``。

    主线程同一 Session 会周期性 ``commit`` 写进度；不能把绑定该 Session 的 ``Job`` 实例
    传给子线程，否则会触发 ``concurrent operations are not permitted``（sqlalchemy isce）。
    """
    db2 = SessionLocal()
    try:
        job2 = db2.get(Job, job_id)
        if job2 is None:
            return PollResult(True, 0.0, None, None, None, "任务不存在")
        return provider.poll(external_job_id, job2)
    finally:
        db2.close()


def _poll_lcon_sync_with_progress_heartbeat(
    *,
    db: Session,
    job_id: int,
    job: Job,
    provider,
    external_job_id: str,
    start: float,
    settings,
) -> PollResult:
    """Lcon ``generateContent`` 在 ``poll`` 内同步阻塞数分钟；主线程周期性写库以推送真实「进行中」进度。

    进度为基于耗时的平滑估计（上游无分阶段回调），避免界面长期卡在 5%。
    """
    ex = ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(_lcon_poll_in_worker_thread, job_id, external_job_id, provider)
    try:
        r = (job.resolution or "2k").strip().lower()
        tau = 280.0 if r == "4k" else 140.0
        interval = max(0.5, min(3.0, float(settings.job_poll_interval_sec)))
        while not fut.done():
            db.refresh(job)
            # 用户已取消：不再推高进度，避免界面像仍在生成；上游线程仍须跑完一次才能释放
            if job.status != JobStatus.cancelled:
                elapsed = time.monotonic() - start
                time_floor = min(0.42, 0.05 + elapsed / 900.0)
                synthetic = 0.05 + 0.88 * (1.0 - math.exp(-elapsed / tau))
                target = min(max(synthetic, time_floor), 0.97)
                if job.progress < target - 1e-6:
                    job.progress = target
                    db.commit()
                    _notify(db, job)
            time.sleep(interval)
        try:
            return fut.result()
        except Exception as e:
            logger.exception("sync Lcon poll thread failed job_id=%s", job_id)
            return PollResult(True, 0.0, None, None, None, str(e))
    finally:
        ex.shutdown(wait=True)


@celery_app.task(name="process_job", max_retries=3)
def process_job(job_id: int) -> None:
    logger.info("process_job celery task begin job_id=%s", job_id)
    settings = get_settings()
    db = SessionLocal()
    try:
        job = db.query(Job).filter(Job.id == job_id).first()
        if job is None:
            pu = urlparse(settings.database_url)
            logger.warning(
                "process_job job_id=%s skipped: no row in DB (stale message or API/Worker 使用不同 DATABASE_URL)。"
                "worker 当前连库 host=%s path=%s",
                job_id,
                pu.hostname or "?",
                (pu.path or "").strip("/") or "?",
            )
            return
        if job.status in (JobStatus.cancelled, JobStatus.succeeded, JobStatus.failed, JobStatus.paused):
            logger.warning(
                "process_job job_id=%s skipped: status=%s (not queued; often stale Celery message after restart)",
                job_id,
                job.status.value,
            )
            return

        claimed = db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.queued)
            .values(status=JobStatus.running, progress=0.05)
        ).rowcount
        db.commit()
        if claimed == 0:
            db.refresh(job)
            logger.warning(
                "process_job job_id=%s skipped: CAS claim lost (rowcount=0), current_status=%s — "
                "usually duplicate message in broker queue while job already running/done",
                job_id,
                job.status.value,
            )
            return
        job = db.query(Job).filter(Job.id == job_id).first()
        if job is None:
            logger.warning("process_job job_id=%s missing row after successful claim", job_id)
            return
        qw = _queue_wait_seconds(job)
        logger.info(
            "process_job job_id=%s claimed, entering provider pipeline queue_wait_s=%s",
            job_id,
            f"{qw:.1f}" if qw is not None else "?",
        )
        _notify(db, job)

        if job.job_type == JobType.reverse_image:
            keys = job.payload.get("upload_keys") or []
            if not keys:
                job.status = JobStatus.failed
                job.error_message = "missing upload"
                db.commit()
                _notify(db, job)
                return
            data = get_bytes(keys[0])
            mime = _guess_mime(data)
            try:
                if job.provider != ProviderKind.midjourney:
                    job.status = JobStatus.failed
                    job.error_message = "反推提示词仅支持 Midjourney"
                    db.commit()
                    _notify(db, job)
                    return
                mj = get_provider(ProviderKind.midjourney)
                if isinstance(mj, MidjourneyHttpProvider):
                    text = mj.describe_image_to_prompt(data, mime)
                else:
                    text = caption_image(data, mime)
            except Exception as e:
                job.status = JobStatus.failed
                job.error_message = str(e)
                db.commit()
                _notify(db, job)
                return
            job.result_text = text
            job.progress = 1.0
            job.status = JobStatus.succeeded
            db.commit()
            _notify(db, job)
            return

        if job.job_type == JobType.shorten:
            original = (job.prompt_original or "").strip()
            if not original:
                job.status = JobStatus.failed
                job.error_message = "缺少待精简的提示词"
                db.commit()
                _notify(db, job)
                return
            try:
                if job.provider != ProviderKind.midjourney:
                    job.status = JobStatus.failed
                    job.error_message = "提示词精简仅支持 Midjourney"
                    db.commit()
                    _notify(db, job)
                    return
                mj = get_provider(ProviderKind.midjourney)
                if not isinstance(mj, MidjourneyHttpProvider):
                    job.status = JobStatus.failed
                    job.error_message = "当前 Midjourney 提供方不支持提示词精简"
                    db.commit()
                    _notify(db, job)
                    return
                text = mj.shorten_prompt_text(original)
            except Exception as e:
                job.status = JobStatus.failed
                job.error_message = str(e)
                db.commit()
                _notify(db, job)
                return
            job.prompt_submitted = original
            job.result_text = text
            job.progress = 1.0
            job.status = JobStatus.succeeded
            db.commit()
            _notify(db, job)
            return

        if job.job_type == JobType.mj_change:
            submitted = (job.prompt_original or "").strip()
            job.prompt_submitted = submitted or None
            db.commit()
        else:
            original = job.prompt_original or ""
            submitted = original
            keys = list(job.payload.get("upload_keys") or [])
            ref_img2img = keys and job.job_type in (JobType.image_to_image, JobType.multi_image, JobType.blend)
            skip_opt_for_ref = (
                ref_img2img
                and job.provider in (
                    ProviderKind.nano,
                    ProviderKind.nano_max,
                    ProviderKind.gpt_image_2,
                    ProviderKind.gpt_image_2_max,
                )
                and not get_settings().nano_optimize_prompt_when_reference_images
            )
            if job.optimize_prompt and original.strip() and not skip_opt_for_ref:
                try:
                    submitted = optimize_prompt(original)
                except Exception:
                    submitted = original
            elif skip_opt_for_ref and job.optimize_prompt and original.strip():
                logger.info(
                    "process_job job_id=%s skip optimize_prompt (nano/nano_max + reference images); "
                    "set NANO_OPTIMIZE_PROMPT_WHEN_REFERENCE_IMAGES=true to force optimize",
                    job_id,
                )
            job.prompt_submitted = submitted
            db.commit()

        provider = get_provider(job.provider)
        sub = provider.submit(job)
        job.external_job_id = sub.external_job_id
        if getattr(sub, "user_notice", None):
            job.payload = {**(job.payload or {}), "mj_user_notice": sub.user_notice}
            flag_modified(job, "payload")
        db.commit()
        _notify(db, job)

        start = time.monotonic()
        poll_n = 0
        while True:
            db.refresh(job)
            if job.status == JobStatus.cancelled:
                provider.cancel(sub.external_job_id)
                _notify(db, job)
                return
            if sub.external_job_id in _LCON_SYNC_POLL_IDS:
                pr = _poll_lcon_sync_with_progress_heartbeat(
                    db=db,
                    job_id=job_id,
                    job=job,
                    provider=provider,
                    external_job_id=sub.external_job_id,
                    start=start,
                    settings=settings,
                )
            else:
                pr = provider.poll(sub.external_job_id, job)
            db.refresh(job)
            if job.status == JobStatus.cancelled:
                provider.cancel(sub.external_job_id)
                _notify(db, job)
                return
            poll_n += 1
            elapsed = time.monotonic() - start
            raw_e = getattr(pr, "error", None)
            if raw_e is None:
                err_msg = ""
            elif isinstance(raw_e, str):
                err_msg = raw_e.strip()
            else:
                err_msg = str(raw_e).strip()

            # 终态须先于「假进度」写库：否则同步长请求返回失败时，会先 commit 一次 running+进度再 failed，前端易短暂误判
            if pr.done:
                if err_msg:
                    job.status = JobStatus.failed
                    job.error_message = err_msg
                    job.progress = 1.0
                    db.commit()
                    _notify(db, job)
                    logger.info(
                        "process_job job_id=%s terminal failed poll#%s elapsed=%.0fs err=%s",
                        job_id,
                        poll_n,
                        elapsed,
                        err_msg[:400],
                    )
                    return
                if pr.image_bytes or pr.images:
                    parts: list[tuple[bytes, str]] = list(pr.images) if pr.images else []
                    if pr.image_bytes and not pr.images:
                        parts = [(pr.image_bytes, pr.mime or "image/png")]
                    planned: list[tuple[bytes, str, bytes, int | None, int | None]] = []
                    planned_need = 0
                    for raw, mime in parts:
                        mime = mime or "image/png"
                        thumb_raw, tw, th = make_thumbnail_webp(raw)
                        planned_need += len(raw) + len(thumb_raw)
                        planned.append((raw, mime, thumb_raw, tw, th))
                    used = user_storage_used_bytes(db, job.user_id)
                    quota = storage_quota_bytes()
                    if used + planned_need > quota:
                        job.status = JobStatus.failed
                        job.error_message = (
                            "存储空间已满（每用户 "
                            f"{quota // (1024 * 1024 * 1024)}GB），请在「存储空间 → 查看」中删除部分图片后重试。"
                        )
                        job.progress = 1.0
                        db.commit()
                        _notify(db, job)
                        return
                    for idx, (raw, mime, thumb_raw, tw, th) in enumerate(planned):
                        mime = mime or "image/png"
                        w, h = read_dimensions(raw)
                        if idx == 0:
                            job.actual_width = w
                            job.actual_height = h
                        rkey = new_result_key(job.user_id, _ext_for_mime(mime))
                        put_bytes(rkey, raw, mime)
                        tkey = rkey.rsplit(".", 1)[0] + "_thumb.webp"
                        put_bytes(tkey, thumb_raw, "image/webp")
                        ra = JobAsset(
                            job_id=job.id,
                            kind=JobAssetKind.result,
                            storage_key=rkey,
                            mime=mime,
                            width=w,
                            height=h,
                            bytes_size=len(raw),
                        )
                        ta = JobAsset(
                            job_id=job.id,
                            kind=JobAssetKind.thumb,
                            storage_key=tkey,
                            mime="image/webp",
                            width=tw,
                            height=th,
                            bytes_size=len(thumb_raw),
                        )
                        db.add(ra)
                        db.add(ta)
                    job.status = JobStatus.succeeded
                    job.progress = 1.0
                    db.commit()
                    _notify(db, job)
                    return
                job.status = JobStatus.failed
                job.error_message = err_msg or "empty result"
                job.progress = 1.0
                db.commit()
                _notify(db, job)
                logger.info(
                    "process_job job_id=%s terminal empty poll#%s elapsed=%.0fs",
                    job_id,
                    poll_n,
                    elapsed,
                )
                return

            # 仍未完成：更新展示进度并休眠后继续轮询
            if sub.external_job_id in _LCON_SYNC_POLL_IDS:
                time_floor = min(0.42, 0.05 + elapsed / 900.0)
            else:
                time_floor = min(0.93, 0.02 + (1.0 - math.exp(-elapsed / 58.0)) * 0.91)
            job.progress = min(max(pr.progress, job.progress, time_floor), 0.99)
            db.commit()
            _notify(db, job)
            if poll_n == 1 or poll_n % 15 == 0:
                logger.info(
                    "process_job job_id=%s external_id=%s poll#%s elapsed=%.0fs pr.done=%s pr.progress=%.2f "
                    "committed_progress=%.2f err=%s",
                    job_id,
                    sub.external_job_id,
                    poll_n,
                    elapsed,
                    pr.done,
                    pr.progress,
                    job.progress,
                    (pr.error or "")[:200],
                )
            if time.monotonic() - start > settings.job_max_wait_sec:
                job.status = JobStatus.failed
                job.error_message = "timeout waiting for provider"
                db.commit()
                _notify(db, job)
                return
            sleep_sec = float(settings.job_poll_interval_sec)
            if job.provider == ProviderKind.midjourney:
                mj_iv = float(getattr(settings, "mj_poll_interval_sec", 1.0) or 1.0)
                sleep_sec = max(0.25, min(4.0, mj_iv))
            time.sleep(sleep_sec)
    except Exception as e:
        db.rollback()
        job = db.query(Job).filter(Job.id == job_id).first()
        if job:
            job.status = JobStatus.failed
            job.error_message = str(e)
            db.commit()
            _notify(db, job)
        raise
    finally:
        db.close()


def enqueue_process_job(job_id: int) -> str:
    """提交 Celery 任务并打日志，便于排查「本机 Worker 无 Task received」。"""
    ar = process_job.delay(job_id)
    s = get_settings()
    # WARNING：默认 uvicorn 下部分环境 root=WARNING，INFO 看不到入队行
    logger.warning(
        "enqueued process_job job_id=%s celery_task_id=%s broker=%s queue=%s",
        job_id,
        ar.id,
        s.celery_broker_url,
        celery_app.conf.task_default_queue,
    )
    return str(ar.id)
