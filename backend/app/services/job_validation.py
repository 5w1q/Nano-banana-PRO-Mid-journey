from fastapi import HTTPException

from app.config import get_settings
from app.models.job import JobType, ProviderKind
from app.schemas.jobs import JobCreate

NANO_ASPECTS = frozenset(
    {
        "1:1",
        "16:9",
        "9:16",
        "4:3",
        "3:4",
        "3:2",
        "2:3",
        "5:4",
        "4:5",
        "21:9",
    }
)
MJ_ASPECTS = frozenset({"2:1", "16:9", "3:2", "4:3", "1:1", "3:4", "5:6", "9:16", "2:3", "6:5", "1:2"})


def validate_job_create(body: JobCreate) -> None:
    if body.job_type == JobType.blend:
        if body.provider != ProviderKind.midjourney:
            raise HTTPException(status_code=400, detail="混图（blend）仅支持 Midjourney")
        if body.aspect_ratio not in MJ_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for Midjourney 混图")
        if body.resolution is not None:
            raise HTTPException(status_code=400, detail="resolution must not be set for Midjourney 混图")
        n = len(body.upload_keys)
        if n < 2 or n > 5:
            raise HTTPException(status_code=400, detail="混图需上传 2～5 张图片")
        return

    if body.job_type == JobType.reverse_image:
        if body.provider != ProviderKind.midjourney:
            raise HTTPException(status_code=400, detail="反推提示词仅支持 Midjourney")
        if not body.upload_keys:
            raise HTTPException(status_code=400, detail="reverse_image requires at least one upload")
        return

    if body.job_type == JobType.shorten:
        if body.provider != ProviderKind.midjourney:
            raise HTTPException(status_code=400, detail="提示词精简仅支持 Midjourney")
        if body.upload_keys:
            raise HTTPException(status_code=400, detail="提示词精简不需要上传图片")
        if not body.prompt or not body.prompt.strip():
            raise HTTPException(status_code=400, detail="请填写需要精简的提示词")
        if body.aspect_ratio not in MJ_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for Midjourney 提示词精简")
        if body.resolution is not None:
            raise HTTPException(status_code=400, detail="resolution must not be set for Midjourney 提示词精简")
        return

    if body.job_type == JobType.inpaint:
        if body.provider != ProviderKind.midjourney:
            raise HTTPException(status_code=400, detail="局部重绘/扩图仅支持 Midjourney")
        intent = (body.mj_modal_intent or "inpaint").strip().lower()
        if intent not in ("inpaint", "zoom"):
            intent = "inpaint"
        is_zoom = intent == "zoom"
        label = "扩图" if is_zoom else "局部重绘"
        tid = (body.mj_modal_task_id or "").strip()
        if not tid:
            raise HTTPException(
                status_code=400,
                detail=f"请填写上游 Midjourney 任务 taskId（{label} 对应 ``POST /mj/submit/modal`` 的 taskId，必填）",
            )
        n_u = len(body.upload_keys)
        if is_zoom:
            if n_u > 2:
                raise HTTPException(
                    status_code=400,
                    detail="扩图参考图最多 2 张（第 2 张为蒙版；0 张则交空 ``maskBase64``，见 ``Midjourney-提交Modal`` 示例）",
                )
        elif n_u != 2:
            raise HTTPException(
                status_code=400,
                detail="局部重绘须上传 2 张图：第 1 张底图/成图参考，第 2 张为蒙版 PNG（与 ``maskBase64``、底图对齐）",
            )
        if not is_zoom and (not body.prompt or not body.prompt.strip()):
            raise HTTPException(status_code=400, detail="局部重绘需要填写提示词")
        if is_zoom and body.prompt is not None and len((body.prompt or "")) > 32_000:
            raise HTTPException(status_code=400, detail="扩图说明过长")
        if body.aspect_ratio not in MJ_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for Midjourney modal 任务")
        if body.resolution is not None:
            raise HTTPException(status_code=400, detail="resolution must not be set for Midjourney 局部重绘/扩图")
        return

    if body.job_type == JobType.mj_change:
        if body.provider != ProviderKind.midjourney:
            raise HTTPException(status_code=400, detail="宫格后续操作仅支持 Midjourney")
        if body.upload_keys:
            raise HTTPException(status_code=400, detail="放大/相似图/重新生成无需上传图片")
        tid = (body.mj_change_task_id or "").strip()
        if not tid:
            raise HTTPException(status_code=400, detail="缺少父任务 taskId（mj_change_task_id）")
        if body.mj_custom_zoom_value is not None and not (body.mj_change_custom_id or "").strip():
            raise HTTPException(
                status_code=400,
                detail="mj_custom_zoom_value 仅可与 mj_change_custom_id（Custom Zoom）同时使用",
            )
        if body.mj_pan_direction is not None and not (body.mj_change_custom_id or "").strip():
            raise HTTPException(
                status_code=400,
                detail="mj_pan_direction 须与 mj_change_custom_id（Pan 按钮）同时传入",
            )
        if body.mj_pan_direction is not None and body.mj_custom_zoom_value is not None:
            raise HTTPException(status_code=400, detail="mj_pan_direction 与 mj_custom_zoom_value 不可同时使用")
        cid = (body.mj_change_custom_id or "").strip()
        if cid:
            if (body.mj_change_action or "").strip():
                raise HTTPException(
                    status_code=400,
                    detail="二阶放大请只传 mj_change_task_id + mj_change_custom_id，不要传 mj_change_action",
                )
            if body.mj_change_index is not None:
                raise HTTPException(status_code=400, detail="二阶放大不要传 mj_change_index")
            if len(cid) < 8:
                raise HTTPException(status_code=400, detail="mj_change_custom_id 无效")
            if body.mj_custom_zoom_value is not None:
                try:
                    zv = float(body.mj_custom_zoom_value)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="mj_custom_zoom_value 无效") from None
                if zv < 1.0 or zv > 2.0:
                    raise HTTPException(
                        status_code=400,
                        detail="mj_custom_zoom_value 须在 1.0～2.0（与 Custom Zoom 弹窗一致）",
                    )
            if body.mj_pan_direction is not None:
                pd = str(body.mj_pan_direction).strip().lower()
                if pd not in ("left", "right", "up", "down"):
                    raise HTTPException(status_code=400, detail="mj_pan_direction 须为 left / right / up / down")
        else:
            act = (body.mj_change_action or "").strip().upper()
            if act not in ("UPSCALE", "VARIATION", "REROLL"):
                raise HTTPException(status_code=400, detail="mj_change_action 须为 UPSCALE / VARIATION / REROLL")
            if act in ("UPSCALE", "VARIATION"):
                if body.mj_change_index is None:
                    raise HTTPException(status_code=400, detail="放大与相似图须指定宫格序号 index（1～4）")
                if body.mj_change_index < 1 or body.mj_change_index > 4:
                    raise HTTPException(status_code=400, detail="宫格序号须为 1～4（左上=1，右上=2，左下=3，右下=4）")
            elif body.mj_change_index is not None:
                raise HTTPException(status_code=400, detail="重新生成（REROLL）不要传 index")
        if body.aspect_ratio not in MJ_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for Midjourney mj_change")
        if body.resolution is not None:
            raise HTTPException(status_code=400, detail="resolution must not be set for Midjourney mj_change")
        return

    if not body.prompt or not body.prompt.strip():
        raise HTTPException(status_code=400, detail="请描述画面…")

    if body.provider == ProviderKind.nano_max:
        if body.job_type not in (JobType.text_to_image, JobType.image_to_image, JobType.multi_image):
            raise HTTPException(
                status_code=400,
                detail="NanoBanana-Pro Max 仅支持文生图、图生图（单图/多图参考，见 NanoBanana-Pro Max-接口文档）",
            )
        if body.aspect_ratio not in NANO_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for NanoBanana-Pro Max")
        if body.resolution not in ("1k", "2k", "4k"):
            raise HTTPException(status_code=400, detail="resolution 1k/2k/4k required for NanoBanana-Pro Max")
        if body.job_type == JobType.text_to_image and body.upload_keys:
            raise HTTPException(status_code=400, detail="文生图不能上传参考图")
        if body.job_type == JobType.image_to_image and len(body.upload_keys) != 1:
            raise HTTPException(status_code=400, detail="图生图需要恰好 1 张参考图")
        if body.job_type == JobType.multi_image and len(body.upload_keys) < 2:
            raise HTTPException(status_code=400, detail="多图参考至少需要 2 张参考图")
        return

    if body.provider in (ProviderKind.gpt_image_2, ProviderKind.gpt_image_2_max):
        provider_label = "GPT-Image-2-Max" if body.provider == ProviderKind.gpt_image_2_max else "GPT-Image-2-Lite"
        if body.job_type not in (JobType.text_to_image, JobType.image_to_image, JobType.multi_image):
            raise HTTPException(
                status_code=400,
                detail=f"{provider_label} 仅支持文生图、图生图（单图/多图参考，见 GPT-Image-2 接口说明）",
            )
        if body.aspect_ratio not in NANO_ASPECTS:
            raise HTTPException(status_code=400, detail=f"invalid aspect_ratio for {provider_label}")
        if body.resolution not in ("1k", "2k", "4k"):
            raise HTTPException(
                status_code=400,
                detail=f"{provider_label} 分辨率仅支持 1K / 2K / 4K（3 档与 OpenAPI ``size`` 对应，见 ``gpt_image_2`` 映射）",
            )
        if body.job_type == JobType.text_to_image and body.upload_keys:
            raise HTTPException(status_code=400, detail="文生图不能上传参考图")
        if body.job_type == JobType.image_to_image and len(body.upload_keys) != 1:
            raise HTTPException(status_code=400, detail="图生图需要恰好 1 张参考图")
        if body.job_type == JobType.multi_image and len(body.upload_keys) < 2:
            raise HTTPException(status_code=400, detail="多图参考至少需要 2 张参考图")
        return

    if body.provider == ProviderKind.nano:
        if (get_settings().provider_mode_nano or "").strip().lower() == "lcon":
            if body.job_type not in (JobType.text_to_image, JobType.image_to_image, JobType.multi_image):
                raise HTTPException(
                    status_code=400,
                    detail="NanoBanana-Pro Lite（Lcon）仅支持文生图、图生图（含多图参考，见 NanoBanana-Pro Lite-图生图）",
                )
            if body.aspect_ratio not in NANO_ASPECTS:
                raise HTTPException(status_code=400, detail="invalid aspect_ratio for NanoBanana-Pro Lite（Lcon）")
            if body.resolution not in ("1k", "2k", "4k"):
                raise HTTPException(status_code=400, detail="resolution 1k/2k/4k required for NanoBanana-Pro Lite（Lcon）")
            if body.job_type == JobType.text_to_image and body.upload_keys:
                raise HTTPException(status_code=400, detail="文生图不能上传参考图")
            if body.job_type == JobType.image_to_image and len(body.upload_keys) != 1:
                raise HTTPException(status_code=400, detail="图生图需要恰好 1 张参考图")
            if body.job_type == JobType.multi_image and len(body.upload_keys) < 2:
                raise HTTPException(status_code=400, detail="多图参考至少需要 2 张参考图")
            return
        if body.aspect_ratio not in NANO_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for NanoBanana")
        if body.resolution not in ("1k", "2k", "4k"):
            raise HTTPException(status_code=400, detail="resolution 1k/2k/4k required for NanoBanana")
        if body.job_type == JobType.text_to_image and body.upload_keys:
            raise HTTPException(status_code=400, detail="文生图不能上传参考图")
        if body.job_type == JobType.image_to_image and len(body.upload_keys) != 1:
            raise HTTPException(status_code=400, detail="图生图需要恰好 1 张参考图")
        if body.job_type == JobType.multi_image and len(body.upload_keys) < 2:
            raise HTTPException(status_code=400, detail="多图参考至少需要 2 张参考图")
    elif body.provider == ProviderKind.midjourney:
        if body.aspect_ratio not in MJ_ASPECTS:
            raise HTTPException(status_code=400, detail="invalid aspect_ratio for Midjourney")
        if body.resolution is not None:
            raise HTTPException(status_code=400, detail="resolution must not be set for Midjourney")
        if body.job_type == JobType.text_to_image and body.upload_keys:
            raise HTTPException(status_code=400, detail="文生图不能上传垫图")
        if body.job_type == JobType.image_to_image and len(body.upload_keys) != 1:
            raise HTTPException(status_code=400, detail="垫图需要恰好 1 张垫图")
        if body.job_type == JobType.multi_image and len(body.upload_keys) < 2:
            raise HTTPException(status_code=400, detail="多垫图至少需要 2 张垫图")
