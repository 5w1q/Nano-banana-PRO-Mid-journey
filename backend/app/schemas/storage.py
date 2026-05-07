from pydantic import BaseModel, Field


class StorageImageItemOut(BaseModel):
    """一条可管理的「成图」（删除时同步删掉对应缩略图）。"""

    job_id: int
    asset_id: int
    mime: str
    width: int | None
    height: int | None
    bytes_result: int = Field(description="成图对象字节数")
    bytes_thumb: int = Field(description="缩略图字节数，无则为 0")
    bytes_total: int
    created_at: str
    download_url: str = Field(description="成图直链（管理弹窗请优先用 thumb_download_url）")
    thumb_download_url: str = Field(description="缩略图直链，列表展示用；无缩略图时与 download_url 相同")
    provider: str = Field(description="任务来源：nano / nano_max / gpt_image_2 / gpt_image_2_max / midjourney")
    job_type: str = Field(description="任务类型枚举值")
    prompt_text: str | None = Field(default=None, description="展示用提示词（优先已提交模型版）")
    resolution: str | None = Field(default=None, description="Nano 档位等")
    aspect_ratio: str | None = Field(default=None, description="任务宽高比设置")


class StorageSummaryOut(BaseModel):
    quota_bytes: int
    used_bytes: int
    used_ratio: float = Field(description="0~1，用于进度展示")
    items: list[StorageImageItemOut]
    items_total: int = Field(description="当前用户成图条数（与分页无关的总数）")
    offset: int
    limit: int
    has_more: bool = Field(description="是否还有下一页")
