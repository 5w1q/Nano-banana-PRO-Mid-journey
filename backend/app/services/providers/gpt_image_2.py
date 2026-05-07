"""LconAI OpenAI 形态 ``POST /v1/images/generations``（GPT-Image-2）。

文生图不传 ``image``。图生图 ``image`` 须为 **字符串数组**，每项为 **公网可访问的 ``https://`` 链接**（见仓库 ``GPT-Image-2`` 单图 / 多图 JSON 示例）；**不支持** Grsai 那种 ``data:*;base64,...`` 内联。

同步接口：``submit`` 返回哨兵 id，``poll`` 内完成请求与解析。密钥轮询 ``credpool:gpt_image_2``，
任务绑定 ``credpool:gpt_image_2:task:{job_id}``（与 Lite/Max Lcon 同步路径一致）。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import time
import uuid
from typing import Any

import httpx
from PIL import Image, ImageOps

from app.config import Settings, get_settings
from app.models.job import Job, JobType, ProviderKind
from app.services import circuit_breaker as cb
from app.services.circuit_breaker import should_trip_http_status
from app.services.credential_pool import (
    bind_gpt_image_2_api_key_to_task,
    bind_gpt_image_2_max_api_key_to_task,
    gpt_image_2_api_key_for_task,
    gpt_image_2_max_api_key_for_task,
    next_gpt_image_2_api_key,
    next_gpt_image_2_max_api_key,
)
from app.services.providers.base import ImageProvider, PollResult, SubmitResult
from app.services.providers.nano_grsai import _presign_host_inaccessible_to_grsai
from app.services.storage import get_bytes, presign_get_public, put_bytes

logger = logging.getLogger(__name__)


class GptImage2ReferenceUrlError(ValueError):
    """参考图预签 URL 不符合 Lcon ``image[]`` 公网 https 要求。"""


def _b64_pad(s: str) -> str:
    p = (-len(s)) % 4
    return s + ("=" * p) if p else s


def _decode_b64_json_to_bytes(b64: str) -> bytes:
    """解码 ``data[].b64_json``：去空白、``data:*;base64,`` 前缀、补 padding；兼容 ``-_`` url-safe 字母表。"""
    s = (b64 or "").strip()
    if not s:
        raise ValueError("empty b64_json")
    low = s[:200].lower()
    if "base64," in low:
        s = s.split("base64,", 1)[1].strip()
    elif s.startswith("data:") and "," in s:
        s = s.split(",", 1)[1].strip()
    s = "".join(s.split())
    if not s:
        raise ValueError("empty b64 payload")
    std = _b64_pad(s.replace("-", "+").replace("_", "/"))
    try:
        return base64.b64decode(std, validate=False)
    except Exception:
        pass
    try:
        return base64.urlsafe_b64decode(_b64_pad(s))
    except Exception as e:
        raise ValueError(str(e)) from e


SYNC_ID_GPT_IMAGE_2 = "__gpt_image_2_sync__"
SYNC_ID_GPT_IMAGE_2_MAX = "__gpt_image_2_max_sync__"

_CONNECT = 45.0
_READ_DEFAULT = 300.0
_POST_ATTEMPTS = 3

# ``size``：与仓库 ``GPT-Image-2确认尺寸.txt`` 第三列「请求 size」一致（Lcon 实测 200）；OpenAPI 枚举外尺寸文档允许自行测试。
# 宽高须被 16 整除；实际输出像素以返回图为准（同文件第五、六列）。
# 分档 1K/2K/4K 仅由 ``size`` 体现，**不要** 发 ``quality``。
_GPT_IMAGE2_LAND = frozenset({"16:9", "21:9", "3:2", "4:3", "5:4"})
_GPT_IMAGE2_PORT = frozenset({"9:16", "2:3", "3:4", "4:5"})

_GPT_IMAGE2_LAND_1K_SIZE: dict[str, str] = {
    "16:9": "1376x768",
    "21:9": "1584x672",
    "3:2": "1264x848",
    "4:3": "1200x896",
    "5:4": "1152x928",
}
_GPT_IMAGE2_PORT_1K_SIZE: dict[str, str] = {
    "9:16": "768x1376",
    "2:3": "848x1264",
    "3:4": "896x1200",
    "4:5": "928x1152",
}

_GPT_IMAGE2_LAND_2K_SIZE: dict[str, str] = {
    "16:9": "2752x1536",
    "21:9": "3168x1344",
    "3:2": "2528x1696",
    "4:3": "2400x1792",
    "5:4": "2304x1856",
}
_GPT_IMAGE2_PORT_2K_SIZE: dict[str, str] = {
    "9:16": "1536x2752",
    "2:3": "1696x2528",
    "3:4": "1792x2400",
    "4:5": "1856x2304",
}

_GPT_IMAGE2_LAND_4K_SIZE: dict[str, str] = {
    "16:9": "3840x2160",
    "21:9": "6336x2688",
    "3:2": "5056x3392",
    "4:3": "4800x3584",
    "5:4": "4608x3712",
}
_GPT_IMAGE2_PORT_4K_SIZE: dict[str, str] = {
    "9:16": "2160x3840",
    "2:3": "3392x5056",
    "3:4": "3584x4800",
    "4:5": "3712x4608",
}


def _job_type_value(job: Job) -> str:
    jt = job.job_type
    if isinstance(jt, JobType):
        return jt.value
    if isinstance(jt, str):
        return jt
    v = getattr(jt, "value", None)
    return str(v) if v is not None else str(jt)


def _size_for_aspect_and_resolution(aspect_ratio: str | None, resolution: str | None) -> str:
    """返回 ``/v1/images/generations`` 的 ``size`` 字符串（与 ``GPT-Image-2确认尺寸.txt`` 请求列一致）。"""
    a = (aspect_ratio or "1:1").strip()
    r = (resolution or "2k").strip().lower()
    if r not in ("1k", "2k", "4k"):
        r = "2k"
    if a == "1:1":
        if r == "1k":
            return "1024x1024"
        if r == "4k":
            return "2160x2160"
        return "2048x2048"
    if a in _GPT_IMAGE2_LAND:
        if r == "1k":
            return _GPT_IMAGE2_LAND_1K_SIZE.get(a, "1376x768")
        if r == "4k":
            return _GPT_IMAGE2_LAND_4K_SIZE.get(a, "3840x2160")
        return _GPT_IMAGE2_LAND_2K_SIZE.get(a, "2752x1536")
    if a in _GPT_IMAGE2_PORT:
        if r == "1k":
            return _GPT_IMAGE2_PORT_1K_SIZE.get(a, "768x1376")
        if r == "4k":
            return _GPT_IMAGE2_PORT_4K_SIZE.get(a, "2160x3840")
        return _GPT_IMAGE2_PORT_2K_SIZE.get(a, "1536x2752")
    if r == "1k":
        return "1024x1024"
    if r == "4k":
        return "2160x2160"
    return "2048x2048"


def _poll_transient(exc: BaseException) -> bool:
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


def _gpt_generations_post_retryable(exc: BaseException) -> bool:
    """``POST /generations`` 是否值得整段读超时后再重试。

    ``RemoteProtocolError`` / 已断连类 ``ReadError``（如 *Server disconnected*）多为上游已放弃本次会话，
    立即失败并写库，避免任务在「假进度」下再卡数分钟（与 Lite/Max 同步失败观感一致）。
    """
    if isinstance(exc, httpx.RemoteProtocolError):
        return False
    if isinstance(exc, httpx.ReadError):
        if "disconnect" in str(exc).lower():
            return False
    return _poll_transient(exc)


def _gpt_generations_likely_proxy_disconnect(exc: BaseException) -> bool:
    """代理链路常见断连：可改为直连（trust_env=False）再试。"""
    if isinstance(exc, httpx.RemoteProtocolError):
        return True
    if isinstance(exc, httpx.ReadError):
        txt = str(exc).lower()
        if "disconnect" in txt or "disconnected" in txt:
            return True
    return False


def _generations_error_detail(parsed: Any) -> str | None:
    """解析 ``/v1/images/generations`` 错误 JSON（OpenAI 形、Lcon 扁平、FastAPI detail 等）。"""
    if not isinstance(parsed, dict):
        return None
    err = parsed.get("error")
    if isinstance(err, dict):
        msg = err.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
        det = err.get("detail")
        if isinstance(det, str) and det.strip():
            return det.strip()
    for key in ("message", "msg", "detail", "error_description", "reason"):
        v = parsed.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def _mime_for_upload_key(key: str) -> str:
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    if ext in ("jpg", "jpeg"):
        return "image/jpeg"
    if ext == "webp":
        return "image/webp"
    if ext == "gif":
        return "image/gif"
    return "image/png"


def _image_to_rgb_for_jpeg(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA"):
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def _prepare_gpt_ref_upload_bytes(
    raw: bytes,
    upload_key: str,
    *,
    threshold: int,
    max_edge: int,
    quality: int,
) -> tuple[bytes, str, bool]:
    """大图先压成 JPEG；与 ``nano_grsai._prepare_inline_ref_bytes`` 同策略。返回 (bytes, mime, did_downscale)。"""
    threshold = max(1, int(threshold))
    max_edge = max(512, int(max_edge))
    q = min(95, max(60, int(quality)))
    if len(raw) <= threshold:
        return raw, _mime_for_upload_key(upload_key), False
    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        longest = max(w, h)
        if longest > max_edge:
            scale = max_edge / float(longest)
            nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        rgb = _image_to_rgb_for_jpeg(im)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=q, optimize=True)
        out = buf.getvalue()
        logger.info(
            "gpt_image_2 ref downscaled upload_key=%s in_bytes=%s out_jpeg_bytes=%s max_edge=%s",
            upload_key,
            len(raw),
            len(out),
            max_edge,
        )
        return out, "image/jpeg", True
    except Exception as e:
        logger.warning("gpt_image_2 ref downscale failed upload_key=%s: %s; using original bytes", upload_key, e)
        return raw, _mime_for_upload_key(upload_key), False


def _gpt_image2_image_field_item(job: Job, upload_key: str, s: Settings) -> str:
    """``image[]`` 单元素：仅 **https://** 公网预签 URL（与 ``GPT-Image-2`` 文档单图/多图示例一致）。"""
    raw = get_bytes(upload_key)
    th = max(1, int(getattr(s, "gpt_image_2_ref_downscale_if_larger_than_bytes", 1_000_000) or 1_000_000))
    max_e = max(512, int(getattr(s, "gpt_image_2_ref_max_edge", 2048) or 2048))
    qual = int(getattr(s, "gpt_image_2_ref_jpeg_quality", 88) or 88)
    prepared, mime, did_downscale = _prepare_gpt_ref_upload_bytes(
        raw, upload_key, threshold=th, max_edge=max_e, quality=qual
    )
    if not did_downscale:
        url = presign_get_public(upload_key, expires_in=7200)
    else:
        new_key = f"uploads/{job.user_id}/gpt-image-2-ref-{uuid.uuid4().hex}.jpg"
        put_bytes(new_key, prepared, mime)
        url = presign_get_public(new_key, expires_in=7200)

    if _presign_host_inaccessible_to_grsai(url):
        raise GptImage2ReferenceUrlError(
            "GPT-Image-2 的 image 参数仅支持文档中的 **公网 https:// 图片链接**（数组内一项=单图，多项=多图），"
            "不支持 data URI。当前预签 URL 的 host 为内网/回环/常见私网，Lcon 无法拉图。"
            "请将 S3_PRESIGN_ENDPOINT_URL（或对象存储公网入口）配置为外网可达地址后重试。"
        )
    u = url.strip()
    if not u.lower().startswith("https://"):
        raise GptImage2ReferenceUrlError(
            "GPT-Image-2 参考图须为 **https://** URL（见 GPT-Image-2 文档示例）。"
            f"当前预签不以 https 开头：{u[:96]}…"
        )
    return u


class GptImage2Provider(ImageProvider):
    def __init__(self, *, max_mode: bool = False) -> None:
        self.max_mode = bool(max_mode)
        self.kind = ProviderKind.gpt_image_2_max if self.max_mode else ProviderKind.gpt_image_2
        self._provider_name = "GPT-Image-2-Max" if self.max_mode else "GPT-Image-2-Lite"
        self._log_tag = "gpt_image_2_max" if self.max_mode else "gpt_image_2"
        self._circuit = "gpt_image_2_max" if self.max_mode else "gpt_image_2"
        self._sync_id = SYNC_ID_GPT_IMAGE_2_MAX if self.max_mode else SYNC_ID_GPT_IMAGE_2

    def _pick_api_key(self) -> str:
        return next_gpt_image_2_max_api_key() if self.max_mode else next_gpt_image_2_api_key()

    def _bind_api_key(self, task_id: str, api_key: str) -> None:
        if self.max_mode:
            bind_gpt_image_2_max_api_key_to_task(task_id, api_key)
        else:
            bind_gpt_image_2_api_key_to_task(task_id, api_key)

    def _api_key_for_task(self, task_id: str) -> str:
        return gpt_image_2_max_api_key_for_task(task_id) if self.max_mode else gpt_image_2_api_key_for_task(task_id)

    def submit(self, job: Job) -> SubmitResult:
        cb.assert_closed(self._circuit)
        api_key = self._pick_api_key()
        if not api_key:
            if self.max_mode:
                raise RuntimeError("GPT_IMAGE_2_MAX_API_KEY / GPT_IMAGE_2_MAX_API_KEYS 未配置")
            raise RuntimeError("GPT_IMAGE_2_API_KEY / GPT_IMAGE_2_API_KEYS 未配置")
        self._bind_api_key(str(job.id), api_key)
        return SubmitResult(external_job_id=self._sync_id)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        if external_job_id != self._sync_id:
            return PollResult(True, 0.0, None, None, None, "invalid provider state")
        s = get_settings()
        cb.assert_closed(self._circuit)
        api_key = self._api_key_for_task(str(job.id))
        if not api_key:
            cfg = "GPT_IMAGE_2_MAX_API_KEYS" if self.max_mode else "GPT_IMAGE_2_API_KEYS"
            return PollResult(True, 0.0, None, None, None, f"未绑定到可用的 {self._provider_name} API Key（请检查 Redis 绑定与 {cfg}）")

        base = (
            (s.gpt_image_2_max_base_url if self.max_mode else s.gpt_image_2_base_url) or "https://n.lconai.com"
        ).rstrip("/")
        url = f"{base}/v1/images/generations"
        model_cfg = s.gpt_image_2_max_model if self.max_mode else s.gpt_image_2_model
        model = (model_cfg or "gpt-image-2-pro").strip() or "gpt-image-2-pro"
        n_cfg = getattr(s, "gpt_image_2_max_n", 1) if self.max_mode else getattr(s, "gpt_image_2_n", 1)
        n = max(1, min(10, int(n_cfg or 1)))
        prompt = (job.prompt_submitted or job.prompt_original or "").strip()
        if not prompt:
            return PollResult(True, 0.0, None, None, None, "提示词为空")

        jt = _job_type_value(job)
        keys = list(job.payload.get("upload_keys") or [])
        image_urls: list[str] | None = None
        if jt in ("image_to_image", "multi_image"):
            if not keys:
                return PollResult(True, 0.0, None, None, None, "图生图缺少参考图")
            try:
                image_urls = [_gpt_image2_image_field_item(job, k, s) for k in keys]
            except GptImage2ReferenceUrlError as e:
                return PollResult(True, 0.0, None, None, None, str(e))

        # Lcon 文档：response_format 支持 ``url`` / ``b64_json``；默认 b64_json 避免再 GET OSS/CDN（系统 HTTP 代理上常见 SSL EOF）
        rf = (getattr(s, "gpt_image_2_response_format", None) or "b64_json").strip().lower()
        if rf not in ("url", "b64_json"):
            rf = "b64_json"
        # 单图/多图参考不带 quality。文生图亦**勿**发 ``quality``：``gpt-image-2-pro`` 对 ``1K``/``2K``/``4K`` 会 400「不合法的 quality」，由 ``size`` 表达档位即可。
        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": n,
            "size": _size_for_aspect_and_resolution(job.aspect_ratio, job.resolution),
            "response_format": rf,
        }
        if image_urls is not None:
            body["image"] = image_urls

        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        # POST：是否走系统 HTTP(S)_PROXY；图生图体量大经代理易断连，可直连时建议 false
        post_trust = bool(getattr(s, "gpt_image_2_result_fetch_trust_env", True))
        url_dl_trust = bool(getattr(s, "gpt_image_2_result_url_trust_env", False))
        read_timeout = float(getattr(s, "gpt_image_2_post_read_timeout_sec", _READ_DEFAULT) or _READ_DEFAULT)
        read_timeout = max(30.0, min(600.0, read_timeout))

        timeout = httpx.Timeout(connect=_CONNECT, read=read_timeout, write=120.0, pool=60.0)

        logger.info(
            "%s generations job_id=%s model=%s n=%s resolution=%s size=%s ref_urls=%s read_timeout=%.0fs",
            self._log_tag,
            job.id,
            model,
            n,
            (job.resolution or "-").strip(),
            body["size"],
            len(image_urls) if image_urls else 0,
            read_timeout,
        )

        response_status: int | None = None
        response_body: bytes = b""
        last_err: BaseException | None = None
        post_t0 = time.monotonic()
        for attempt in range(1, _POST_ATTEMPTS + 1):
            trust_env_candidates: list[bool] = [post_trust]
            # 若默认走系统代理，遇到上游“未回响应直接断连”时，补一次直连尝试。
            if post_trust:
                trust_env_candidates.append(False)
            try:
                for trust_env_now in trust_env_candidates:
                    logger.info(
                        "%s http_post_begin job_id=%s attempt=%s/%s trust_env=%s",
                        self._log_tag,
                        job.id,
                        attempt,
                        _POST_ATTEMPTS,
                        trust_env_now,
                    )
                    try:
                        with httpx.Client(timeout=timeout, trust_env=trust_env_now) as client:
                            resp = client.post(url, json=body, headers=headers)
                            response_status = resp.status_code
                            response_body = resp.content
                        last_err = None
                        logger.info(
                            "%s http_post_done job_id=%s status=%s elapsed=%.1fs body_len=%s trust_env=%s",
                            self._log_tag,
                            job.id,
                            response_status,
                            time.monotonic() - post_t0,
                            len(response_body),
                            trust_env_now,
                        )
                        break
                    except Exception as e_inner:
                        last_err = e_inner
                        # 仅在“疑似代理断连”时，尝试同轮直连；其他异常按原策略走外层重试。
                        if trust_env_now and _gpt_generations_likely_proxy_disconnect(e_inner):
                            logger.warning(
                                "%s proxy path disconnected job_id=%s attempt=%s/%s; retry direct trust_env=false",
                                self._log_tag,
                                job.id,
                                attempt,
                                _POST_ATTEMPTS,
                            )
                            continue
                        raise
                if response_status is not None:
                    break
            except Exception as e:
                last_err = e
                if _gpt_generations_post_retryable(e) and attempt < _POST_ATTEMPTS:
                    wait = 2.0 ** (attempt - 1)
                    logger.warning(
                        "%s transient error job_id=%s attempt=%s/%s wait=%.1fs: %s",
                        self._log_tag,
                        job.id,
                        attempt,
                        _POST_ATTEMPTS,
                        wait,
                        e,
                    )
                    time.sleep(wait)
                    continue
                logger.exception("%s request failed job_id=%s", self._log_tag, job.id)
                cb.record_failure(self._circuit)
                return PollResult(True, 0.0, None, None, None, str(e))

        if response_status is None:
            msg = str(last_err) if last_err else "unknown error"
            cb.record_failure(self._circuit)
            return PollResult(True, 0.0, None, None, None, msg)

        try:
            parsed: Any = json.loads(response_body) if response_body else {}
        except Exception:
            parsed = None

        if should_trip_http_status(response_status):
            cb.record_failure(self._circuit)
            msg = _generations_error_detail(parsed) if isinstance(parsed, dict) else None
            body_txt = response_body.decode("utf-8", errors="replace")[:800] if response_body else ""
            detail = msg or body_txt or str(response_status)
            # 同步型 provider 必须 done=True，否则 Worker 会误以为可轮询而反复 POST、任务长期 running
            return PollResult(
                True, 0.0, None, None, None, f"{self._provider_name} 上游错误 ({response_status}): {detail}"
            )

        if not (200 <= response_status < 300):
            msg = _generations_error_detail(parsed) if isinstance(parsed, dict) else None
            body_txt = response_body.decode("utf-8", errors="replace")[:800] if response_body else ""
            detail = msg or body_txt or str(response_status)
            return PollResult(
                True, 0.0, None, None, None, f"{self._provider_name} 上游错误 ({response_status}): {detail}"
            )

        if not isinstance(parsed, dict):
            return PollResult(True, 0.0, None, None, None, "invalid JSON from GPT-Image-2")

        err_msg = _generations_error_detail(parsed)
        if err_msg:
            return PollResult(True, 0.0, None, None, None, err_msg)

        rows = parsed.get("data")
        if not isinstance(rows, list) or not rows:
            return PollResult(True, 0.0, None, None, None, "响应中未找到 data[]")

        out: list[tuple[bytes, str]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            b64 = item.get("b64_json")
            u = item.get("url")
            if isinstance(b64, str) and b64.strip():
                try:
                    raw = _decode_b64_json_to_bytes(b64)
                    out.append((raw, "image/png"))
                    continue
                except Exception as e:
                    if isinstance(u, str) and u.strip():
                        logger.warning(
                            "%s b64_json decode failed job_id=%s, fallback to url: %s",
                            self._log_tag,
                            job.id,
                            e,
                        )
                    else:
                        return PollResult(True, 0.0, None, None, None, f"解码 b64_json 失败: {e}")
            if isinstance(u, str) and u.strip():
                uu = u.strip()
                for dl_attempt in range(1, 3):
                    try:
                        with httpx.Client(timeout=httpx.Timeout(180.0), trust_env=url_dl_trust) as dl:
                            r2 = dl.get(uu)
                            r2.raise_for_status()
                            raw2 = r2.content
                            ct = (r2.headers.get("content-type") or "image/png").split(";")[0].strip()
                            out.append((raw2, ct or "image/png"))
                            break
                    except Exception as e:
                        if dl_attempt < 2 and _poll_transient(e):
                            time.sleep(1.5 * dl_attempt)
                            continue
                        cb.record_failure(self._circuit)
                        return PollResult(
                            True,
                            0.0,
                            None,
                            None,
                            None,
                            f"下载结果图失败: {e}（建议 GPT_IMAGE_2_RESPONSE_FORMAT=b64_json 免二次 GET；url 模式下可设 GPT_IMAGE_2_RESULT_URL_TRUST_ENV=false 直连 CDN）",
                        )

        if not out:
            return PollResult(True, 0.0, None, None, None, "响应中无可用图像（url / b64_json）")

        cb.record_success(self._circuit)
        if len(out) == 1:
            b, m = out[0]
            return PollResult(True, 1.0, b, m, None, None)
        return PollResult(True, 1.0, None, None, None, None, images=out)
