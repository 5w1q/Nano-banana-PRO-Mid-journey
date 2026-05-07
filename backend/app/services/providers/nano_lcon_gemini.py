"""LconAI Gemini `POST /v1beta/models/{model}:generateContent` 文生图 / 图生图 / 多图参考。

- **NanoBanana-Pro Max**（``provider=nano_max``）：见 ``NanoBanana-Pro Max-文生图``，Key 池 ``NANO_MAX_*``（可回退 ``NANO_*``）。
- **NanoBanana-Pro Lite**（``provider=nano``，``PROVIDER_MODE_NANO=lcon``）：见 ``NanoBanana-Pro Lite-文生图``、``NanoBanana-Pro Lite-图生图``（``contents[].parts``：``text`` + 可选多条 ``inline_data``）。
  Key 仅 ``NANO_API_KEY`` / ``NANO_API_KEYS``；Redis ``credpool:nano`` + ``credpool:nano:task:{job_id}``（与 Grsai 的 ``credpool:nano_grsai`` 分离）。
  另有 ``NANO_LCON_BASE_URL`` / ``NANO_LCON_MODEL``。

路径 model：1K/2K → ``gemini-3-pro-image-preview-2k``，4K → ``gemini-3-pro-image-preview-4k``（与《NanoBanana-Pro Lite-相关说明》《NanoBanana-Pro Max-相关说明》一致）；``NANO_*_MODEL`` 非空时强制使用该 model。
选 **1k** 时请求体 ``imageSize`` 仍为 ``2K``（上游仅支持 2K/4K），成图返回后按《Lite-相关说明》1K 像素表缩放到目标宽高（如 1:1 → 1024×1024）。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
from typing import Any

import httpx
from PIL import Image, ImageOps

from app.config import get_settings
from app.models.job import Job, JobType, ProviderKind
from app.services import circuit_breaker as cb
from app.services.circuit_breaker import should_trip_http_status
from app.services.credential_pool import (
    bind_nano_api_key_to_task,
    bind_nano_max_api_key_to_task,
    nano_api_key_for_task,
    nano_max_api_key_for_task,
    next_nano_api_key,
    next_nano_max_api_key,
)
from app.services.providers.base import ImageProvider, PollResult, SubmitResult
from app.services.storage import get_bytes

logger = logging.getLogger(__name__)

_MODEL_2K = "gemini-3-pro-image-preview-2k"
_MODEL_4K = "gemini-3-pro-image-preview-4k"

# 《NanoBanana-Pro Lite-相关说明》1K 列；上游 ``imageSize`` 无 1K，仍请求 2K 后缩至此表（与 NANO_ASPECTS 一致）
_LCON_1K_SIZE_BY_ASPECT: dict[str, tuple[int, int]] = {
    "1:1": (1024, 1024),
    "2:3": (848, 1264),
    "3:2": (1264, 848),
    "3:4": (896, 1200),
    "4:3": (1200, 896),
    "4:5": (928, 1152),
    "5:4": (1152, 928),
    "9:16": (768, 1376),
    "16:9": (1376, 768),
    "21:9": (1584, 672),
}

SYNC_ID_MAX = "__nano_max_sync__"
SYNC_ID_LITE = "__nano_lite_sync__"

# 4K 生图 + 大体积 inline JSON 往往远慢于 2K；代理/网关常在 ~90–180s 无字节即断连
_LCON_READ_TIMEOUT_4K = 600.0
_LCON_READ_TIMEOUT_DEFAULT = 180.0
_LCON_CONNECT_TIMEOUT = 45.0
_LCON_WRITE_TIMEOUT = 120.0
_LCON_POST_ATTEMPTS = 3


def _httpx_timeout_for_resolution(resolution: str | None) -> httpx.Timeout:
    r = (resolution or "2k").strip().lower()
    read = _LCON_READ_TIMEOUT_4K if r == "4k" else _LCON_READ_TIMEOUT_DEFAULT
    return httpx.Timeout(
        connect=_LCON_CONNECT_TIMEOUT,
        read=read,
        write=_LCON_WRITE_TIMEOUT,
        pool=60.0,
    )


def _lcon_post_transient(exc: BaseException) -> bool:
    return isinstance(
        exc,
        (
            httpx.RemoteProtocolError,
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.WriteTimeout,
        ),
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


def _job_type_value(job: Job) -> str:
    """ORM 可能返回 Enum 或底层字符串；统一成 API 用的枚举值。"""
    jt = job.job_type
    if isinstance(jt, JobType):
        return jt.value
    if isinstance(jt, str):
        return jt
    v = getattr(jt, "value", None)
    return str(v) if v is not None else str(jt)


def _parts_for_lcon_job(job: Job) -> tuple[list[dict[str, Any]], str | None]:
    """Gemini REST v1beta：``text`` + ``inlineData``（mimeType/data）。

    《Lite-图生图》Apifox 示例为 ``inline_data``；Lcon 网关与 Google 一致时只认 **camelCase**，
    若仅发 snake_case 会被丢弃，表现为「完全不看参考图」。
    """
    prompt = (job.prompt_submitted or job.prompt_original or "").strip()
    parts: list[dict[str, Any]] = [{"text": prompt}]
    keys = list(job.payload.get("upload_keys") or [])
    jt = _job_type_value(job)
    if jt in ("image_to_image", "multi_image"):
        if not keys:
            return [], "图生图 / 多图参考缺少上传的参考图"
        for key in keys:
            try:
                raw = get_bytes(key)
            except Exception as e:
                return [], f"读取参考图失败: {e}"
            mime = _guess_mime(raw)
            b64 = base64.standard_b64encode(raw).decode("ascii")
            parts.append({"inlineData": {"mimeType": mime, "data": b64}})
    elif keys:
        return [], "文生图任务不应包含参考图"
    return parts, None


def _image_size_from_resolution(res: str | None) -> str:
    r = (res or "2k").strip().lower()
    if r == "4k":
        return "4K"
    return "2K"


def _downscale_lcon_result_to_1k(raw: bytes, mime: str, aspect_ratio: str) -> tuple[bytes, str]:
    """Lcon 仅支持 ``imageSize`` 2K/4K；界面选 1k 时仍走 2K 请求，再将成图缩至文档 1K 像素表。"""
    ar = (aspect_ratio or "1:1").strip()
    target = _LCON_1K_SIZE_BY_ASPECT.get(ar)
    try:
        with Image.open(io.BytesIO(raw)) as im0:
            im = ImageOps.exif_transpose(im0)
            if im.mode == "RGBA":
                rgb = Image.new("RGB", im.size, (255, 255, 255))
                rgb.paste(im, mask=im.split()[3])
                im = rgb
            elif im.mode != "RGB":
                im = im.convert("RGB")

            if target is None:
                w, h = im.size
                if w < 1 or h < 1:
                    return raw, mime
                m = max(w, h)
                if m <= 1024:
                    return raw, mime
                s = 1024 / m
                tw, th = max(1, int(round(w * s))), max(1, int(round(h * s)))
            else:
                tw, th = target

            out = im.resize((tw, th), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            out.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), "image/png"
    except Exception as e:
        logger.warning("lcon 1k downscale failed aspect=%s err=%s; returning upstream image", ar, e)
        return raw, mime


def _model_for_job(settings_model: str, job_resolution: str | None) -> str:
    explicit = (settings_model or "").strip().strip("/")
    if explicit:
        return explicit
    r = (job_resolution or "2k").strip().lower()
    if r == "4k":
        return _MODEL_4K
    return _MODEL_2K


def _extract_inline_image(data: dict[str, Any]) -> tuple[bytes, str] | None:
    cands = data.get("candidates")
    if not isinstance(cands, list):
        return None
    for cand in cands:
        if not isinstance(cand, dict):
            continue
        content = cand.get("content")
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for p in parts:
            if not isinstance(p, dict):
                continue
            inline = p.get("inlineData") or p.get("inline_data")
            if not isinstance(inline, dict):
                continue
            b64 = inline.get("data") or inline.get("bytesBase64Encoded")
            mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
            if isinstance(b64, str) and b64.strip():
                try:
                    return base64.standard_b64decode(b64), str(mime)
                except Exception:
                    continue
    return None


def _error_message_from_body(data: dict[str, Any]) -> str | None:
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("status")
        if msg:
            return str(msg)
    return None


class NanoMaxLconProvider(ImageProvider):
    kind = ProviderKind.nano_max

    def submit(self, job: Job) -> SubmitResult:
        cb.assert_closed("nano_max")
        api_key = next_nano_max_api_key()
        if not api_key:
            raise RuntimeError("NANO_MAX_API_KEY / NANO_MAX_API_KEYS（或回退的 NANO_API_KEY / NANO_API_KEYS）未配置")
        bind_nano_max_api_key_to_task(str(job.id), api_key)
        return SubmitResult(external_job_id=SYNC_ID_MAX)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        return _poll_lcon_gemini(
            external_job_id,
            job,
            expect_sync_id=SYNC_ID_MAX,
            circuit="nano_max",
            log_label="nano_max",
            brand_err="NanoBanana-Pro Max",
            use_max_pool=True,
        )


class NanoLiteLconProvider(ImageProvider):
    kind = ProviderKind.nano

    def submit(self, job: Job) -> SubmitResult:
        cb.assert_closed("nano_lcon")
        api_key = next_nano_api_key()
        if not api_key:
            raise RuntimeError("NANO_API_KEY / NANO_API_KEYS 未配置（Lite Lcon 文生图）")
        bind_nano_api_key_to_task(str(job.id), api_key)
        return SubmitResult(external_job_id=SYNC_ID_LITE)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        return _poll_lcon_gemini(
            external_job_id,
            job,
            expect_sync_id=SYNC_ID_LITE,
            circuit="nano_lcon",
            log_label="nano_lite",
            brand_err="NanoBanana-Pro Lite",
            use_max_pool=False,
        )


def _poll_lcon_gemini(
    external_job_id: str,
    job: Job,
    *,
    expect_sync_id: str,
    circuit: str,
    log_label: str,
    brand_err: str,
    use_max_pool: bool,
) -> PollResult:
    if external_job_id != expect_sync_id:
        return PollResult(True, 0.0, None, None, None, "invalid provider state")
    s = get_settings()
    cb.assert_closed(circuit)
    if use_max_pool:
        api_key = nano_max_api_key_for_task(str(job.id))
    else:
        api_key = nano_api_key_for_task(str(job.id))
    if not api_key:
        return PollResult(
            True,
            0.0,
            None,
            None,
            None,
            f"{brand_err}：未绑定到可用的 API Key（请检查 Redis 绑定与 NANO_*_API_KEYS）",
        )

    if use_max_pool:
        base = (s.nano_max_base_url or "https://n.lconai.com").rstrip("/")
        model = _model_for_job(s.nano_max_model, job.resolution)
    else:
        base = (s.nano_lcon_base_url or "https://n.lconai.com").rstrip("/")
        model = _model_for_job(s.nano_lcon_model, job.resolution)

    url = f"{base}/v1beta/models/{model}:generateContent"
    aspect = (job.aspect_ratio or "1:1").strip()
    image_size = _image_size_from_resolution(job.resolution)
    parts, parts_err = _parts_for_lcon_job(job)
    if parts_err:
        return PollResult(True, 0.0, None, None, None, parts_err)
    body: dict[str, Any] = {
        "contents": [{"parts": parts}],
        "generationConfig": {"imageConfig": {"aspectRatio": aspect, "imageSize": image_size}},
    }
    logger.info(
        "%s generateContent job_id=%s model=%s aspectRatio=%s imageSize=%s parts=%s ref_images=%s",
        log_label,
        job.id,
        model,
        aspect,
        image_size,
        len(parts),
        max(0, len(parts) - 1),
    )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    trust = bool(getattr(s, "nano_result_fetch_trust_env", True))
    timeout = _httpx_timeout_for_resolution(job.resolution)
    response_status: int | None = None
    response_body: bytes = b""
    last_err: BaseException | None = None
    for attempt in range(1, _LCON_POST_ATTEMPTS + 1):
        try:
            t0 = time.monotonic()
            with httpx.Client(timeout=timeout, trust_env=trust) as client:
                with client.stream("POST", url, json=body, headers=headers) as resp:
                    t_headers = time.monotonic() - t0
                    response_body = resp.read()
                    t_total = time.monotonic() - t0
                    response_status = resp.status_code
            logger.info(
                "%s generateContent http_timing job_id=%s total_s=%.2f headers_s=%.2f body_read_s=%.2f bytes=%s",
                log_label,
                job.id,
                t_total,
                t_headers,
                max(0.0, t_total - t_headers),
                len(response_body),
            )
            last_err = None
            break
        except Exception as e:
            last_err = e
            if _lcon_post_transient(e) and attempt < _LCON_POST_ATTEMPTS:
                wait = 2.0 ** (attempt - 1)
                logger.warning(
                    "%s generateContent transient error job_id=%s attempt=%s/%s wait=%.1fs: %s",
                    log_label,
                    job.id,
                    attempt,
                    _LCON_POST_ATTEMPTS,
                    wait,
                    e,
                )
                time.sleep(wait)
                continue
            logger.exception("%s request failed job_id=%s", log_label, job.id)
            cb.record_failure(circuit)
            return PollResult(True, 0.0, None, None, None, str(e))
    if response_status is None:
        msg = str(last_err) if last_err else "unknown error"
        logger.error("%s request exhausted retries job_id=%s err=%s", log_label, job.id, msg)
        cb.record_failure(circuit)
        return PollResult(True, 0.0, None, None, None, msg)
    try:
        parsed: Any = json.loads(response_body) if response_body else {}
    except Exception:
        parsed = None
    if should_trip_http_status(response_status):
        cb.record_failure(circuit)
        msg = _error_message_from_body(parsed) if isinstance(parsed, dict) else None
        body_txt = response_body.decode("utf-8", errors="replace")[:800] if response_body else ""
        detail = msg or body_txt or str(response_status)
        # 同步 generateContent：须 done=True，否则 Worker 会反复发起请求、任务长期 running
        return PollResult(
            True, 0.0, None, None, None, f"{brand_err} 上游错误 ({response_status}): {detail}"
        )
    if not (200 <= response_status < 300):
        msg = _error_message_from_body(parsed) if isinstance(parsed, dict) else None
        body_txt = response_body.decode("utf-8", errors="replace")[:800] if response_body else ""
        detail = msg or body_txt or str(response_status)
        return PollResult(
            True, 0.0, None, None, None, f"{brand_err} 上游错误 ({response_status}): {detail}"
        )
    if not isinstance(parsed, dict):
        return PollResult(True, 0.0, None, None, None, f"invalid JSON from {brand_err}")
    data = parsed
    err_msg = _error_message_from_body(data)
    if err_msg:
        return PollResult(True, 0.0, None, None, None, err_msg)
    got = _extract_inline_image(data)
    if not got:
        snippet = str(data)[:500]
        logger.warning("%s no inline image job_id=%s snippet=%s", log_label, job.id, snippet)
        return PollResult(True, 0.0, None, None, None, "响应中未找到图像数据（inlineData）")
    raw, mime = got
    if (job.resolution or "").strip().lower() == "1k":
        raw, mime = _downscale_lcon_result_to_1k(raw, mime, job.aspect_ratio or "1:1")
    cb.record_success(circuit)
    return PollResult(True, 1.0, raw, mime, None, None)
