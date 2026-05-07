import os
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# 与 Celery Worker 共用配置：优先读「backend/.env」，避免在仓库根目录起 uvicorn 时读到错误的 .env 或默认值，导致 broker 与 Worker 不一致、队列无消费
_BACKEND_DIR = Path(__file__).resolve().parent.parent


def _env_file_tuple() -> tuple[str, ...]:
    ge = os.environ.get("GENIMG_DOTENV", "").strip()
    if ge and Path(ge).expanduser().is_file():
        return (str(Path(ge).expanduser().resolve()),)
    p = _BACKEND_DIR / ".env"
    if p.is_file():
        return (str(p.resolve()),)
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file():
        return (str(cwd_env.resolve()),)
    return (".env",)


def resolved_env_file() -> str:
    ge = os.environ.get("GENIMG_DOTENV", "").strip()
    if ge and Path(ge).expanduser().is_file():
        return str(Path(ge).expanduser().resolve())
    p = _BACKEND_DIR / ".env"
    if p.is_file():
        return str(p.resolve())
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file():
        return str(cwd_env.resolve())
    if Path("/.dockerenv").exists():
        return "Docker 容器内：未挂载 backend/.env 文件；当前配置来自 Compose 的 environment / env_file 注入"
    if ge:
        return f"GENIMG_DOTENV 已设但文件不存在: {ge}"
    return "(未找到 backend/.env 或当前目录 .env，仅环境变量与默认值)"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=_env_file_tuple(), env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg2://app:app@localhost:5432/genimg"
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    jwt_secret: str = "change-me"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24 * 7

    s3_endpoint_url: str = "http://localhost:9000"
    # Docker 等场景：put/get/delete 专用内网 MinIO，避免 S3_ENDPOINT_URL 误为宿主机:19000 导致读写超时
    genimg_s3_io_endpoint: str = ""
    s3_access_key: str = "minio"
    s3_secret_key: str = "minio123456"
    s3_bucket: str = "genimg"
    # 阿里云 OSS 须与桶地域一致（如 cn-shanghai）；MinIO 可留空，代码默认 us-east-1
    s3_region: str = ""
    s3_public_base_url: str | None = None

    # nano: mock | grsai | lcon（LconAI generateContent，见 NanoBanana-Pro Lite-文生图）| http_legacy ; mj: mock | midapi | http_legacy
    provider_mode_nano: str = "mock"
    provider_mode_mj: str = "mock"
    nano_base_url: str = ""
    # Lite Lcon（PROVIDER_MODE_NANO=lcon）与 http_legacy 等：仅使用本组 Key；与 Grsai 密钥分离
    nano_api_key: str = ""
    nano_api_keys: str = ""
    # Lite Grsai（PROVIDER_MODE_NANO=grsai）：专用 Key；空则回退 NANO_*（兼容旧 .env）
    nano_grsai_api_key: str = ""
    nano_grsai_api_keys: str = ""
    nano_grsai_model: str = "nano-banana-pro"
    nano_grsai_webhook_async: str = "-1"
    # Grsai 提交 draw 时的 cdn 区域（与官方/ComfyUI 客户端一致，影响结果图 CDN）
    nano_grsai_cdn: str = "zh"
    # 为 False 时拉取结果图禁用系统代理（部分环境代理会导致 TLS EOF）
    nano_result_fetch_trust_env: bool = True
    # Grsai 参考图：始终从 S3 读字节内联进请求体（不依赖上游拉预签名 URL；适合隧道/鉴权/403 仍失败时）
    nano_grsai_ref_always_inline: bool = False
    # 内联时 True=data URI（与 Gemini 常见写法一致）；False=纯 base64
    nano_grsai_ref_inline_data_uri: bool = True
    # 原始参考图超过该字节数则先缩放并转 JPEG 再内联（避免 4MB+ PNG 变成 5MB+ JSON 被上游静默丢弃 urls）
    nano_grsai_ref_downscale_if_larger_than_bytes: int = 1_000_000
    nano_grsai_ref_max_edge: int = 2048
    nano_grsai_ref_jpeg_quality: int = 88
    # 有参考图时是否在提交前仍走「优化提示词」（LLM 看不到图，易把指令改跑题；默认关闭）
    nano_optimize_prompt_when_reference_images: bool = False
    # 非空时：Grsai 且 body 含 urls 时在 prompt 前拼接（例如「请结合参考图生成。」）
    nano_grsai_ref_prompt_prefix: str = ""
    # NanoBanana-Pro Max：mock | grsai（见 NanoBanana-Pro Max-接口文档 /v1/draw/nano-banana）| lcon（generateContent）
    provider_mode_nano_max: str = "mock"
    nano_max_base_url: str = "https://n.lconai.com"
    # 空字符串：按任务分辨率自动选路径模型（见 NanoBanana-Pro Max-相关说明）；非空则所有分辨率强制用该 model
    nano_max_model: str = ""
    nano_max_api_key: str = ""
    nano_max_api_keys: str = ""
    # Max Grsai：与 Lite 密钥/Host 隔离；须配置 NANO_MAX_GRSAI_BASE_URL（不回退 NANO_BASE_URL）；Key 仅 NANO_MAX_GRSAI_* → NANO_MAX_*
    nano_max_grsai_base_url: str = ""
    nano_max_grsai_api_key: str = ""
    nano_max_grsai_api_keys: str = ""
    nano_max_grsai_model: str = "nano-banana-pro"
    nano_max_grsai_webhook_async: str = ""
    nano_max_grsai_cdn: str = ""
    # Max Grsai 参考图内联：与 Lite 的 NANO_GRSAI_REF_* 独立（默认数值与 Lite 一致）
    nano_max_grsai_ref_downscale_if_larger_than_bytes: int = 1_000_000
    nano_max_grsai_ref_max_edge: int = 2048
    nano_max_grsai_ref_jpeg_quality: int = 88
    # Lite Lcon：与 Max 同域时可沿用默认；空 model 时按分辨率选 gemini-3-pro-image-preview-2k / -4k
    nano_lcon_base_url: str = "https://n.lconai.com"
    nano_lcon_model: str = ""
    # LconAI Imagine 默认；若仍用旧 MidAPI 请改为 https://api.midapi.ai 并需旧版适配器（当前 midjourney.py 已切 Imagine）
    mj_base_url: str = "https://n.lconai.com"
    mj_api_key: str = ""
    mj_api_keys: str = ""
    # MID_JOURNEY | NIJI_JOURNEY（LconAI Imagine）
    mj_bot_type: str = "MID_JOURNEY"
    mj_speed: str = "fast"
    mj_enable_translation: bool = False
    mj_omni_ow: int = 500
    # MJ Imagine 垫图 base64：大图先压 JPEG 再编码，减轻网关/上游对 JSON 体积的限制（与 Grsai 参考图策略同类）
    mj_ref_downscale_if_larger_than_bytes: int = 1_000_000
    mj_ref_max_edge: int = 2048
    mj_ref_jpeg_quality: int = 88
    # Imagine 垫图：base64Array 每项是否带 ``data:image/...;base64,`` 前缀（与 Midjourney-提交Blend任务 示例一致）；裸 base64 若上游失败可对比测试
    mj_imagine_base64array_data_uri: bool = True
    # ``POST /mj/submit/modal`` 的 ``maskBase64``：文档 Apifox 示例为裸 base64；部分 Lcon/new-api 线路更接受 ``data:image/png;base64,...``
    mj_modal_mask_base64_data_uri: bool = False
    # True：局部重绘**仅**按 ``Midjourney-提交Modal`` 的 ModalDTO 提交（三字段、顺序 maskBase64→prompt→taskId、``maskBase64``=裸 base64，不附带 botType；失败时可设 false 以启用旧多体回退）
    mj_modal_inpaint_strict_modal_dto: bool = True
    # strict 时 ``taskId``：``action_result``=仅子任务；``parent``=仅父任务（易与 MODAL 子任务不同步，常 code=4）；``both``=**同一套 OpenAPI 三字段**先子后父各 POST 一次（推荐，需二选一能 200 即可）
    mj_modal_inpaint_strict_task_id_source: str = "both"
    # 扩图（ZOOM）：用户上传蒙版时 body 可达数百 KB，Lcon 易 HTTP 400 code=4；``True`` 时在 strict ModalDTO 下**先**按 ``Midjourney-提交Modal`` 示例试空 ``maskBase64``，再试用户蒙版
    mj_modal_zoom_prepend_empty_mask: bool = True
    # 扩图：在 ``POST /mj/submit/modal`` 之前先 ``POST /mj/submit/action`` 点 **Zoom Out/扩图** 类按钮，与「局部重绘需先 Vary(Region)」一致；``False`` 时仅发 modal（无前置时 Lcon 常 code=4）
    mj_zoom_prime_zoom_out_action: bool = True
    # 侧栏有提示词或上传蒙版时：优先点 **Custom Zoom**（Discord 会开弹窗等 modal），再 ``POST /mj/submit/modal`` 才能带词/蒙版。
    # 若误点固定 ``Outpaint 50%`` 等，子任务会立刻 ZOOM IN_PROGRESS，modal 会全程 400、成图等同无侧栏词。
    mj_zoom_prefer_custom_zoom_when_prompt_or_mask: bool = True
    # 扩图：若前置 action 后子任务已是 ZOOM 且为 IN_PROGRESS / SUCCESS 等（含**已成图**的 SUCCESS，避免慢路径仍 POST modal），则**跳过**整轮 ``/mj/submit/modal``（及二轮/ salvage 等待），直接 ``code:22`` 轮询/取图，省掉无效 400 与多轮 sleep
    mj_zoom_skip_modal_when_subtask_running: bool = True
    # 在下载/对齐蒙版、strict bodies 与 POST modal **之前**对子 taskId fetch 一次；若上项判定可跳则**直接**走 code=22（可省大蒙版 base64 处理数十秒+整段无效 modal）
    mj_zoom_early_fetch_skip_mask_modal: bool = True
    # 为 ``True`` 时：有侧栏提示词也仍走「早取 + 子任务在跑时跳过 modal」等快路径（侧栏词**往往不进**上游）。``False``（默认）：有非空侧栏词则**不**走上述跳过，须发 ``/mj/submit/modal`` 以携带 prompt
    mj_zoom_early_fetch_ignore_side_prompt: bool = False
    # 上项为真且子任务已像 ZOOM/Outpaint 在跑时：``True`` 时即使用户有侧栏蒙版也**不再** ``POST /mj/submit/modal``（该场景常 400 code=4，成图不依赖 modal）；``False`` 时仍对蒙版发 modal（可能多等+无效请求）
    mj_zoom_skip_modal_omit_user_mask: bool = True
    # 扩图：action 若返回子任务 id（如 code=21/result），是否优先用子任务作 modal 的 ``taskId``（与 ``MJ_MODAL_INPAINT_USE_ACTION_RESULT_TASK_ID`` 同语义）
    mj_modal_zoom_use_action_result_task_id: bool = True
    # 扩图专用：Outpaint/Zoom action 后**仅扩图路径**使用的 sleep（秒），与 ``mj_modal_after_action_sleep_sec``（局部重绘 4s 等）分离。
    # Outpaint 子任务很快进入 ZOOM IN_PROGRESS；若此处过大，首轮 ``/mj/submit/modal`` 过晚，Discord 已不收蒙版/提示词 → 全程 HTTP 400、成图等同无侧栏。
    mj_zoom_modal_after_action_sleep_sec: float = 1.0
    # 扩图且已上传蒙版时：首轮 modal **之前**不下载父单图探测宽高（省 1～数秒），尽快提交 prompt+蒙版；首轮全失败后再探测并对齐重试一轮。
    mj_zoom_defer_parent_image_probe_before_modal: bool = True
    # True：modal 请求体仅含 OpenAPI 三字段（maskBase64、prompt、taskId）；False：附带 botType/accountFilter 等与 Imagine 一致字段（**strict 开启时以文档为准，此项仅影响非 strict**）
    mj_modal_submit_minimal_json: bool = True
    # 局部重绘：首次 modal 若 HTTP 400 + upstream_error/code=4，自动换蒙版编码、action 的 result 作 taskId、minimal/扩展 JSON 等组合重试
    mj_modal_auto_fallback_variants: bool = True
    # 上述回退时两次 POST modal 之间的间隔（秒）；过小可能抢窗，过大拖慢出图
    mj_modal_fallback_sleep_sec: float = 0.08
    # 局部重绘：先 ``POST /mj/submit/action`` 触发「Vary (Region) / 区域重绘」等按钮再提交 modal（Discord 侧常要求先打开面板）
    mj_inpaint_prime_vary_region: bool = True
    # 触发 action 后等待秒数，再拉蒙版/POST modal（过短时 Discord 窗未就绪，modal 全 400，成图易等同原图）
    mj_modal_after_action_sleep_sec: float = 4.0
    # 扩图且侧栏有非空提示词时，在 ``mj_zoom_modal_after_action_sleep_sec`` 之后**再**追加的秒数（仅 Zoom Out/Outpaint 成功 prime 后）。
    # 过长会错过 modal 窗口（与 ``mj_zoom_modal_after_action_sleep_sec`` 说明一致）；若仍抢窗可调到 0.5～1.0。
    mj_zoom_after_action_extra_sleep_if_prompt_sec: float = 0.35
    # 多路 body 全失败后：先 sleep 再对「第一个 body」只试一次 /mj/submit/modal，争取 HTTP 200，使蒙版与提示词真进上游（否则常仅靠轮询得到「成图=原图」）
    mj_modal_inpaint_salvage_retry_enabled: bool = True
    mj_modal_inpaint_salvage_extra_sleep_sec: float = 2.5
    # salvage 阶段依次重试的 body 数量（含不同 taskId/蒙版编码；避免只试 1 个 body 即放弃）
    mj_modal_inpaint_salvage_max_bodies: int = 8
    mj_modal_inpaint_salvage_between_sec: float = 0.75
    # modal 的 ``prompt`` 如何拼父任务 fetch 与侧栏：user_first=侧栏在前(默认，利于只改局部语义)；merged=父+侧栏(旧式)；user_only=仅侧栏(适合「只写涂抹区说明」)
    mj_modal_inpaint_prompt_mode: str = "user_first"
    # 侧栏含中文等 CJK 时，先译为英文再拼进 modal（部分 Lcon/MJ 对中文不友好）；关闭则原样提交
    mj_modal_inpaint_auto_translate_cjk: bool = True
    # LibreTranslate 兼容接口根 URL（实际请求 ``{url}/translate``）。留空则不做自动翻译。公网 ``libretranslate.com`` 常 400/限流，生产请自托管或设 ``mj_modal_inpaint_auto_translate_cjk=false``
    mj_modal_inpaint_libretranslate_url: str = "https://libretranslate.com"
    mj_modal_inpaint_auto_translate_max_chars: int = 4000
    # 局部重绘：在 minimal 三字段体之前先试带 ``botType`` 的扩展 JSON（部分 Lcon 线路才返回 200）
    mj_modal_inpaint_lead_with_extended_json: bool = True
    # 局部重绘 ``maskBase64``：True=优先 ``data:image/png;base64,...``；False=与 Midjourney-提交Modal 一致用裸 base64
    mj_modal_inpaint_mask_data_uri: bool = False
    # 0=蒙版与成图同分辨率（与 Discord 画布一致，优先）；>0 时蒙版长边再压到此值以减小 JSON（可缓解 Lcon 对 modal 的 code=4「创建任务记录失败」；极端情况下可能与画布像素不完全一致，仅作排障/对照）
    mj_modal_inpaint_max_mask_edge: int = 0
    # code=21 有子任务 ID 时：在 body 列表**最前**增加 ``taskId=父单图任务`` 的 modal（与 Apifox 文档中 modal 的 taskId 与 submit/action 的父 id 同型；不少 Lcon 仅父 id 能 200）
    mj_modal_inpaint_prepend_parent_task_id: bool = True
    # True：任意 HTTP 400 也换下一套 body（不局限于 upstream_error/code=4）；防「首包错误文案不匹配导致后续父 taskId/裸蒙版 从未尝试」
    mj_modal_inpaint_try_all_bodies_on_http_400: bool = True
    # True：若无 modal HTTP 200 且 recovery 也**未**得到 code1/22 的继续，则直接失败。若 recovery 已轮询到子任务 SUCCESS+成图，不再因此失败（与 Lcon 面不一致时任务仍可完成，见 midjourney.py 中 recovery_allows_job）
    mj_modal_inpaint_fail_if_no_modal_http_200: bool = True
    # 首轮多 body 全失败后：先 sleep 再**整批重试**一次（同 bodies）；用于 Discord 弹窗尚未就绪的线路。0=关闭
    mj_modal_inpaint_second_round_sleep_sec: float = 6.0
    # 将 modal 4xx/5xx 的响应体打 WARNING（便于核对 Lcon 实际拒绝原因，勿在生产长期全量开若日志过大）
    mj_modal_log_http_error_response: bool = True
    # 全局：为 True 时局部重绘 modal 的 taskId 固定用 Vary(Region) action 的 result（子任务 ID）。
    mj_modal_use_action_result_task_id: bool = False
    # 局部重绘：code=21 且已拿到 result 时，是否用 **result 作为 modal 的 taskId**（Lcon 多数线路应对「弹窗子单」发蒙版；为 False 时仅用父图任务 ID，易全 400 且成图=原图）
    mj_modal_inpaint_use_action_result_task_id: bool = True
    # 拉取上游成图 URL 以探测蒙版应对齐的宽高时，是否读取系统代理（与 poll 下载成图一致）
    mj_result_fetch_trust_env: bool = True
    # True：对子任务 taskId 的 modal body 优先于父任务（在列表里排前）。若开 ``mj_modal_inpaint_prepend_parent_task_id``，会再被 ``mj_modal_inpaint_prefer_parent_task_id_first`` 覆盖排序
    mj_modal_inpaint_order_action_result_first: bool = True
    # True 且父/子 taskId 均存在时，最终 body 顺序为**父先子后**（与文档一致；子优先时常导致仅子 taskId 被 post）
    mj_modal_inpaint_prefer_parent_task_id_first: bool = True
    # 局部重绘：全部 ``POST /mj/submit/modal`` 变体均 HTTP 400 时，仍轮询 code=21 返回的 ``result`` taskId（Lcon 控制台可能已记 MODAL 成功）
    mj_modal_inpaint_recover_poll_on_http_error: bool = True
    # modal 全 400 后轮询子任务时上限（秒）；过短易误报「timeout」而实际上游仍在处理
    mj_modal_inpaint_recover_poll_deadline_sec: float = 180.0
    # modal 全失败后轮询 action result 的间隔（秒）；勿与 Celery 主轮询混用，可明显快于 job_poll_interval_sec
    mj_modal_inpaint_recover_poll_interval_sec: float = 0.35
    # recovery 首次看到 FAILURE 时，再额外拉取若干次（减轻瞬时误判；仍为 FAILURE 则认定上游已拒单）
    mj_modal_inpaint_failure_confirm_extra_polls: int = 2
    mj_modal_inpaint_failure_confirm_sleep_sec: float = 1.2
    # Celery ``process_job`` 轮询 Midjourney 的间隔（秒）；与全局 job_poll_interval_sec 分离以便局部重绘更快出图
    mj_poll_interval_sec: float = 1.0
    # 局部重绘：上游 fetch 仍为 IN_PROGRESS/SUBMITTED 但已带成图 URL 时提前下载（Lcon 常先于 SUCCESS 写 URL）
    mj_inpaint_poll_early_when_image_urls: bool = True

    # GPT-Image-2 产品名；上游 ``model`` 默认 ``gpt-image-2-pro``（Lcon OpenAI 形态 POST /v1/images/generations，见根目录 GPT-Image-2-文生图 / 图生图）：mock | http
    provider_mode_gpt_image_2: str = "mock"
    gpt_image_2_base_url: str = "https://n.lconai.com"
    gpt_image_2_api_key: str = ""
    gpt_image_2_api_keys: str = ""
    gpt_image_2_model: str = "gpt-image-2-pro"
    gpt_image_2_n: int = 1
    # GPT-Image-2 Max：调用方式同 Lite，但 key 池与熔断独立（provider=gpt_image_2_max）
    provider_mode_gpt_image_2_max: str = "mock"
    gpt_image_2_max_base_url: str = "https://n.lconai.com"
    gpt_image_2_max_api_key: str = ""
    gpt_image_2_max_api_keys: str = ""
    gpt_image_2_max_model: str = "gpt-image-2-pro"
    gpt_image_2_max_n: int = 1
    gpt_image_2_result_fetch_trust_env: bool = True
    # 上游 data[].url 二次下载是否读取系统代理；默认 false 直连公网 CDN，避免代理上 TLS EOF（见 GPT-Image-2 文档 response_format）
    gpt_image_2_result_url_trust_env: bool = False
    # ``b64_json``=响应内嵌 base64（推荐，免二次 GET）；``url``=需 Worker 再拉 CDN（易遇代理 SSL 问题）
    gpt_image_2_response_format: str = "b64_json"
    # ``POST /generations`` 读超时（秒），文生图与图生图共用（默认 300，上限 600 见代码 clamp）
    gpt_image_2_post_read_timeout_sec: float = 300.0
    # 图生图参考图：超过阈值则缩边长并转 JPEG 再写入临时 key 并预签名（与 NANO_GRSAI_REF_* 同类，减轻上游拉图体积/超时）
    gpt_image_2_ref_downscale_if_larger_than_bytes: int = 1_000_000
    gpt_image_2_ref_max_edge: int = 2048
    gpt_image_2_ref_jpeg_quality: int = 88

    openai_compat_base_url: str = ""
    openai_compat_api_key: str = ""
    openai_compat_model: str = "gpt-4o-mini"
    # reverse: auto (bailian key > openai) | bailian | openai
    reverse_provider: str = "auto"
    bailian_api_key: str = ""
    bailian_api_keys: str = ""
    bailian_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    reverse_model: str = "qwen3-vl-plus"

    prompts_config_path: str = ""
    s3_presign_endpoint_url: str = ""

    circuit_breaker_enabled: bool = True
    circuit_failure_threshold: int = 5
    circuit_open_seconds: int = 60

    rate_limit_jobs_per_minute_per_user: int = 30
    rate_limit_uploads_per_minute_per_user: int = 60
    rate_limit_global_jobs_per_second: int = 25

    job_poll_interval_sec: float = 2.0
    # Midjourney 在 ``process_job`` 内另用 ``mj_poll_interval_sec``；其它 provider 仍用 ``job_poll_interval_sec``。
    # Grsai 2K/慢队列可能 >30min；``job_max_wait_sec`` 过短会误报 timeout waiting for provider（与上游控制台不同步）
    job_max_wait_sec: int = 3600
    thumb_max_edge: int = 1280
    # 每用户成图 + 缩略图占用上限（字节），默认 3GiB
    storage_quota_bytes: int = 3 * 1024 * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
