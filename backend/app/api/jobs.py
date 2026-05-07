import mimetypes
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from sqlalchemy.orm import Session, joinedload

from app.config import get_settings
from app.db import get_db
from app.deps import get_current_user, get_current_user_bearer_or_query
from app.models.job import Job, JobStatus, JobType, ProviderKind
from app.models.job_asset import JobAsset
from app.models.user import User
from app.schemas.jobs import (
    JobCreate,
    JobOut,
    MjFollowupScaleOptionsOut,
    MjVaryStyleOptionsOut,
    MjVaryStyleSlotOut,
    MjZoomOutCustomIdOut,
    MjZoomQuickOptionsOut,
    MjPanOptionsOut,
)
from app.services import events
from app.services.circuit_breaker import is_open
from app.services.job_serialize import job_out
from app.services.job_validation import validate_job_create
from app.services.rate_limit import check_global_per_second, check_user_minute
from app.services.providers.factory import get_provider
from app.services.providers.midjourney import MidjourneyHttpProvider
from app.services.storage import delete_key, get_bytes
from app.workers.tasks import enqueue_process_job

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _normalize_merged_img2img(body: JobCreate) -> JobCreate:
    """界面「图生图 / 垫图」合并多图：≥2 张参考图在存储与校验上等价于原 ``multi_image``（Midjourney Imagine 多垫图）。"""
    if body.job_type == JobType.image_to_image and len(body.upload_keys) >= 2:
        return body.model_copy(update={"job_type": JobType.multi_image})
    return body


@router.post("", response_model=JobOut)
def create_job(
    body: JobCreate,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> JobOut:
    s = get_settings()
    check_global_per_second("jobs", s.rate_limit_global_jobs_per_second)
    check_user_minute("jobs", user.id, s.rate_limit_jobs_per_minute_per_user)
    body = _normalize_merged_img2img(body)
    validate_job_create(body)
    if body.provider == ProviderKind.midjourney and s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    if body.provider == ProviderKind.nano and s.provider_mode_nano == "grsai" and is_open("grsai"):
        raise HTTPException(status_code=503, detail="Nano 上游暂时熔断，请稍后重试")
    if body.provider == ProviderKind.nano and (s.provider_mode_nano or "").strip().lower() == "lcon" and is_open("nano_lcon"):
        raise HTTPException(status_code=503, detail="NanoBanana-Pro Lite（Lcon）上游暂时熔断，请稍后重试")
    if body.provider == ProviderKind.nano_max:
        nm = (s.provider_mode_nano_max or "").strip().lower()
        if nm == "mock":
            pass
        elif nm == "grsai":
            if is_open("grsai_max"):
                raise HTTPException(status_code=503, detail="NanoBanana-Pro Max（Grsai）上游暂时熔断，请稍后重试")
        else:
            if is_open("nano_max"):
                raise HTTPException(status_code=503, detail="NanoBanana-Pro Max（Lcon）上游暂时熔断，请稍后重试")
    if body.provider == ProviderKind.gpt_image_2:
        if (s.provider_mode_gpt_image_2 or "").strip().lower() != "mock" and is_open("gpt_image_2"):
            raise HTTPException(status_code=503, detail="GPT-Image-2-Lite 上游暂时熔断，请稍后重试")
    if body.provider == ProviderKind.gpt_image_2_max:
        if (s.provider_mode_gpt_image_2_max or "").strip().lower() != "mock" and is_open("gpt_image_2_max"):
            raise HTTPException(status_code=503, detail="GPT-Image-2-Max 上游暂时熔断，请稍后重试")
    db.refresh(user)
    payload: dict = {"upload_keys": list(body.upload_keys)}
    mid = (body.mj_modal_task_id or "").strip()
    if mid:
        payload["mj_modal_task_id"] = mid
    mod_int = (body.mj_modal_intent or "").strip()
    if mod_int in ("inpaint", "zoom"):
        payload["mj_modal_intent"] = mod_int
    if body.job_type == JobType.mj_change:
        payload["mj_change_task_id"] = (body.mj_change_task_id or "").strip()
        cidc = (body.mj_change_custom_id or "").strip()
        if cidc:
            payload["mj_change_custom_id"] = cidc
        else:
            payload["mj_change_action"] = (body.mj_change_action or "").strip().upper()
            if body.mj_change_index is not None:
                payload["mj_change_index"] = int(body.mj_change_index)
        if body.mj_custom_zoom_value is not None:
            payload["mj_custom_zoom_value"] = float(body.mj_custom_zoom_value)
        if body.mj_pan_direction is not None:
            payload["mj_pan_direction"] = str(body.mj_pan_direction).strip().lower()
    prompt_original = body.prompt
    if body.job_type == JobType.mj_change and not (prompt_original or "").strip():
        if (body.mj_change_custom_id or "").strip():
            if body.mj_custom_zoom_value is not None:
                prompt_original = f"自定义缩放 {body.mj_custom_zoom_value:g}"
            elif body.mj_pan_direction is not None:
                _pd = str(body.mj_pan_direction).strip().lower()
                _pan_zh = {"left": "向左", "right": "向右", "up": "向上", "down": "向下"}
                prompt_original = f"扩图 {_pan_zh.get(_pd, _pd)}"
            else:
                prompt_original = "将图片放大（二阶）"
        else:
            a = (body.mj_change_action or "").strip().upper()
            ix = body.mj_change_index
            corner = {1: "左上角", 2: "右上角", 3: "左下角", 4: "右下角"}
            if a == "REROLL":
                prompt_original = "重新生成 4 宫格"
            elif ix in (1, 2, 3, 4) and a == "UPSCALE":
                prompt_original = f"放大{corner[ix]}第 {ix} 张图"
            elif ix in (1, 2, 3, 4) and a == "VARIATION":
                prompt_original = f"基于{corner[ix]}第 {ix} 张图生成相似图"
            else:
                prompt_original = f"MJ {a}" + (f" #{ix}" if ix is not None else "")
    job = Job(
        user_id=user.id,
        provider=body.provider,
        job_type=body.job_type,
        status=JobStatus.paused if user.queue_paused else JobStatus.queued,
        progress=0.0,
        prompt_original=prompt_original,
        prompt_submitted=None,
        optimize_prompt=body.optimize_prompt,
        aspect_ratio=body.aspect_ratio,
        resolution=body.resolution
        if body.provider in (ProviderKind.nano, ProviderKind.nano_max, ProviderKind.gpt_image_2, ProviderKind.gpt_image_2_max)
        else None,
        payload=payload,
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    if not user.queue_paused:
        tid = enqueue_process_job(job.id)
        response.headers["X-Genimg-Celery-Enqueued"] = "1"
        response.headers["X-Genimg-Celery-Task-Id"] = tid
    else:
        response.headers["X-Genimg-Celery-Enqueued"] = "0"
        response.headers["X-Genimg-Celery-Skip"] = "queue_paused"
    return job_out(job)


@router.post("/from/{job_id}", response_model=JobOut)
def resubmit_from(
    job_id: int,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> JobOut:
    s = get_settings()
    check_global_per_second("jobs", s.rate_limit_global_jobs_per_second)
    check_user_minute("jobs", user.id, s.rate_limit_jobs_per_minute_per_user)
    old = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if old is None:
        raise HTTPException(404, "job not found")
    if old.status not in (JobStatus.failed, JobStatus.cancelled, JobStatus.paused):
        raise HTTPException(400, "can only resubmit failed, cancelled, or paused jobs")
    if old.provider == ProviderKind.midjourney and s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    if old.provider == ProviderKind.nano and s.provider_mode_nano == "grsai" and is_open("grsai"):
        raise HTTPException(status_code=503, detail="Nano 上游暂时熔断，请稍后重试")
    if old.provider == ProviderKind.nano and (s.provider_mode_nano or "").strip().lower() == "lcon" and is_open("nano_lcon"):
        raise HTTPException(status_code=503, detail="NanoBanana-Pro Lite（Lcon）上游暂时熔断，请稍后重试")
    if old.provider == ProviderKind.nano_max:
        nm = (s.provider_mode_nano_max or "").strip().lower()
        if nm == "mock":
            pass
        elif nm == "grsai":
            if is_open("grsai_max"):
                raise HTTPException(status_code=503, detail="NanoBanana-Pro Max（Grsai）上游暂时熔断，请稍后重试")
        else:
            if is_open("nano_max"):
                raise HTTPException(status_code=503, detail="NanoBanana-Pro Max（Lcon）上游暂时熔断，请稍后重试")
    if old.provider == ProviderKind.gpt_image_2:
        if (s.provider_mode_gpt_image_2 or "").strip().lower() != "mock" and is_open("gpt_image_2"):
            raise HTTPException(status_code=503, detail="GPT-Image-2-Lite 上游暂时熔断，请稍后重试")
    if old.provider == ProviderKind.gpt_image_2_max:
        if (s.provider_mode_gpt_image_2_max or "").strip().lower() != "mock" and is_open("gpt_image_2_max"):
            raise HTTPException(status_code=503, detail="GPT-Image-2-Max 上游暂时熔断，请稍后重试")
    db.refresh(user)
    job = Job(
        user_id=user.id,
        provider=old.provider,
        job_type=old.job_type,
        status=JobStatus.paused if user.queue_paused else JobStatus.queued,
        progress=0.0,
        prompt_original=old.prompt_original,
        prompt_submitted=None,
        optimize_prompt=old.optimize_prompt,
        aspect_ratio=old.aspect_ratio,
        resolution=old.resolution,
        payload=dict(old.payload or {}),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    if not user.queue_paused:
        tid = enqueue_process_job(job.id)
        response.headers["X-Genimg-Celery-Enqueued"] = "1"
        response.headers["X-Genimg-Celery-Task-Id"] = tid
    else:
        response.headers["X-Genimg-Celery-Enqueued"] = "0"
        response.headers["X-Genimg-Celery-Skip"] = "queue_paused"
    return job_out(job)


@router.get("", response_model=list[JobOut])
def list_jobs(
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0, le=50_000),
) -> list[JobOut]:
    response.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    jobs = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.user_id == user.id)
        .order_by(Job.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [job_out(j) for j in jobs]


@router.post("/{job_id}/enqueue-if-queued", response_model=JobOut)
def enqueue_if_still_queued(
    job_id: int,
    response: Response,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> JobOut:
    """任务长期停在 queued 时，可再发一次入队（幂等：认领时 CAS 只允许一个 Worker 执行）。"""
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    if job.status != JobStatus.queued:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"job is not queued (current={job.status.value})",
        )
    tid = enqueue_process_job(job_id)
    response.headers["X-Genimg-Celery-Enqueued"] = "1"
    response.headers["X-Genimg-Celery-Task-Id"] = tid
    db.refresh(job)
    return job_out(job)


@router.get("/{job_id}/mj-followup-scale-options", response_model=MjFollowupScaleOptionsOut)
def get_mj_followup_scale_options(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> MjFollowupScaleOptionsOut:
    """对已成功 ``mj_change`` 单张图任务，向 Lcon 拉取 fetch 并解析二阶 2K/4K 对应 ``customId``（供前端按钮）。"""
    s = get_settings()
    if s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    if job.provider != ProviderKind.midjourney or job.job_type != JobType.mj_change:
        raise HTTPException(status_code=400, detail="仅 Midjourney 宫格后续（mj_change）成功任务可查询二阶放大")
    if job.status != JobStatus.succeeded:
        raise HTTPException(status_code=400, detail="任务须已成功完成")
    ext = (job.external_job_id or "").strip()
    if not ext:
        raise HTTPException(status_code=400, detail="任务缺少 external_job_id")
    mj = get_provider(ProviderKind.midjourney)
    if not isinstance(mj, MidjourneyHttpProvider):
        return MjFollowupScaleOptionsOut(options=[])
    opts = mj.list_followup_scale_options(ext)
    return MjFollowupScaleOptionsOut(options=opts)


@router.get("/{job_id}/mj-vary-style-options", response_model=MjVaryStyleOptionsOut)
def get_mj_vary_style_options(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> MjVaryStyleOptionsOut:
    """对已成功 ``mj_change`` 单张图任务 fetch，解析 Vary (Subtle) / Vary (Strong) 的 ``customId``（轻微/强烈变化）。"""
    s = get_settings()
    if s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    if job.provider != ProviderKind.midjourney or job.job_type != JobType.mj_change:
        raise HTTPException(status_code=400, detail="仅 Midjourney 宫格后续（mj_change）成功任务可查询轻微/强烈变化")
    if job.status != JobStatus.succeeded:
        raise HTTPException(status_code=400, detail="任务须已成功完成")
    ext = (job.external_job_id or "").strip()
    if not ext:
        raise HTTPException(status_code=400, detail="任务缺少 external_job_id")
    mj = get_provider(ProviderKind.midjourney)
    if not isinstance(mj, MidjourneyHttpProvider):
        return MjVaryStyleOptionsOut()
    raw = mj.list_vary_subtle_strong_options(ext)
    sub = raw.get("subtle")
    stg = raw.get("strong")
    return MjVaryStyleOptionsOut(
        subtle=MjVaryStyleSlotOut(custom_id=sub["custom_id"], label=sub["label"]) if isinstance(sub, dict) else None,
        strong=MjVaryStyleSlotOut(custom_id=stg["custom_id"], label=stg["label"]) if isinstance(stg, dict) else None,
    )


@router.get("/{job_id}/mj-zoom-out-custom-id", response_model=MjZoomOutCustomIdOut)
def get_mj_zoom_out_custom_id(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> MjZoomOutCustomIdOut:
    """对已成功 Midjourney 单图任务 fetch，解析 Zoom Out / 扩图类 ``customId``（``POST /mj/submit/action``）。"""
    s = get_settings()
    if s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    if job.provider != ProviderKind.midjourney or job.job_type != JobType.mj_change:
        raise HTTPException(status_code=400, detail="仅 Midjourney 宫格后续（mj_change）任务可查询扩图按钮")
    if job.status != JobStatus.succeeded:
        raise HTTPException(status_code=400, detail="任务须已成功完成")
    ext = (job.external_job_id or "").strip()
    if not ext:
        raise HTTPException(status_code=400, detail="任务缺少 external_job_id")
    mj = get_provider(ProviderKind.midjourney)
    if not isinstance(mj, MidjourneyHttpProvider):
        return MjZoomOutCustomIdOut(custom_id=None, label=None)
    hit = mj.pick_zoom_out_button(ext)
    if not hit:
        return MjZoomOutCustomIdOut(custom_id=None, label=None)
    return MjZoomOutCustomIdOut(custom_id=hit.get("custom_id"), label=hit.get("label"))


@router.get("/{job_id}/mj-zoom-quick-options", response_model=MjZoomQuickOptionsOut)
def get_mj_zoom_quick_options(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> MjZoomQuickOptionsOut:
    """对已成功 ``mj_change`` 单图任务 fetch，解析 Zoom Out 2×、1.5× 与 Custom Zoom（缩小快捷 + 自定义缩放）。"""
    s = get_settings()
    if s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    if job.provider != ProviderKind.midjourney or job.job_type != JobType.mj_change:
        raise HTTPException(status_code=400, detail="仅 Midjourney 宫格后续（mj_change）成功任务可查询缩放快捷")
    if job.status != JobStatus.succeeded:
        raise HTTPException(status_code=400, detail="任务须已成功完成")
    ext = (job.external_job_id or "").strip()
    if not ext:
        raise HTTPException(status_code=400, detail="任务缺少 external_job_id")
    mj = get_provider(ProviderKind.midjourney)
    if not isinstance(mj, MidjourneyHttpProvider):
        return MjZoomQuickOptionsOut()
    raw = mj.list_zoom_quick_slots(ext)
    z2 = raw.get("zoom_out_2x")
    z15 = raw.get("zoom_out_1_5x")
    cz = raw.get("custom_zoom")
    return MjZoomQuickOptionsOut(
        zoom_out_2x=MjVaryStyleSlotOut(custom_id=z2["custom_id"], label=z2["label"]) if isinstance(z2, dict) else None,
        zoom_out_1_5x=MjVaryStyleSlotOut(custom_id=z15["custom_id"], label=z15["label"])
        if isinstance(z15, dict)
        else None,
        custom_zoom=MjVaryStyleSlotOut(custom_id=cz["custom_id"], label=cz["label"]) if isinstance(cz, dict) else None,
    )


@router.get("/{job_id}/mj-pan-options", response_model=MjPanOptionsOut)
def get_mj_pan_options(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> MjPanOptionsOut:
    """对已成功 ``mj_change`` 单图任务 fetch，解析 Pan 左/右/上/下（扩图下拉；提交仍为 ``mj_change`` + ``customId``）。"""
    s = get_settings()
    if s.provider_mode_mj == "midapi" and is_open("midapi"):
        raise HTTPException(status_code=503, detail="Midjourney 上游暂时熔断，请稍后重试")
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    if job.provider != ProviderKind.midjourney or job.job_type != JobType.mj_change:
        raise HTTPException(status_code=400, detail="仅 Midjourney 宫格后续（mj_change）成功任务可查询 Pan 扩图")
    if job.status != JobStatus.succeeded:
        raise HTTPException(status_code=400, detail="任务须已成功完成")
    ext = (job.external_job_id or "").strip()
    if not ext:
        raise HTTPException(status_code=400, detail="任务缺少 external_job_id")
    mj = get_provider(ProviderKind.midjourney)
    if not isinstance(mj, MidjourneyHttpProvider):
        return MjPanOptionsOut()
    raw = mj.list_mj_pan_options(ext)
    return MjPanOptionsOut(
        left=MjVaryStyleSlotOut(custom_id=raw["left"]["custom_id"], label=raw["left"]["label"])
        if isinstance(raw.get("left"), dict)
        else None,
        right=MjVaryStyleSlotOut(custom_id=raw["right"]["custom_id"], label=raw["right"]["label"])
        if isinstance(raw.get("right"), dict)
        else None,
        up=MjVaryStyleSlotOut(custom_id=raw["up"]["custom_id"], label=raw["up"]["label"])
        if isinstance(raw.get("up"), dict)
        else None,
        down=MjVaryStyleSlotOut(custom_id=raw["down"]["custom_id"], label=raw["down"]["label"])
        if isinstance(raw.get("down"), dict)
        else None,
    )


@router.get("/{job_id}", response_model=JobOut)
def get_job(
    response: Response,
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> JobOut:
    response.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    job = (
        db.query(Job)
        .options(joinedload(Job.assets))
        .filter(Job.id == job_id, Job.user_id == user.id)
        .first()
    )
    if job is None:
        raise HTTPException(404, "job not found")
    return job_out(job)


@router.get("/{job_id}/assets/{asset_id}/file")
def get_job_asset_file(
    job_id: int,
    asset_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user_bearer_or_query)],
) -> Response:
    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if job is None:
        raise HTTPException(404, "job not found")
    asset = db.query(JobAsset).filter(JobAsset.id == asset_id, JobAsset.job_id == job_id).first()
    if asset is None:
        raise HTTPException(404, "asset not found")
    data = get_bytes(asset.storage_key)
    mime = asset.mime or "application/octet-stream"
    return Response(
        content=data,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/{job_id}/reference-uploads/{slot}/file")
def get_job_reference_upload_file(
    job_id: int,
    slot: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user_bearer_or_query)],
) -> Response:
    """按任务 ``payload.upload_keys`` 顺序返回参考图字节（供任务列表缩略图 ``<img src>`` + ``?token=``）。"""
    if slot < 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "invalid slot")
    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if job is None:
        raise HTTPException(404, "job not found")
    keys = list((job.payload or {}).get("upload_keys") or [])
    if slot >= len(keys):
        raise HTTPException(404, "reference slot not found")
    raw_key = keys[slot]
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise HTTPException(404, "invalid key")
    storage_key = raw_key.strip()
    try:
        data = get_bytes(storage_key)
    except Exception:
        raise HTTPException(404, "object not found")
    mime, _ = mimetypes.guess_type(storage_key)
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    return Response(
        content=data,
        media_type=mime,
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.post("/{job_id}/cancel", response_model=JobOut)
def cancel_job(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> JobOut:
    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if job is None:
        raise HTTPException(404, "job not found")
    if job.status in (JobStatus.succeeded, JobStatus.failed, JobStatus.cancelled):
        return job_out(job)
    job.status = JobStatus.cancelled
    job.progress = 1.0
    job.error_message = "任务已取消"
    db.commit()
    events.publish_user_event(user.id, {"type": "job_update", "job_id": job.id, "status": job.status.value, "progress": job.progress})
    db.refresh(job)
    return job_out(job)


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_job(
    job_id: int,
    db: Annotated[Session, Depends(get_db)],
    user: Annotated[User, Depends(get_current_user)],
) -> None:
    job = db.query(Job).filter(Job.id == job_id, Job.user_id == user.id).first()
    if job is None:
        raise HTTPException(404, "job not found")
    for a in list(job.assets):
        try:
            delete_key(a.storage_key)
        except Exception:
            pass
    db.delete(job)
    db.commit()
