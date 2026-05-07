"""Grsai Nano Banana: POST /v1/draw/nano-banana + POST /v1/draw/result (async webHook=-1 pattern).

- **Lite**（``provider=nano``，``PROVIDER_MODE_NANO=grsai``）：``NANO_BASE_URL`` + ``NANO_GRSAI_*``。
- **Max**（``provider=nano_max``，``PROVIDER_MODE_NANO_MAX=grsai``）：须配置 ``NANO_MAX_GRSAI_BASE_URL``（与 Lite 的 ``NANO_BASE_URL`` 隔离）；Key 池 ``credpool:nano_max_grsai``；参考图缩放用 ``NANO_MAX_GRSAI_REF_*``（与 ``NANO_GRSAI_REF_*`` 独立，默认数值相同）。

图生图与多图参考共用 ``urls`` 数组；顺序与 ``upload_keys`` 一致。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import math
import ssl
import time
from typing import Any
from urllib import request as urllib_request
from urllib.parse import urlparse

import httpx
from PIL import Image, ImageOps

from app.config import get_settings
from app.models.job import Job, JobType, ProviderKind
from app.services import circuit_breaker as cb
from app.services.credential_pool import (
    bind_nano_grsai_api_key_to_task,
    bind_nano_max_grsai_api_key_to_task,
    nano_grsai_api_key_for_task,
    nano_max_grsai_api_key_for_task,
    next_nano_grsai_api_key,
    next_nano_max_grsai_api_key,
)
from app.services.providers.base import ImageProvider, PollResult, SubmitResult
from app.services.storage import get_bytes, presign_get_public

logger = logging.getLogger(__name__)

# 单张参考图以内联 Base64 写入 JSON 时的字节上限（避免请求体过大）
_MAX_INLINE_REF_BYTES = 12 * 1024 * 1024


def _resolve_grsai_draw_model(job: Job, configured_model: str) -> str:
    """文生图 / 图生图 / 多图参考：1K、2K → nano-banana-pro-vip，4K → nano-banana-pro-4k-vip（仅 Pro 系列配置名时自动切换）。"""
    cfg = (configured_model or "nano-banana-pro").strip()
    if job.job_type not in (JobType.text_to_image, JobType.image_to_image, JobType.multi_image):
        return cfg
    if cfg not in ("nano-banana-pro", "nano-banana-pro-cl", "nano-banana-pro-vip", "nano-banana-pro-4k-vip"):
        return cfg
    res = (job.resolution or "2k").strip().lower()
    if res == "4k":
        return "nano-banana-pro-4k-vip"
    if res in ("1k", "2k"):
        return "nano-banana-pro-vip"
    return cfg


def _image_to_rgb_for_jpeg(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA"):
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def _grsai_ref_resize_params(settings: Any, *, max_grsai: bool) -> tuple[int, int, int]:
    """返回 (downscale_threshold_bytes, max_edge, jpeg_quality)。Lite 与 Max Grsai 各自独立配置。"""
    if max_grsai:
        return (
            int(settings.nano_max_grsai_ref_downscale_if_larger_than_bytes or 1_000_000),
            int(settings.nano_max_grsai_ref_max_edge or 2048),
            int(settings.nano_max_grsai_ref_jpeg_quality or 88),
        )
    return (
        int(getattr(settings, "nano_grsai_ref_downscale_if_larger_than_bytes", 1_000_000) or 1_000_000),
        int(getattr(settings, "nano_grsai_ref_max_edge", 2048) or 2048),
        int(getattr(settings, "nano_grsai_ref_jpeg_quality", 88) or 88),
    )


def _prepare_inline_ref_bytes(
    raw: bytes,
    key: str,
    *,
    threshold: int,
    max_edge: int,
    quality: int,
) -> tuple[bytes, str]:
    """大图先压成 JPEG 再内联，避免 JSON 数 MB 导致上游忽略 ``urls``（仍返回 200）。Lite/Max 由调用方传入阈值。"""
    threshold = max(1, int(threshold))
    max_edge = max(512, int(max_edge))
    q = min(95, max(60, int(quality)))
    if len(raw) <= threshold:
        return raw, _mime_for_upload_key(key)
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
            "grsai ref downscaled for inline key=%s in_bytes=%s out_jpeg_bytes=%s max_edge=%s",
            key,
            len(raw),
            len(out),
            max_edge,
        )
        return out, "image/jpeg"
    except Exception as e:
        logger.warning("grsai ref downscale failed key=%s: %s; using original bytes", key, e)
        return raw, _mime_for_upload_key(key)


def _mime_for_upload_key(key: str) -> str:
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
    if ext in ("jpg", "jpeg"):
        return "image/jpeg"
    if ext == "webp":
        return "image/webp"
    if ext == "gif":
        return "image/gif"
    return "image/png"


def _presign_host_inaccessible_to_grsai(url: str) -> bool:
    """Grsai 云端无法拉取：回环、容器名、常见 RFC1918 私网（预签名 URL 的 host）。"""
    try:
        h = (urlparse(url).hostname or "").lower().strip()
    except Exception:
        return True
    if not h:
        return True
    if h in ("localhost", "127.0.0.1", "::1", "minio"):
        return True
    parts = h.split(".")
    if len(parts) == 4 and all(x.isdigit() for x in parts):
        a, b, _, _ = (int(x) for x in parts)
        if a == 10:
            return True
        if a == 172 and 16 <= b <= 31:
            return True
        if a == 192 and b == 168:
            return True
        if a == 127:
            return True
    return False


def _inline_ref_string(raw: bytes, mime: str, *, as_data_uri: bool) -> str:
    b64 = base64.standard_b64encode(raw).decode("ascii")
    if as_data_uri:
        return f"data:{mime};base64,{b64}"
    return b64


def _grsai_reference_urls(keys: list[str], *, max_grsai: bool = False) -> list[str]:
    """构建官方 ``urls`` 数组（与图生图 / 多图参考共用）。

    文档：``urls`` 选填，array；每项为参考图 **URL 或 Base64**。多图时数组含多项，顺序与 ``keys`` 一致。
    超过阈值的内联前会按 Lite/Max 各自 ``*_REF_*`` 做缩边长 + JPEG（与 ``NANO_GRSAI_REF_*`` / ``NANO_MAX_GRSAI_REF_*`` 对应）。
    """
    s = get_settings()
    th, me, jq = _grsai_ref_resize_params(s, max_grsai=max_grsai)
    always_inline = bool(getattr(s, "nano_grsai_ref_always_inline", False))
    as_data_uri = bool(getattr(s, "nano_grsai_ref_inline_data_uri", False))
    out: list[str] = []
    for k in keys:
        url = presign_get_public(k, expires_in=7200)
        use_inline = always_inline or _presign_host_inaccessible_to_grsai(url)
        if not use_inline:
            out.append(url)
            continue
        try:
            raw = get_bytes(k)
        except Exception as e:
            logger.warning("grsai ref inline get_bytes failed key=%s: %s", k, e)
            out.append(url)
            continue
        raw, mime = _prepare_inline_ref_bytes(raw, k, threshold=th, max_edge=me, quality=jq)
        if len(raw) > _MAX_INLINE_REF_BYTES:
            logger.warning(
                "grsai ref key=%s size=%s exceeds inline cap; using presigned URL (Grsai may not reach host)",
                k,
                len(raw),
            )
            out.append(url)
            continue
        inline = _inline_ref_string(raw, mime, as_data_uri=as_data_uri)
        logger.info(
            "grsai ref inline key=%s payload_bytes=%s mime=%s encoding=%s",
            k,
            len(raw),
            mime,
            "data_uri" if as_data_uri else "raw_base64",
        )
        out.append(inline)
    return out


def _unwrap(data: dict[str, Any]) -> dict[str, Any]:
    inner = data.get("data")
    if isinstance(inner, dict):
        return inner
    return data


def _grsai_api_base(raw: str) -> str:
    """NANO_BASE_URL may be origin only or mistakenly include /v1/draw/nano-banana."""
    u = raw.rstrip("/")
    suffix = "/v1/draw/nano-banana"
    if u.lower().endswith(suffix.lower()):
        return u[: -len(suffix)].rstrip("/") or u
    return u


def _download_result_bytes_urllib(url: str) -> tuple[bytes, str]:
    req = urllib_request.Request(
        str(url),
        headers={"User-Agent": "NanoBananaWorkbench/1.0 (urllib)"},
        method="GET",
    )
    with urllib_request.urlopen(req, timeout=300) as r:
        data = r.read()
        ctype = r.headers.get("content-type", "image/png")
        if isinstance(ctype, str) and ";" in ctype:
            ctype = ctype.split(";", 1)[0].strip()
        return data, ctype or "image/png"


def _download_result_bytes(url: str) -> tuple[bytes, str]:
    """Fetch image from Grsai/CDN; retries on transient TLS and read errors."""
    url_prefix = str(url).split("?", 1)[0][:200]
    logger.info("grsai result image download start url_prefix=%s (read 最长约 300s，此期间 Celery 日志可能不再刷 draw/result)", url_prefix)
    s = get_settings()
    timeout = httpx.Timeout(60.0, connect=30.0, read=300.0, write=30.0)
    headers = {"User-Agent": "NanoBananaWorkbench/1.0 (result-fetch)"}
    last: Exception | None = None
    host = urlparse(str(url)).netloc or "?"
    for attempt in range(5):
        try:
            with httpx.Client(
                timeout=timeout,
                follow_redirects=True,
                trust_env=s.nano_result_fetch_trust_env,
            ) as client:
                r = client.get(str(url), headers=headers)
                r.raise_for_status()
                mime = r.headers.get("content-type", "image/png")
                if isinstance(mime, str) and ";" in mime:
                    mime = mime.split(";", 1)[0].strip()
                logger.info(
                    "grsai result image download ok bytes=%s mime=%s host=%s",
                    len(r.content),
                    mime or "image/png",
                    urlparse(str(url)).netloc or "?",
                )
                return r.content, mime or "image/png"
        except (httpx.ReadError, httpx.ConnectError, httpx.RemoteProtocolError, ssl.SSLError) as e:
            last = e
            logger.warning(
                "grsai result image download attempt %s host=%s: %s",
                attempt + 1,
                host,
                e,
            )
            if attempt < 4:
                time.sleep(min(8.0, 1.0 * (2**attempt)))
        except httpx.HTTPError as e:
            last = e
            if attempt < 4 and getattr(e, "response", None) is not None:
                sc = e.response.status_code
                if sc in (429, 500, 502, 503, 504):
                    time.sleep(min(8.0, 1.0 * (2**attempt)))
                    continue
            raise
    logger.warning("grsai httpx download exhausted for host=%s, trying urllib fallback", host)
    try:
        raw, mime = _download_result_bytes_urllib(url)
        logger.info("grsai urllib fallback ok bytes=%s mime=%s", len(raw), mime)
        return raw, mime
    except Exception as uerr:
        logger.error("grsai urllib fallback failed host=%s: %s", host, uerr)
    assert last is not None
    raise last


def _bytes_from_result_item(item: dict[str, Any]) -> tuple[bytes, str] | None:
    """Grsai may return url fields or base64 payloads."""
    mime_guess = "image/png"
    for mk in ("mimeType", "mime", "content_type"):
        v = item.get(mk)
        if isinstance(v, str) and "/" in v:
            mime_guess = v
            break
    for bk in ("base64", "b64", "imageData", "image_base64"):
        b64 = item.get(bk)
        if isinstance(b64, str) and len(b64) > 32:
            try:
                raw = base64.b64decode(b64.strip(), validate=False)
                if len(raw) > 64:
                    return raw, mime_guess
            except Exception:
                continue
    for uk in (
        "url",
        "resultUrl",
        "imageUrl",
        "image_url",
        "result_url",
        "image",
        "fileUrl",
        "file_url",
        "src",
        "output",
        "outputUrl",
        "output_url",
    ):
        u = item.get(uk)
        if isinstance(u, str):
            u = u.strip()
            if u.startswith(("http://", "https://")):
                return _download_result_bytes(u)
    return None


def _append_rows_from_response_json_str(rows: list[dict[str, Any]], s: str) -> None:
    try:
        parsed: Any = json.loads(s.strip())
    except (json.JSONDecodeError, TypeError, AttributeError):
        return
    if isinstance(parsed, str) and parsed.startswith(("http://", "https://")):
        rows.append({"url": parsed})
        return
    if isinstance(parsed, list):
        for el in parsed:
            if isinstance(el, str) and el.startswith(("http://", "https://")):
                rows.append({"url": el})
            elif isinstance(el, dict):
                rows.append(el)


def _candidate_payload_roots(data: dict[str, Any]) -> list[dict[str, Any]]:
    """同一响应里 status/results 可能在外层、data 内层、result 嵌套或 JSON 字符串里，全部扫一遍。
    顺序：优先内层 payload（避免外层 envelope 的 progress=0 / status=processing 盖住真实结果）。
    """
    out: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add(d: dict[str, Any]) -> None:
        sid = id(d)
        if sid in seen:
            return
        seen.add(sid)
        out.append(d)

    if not isinstance(data, dict):
        return out

    unwrapped = _unwrap(data)
    inner_distinct = isinstance(unwrapped, dict) and id(unwrapped) != id(data)
    if inner_distinct:
        add(unwrapped)

    raw = data.get("data")
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            j = json.loads(raw)
            if isinstance(j, dict):
                add(j)
        except json.JSONDecodeError:
            pass

    for src in (unwrapped if isinstance(unwrapped, dict) else None, data):
        if not isinstance(src, dict):
            continue
        for k in ("result", "payload", "body", "record", "task", "detail"):
            v = src.get(k)
            if isinstance(v, dict):
                add(v)
            elif isinstance(v, str) and v.strip().startswith("{"):
                try:
                    j = json.loads(v)
                    if isinstance(j, dict):
                        add(j)
                except json.JSONDecodeError:
                    pass

    add(data)
    return out


def _gather_result_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """合并各层 results、urls、response(JSON 字符串) 等常见形态。"""
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add_row(d: dict[str, Any]) -> None:
        sid = id(d)
        if sid in seen:
            return
        seen.add(sid)
        rows.append(d)

    for root in _candidate_payload_roots(data):
        r = root.get("results")
        if isinstance(r, list):
            for item in r:
                if isinstance(item, dict):
                    add_row(item)
        urls = root.get("urls")
        if isinstance(urls, list):
            for u in urls:
                if isinstance(u, str) and u.startswith(("http://", "https://")):
                    add_row({"url": u})
        resp = root.get("response")
        if isinstance(resp, str):
            _append_rows_from_response_json_str(rows, resp)
    return rows


def _norm_status(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "succeeded" if v else ""
    if isinstance(v, (int, float)):
        i = int(v)
        if i == 2:
            return "failed"
        return str(i)
    return str(v).strip().lower()


def _first_image_from_rows(rows: list[dict[str, Any]]) -> tuple[bytes, str] | None:
    for row in rows:
        got = _bytes_from_result_item(row)
        if got:
            return got
    return None


def _try_top_level_image(data: dict[str, Any]) -> tuple[bytes, str] | None:
    for top in _candidate_payload_roots(data):
        got = _bytes_from_result_item(top)
        if got:
            return got
    return None


def _pick_status(data: dict[str, Any]) -> str:
    roots = _candidate_payload_roots(data)
    for root in roots:
        r = root.get("results")
        if isinstance(r, list) and len(r) > 0:
            for k in ("status", "state", "task_status"):
                if k in root and root[k] is not None:
                    return _norm_status(root[k])
    for root in roots:
        for k in ("status", "state", "task_status"):
            if k in root and root[k] is not None:
                return _norm_status(root[k])
    return ""


_PROGRESS_KEYS = (
    "progress",
    "Progress",
    "percent",
    "percentage",
    "progressPercent",
    "progress_pct",
)


def _try_parse_progress_percent(raw: Any) -> float | None:
    """将上游进度字段解析为「百分比数值」：常见为 0~100，或带 %% 的字符串。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        v = float(raw)
        return v if math.isfinite(v) else None
    if isinstance(raw, str):
        t = raw.strip().rstrip("%").strip()
        if not t:
            return None
        try:
            v = float(t)
            return v if math.isfinite(v) else None
        except ValueError:
            return None
    return None


def _collect_grsai_progress_percents(data: dict[str, Any]) -> list[float]:
    """从各层 payload 与 ``results[]`` 条目中收集进度（取 max 前合并），避免外层 progress=0 盖住 ``data.progress``。"""
    out: list[float] = []

    def push_from_dict(d: dict[str, Any]) -> None:
        for k in _PROGRESS_KEYS:
            if k not in d:
                continue
            v = _try_parse_progress_percent(d.get(k))
            if v is not None:
                out.append(v)

    for root in _candidate_payload_roots(data):
        push_from_dict(root)
        res = root.get("results")
        if isinstance(res, list):
            for item in res:
                if isinstance(item, dict):
                    push_from_dict(item)
    return out


def _best_grsai_progress_percent(data: dict[str, Any]) -> float | None:
    vals = _collect_grsai_progress_percents(data)
    if not vals:
        return None
    return max(vals)


def _grsai_progress_percent_to_fraction(pct: float) -> float:
    """官方文档：任务进度 0~100。映射为 ``PollResult.progress`` 使用的 0..1。"""
    if not math.isfinite(pct) or pct < 0:
        return 0.0
    if pct >= 100:
        return 1.0
    if pct > 1:
        return min(0.99, max(0.0, pct / 100.0))
    if pct <= 0:
        return 0.0
    # pct ∈ (0, 1]：按文档整数 1 表示 1%%；小数（如 0.45）视为已是 0~1 比例（兼容非标准网关）
    if abs(pct - 1.0) < 1e-9:
        return 0.01
    return min(0.99, max(0.0, pct))


def _first_error_message(data: dict[str, Any]) -> Any:
    for root in _candidate_payload_roots(data):
        for k in ("error", "failure_reason", "message", "msg"):
            if k in root and root[k] not in (None, ""):
                return root[k]
    return None


class GrsaiNanoProvider(ImageProvider):
    kind = ProviderKind.nano

    def __init__(self, *, max_mode: bool = False) -> None:
        self._max_mode = max_mode
        if max_mode:
            self.kind = ProviderKind.nano_max

    def _headers(self, api_key: str) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if api_key:
            h["Authorization"] = f"Bearer {api_key}"
        return h

    def submit(self, job: Job) -> SubmitResult:
        s = get_settings()
        circuit = "grsai_max" if self._max_mode else "grsai"
        cb.assert_closed(circuit)
        if self._max_mode:
            base_raw = (s.nano_max_grsai_base_url or "").strip()
            if not base_raw:
                raise RuntimeError(
                    "NANO_MAX_GRSAI_BASE_URL 未配置（Max Grsai 与 Lite 的 NANO_BASE_URL 隔离，须单独填写 Grsai 根地址，见 NanoBanana-Pro Max-接口文档）"
                )
            api_key = next_nano_max_grsai_api_key()
            if not api_key:
                raise RuntimeError(
                    "NANO_MAX_GRSAI_API_KEY / NANO_MAX_GRSAI_API_KEYS 与 NANO_MAX_API_KEY / NANO_MAX_API_KEYS 均未配置（Max Grsai 与 Lite 密钥隔离，不使用 NANO_GRSAI_* / NANO_*）"
                )
            model_cfg = (s.nano_max_grsai_model or "nano-banana-pro").strip()
            webhook = ((s.nano_max_grsai_webhook_async or "").strip() or (s.nano_grsai_webhook_async or "-1").strip())
            cdn = ((s.nano_max_grsai_cdn or "").strip() or (s.nano_grsai_cdn or "").strip())
        else:
            base_raw = (s.nano_base_url or "").strip()
            if not base_raw:
                raise RuntimeError("NANO_BASE_URL not set (Grsai host origin, e.g. https://api.grsai.com)")
            api_key = next_nano_grsai_api_key()
            if not api_key:
                raise RuntimeError(
                    "NANO_GRSAI_API_KEY / NANO_GRSAI_API_KEYS not set (or legacy NANO_API_KEY / NANO_API_KEYS as fallback)"
                )
            model_cfg = s.nano_grsai_model
            webhook = (s.nano_grsai_webhook_async or "-1").strip() or "-1"
            cdn = (s.nano_grsai_cdn or "").strip()
        base = _grsai_api_base(base_raw)
        if not base:
            raise RuntimeError("Grsai base URL 无效")

        keys = list(job.payload.get("upload_keys") or [])
        urls = _grsai_reference_urls(keys, max_grsai=self._max_mode) if keys else []
        if keys and not urls:
            logger.warning("grsai submit had upload_keys=%s but urls resolved empty", keys)
        if keys and urls and len(keys) != len(urls):
            logger.warning("grsai submit upload_keys count=%s != urls count=%s", len(keys), len(urls))
        if job.job_type == JobType.image_to_image and urls and len(urls) != 1:
            logger.warning(
                "grsai doc: image_to_image expects one reference; got urls=%s (upload_keys=%s)",
                len(urls),
                len(keys),
            )
        if job.job_type == JobType.multi_image and urls and len(urls) < 2:
            logger.warning(
                "grsai doc: multi_image expects multiple references; got urls=%s (upload_keys=%s)",
                len(urls),
                len(keys),
            )

        image_size = (job.resolution or "2k").upper()
        if image_size not in ("1K", "2K", "4K"):
            image_size = "2K"

        model = _resolve_grsai_draw_model(job, model_cfg)
        if model != model_cfg:
            logger.info(
                "%s submit model=%s (job_type=%s resolution=%s configured=%s)",
                "nano_max_grsai" if self._max_mode else "grsai",
                model,
                job.job_type.value,
                job.resolution,
                model_cfg,
            )

        prompt = (job.prompt_submitted or job.prompt_original or "").strip()
        rp = (getattr(s, "nano_grsai_ref_prompt_prefix", "") or "").strip()
        if urls and rp:
            prompt = f"{rp}\n{prompt}" if prompt else rp

        body: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "aspectRatio": job.aspect_ratio or "auto",
            "imageSize": image_size,
            "webHook": webhook,
            # 文档默认 false；显式关闭避免部分网关默认 shutProgress=true 导致轮询拿不到中间进度
            "shutProgress": False,
        }
        if urls:
            body["urls"] = urls
        if cdn:
            body["cdn"] = cdn

        n_http = sum(1 for u in urls if isinstance(u, str) and u.startswith(("http://", "https://")))
        approx_json = len(json.dumps(body, ensure_ascii=False))
        logger.info(
            "%s submit refs keys=%s urls=%s via_http=%s inline=%s body_json_chars≈%s model=%s",
            "nano_max_grsai" if self._max_mode else "grsai",
            len(keys),
            len(urls),
            n_http,
            len(urls) - n_http,
            approx_json,
            model,
        )

        url = f"{base}/v1/draw/nano-banana"
        submit_timeout = 120.0 if urls and approx_json > 500_000 else 60.0
        try:
            with httpx.Client(timeout=submit_timeout) as client:
                r = client.post(url, json=body, headers=self._headers(api_key))
                r.raise_for_status()
                data = r.json()
        except httpx.HTTPError:
            cb.record_failure(circuit)
            raise
        inner = _unwrap(data)
        ext_id = str(
            inner.get("task_id")
            or inner.get("taskId")
            or inner.get("id")
            or data.get("task_id")
            or data.get("taskId")
            or data.get("id")
        )
        if not ext_id or ext_id == "None":
            logger.warning("%s submit unexpected response: %s", "nano_max_grsai" if self._max_mode else "grsai", data)
            cb.record_failure(circuit)
            raise RuntimeError("Grsai submit did not return task id")
        cb.record_success(circuit)
        if self._max_mode:
            bind_nano_max_grsai_api_key_to_task(ext_id, api_key)
        else:
            bind_nano_grsai_api_key_to_task(ext_id, api_key)
        return SubmitResult(external_job_id=ext_id)

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        _ = job
        settings = get_settings()
        circuit = "grsai_max" if self._max_mode else "grsai"
        if self._max_mode:
            base_raw = (settings.nano_max_grsai_base_url or "").strip()
            api_key = nano_max_grsai_api_key_for_task(external_job_id)
        else:
            base_raw = settings.nano_base_url
            api_key = nano_grsai_api_key_for_task(external_job_id)
        base = _grsai_api_base(base_raw)
        if not api_key:
            return PollResult(False, 0.12, None, None, None, None)
        if not base:
            return PollResult(
                True,
                0.0,
                None,
                None,
                None,
                "Grsai 基础 URL 未配置（Lite：NANO_BASE_URL；Max：仅 NANO_MAX_GRSAI_BASE_URL）",
            )
        url = f"{base}/v1/draw/result"
        timeout = httpx.Timeout(60.0, connect=20.0, read=120.0, write=30.0)
        headers = dict(self._headers(api_key))
        headers["Connection"] = "close"

        data: dict[str, Any] | None = None
        for attempt in range(4):
            try:
                with httpx.Client(timeout=timeout, trust_env=settings.nano_result_fetch_trust_env) as client:
                    # 官方文档：POST /v1/draw/result 请求体为 {"id":"..."}，不是 task_id
                    r = client.post(url, json={"id": external_job_id}, headers=headers)
                if r.status_code >= 400:
                    if cb.should_trip_http_status(r.status_code):
                        cb.record_failure(circuit)
                    return PollResult(False, 0.1, None, None, None, r.text[:500])
                data = r.json()
                break
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError, httpx.ReadTimeout, ssl.SSLError) as e:
                logger.warning("grsai poll POST transient attempt %s/4: %s", attempt + 1, e)
                if attempt >= 3:
                    return PollResult(False, 0.12, None, None, None, None)
                time.sleep(0.35 * (2**attempt))
            except json.JSONDecodeError as e:
                logger.warning("grsai poll JSON attempt %s/4: %s", attempt + 1, e)
                if attempt >= 3:
                    return PollResult(False, 0.12, None, None, None, None)
                time.sleep(0.35 * (2**attempt))
        if data is None:
            return PollResult(False, 0.12, None, None, None, None)
        if not isinstance(data, dict):
            return PollResult(False, 0.12, None, None, None, None)

        inner_raw = _unwrap(data)
        inner: dict[str, Any] = inner_raw if isinstance(inner_raw, dict) else {}

        code = data.get("code")
        if code is not None and str(code).isdigit() and int(code) >= 400:
            cb.record_failure(circuit)
            return PollResult(False, 0.12, None, None, None, str(data.get("msg") or data.get("message") or code))

        status = _pick_status(data)
        pct_best = _best_grsai_progress_percent(data)
        progress = _grsai_progress_percent_to_fraction(pct_best) if pct_best is not None else 0.0

        err_raw = _first_error_message(data)
        err_s = str(err_raw).strip().lower() if err_raw not in (None, "") else ""
        if status in ("failed", "error", "2") or err_s in ("error", "failed"):
            cb.record_failure(circuit)
            return PollResult(True, 1.0, None, None, None, str(err_raw or "failed"))

        rows = _gather_result_rows(data)
        got = _try_top_level_image(data) or _first_image_from_rows(rows)
        if rows and not got:
            logger.warning(
                "grsai poll task_id=%s status=%r progress=%.2f: upstream returned %s result row(s) but no usable "
                "image (url/base64). Console may show「完成」while /v1/draw/result still lacks fields we parse. "
                "first_row_keys=%s",
                external_job_id,
                status,
                progress,
                len(rows),
                list(rows[0].keys())[:24] if rows else [],
            )
        if got:
            raw, mime = got
            cb.record_success(circuit)
            return PollResult(True, 1.0, raw, mime, None, None)

        success_markers = (
            "succeeded",
            "success",
            "completed",
            "complete",
            "done",
            "finished",
            "完成",
            "成功",
            "1",
        )
        success_flag = any(
            isinstance(r, dict) and r.get("success") is True for r in _candidate_payload_roots(data)
        )
        if status in success_markers or success_flag or data.get("success") is True:
            logger.warning(
                "grsai marked success but no image bytes; status=%s keys inner=%s data=%s",
                status,
                list(inner.keys()),
                list(data.keys()),
            )
            return PollResult(True, 1.0, None, None, None, "no image url in grsai result")

        return PollResult(False, min(max(progress, 0.05), 0.95), None, None, None, None)

    def cancel(self, external_job_id: str) -> bool:
        _ = external_job_id
        return False
