from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.job import JobStatus, JobType, ProviderKind

NanoResolution = Literal["1k", "2k", "4k"]
NanoAspect = Literal[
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
]
MJAspect = Literal["2:1", "16:9", "3:2", "4:3", "1:1", "3:4", "5:6", "9:16", "2:3", "6:5", "1:2"]


class JobCreate(BaseModel):
    provider: ProviderKind
    job_type: JobType
    prompt: str | None = None
    aspect_ratio: str = "1:1"
    resolution: NanoResolution | None = None
    optimize_prompt: bool = False
    upload_keys: list[str] = Field(default_factory=list)
    """Lcon 返回的 Midjourney 上游任务 id（``POST /mj/submit/modal`` 的 ``taskId``，必填）；``inpaint`` 与 ``zoom``（扩图）。"""
    mj_modal_task_id: str | None = None
    """父级宫格任务的 Lcon ``taskId``；仅 ``mj_change`` 使用。"""
    mj_change_task_id: str | None = None
    """``UPSCALE`` | ``VARIATION`` | ``REROLL``；仅 ``mj_change``。"""
    mj_change_action: str | None = None
    """宫格序号 1～4；``UPSCALE``/``VARIATION`` 必填，``REROLL`` 不传。"""
    mj_change_index: int | None = None
    """二阶放大：对**已成功**单张图任务的 Lcon ``taskId`` 调 ``POST /mj/submit/action``；与 ``mj_change_action`` 互斥。"""
    mj_change_custom_id: str | None = None
    """与 ``mj_change_custom_id`` 为 **Custom Zoom** 时可选：缩放系数 1.0～2.0；Worker 在 ``POST /mj/submit/action`` 后链式 ``POST /mj/submit/modal``。"""
    mj_custom_zoom_value: float | None = None
    """``POST /mj/submit/modal`` 语义；``inpaint``=局部重绘，``zoom``=扩图（ZOOM 与蒙版/任务 id 同接口，见 ``Midjourney-提交Modal``）。"""
    mj_modal_intent: Literal["inpaint", "zoom"] | None = None
    """单图 Pan（平移扩展）：与 ``mj_change`` + ``mj_change_custom_id`` 同传，写入 ``payload`` 便于区分方向；Worker 走 ``POST /mj/submit/action``。"""
    mj_pan_direction: Literal["left", "right", "up", "down"] | None = None


class MjFollowupScaleOptionOut(BaseModel):
    tier: Literal["2k", "4k"]
    label: str
    custom_id: str
    tier_is_literal_resolution: bool = Field(
        default=True,
        description="为 false 时表示两枚并列 upscale（如 Subtle/Creative），tier 仅作左右区分，非真实 2K→4K 分辨率阶梯",
    )


class MjFollowupScaleOptionsOut(BaseModel):
    options: list[MjFollowupScaleOptionOut]


class MjZoomOutCustomIdOut(BaseModel):
    """单张成图任务 fetch 上解析「Zoom Out / 扩图」类按钮的 ``customId``（供 ``POST /mj/submit/action``）。"""

    custom_id: str | None = None
    label: str | None = None


class MjVaryStyleSlotOut(BaseModel):
    """单图后续「Vary (Subtle)」/「Vary (Strong)」等对应 ``customId``（``mj_change`` + ``mj_change_custom_id``）。"""

    custom_id: str
    label: str


class MjVaryStyleOptionsOut(BaseModel):
    subtle: MjVaryStyleSlotOut | None = None
    strong: MjVaryStyleSlotOut | None = None


class MjZoomQuickOptionsOut(BaseModel):
    """单图后续：Zoom Out 2× / 1.5× 与 Custom Zoom 的 ``customId``（``mj_change`` + ``mj_change_custom_id``）。"""

    zoom_out_2x: MjVaryStyleSlotOut | None = None
    zoom_out_1_5x: MjVaryStyleSlotOut | None = None
    custom_zoom: MjVaryStyleSlotOut | None = None


class MjPanOptionsOut(BaseModel):
    """单图后续：Pan 左/右/上/下 的 ``customId``（``mj_change`` + ``mj_change_custom_id``，Lcon ``POST /mj/submit/action``）。"""

    left: MjVaryStyleSlotOut | None = None
    right: MjVaryStyleSlotOut | None = None
    up: MjVaryStyleSlotOut | None = None
    down: MjVaryStyleSlotOut | None = None


class JobOut(BaseModel):
    id: int
    provider: ProviderKind
    job_type: JobType
    status: JobStatus
    progress: float
    external_job_id: str | None = None
    prompt_original: str | None
    prompt_submitted: str | None
    optimize_prompt: bool
    aspect_ratio: str | None
    resolution: str | None
    actual_width: int | None
    actual_height: int | None
    result_text: str | None
    error_message: str | None
    payload: dict[str, Any]
    created_at: str
    updated_at: str
    assets: list["JobAssetOut"]

    model_config = {"from_attributes": True}


class JobAssetOut(BaseModel):
    id: int
    kind: str
    storage_key: str
    mime: str
    width: int | None
    height: int | None
    bytes_size: int | None
    download_url: str | None = None

    model_config = {"from_attributes": True}


JobOut.model_rebuild()
