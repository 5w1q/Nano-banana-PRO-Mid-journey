"""LconAI Midjourney：Imagine ``POST /mj/submit/imagine``、混图 ``POST /mj/submit/blend``、
局部重绘 ``POST /mj/submit/modal``、宫格后续 ``POST /mj/submit/action``（优先）/ ``POST /mj/submit/change``、
反推 ``POST /mj/submit/describe`` + ``GET /mj/task/{id}/fetch``
（见 Midjourney-提交Imagine、Blend、Modal、Action、Change、Describe、查询任务）。
局部重绘在 ``mj_modal_inpaint_strict_modal_dto`` 为 True 时，``POST /mj/submit/modal`` 的 JSON 与 ``Midjourney-提交Modal`` OpenAPI 中 ``modalDTO`` 一致（三字段、``x-apifox-orders`` 顺序；``taskId`` 默认取 code=21 子任务，见 ``mj_modal_inpaint_strict_task_id_source``）。"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
import time
from typing import Any

import httpx
from PIL import Image, ImageOps

from app.config import get_settings
from app.models.job import Job, JobType, ProviderKind
from app.services import circuit_breaker as cb
from app.services.credential_pool import bind_mj_api_key_to_task, mj_all_keys, mj_api_key_for_task, next_mj_api_key
from app.services.providers.base import ImageProvider, PollResult, SubmitResult
from app.services.storage import get_bytes

logger = logging.getLogger(__name__)

# 单张垫图原始字节上限（避免 base64 过大；先经 MJ_REF_* 压缩再测此上限）
_MAX_REF_BYTES = 12 * 1024 * 1024


def _mj_image_to_rgb(im: Image.Image) -> Image.Image:
    if im.mode in ("RGBA", "LA"):
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    if im.mode != "RGB":
        return im.convert("RGB")
    return im


def _mj_prepare_ref_bytes(raw: bytes, key: str) -> bytes:
    """大图缩边长并转 JPEG，减轻 Imagine 提交 JSON 体积（与 Grsai ``urls`` 内联策略同类）。"""
    s = get_settings()
    threshold = max(1, int(getattr(s, "mj_ref_downscale_if_larger_than_bytes", 1_000_000) or 1_000_000))
    if len(raw) <= threshold:
        return raw
    max_edge = max(512, int(getattr(s, "mj_ref_max_edge", 2048) or 2048))
    q = min(95, max(60, int(getattr(s, "mj_ref_jpeg_quality", 88) or 88)))
    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        longest = max(w, h)
        if longest > max_edge:
            scale = max_edge / float(longest)
            nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        rgb = _mj_image_to_rgb(im)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=q, optimize=True)
        out = buf.getvalue()
        logger.info(
            "mj ref downscaled key=%s in_bytes=%s out_jpeg_bytes=%s max_edge=%s",
            key,
            len(raw),
            len(out),
            max_edge,
        )
        return out
    except Exception as e:
        logger.warning("mj ref downscale failed key=%s: %s; using original bytes", key, e)
        return raw

_CB = "midapi"  # 与 jobs.py 熔断名一致
# 上游网关过载/维护常见 502/503/504，多试几次且勿在每次 503 都记熔断（否则会立刻 open）
_MJ_POST_MAX_ATTEMPTS = 8
_MJ_GET_MAX_ATTEMPTS = 6
_TRANSIENT_STATUS = frozenset({500, 502, 503, 504})


def _default_account_filter() -> dict[str, Any]:
    return {
        "channelId": "",
        "instanceId": "",
        "modes": [],
        "remark": "",
        "remix": True,
        "remixAutoConsidered": True,
    }


# Lcon blend ``dimensions``：与宽高比粗对应（非 Imagine 的 --ar）
_MJ_BLEND_PORTRAIT_ASPECTS = frozenset({"9:16", "3:4", "2:3", "5:6", "1:2"})


def _mj_blend_dimensions(aspect_ratio: str | None) -> str:
    ar = (aspect_ratio or "1:1").strip()
    if ar == "1:1":
        return "SQUARE"
    if ar in _MJ_BLEND_PORTRAIT_ASPECTS:
        return "PORTRAIT"
    return "LANDSCAPE"


def _prompt_with_aspect(prompt: str, aspect_ratio: str | None) -> str:
    """Midjourney 常用参数：宽高比通过 --ar 写在 prompt 末尾。"""
    p = (prompt or "").strip()
    ar = (aspect_ratio or "1:1").strip()
    if not ar or ar == "1:1":
        return p
    if re.search(r"--ar\s+\S+", p):
        return p
    return f"{p} --ar {ar}".strip()


def _mj_bytes_media_type(raw: bytes) -> str:
    """按魔数推断垫图 MIME，供 data URI 与上游解析一致。"""
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG"):
        return "image/png"
    if len(raw) >= 12 and raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw.startswith(b"GIF87a") or raw.startswith(b"GIF89a"):
        return "image/gif"
    return "image/png"


def _mj_raw_to_base64_array_item(raw: bytes) -> str:
    """Lcon ``/mj/submit/blend`` 文档要求 ``data:image/png;base64,...``；Imagine 垫图部分网关同样只认带前缀的 data URI。"""
    b64 = base64.standard_b64encode(raw).decode("ascii")
    s = get_settings()
    if not bool(getattr(s, "mj_imagine_base64array_data_uri", True)):
        return b64
    mime = _mj_bytes_media_type(raw)
    return f"data:{mime};base64,{b64}"


def _image_bytes_to_b64_list(keys: list[str]) -> list[str]:
    out: list[str] = []
    for k in keys:
        raw = get_bytes(k)
        raw = _mj_prepare_ref_bytes(raw, k)
        if len(raw) > _MAX_REF_BYTES:
            raise RuntimeError(f"reference image too large for MJ Imagine (key={k}, max {_MAX_REF_BYTES} bytes)")
        out.append(_mj_raw_to_base64_array_item(raw))
    return out


def _mj_modal_mask_bytes(raw: bytes) -> bytes:
    """Modal 蒙版：保留 PNG 透明度，过大时仅缩小边长（不转 JPEG，避免 alpha 被破坏）。"""
    s = get_settings()
    max_edge = max(512, int(getattr(s, "mj_ref_max_edge", 2048) or 2048))
    if len(raw) <= _MAX_REF_BYTES:
        return raw
    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        longest = max(w, h)
        if longest > max_edge:
            scale = max_edge / float(longest)
            nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
        if im.mode not in ("L", "LA", "RGB", "RGBA"):
            im = im.convert("RGBA")
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        out = buf.getvalue()
        if len(out) > _MAX_REF_BYTES:
            raise RuntimeError(f"inpaint mask too large after resize (max {_MAX_REF_BYTES} bytes)")
        return out
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"inpaint mask decode/resize failed: {e}") from e


def _mj_modal_mask_b64_pair(mask_raw: bytes, target_wh: tuple[int, int] | None = None) -> tuple[str, str]:
    """返回 ``(裸 PNG base64, data:image/png;base64,... 前缀)`` 两种 ``maskBase64`` 形式，供网关兼容与自动回退。"""
    raw = _mj_modal_mask_bytes(mask_raw)
    try:
        im = Image.open(io.BytesIO(raw))
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA"):
            bg = Image.new("RGB", im.size, (0, 0, 0))
            bg.paste(im, mask=im.split()[-1])
            im = bg.convert("L")
        elif im.mode != "L":
            im = im.convert("L")
        if target_wh is not None:
            tw, th = int(target_wh[0]), int(target_wh[1])
            if tw > 0 and th > 0 and (im.width != tw or im.height != th):
                im = im.resize((tw, th), Image.Resampling.LANCZOS)
        cap = max(0, int(getattr(get_settings(), "mj_modal_inpaint_max_mask_edge", 0) or 0))
        if cap > 0 and max(im.width, im.height) > cap:
            ow, oh = im.width, im.height
            s = cap / float(max(ow, oh))
            nw, nh = max(1, int(ow * s)), max(1, int(oh * s))
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)
            logger.info(
                "mj inpaint mask: max edge %sx%s -> %sx%s (mj_modal_inpaint_max_mask_edge=%s)",
                ow,
                oh,
                nw,
                nh,
                cap,
            )
        ex = im.getextrema()
        if not isinstance(ex, tuple) or len(ex) < 2 or ex[1] < 1:
            raise RuntimeError("蒙版全黑：未检测到需要重绘的区域，请用画笔涂抹白色/浅色区域后再提交")
        buf = io.BytesIO()
        im.save(buf, format="PNG", compress_level=9, optimize=True)
        out = buf.getvalue()
    except Exception as e:
        raise RuntimeError(f"inpaint mask normalize to grayscale PNG failed: {e}") from e

    b64 = base64.standard_b64encode(out).decode("ascii")
    return b64, f"data:image/png;base64,{b64}"


def _mj_modal_mask_to_submit_b64(mask_raw: bytes, target_wh: tuple[int, int] | None = None) -> str:
    """将蒙版编码为 ``/mj/submit/modal`` 的 ``maskBase64``。

    - 先走 ``_mj_modal_mask_bytes`` 控制体积；
    - 转为 **L 灰度 PNG**（白=重绘区、黑=保留），避免 RGBA 与网关解析差异；
    - 若给定 ``target_wh``（与上游单图成图宽高一致），则 **LANCZOS 对齐缩放**，避免与 Discord 画布像素不一致导致创建失败；
    - 默认 **裸 base64**（与 ``Midjourney-提交Modal`` 文档一致）；仅 ``MJ_MODAL_MASK_BASE64_DATA_URI=true`` 时加 data URI 前缀。
    """
    plain, uri = _mj_modal_mask_b64_pair(mask_raw, target_wh)
    s = get_settings()
    return uri if bool(getattr(s, "mj_modal_mask_base64_data_uri", False)) else plain


def _mj_modal_hs_retryable_upstream(err_text: str) -> bool:
    """Modal 首次提交 HTTP 400 + Lcon ``upstream_error`` / code=4 时，可尝试另一套 body（蒙版编码、taskId、minimal/扩展 JSON）。"""
    m = err_text.lower()
    if "http 400" not in m and "400 bad request" not in m:
        return False
    if "upstream_error" in m or '"code":4' in m or "'code': 4" in err_text or "code=4" in m:
        return True
    if "创建任务记录失败" in err_text:
        return True
    return False


def _mj_modal_inpaint_http_400_retryable(err_text: str) -> bool:
    """仅看 Lcon 返回文案里是否像「可换 body 再试」的 HTTP 400。"""
    m = (err_text or "").lower()
    return "http 400" in m or "400 bad request" in m


def _mj_lcon_request_id_from_exception(err: BaseException) -> str:
    """从异常链的字符串中取出 Lcon ``X-Api-Request-Id``（供工单）。

    不能再用 ``X-Api-Request-Id:?(\\S+)`` 之类写法的宽松捕获：长提示里会有
    「…附上响应头里的 X-Api-Request-Id。」，下一字为全角句号，误当成 ID。
    """
    c: BaseException | None = err
    seen: set[int] = set()
    for _ in range(10):
        if c is None or id(c) in seen:
            break
        seen.add(id(c))
        s = str(c)
        for pat in (
            r"\[X-Api-Request-Id:\s*([A-Za-z0-9._-]+)\s*\]",
            r"(?i)X-Api-Request-Id[:\s]\s*([A-Za-z0-9._-]{12,64})(?:\s|\]|$)",
        ):
            m = re.search(pat, s)
            if m:
                cand = (m.group(1) or "").strip()
                if len(cand) >= 8 and re.match(r"^[A-Za-z0-9._-]+$", cand):
                    return cand
        c = c.__cause__  # type: ignore[assignment]
    return ""


def _mj_inpaint_no_modal_200_error_message(latest_err: BaseException) -> str:
    """在 ``fail_if`` 为真、recovery 有伪成功路径时，给出可投给 Lcon 的说明。"""
    rid = _mj_lcon_request_id_from_exception(latest_err)
    se = (str(latest_err) or "").replace("\n", " ").strip()
    if len(se) > 420:
        se = se[:420] + "…"
    core = (
        "局部重绘未收到任何 POST /mj/submit/modal 的 HTTP 200；Lcon 侧对你本次重试的响应为上游 "
        f"``upstream_error``/``创建任务记录失败``（与客户端 JSON 字段名无必然关系）。" f" 最近一条错误片段：{se}"
    )
    if rid:
        core += f" 请在工单中附 **X-Api-Request-Id: {rid}** 供 Lcon 查网关与 Discord 账号侧日志。"
    else:
        core += " 请从 Celery 日志中复制任一条 ``mj modal POST HTTP 400`` 的 ``X-Api-Request-Id`` 给 Lcon。"
    core += (
        " 若需自行对照：在 ``.env`` 中可试 **MJ_MODAL_INPAINT_MAX_MASK_EDGE=1536** 或 **1024** 以缩短 ``maskBase64`` "
        "（体积极限时或缓解 code=4；若仍失败则多为渠道/账号池问题）。"
        " 若必须让任务不报错地结束，可设 **MJ_MODAL_INPAINT_FAIL_IF_NO_MODAL_HTTP_200=false**（仍有「出图=原图」风险）。"
    )
    return core


def _mj_pick_vary_region_custom_id(task: dict[str, Any]) -> str | None:
    """从已成功单图任务的 fetch 上解析「Vary (Region) / 区域重绘」等打开局部重绘 UI 的按钮 ``customId``。

    Discord 侧通常需先触发该 action，再 ``POST /mj/submit/modal`` 提交蒙版；仅 ``/modal`` 而无前置时易报 ``upstream_error``/创建任务失败。
    """
    for cid, lab in _mj_collect_button_custom_ids(task):
        l = (lab or "").lower()
        c = (cid or "").lower()
        if "vary" in l and "region" in l:
            return cid
        if "vary_region" in c or "varyregion" in c.replace("_", ""):
            return cid
        if "inpaint" in l or "局部" in (lab or "") or "区域重绘" in (lab or ""):
            return cid
        if "inpaint" in c or "region_variation" in c:
            return cid
    return None


def _mj_result_image_size_from_task(task: dict[str, Any]) -> tuple[int, int] | None:
    """从上游 fetch 的首张成图 URL 探测像素，供蒙版与画布对齐。"""
    urls = _mj_collect_result_image_urls(task)
    if not urls:
        return None
    s = get_settings()
    trust = bool(getattr(s, "mj_result_fetch_trust_env", True))
    try:
        with httpx.Client(timeout=90.0, follow_redirects=True, trust_env=trust) as c:
            r = c.get(str(urls[0]))
            r.raise_for_status()
        im = Image.open(io.BytesIO(r.content))
        im = ImageOps.exif_transpose(im)
        return im.size
    except Exception as e:
        logger.warning("mj inpaint: could not probe result image size: %s", e)
        return None


def _unwrap_task_payload(data: dict[str, Any]) -> dict[str, Any]:
    """查询接口可能为 {data:{...}} 或与提交结果混排，统一成任务对象 dict。"""
    if not isinstance(data, dict):
        return {}
    for k in ("data", "result", "task"):
        v = data.get(k)
        if isinstance(v, dict) and (v.get("status") is not None or v.get("imageUrl") is not None):
            return v
    if data.get("status") is not None or data.get("imageUrl") is not None:
        return data
    return data


def _mj_fetch_task_display_prompt(task: dict[str, Any]) -> str:
    """从 ``/mj/task/{id}/fetch`` 任务对象取场景提示词，供局部重绘与用户补充词拼接。"""
    for k in ("finalPrompt", "promptEn", "prompt", "description"):
        v = task.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


_UINT_LIKE_MJ_FLAGS = (
    "stylize",
    "s",
    "chaos",
    "c",
    "weird",
    "w",
    "quality",
    "q",
    "seed",
    "stop",
    "iw",
    "no",
)


def _mj_sanitize_inpaint_modal_prompt(p: str) -> str:
    """修正局部重绘 modal ``prompt`` 中易触发上游解析错误的片段。

    典型问题：父任务提示以 ``--stylize 100`` 结尾，再用 ``, `` 与用户词拼接会变成 ``--stylize 100, xxx``，
    Discord/go 侧会把 ``100,`` 当成 ``--stylize`` 的值而报 ``strconv.ParseUint``。
    """
    out = (p or "").strip()
    if not out:
        return out
    for name in _UINT_LIKE_MJ_FLAGS:
        out = re.sub(rf"(?i)(--{re.escape(name)})(\s+)(\d+)\s*,", r"\1\2\3", out)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out


def _mj_zoom_user_side_prompt_nonempty(job: Job) -> bool:
    return bool((job.prompt_submitted or job.prompt_original or "").strip())


def _mj_zoom_subtask_allows_skip_modal(tpre: dict[str, Any], modal_body_task_id: str) -> bool:
    """与 submit 中「扩图先 fetch 子任务再决定是否跳 modal」同一判定；早取/晚取复用，避免散落的 status 表。"""
    st0 = (tpre.get("status") or "").strip().upper()
    a0 = (str(tpre.get("action") or "")).upper()
    d0 = (str(tpre.get("description") or "")).casefold()
    zoom_like = "ZOOM" in a0 or "OUT" in a0 or "OUTPAINT" in a0 or "outpaint" in d0
    rmid0 = str(modal_body_task_id or "").strip()
    if not (zoom_like and rmid0 and rmid0 != "None"):
        return False
    return bool(
        st0
        in (
            "IN_PROGRESS",
            "QUEUED",
            "PENDING",
            "MODAL",
            "NOT_START",
            "NOT_STARTED",
            "22",
            "SUBMITTED",
            "SUBMITTING",
            "SUCCESS",
            "SUCCEEDED",
            "COMPLETE",
            "COMPLETED",
            "FINISHED",
            "DONE",
        )
        or st0.startswith("PENDING")
        or (not st0 and zoom_like)
    )


def _append_lcon_modal_request_id(resp: httpx.Response, bag: list[str] | None) -> None:
    if not bag:
        return
    rid = (resp.headers.get("X-Api-Request-Id") or resp.headers.get("x-api-request-id") or "").strip()
    if rid and rid not in bag:
        bag.append(rid)


def _mj_text_has_cjk(s: str) -> bool:
    return bool(
        re.search(
            r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]", (s or "")
        )
    )


def _mj_inpaint_user_prompt_translate_cjk_to_en(user_text: str) -> str:
    """将侧栏词中的 CJK 经 LibreTranslate 风格接口译为英文；失败时返回原文。"""
    original = (user_text or "").strip()
    if not original or not _mj_text_has_cjk(original):
        return user_text
    s = get_settings()
    if not bool(getattr(s, "mj_modal_inpaint_auto_translate_cjk", False)):
        return user_text
    max_c = max(64, int(getattr(s, "mj_modal_inpaint_auto_translate_max_chars", 4000) or 4000))
    t = original if len(original) <= max_c else original[:max_c]
    base = (getattr(s, "mj_modal_inpaint_libretranslate_url", None) or "").strip().rstrip("/")
    if not base:
        return user_text
    url = f"{base}/translate" if not base.lower().endswith("/translate") else base
    try:
        with httpx.Client(timeout=60.0) as client:
            r = client.post(
                url,
                json={"q": t, "source": "auto", "target": "en", "format": "text"},
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        r.raise_for_status()
        data = r.json() if r.content else {}
        if not isinstance(data, dict):
            return user_text
        tr = data.get("translatedText")
        if isinstance(tr, str) and tr.strip():
            out = tr.strip()
            if len(original) > max_c and out:
                out = f"{out}…"
            logger.info("mj modal inpaint: CJK sidebar translated to English (chars %s -> %s)", len(t), len(out))
            return out
    except Exception as e:
        st = getattr(getattr(e, "response", None), "status_code", None)
        # 公共 libretranslate.com 常 400/403/429；与 Lcon ``/mj/submit/modal`` 是否 400 无直接因果关系
        if st is not None:
            logger.info(
                "mj modal inpaint: CJK->EN 翻译未用（HTTP %s），侧栏以原文进 modal。可：自托管/换 ``mj_modal_inpaint_libretranslate_url``、"
                "或 ``MJ_MODAL_INPAINT_AUTO_TRANSLATE_CJK=false`` 并侧栏手写英文。详情: %s",
                st,
                str(e)[:200],
            )
        else:
            logger.warning("mj modal inpaint: CJK->EN translate failed, using original sidebar text: %s", e)
    return user_text


def _mj_build_inpaint_modal_prompt(
    user_inpaint: str, parent_scene: str, mode_raw: str | None = None
) -> str:
    """按配置拼接 Vary(Region) modal 的 ``prompt``（与 ``maskBase64`` 一起发）。"""
    u = (user_inpaint or "").strip()
    p = (parent_scene or "").strip()
    m = (mode_raw or "user_first")
    m = str(m).strip().lower()
    if m not in ("merged", "user_first", "user_only", "parent_first"):
        m = "user_first"
    if not u and not p:
        return ""
    if not u:
        return p
    if not p:
        return u
    if m == "user_only":
        return u
    if m in ("user_first",):
        return f"{u} {p}".strip()
    return f"{p} {u}".strip()  # merged / parent_first


def _lconai_upstream_error_message(body_text: str) -> str | None:
    """解析 LconAI/new-api 风格 JSON 错误：{\"error\":{\"message\":\"...\",\"type\":\"new_api_error\"}}"""
    try:
        j = json.loads(body_text)
        err = j.get("error")
        if isinstance(err, dict) and err.get("message"):
            return str(err["message"])
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return None


def _mj_imagine_http_error_detail(status_code: int, body_text: str) -> str:
    """把 /mj/submit/imagine 非 2xx 的响应体转成可读说明（含 Lcon 常见 upstream_error 释义）。"""
    raw = (body_text or "").strip()
    preview = raw[:480]
    try:
        j = json.loads(raw)
        if isinstance(j, dict):
            desc = str(j.get("description") or "")
            typ = str(j.get("type") or "")
            if "all_retries_failed" in desc or typ == "upstream_error":
                return (
                    f"HTTP {status_code} {preview}"
                    " — 【释义】Lcon 网关已收到请求，但在调用 Midjourney（Discord 侧）时多次重试仍失败；"
                    "通常不是本仓库 JSON 字段名错误。"
                    " 常见原因：上游线路忙/账号池暂不可用、垫图或提示词被上游拒绝、套餐或并发限制。"
                    " 建议：在 Lcon 控制台核对 MJ 渠道与分组；换时段或换垫图/简化提示词；联系 Lcon 并附上响应头里的 X-Api-Request-Id。"
                )
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return f"HTTP {status_code} {preview}"


def _mj_http_err_with_req_id(status_code: int, body_text: str, response: httpx.Response | None) -> str:
    base = _mj_imagine_http_error_detail(status_code, body_text or "")
    if response is None:
        return base
    rid = response.headers.get("X-Api-Request-Id") or response.headers.get("x-api-request-id")
    if rid:
        return f"{base}  [X-Api-Request-Id: {rid}]"
    return base


def _is_no_distributor_error(body_text: str) -> bool:
    """无可用渠道：重试无效，应直接失败并提示用户改后台配置。"""
    msg = (body_text or "").lower()
    if "无可用渠道" in (body_text or ""):
        return True
    if "distributor" in msg and "mj_imagine" in msg:
        return True
    return False


def _mj_collect_result_image_urls(task: dict[str, Any]) -> list[str]:
    """从 LconAI/MJ fetch 任务对象里收集成品图 URL（单张合成或多张分图）。

    顺序影响下载优先级：``poll`` 使用首张 URL；宜先 Discord/CDN 直链，再 ``imageUrl``
    代理，避免放大任务误下低清预览。
    """
    urls: list[str] = []

    def push(u: str) -> None:
        s = u.strip()
        if s.startswith("http://") or s.startswith("https://"):
            urls.append(s)

    # 与常见 new-api / Lcon 字段一致：discord / cdn 往往高于 imageUrl 代理图
    _scalar_url_keys = (
        "discordImage",
        "discord_image",
        "cdnImage",
        "cdn_image",
        "cdnUrl",
        "cdn_url",
        "imageUrl",
        "image_url",
    )

    for key in _scalar_url_keys:
        v = task.get(key)
        if isinstance(v, str):
            push(v)

    for key in ("imageUrls", "image_urls", "urls", "imageList", "attachments", "images"):
        v = task.get(key)
        if isinstance(v, list):
            for x in v:
                if isinstance(x, str):
                    push(x)
                elif isinstance(x, dict):
                    uu = (
                        x.get("url")
                        or x.get("proxy_url")
                        or x.get("discordImage")
                        or x.get("cdnImage")
                        or x.get("imageUrl")
                        or x.get("image_url")
                    )
                    if isinstance(uu, str):
                        push(uu)

    props = task.get("properties")
    if isinstance(props, str):
        try:
            props = json.loads(props)
        except (json.JSONDecodeError, TypeError, ValueError):
            props = None
    if isinstance(props, dict):
        for key in _scalar_url_keys:
            v = props.get(key)
            if isinstance(v, str):
                push(v)
        for subk, subv in props.items():
            skl = str(subk).lower()
            if isinstance(subv, str) and skl.endswith("url") and ("http://" in subv or "https://" in subv):
                push(subv)
            elif isinstance(subv, dict):
                for ck in ("url", "proxy_url", "proxyUrl", "discordImage", "cdnImage", "imageUrl", "image_url"):
                    vv = subv.get(ck)
                    if isinstance(vv, str):
                        push(vv)
            elif isinstance(subv, list) and skl in ("images", "imageurls", "urls", "attachments"):
                for x in subv:
                    if isinstance(x, str):
                        push(x)
                    elif isinstance(x, dict):
                        uu = (
                            x.get("url")
                            or x.get("proxy_url")
                            or x.get("discordImage")
                            or x.get("cdnImage")
                            or x.get("imageUrl")
                            or x.get("image_url")
                        )
                        if isinstance(uu, str):
                            push(uu)

    # 去重保序（先出现的优先下载）
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _parse_progress_pct(raw: Any) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip()
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    if m:
        try:
            return min(max(float(m.group(1)) / 100.0, 0.05), 0.99)
        except ValueError:
            return None
    return None


def _mj_walk_roots_for_buttons(task: dict[str, Any]) -> list[Any]:
    """父任务 fetch 里 buttons 可能在顶层或 ``properties``（有时为 JSON 字符串）。"""
    roots: list[Any] = [task]
    props = task.get("properties")
    if isinstance(props, str):
        try:
            props = json.loads(props)
        except (json.JSONDecodeError, TypeError, ValueError):
            props = None
    if isinstance(props, dict):
        roots.append(props)
    return roots


def _mj_collect_button_custom_ids(task: dict[str, Any]) -> list[tuple[str, str]]:
    """收集 ``(customId, label)``，供 ``POST /mj/submit/action``（Midjourney-提交Action任务）。"""
    out: list[tuple[str, str]] = []

    def visit(o: Any, depth: int = 0) -> None:
        if depth > 22:
            return
        if isinstance(o, dict):
            cid = o.get("customId") or o.get("custom_id")
            if isinstance(cid, str) and cid.upper().startswith("MJ::"):
                lab = ""
                el = o.get("label")
                if isinstance(el, str):
                    lab = el.strip()
                em = o.get("emoji")
                if isinstance(em, dict):
                    lab = lab or str(em.get("name") or "").strip()
                out.append((cid, lab))
            for v in o.values():
                visit(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                visit(v, depth + 1)

    for root in _mj_walk_roots_for_buttons(task):
        visit(root, 0)
    seen: set[str] = set()
    uniq: list[tuple[str, str]] = []
    for cid, lab in out:
        if cid not in seen:
            seen.add(cid)
            uniq.append((cid, lab))
    return uniq


def _mj_pick_action_custom_id(task: dict[str, Any], action: str, index: int | None) -> str | None:
    """从父宫格任务上选 U1–U4 / V1–V4 / 🔄 对应的 ``customId``；无则返回 None 并回退 ``/mj/submit/change``。"""
    buttons = _mj_collect_button_custom_ids(task)
    if not buttons:
        return None
    act = (action or "").strip().upper()
    if act == "UPSCALE" and index is not None:
        n = int(index)
        want = f"U{n}"
        for cid, lab in buttons:
            if lab.replace(" ", "").casefold() == want.casefold():
                return cid
        rx = re.compile(rf"(?:MJ::JOB::|MJ::IMG::|MJ::Job::)upsample::{n}::", re.I)
        for cid, _ in buttons:
            if rx.search(cid):
                return cid
    if act == "VARIATION" and index is not None:
        n = int(index)
        want = f"V{n}"
        for cid, lab in buttons:
            if lab.replace(" ", "").casefold() == want.casefold():
                return cid
        for cid, _ in buttons:
            if re.search(rf"(variation|low_variation|high_variation)::{n}::", cid, re.I):
                return cid
    if act == "REROLL":
        for cid, lab in buttons:
            if "reroll" in cid.casefold():
                return cid
            lu = (lab or "").strip()
            if "🔄" in lu or lu in ("🔄", "重新生成"):
                return cid
    return None


def _mj_is_grid_tile_pick_label(lab: str) -> bool:
    t = (lab or "").replace(" ", "").casefold()
    return t in {"u1", "u2", "u3", "u4", "v1", "v2", "v3", "v4"}


def _mj_followup_scale_is_noise_button(lab: str, cid: str) -> bool:
    """排除 Zoom Out / Pan 等，避免与 Upscale (Subtle/Creative) 混排时被当成「二阶 4K」。"""
    l = (lab or "").lower()
    c = (cid or "").lower()
    if "zoom out" in l or "zoom in" in l or "zoom-out" in l:
        return True
    if "zoomout" in l.replace(" ", "").replace("-", ""):
        return True
    if re.search(r"\bpan\s+(left|right|up|down)\b", l):
        return True
    if "vary region" in l or "vary_region" in c:
        return True
    if "inpaint" in l or "outpaint" in l:
        return True
    if "zoom_out" in c or "zoomout" in c or "::pan_" in c or "pan_left" in c or "pan_right" in c:
        return True
    return False


def mj_followup_scale_button_options(task: dict[str, Any]) -> list[dict[str, Any]]:
    """单张成图任务 fetch 上解析二阶放大（Subtle/Creative、2×、4× 等），映射为 ``2k`` / ``4k`` 供前端。

    若上游仅有 Subtle/Creative 等并列 upscale（无 4×/4K 字样），第二枚仍用 ``tier=4k`` 作键位区分，
    但 ``tier_is_literal_resolution=false``，避免与真实 4096 档混淆。
    """
    buttons = _mj_collect_button_custom_ids(task)
    if not buttons:
        return []
    filtered = [(c, l) for c, l in buttons if not _mj_is_grid_tile_pick_label(l or "")]

    def score_4k(lab: str, cid: str) -> int:
        l = (lab or "").lower()
        c = cid.lower()
        s = 0
        if any(k in l for k in ("4x", "4×", "4096", "4k", "quadruple")):
            s += 100
        if any(k in c for k in ("4x", "4096", "quadruple")):
            s += 80
        return s

    def score_2k(lab: str, cid: str) -> int:
        if _mj_followup_scale_is_noise_button(lab, cid):
            return 0
        l = (lab or "").lower()
        c = cid.lower()
        # 「Vary (Subtle)」等含 subtle 但不是放大，不应进二阶 2K/4K 条
        if re.search(r"\bvary\b", l) and "upscale" not in l:
            return 0
        s = 0
        upscaleish = "upscale" in l or "upscale" in c or "upsample" in c
        if upscaleish and ("subtle" in l or "subtle" in c):
            s += 120
        if upscaleish and ("creative" in l or "creative" in c):
            s += 100
        # 「Zoom Out 2x」等含 2x 但不是分辨率 upscale，须依赖 is_noise 已排除
        if "zoom" not in l and "zoom" not in c:
            if any(k in l for k in ("2x", "2×", "2048", "2k", "double")):
                s += 90
            if any(k in c for k in ("2x", "2048", "double")):
                s += 70
        if "upscale" in l and "4x" not in l and "4×" not in l:
            s += 25
        if "high_res" in c or "highres" in c or "upscale" in c:
            s += 20
        return s

    best4: tuple[int, str, str] | None = None
    best2: tuple[int, str, str] | None = None
    for cid, lab in filtered:
        if _mj_followup_scale_is_noise_button(lab, cid):
            continue
        s4 = score_4k(lab, cid)
        if s4 > 0 and (best4 is None or s4 > best4[0]):
            best4 = (s4, cid, lab)
        s2 = score_2k(lab, cid)
        if s2 > 0 and (best2 is None or s2 > best2[0]):
            best2 = (s2, cid, lab)

    if best2 and best4 and best2[1] == best4[1]:
        best4 = None

    out: list[dict[str, Any]] = []
    if best2:
        out.append({"tier": "2k", "label": ((best2[2] or "").strip() or "2K"), "custom_id": best2[1]})
    if best4:
        out.append({"tier": "4k", "label": ((best4[2] or "").strip() or "4K"), "custom_id": best4[1]})

    # 上游常为 Upscale (Subtle) / (Creative) 两个并列按钮，均无 4× 字样时 score_4k 为 0；
    # 二者均为「首次从宫格放大」的变体，并非 2K→4K 分辨率阶梯，须打 tier_is_literal_resolution=false。
    if len(out) == 1 and out[0].get("tier") == "2k":
        ranked: list[tuple[int, str, str]] = []
        seen_cids: set[str] = set()
        for cid, lab in filtered:
            s2 = score_2k(lab, cid)
            if s2 <= 0:
                continue
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            ranked.append((s2, cid, lab))
        ranked.sort(key=lambda x: -x[0])
        if len(ranked) >= 2 and ranked[0][1] != ranked[1][1]:
            lab0 = (ranked[0][2] or "").strip() or "Upscale A"
            lab1 = (ranked[1][2] or "").strip() or "Upscale B"
            out = [
                {"tier": "2k", "label": lab0, "custom_id": ranked[0][1], "tier_is_literal_resolution": False},
                {"tier": "4k", "label": lab1, "custom_id": ranked[1][1], "tier_is_literal_resolution": False},
            ]

    return out


def mj_pick_zoom_out_button(task: dict[str, Any]) -> dict[str, str] | None:
    """从已成功任务 fetch 中选取 Zoom Out / Outpaint / 扩图类按钮（与二阶放大条噪声过滤独立）。"""
    for cid, lab in _mj_collect_button_custom_ids(task):
        l = (lab or "").lower()
        c = (cid or "").lower()
        if "zoom out" in l or "zoom-out" in l or "zoomout" in l.replace(" ", "").replace("-", ""):
            return {"custom_id": cid, "label": (lab or "").strip()}
        if "zoom_out" in c:
            return {"custom_id": cid, "label": (lab or "").strip()}
        # 固定百分比 Outpaint（如 ``MJ::Outpaint::50``）：与 Zoom Out 同属「扩图」入口，但**通常不等 modal**，侧栏词须走 Custom Zoom
        if "outpaint" in l or "::outpaint::" in c or c.startswith("mj::outpaint::"):
            return {"custom_id": cid, "label": (lab or "").strip()}
    return None


def mj_pick_custom_zoom_button(task: dict[str, Any]) -> dict[str, str] | None:
    """选取会打开「自定义缩放」弹窗的按钮；该路径下 ``/mj/submit/modal`` 才能携带提示词与蒙版。"""
    for cid, lab in _mj_collect_button_custom_ids(task):
        l = (lab or "").lower()
        c = (cid or "").lower()
        if ("custom" in l and "zoom" in l) or ("自定义" in (lab or "") and "缩放" in (lab or "")):
            return {"custom_id": cid, "label": (lab or "").strip()}
        if "custom_zoom" in c or "customzoom" in c.replace(":", "").replace("_", ""):
            return {"custom_id": cid, "label": (lab or "").strip()}
        if "::custom" in c and "zoom" in c:
            return {"custom_id": cid, "label": (lab or "").strip()}
        if "mj::job::custom" in c and "zoom" in c:
            return {"custom_id": cid, "label": (lab or "").strip()}
    return None


def mj_pick_vary_subtle_strong_buttons(task: dict[str, Any]) -> dict[str, dict[str, str] | None]:
    """单张成图任务 fetch 上解析 **Vary (Subtle)** / **Vary (Strong)**（与宫格 V1～V4、Vary Region 区分）。

    Lcon/Midjourney 按钮文案因版本略有差异，多关键字兜底；对应 ``POST /mj/submit/action`` 的 ``customId``。
    """
    out_sub: dict[str, str] | None = None
    out_str: dict[str, str] | None = None
    for cid, lab in _mj_collect_button_custom_ids(task):
        l = (lab or "").lower()
        c = (cid or "").lower()
        if ("vary" in l and "region" in l) or "vary_region" in c:
            continue
        c_compact = c.replace(":", "").replace("_", "")
        is_subtle = (
            ("vary" in l and "subtle" in l)
            or ("subtle" in l and "vary" in l)
            or "low_variation" in c
            or "lowvariation" in c_compact
        )
        is_strong = (
            ("vary" in l and "strong" in l)
            or ("strong" in l and "vary" in l)
            or "high_variation" in c
            or "highvariation" in c_compact
            or ("vary" in l and "dramatic" in l)
        )
        if is_subtle and not is_strong and out_sub is None:
            out_sub = {"custom_id": cid, "label": (lab or "").strip()}
        if is_strong and out_str is None:
            out_str = {"custom_id": cid, "label": (lab or "").strip()}
    return {"subtle": out_sub, "strong": out_str}


def mj_pick_zoom_prime_button(
    task: dict[str, Any],
    *,
    prefer_custom_when_prompt_or_mask: bool,
    has_side_prompt: bool,
    has_mask_upload: bool,
) -> tuple[dict[str, str] | None, str]:
    """扩图前置 ``/mj/submit/action`` 用哪个按钮：有词/蒙版时优先 Custom Zoom，否则 Zoom Out/Outpaint。

    返回 ``(pick, kind)``，``kind`` 为 ``custom_zoom`` | ``fixed_zoom_out`` | ``none``。
    """
    want_modal = bool(prefer_custom_when_prompt_or_mask and (has_side_prompt or has_mask_upload))
    if want_modal:
        cz = mj_pick_custom_zoom_button(task)
        if cz:
            return cz, "custom_zoom"
        logger.warning(
            "mj zoom: 侧栏有提示词或蒙版，但父任务 fetch 未解析到 Custom Zoom；"
            "将退回 Zoom Out/Outpaint。固定 Outpaint 常立即 ZOOM，/mj/submit/modal 无法带词——请在 MJ 成图下确认存在「Custom zoom」类按钮。"
        )
    zo = mj_pick_zoom_out_button(task)
    if zo:
        return zo, "fixed_zoom_out"
    return None, "none"


def _mj_button_is_custom_zoom_slot(cid: str, lab: str) -> bool:
    l_raw = lab or ""
    ll = l_raw.lower()
    c = (cid or "").lower()
    if ("custom" in ll and "zoom" in ll) or ("自定义" in l_raw and "缩放" in l_raw):
        return True
    if "custom_zoom" in c or "customzoom" in c.replace(":", "").replace("_", ""):
        return True
    if "::custom" in c and "zoom" in c:
        return True
    if "mj::job::custom" in c and "zoom" in c:
        return True
    return False


def mj_followup_zoom_quick_slots(task: dict[str, Any]) -> dict[str, dict[str, str] | None]:
    """单张成图 fetch：Zoom Out 2×、1.5× 与 Custom Zoom（供任务卡「缩小 2 倍 / 1.5 倍 / 自定义缩放」）。"""
    custom = mj_pick_custom_zoom_button(task)
    zo15: dict[str, str] | None = None
    zo2: dict[str, str] | None = None
    for cid, lab in _mj_collect_button_custom_ids(task):
        if _mj_is_grid_tile_pick_label(lab or ""):
            continue
        l_raw = lab or ""
        ll = l_raw.lower()
        c = (cid or "").lower()
        if ("vary" in ll and "region" in ll) or "vary_region" in c:
            continue
        if _mj_button_is_custom_zoom_slot(cid, l_raw):
            continue
        is_family = (
            "zoom out" in ll
            or "zoom-out" in ll
            or "zoomout" in ll.replace(" ", "").replace("-", "")
            or "zoom_out" in c
            or "outpaint" in ll
            or "::outpaint::" in c
            or c.startswith("mj::outpaint::")
            or ("缩小" in l_raw and ("倍" in l_raw or "2" in l_raw or "1.5" in l_raw or "1,5" in l_raw))
        )
        if not is_family:
            continue
        if (
            re.search(r"1[.,]5\s*(?:x|×|倍)", ll)
            or re.search(r"1[.,]5\s*(?:x|×|倍)", c)
            or "150%" in ll
            or "一倍半" in l_raw
        ):
            if zo15 is None:
                zo15 = {"custom_id": cid, "label": l_raw.strip()}
            continue
        if re.search(r"(?:^|[^\d.])2\s*(?:x|×|倍)\b", ll) or re.search(r"\b2\s*x\b", ll) or "二倍" in l_raw or "两倍" in l_raw:
            if zo2 is None:
                zo2 = {"custom_id": cid, "label": l_raw.strip()}
            continue
        if re.search(r"(?:zoom_?out|outpaint).*2\s*[x×]", c) or re.search(r"2\s*[x×].*(?:zoom_?out|outpaint)", c):
            if zo2 is None:
                zo2 = {"custom_id": cid, "label": l_raw.strip()}
    return {"zoom_out_2x": zo2, "zoom_out_1_5x": zo15, "custom_zoom": custom}


def mj_followup_pan_options(task: dict[str, Any]) -> dict[str, dict[str, str] | None]:
    """单张成图 fetch：Pan Left/Right/Up/Down（Lcon ``POST /mj/submit/action`` 的 ``customId``）。"""
    slots: dict[str, dict[str, str] | None] = {"left": None, "right": None, "up": None, "down": None}
    for cid, lab in _mj_collect_button_custom_ids(task):
        if _mj_is_grid_tile_pick_label(lab or ""):
            continue
        l_raw = lab or ""
        ll = l_raw.lower()
        c = (cid or "").lower()
        if ("vary" in ll and "region" in ll) or "vary_region" in c:
            continue
        if slots["left"] is None and (
            re.search(r"\bpan\s+left\b", ll)
            or "pan_left" in c
            or "::pan_left" in c
            or ("左" in l_raw and ("pan" in ll or "平移" in l_raw))
        ):
            slots["left"] = {"custom_id": cid, "label": (lab or "").strip() or "Pan left"}
            continue
        if slots["right"] is None and (
            re.search(r"\bpan\s+right\b", ll)
            or "pan_right" in c
            or "::pan_right" in c
            or ("右" in l_raw and ("pan" in ll or "平移" in l_raw))
        ):
            slots["right"] = {"custom_id": cid, "label": (lab or "").strip() or "Pan right"}
            continue
        if slots["up"] is None and (
            re.search(r"\bpan\s+up\b", ll)
            or "pan_up" in c
            or "::pan_up" in c
            or ("上" in l_raw and ("pan" in ll or "平移" in l_raw))
        ) and "upscale" not in ll:
            slots["up"] = {"custom_id": cid, "label": (lab or "").strip() or "Pan up"}
            continue
        if slots["down"] is None and (
            re.search(r"\bpan\s+down\b", ll)
            or "pan_down" in c
            or "::pan_down" in c
            or ("下" in l_raw and ("pan" in ll or "平移" in l_raw))
        ):
            slots["down"] = {"custom_id": cid, "label": (lab or "").strip() or "Pan down"}
            continue
    return slots


def _mj_float_zoom_token(z: float) -> str:
    """``--zoom`` 后的数值（1～2，与 Midjourney 文档一致）。"""
    rounded = min(2.0, max(1.0, round(float(z), 4)))
    if rounded <= 0:
        return "1"
    s = f"{rounded:.10f}".rstrip("0").rstrip(".")
    return s if s else "1"


def _mj_parent_prompt_for_custom_zoom_modal(task: dict[str, Any], *, max_chars: int = 3000) -> str:
    """父任务 fetch 中的成图提示词，与 ``--zoom`` 拼接（Discord Custom Zoom 弹窗为「提示词 + --zoom」）。"""
    p = (_mj_fetch_task_display_prompt(task) or "").strip()
    if not p or _mj_describe_chunk_is_meta_junk(p):
        p = ""
    if not p:
        props = task.get("properties")
        if isinstance(props, dict):
            for k in ("finalPrompt", "promptEn", "prompt", "text"):
                v = props.get(k)
                if isinstance(v, str) and v.strip() and not _mj_describe_chunk_is_meta_junk(v.strip()):
                    p = v.strip()
                    break
    if not p:
        return ""
    p = re.sub(r"\s*--zoom\s+[\d.]+\b", "", p, flags=re.I).strip()
    if len(p) > max_chars:
        p = p[:max_chars].rsplit(" ", 1)[0]
    return p


def _mj_build_custom_zoom_modal_prompt(parent_task: dict[str, Any], z: float) -> str:
    """``POST /mj/submit/modal`` 的 ``prompt``：须含 ``--zoom``；勿仅发裸数字（上游常 ``upstream_error``）。"""
    tok = _mj_float_zoom_token(z)
    zoom_clause = f"--zoom {tok}"
    base = _mj_parent_prompt_for_custom_zoom_modal(parent_task)
    if base:
        if re.search(r"\s--zoom\s+[\d.]+\b", base, flags=re.I):
            merged = re.sub(r"\s--zoom\s+[\d.]+\b", f" {zoom_clause}", base, count=1, flags=re.I).strip()
        else:
            merged = f"{base} {zoom_clause}".strip()
        return _mj_sanitize_inpaint_modal_prompt(merged)
    return zoom_clause


def _mj_describe_chunk_is_meta_junk(chunk: str) -> bool:
    """上游常在 ``description`` 等字段附带「提交成功 / Submit success」等状态句，不应写入反推结果。"""
    t = chunk.strip()
    if not t:
        return True
    tl = t.casefold().rstrip(".!！?？")
    junk = frozenset(
        {
            "submit success",
            "submission success",
            "提交成功",
            "提交成功。",
            "queued",
            "queue",
            "排队中",
        }
    )
    if tl in junk:
        return True
    # 整段极短、无换行且仅含这类词
    if len(t) < 64 and "\n" not in t and re.fullmatch(r"(?i)submit\s+success\.?", t):
        return True
    return False


def _mj_extract_describe_prompt_text(task: dict[str, Any]) -> str:
    """Describe 任务成功后，从 fetch 任务对象中取出提示词（字段名因上游版本可能略有差异）。"""
    lines: list[str] = []

    def _take(label: str, v: Any) -> None:
        if isinstance(v, str) and v.strip():
            lines.append(v.strip())

    _take("promptEn", task.get("promptEn") or task.get("prompt_en"))
    _take("prompt", task.get("prompt"))
    _take("description", task.get("description"))

    props = task.get("properties")
    if isinstance(props, dict):
        for k in ("finalPrompt", "prompt", "promptEn", "text", "caption", "content"):
            v = props.get(k)
            if isinstance(v, str) and v.strip():
                _take(k, v)
                break
        pz = props.get("prompts")
        if isinstance(pz, list):
            for x in pz:
                if isinstance(x, str) and x.strip():
                    lines.append(x.strip())
                elif isinstance(x, dict):
                    t = x.get("text") or x.get("prompt") or x.get("promptEn")
                    if isinstance(t, str) and t.strip():
                        lines.append(t.strip())

    if not lines:
        return ""
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for ln in lines:
        if ln not in seen:
            seen.add(ln)
            out.append(ln)
    merged = "\n\n".join(out)
    # 再按段落去掉夹在中间的提交状态句（避免与正文拼在同一段时误删，这里只丢独立段）
    parts = [p for p in merged.split("\n\n") if not _mj_describe_chunk_is_meta_junk(p)]
    return "\n\n".join(parts).strip()


class MidjourneyHttpProvider(ImageProvider):
    kind = ProviderKind.midjourney

    def _headers(self, api_key: str) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if api_key:
            # 文档占位为 Authorization；多数服务兼容 Bearer
            h["Authorization"] = api_key if api_key.lower().startswith("bearer ") else f"Bearer {api_key}"
        return h

    def _base(self) -> str:
        s = get_settings()
        b = (s.mj_base_url or "https://n.lconai.com").rstrip("/")
        return b

    def _post_imagine(self, body: dict[str, Any], api_key: str) -> dict[str, Any]:
        url = f"{self._base()}/mj/submit/imagine"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下「mj_imagine」没有可用的上游渠道（distributor），属于供应商侧配置/线路问题，"
                            "短时重试一般无效。请到 LconAI 控制台检查：渠道是否启用、分组 default、模型路由、余额/套餐；或联系 API 提供方。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj imagine POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        f"LconAI 连续返回 HTTP {sc}（服务暂不可用或维护中），请稍后重试。"
                        f" 若长期如此请联系上游或核对 MJ_BASE_URL={self._base()}。"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning("mj imagine POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w)
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError("LconAI 返回 429（请求过频），请降低并发或稍后重试。")
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_imagine_http_error_detail(e.response.status_code, e.response.text or "")
                    raise RuntimeError(f"LconAI 提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj imagine POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI 连接失败（网络/ DNS / 代理）: {e}") from e
        raise RuntimeError("mj imagine submit exhausted retries")

    def _post_blend(self, body: dict[str, Any], api_key: str) -> dict[str, Any]:
        url = f"{self._base()}/mj/submit/blend"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下 Midjourney 没有可用的上游渠道（distributor），"
                            "短时重试一般无效。请到 LconAI 控制台检查渠道与分组。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj blend POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        f"LconAI 混图连续返回 HTTP {sc}（服务暂不可用或维护中），请稍后重试。"
                        f" 若长期如此请联系上游或核对 MJ_BASE_URL={self._base()}。"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning("mj blend POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w)
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError("LconAI 返回 429（请求过频），请降低并发或稍后重试。")
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_imagine_http_error_detail(e.response.status_code, e.response.text or "")
                    raise RuntimeError(f"LconAI 混图提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj blend POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI 混图连接失败（网络/ DNS / 代理）: {e}") from e
        raise RuntimeError("mj blend submit exhausted retries")

    def _post_describe(self, body: dict[str, Any], api_key: str) -> dict[str, Any]:
        url = f"{self._base()}/mj/submit/describe"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下 Midjourney Describe 没有可用的上游渠道，请检查控制台渠道与分组。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj describe POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        f"LconAI Describe 连续返回 HTTP {sc}，请稍后重试。MJ_BASE_URL={self._base()}"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning(
                        "mj describe POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError("LconAI Describe 返回 429（请求过频），请降低并发或稍后重试。")
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_imagine_http_error_detail(e.response.status_code, e.response.text or "")
                    raise RuntimeError(f"LconAI Describe 提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj describe POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI Describe 连接失败: {e}") from e
        raise RuntimeError("mj describe submit exhausted retries")

    def _post_shorten(self, body: dict[str, Any], api_key: str) -> dict[str, Any]:
        url = f"{self._base()}/mj/submit/shorten"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下 Midjourney Shorten 没有可用的上游渠道，请检查控制台渠道与分组。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj shorten POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        f"LconAI Shorten 连续返回 HTTP {sc}，请稍后重试。MJ_BASE_URL={self._base()}"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning(
                        "mj shorten POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError("LconAI Shorten 返回 429（请求过频），请降低并发或稍后重试。")
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_imagine_http_error_detail(e.response.status_code, e.response.text or "")
                    raise RuntimeError(f"LconAI Shorten 提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj shorten POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI Shorten 连接失败: {e}") from e
        raise RuntimeError("mj shorten submit exhausted retries")

    def _post_modal(
        self,
        body: dict[str, Any],
        api_key: str,
        *,
        lcon_mj_modal_request_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base()}/mj/submit/modal"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        _append_lcon_modal_request_id(r, lcon_mj_modal_request_ids)
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下 Midjourney Modal（局部重绘）没有可用的上游渠道，请检查控制台渠道与分组。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj modal POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    _append_lcon_modal_request_id(r, lcon_mj_modal_request_ids)
                    raise RuntimeError(
                        f"LconAI Modal 连续返回 HTTP {sc}，请稍后重试。MJ_BASE_URL={self._base()}"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning("mj modal POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w)
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    _append_lcon_modal_request_id(r, lcon_mj_modal_request_ids)
                    raise RuntimeError("LconAI Modal 返回 429（请求过频），请降低并发或稍后重试。")
                if sc not in (200,):
                    s_m = get_settings()
                    if bool(getattr(s_m, "mj_modal_log_http_error_response", True)) and sc in (400, 401, 403, 413, 422, 500, 502):
                        rid = r.headers.get("X-Api-Request-Id") or r.headers.get("x-api-request-id") or "-"
                        tid0 = (body or {}).get("taskId", "")
                        ms = 0
                        try:
                            ms = len(json.dumps(body, ensure_ascii=True))
                        except (TypeError, ValueError, OverflowError):
                            ms = 0
                        logger.warning(
                            "mj modal POST HTTP %s taskId=…%s body_json_chars≈%s X-Api-Request-Id=%s response=%s",
                            sc,
                            str(tid0)[-14:] if tid0 else "-",
                            ms,
                            rid,
                            (r.text or "")[:1200],
                        )
                if sc != 200:
                    _append_lcon_modal_request_id(r, lcon_mj_modal_request_ids)
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_http_err_with_req_id(e.response.status_code, e.response.text or "", e.response)
                    raise RuntimeError(f"LconAI Modal 提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj modal POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI Modal 连接失败: {e}") from e
        raise RuntimeError("mj modal submit exhausted retries")

    def _post_modal_try_bodies(
        self,
        bodies: list[dict[str, Any]],
        api_key: str,
        *,
        sleep_between: float = 0.0,
        treat_http_400_as_retryable: bool = False,
        lcon_mj_modal_request_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """依次 ``POST /mj/submit/modal``。默认仅当错误像 ``upstream_error``/code=4 时换 body；``treat_http_400_as_retryable`` 时任意 400 都试下一套。"""
        last: RuntimeError | None = None
        n = len(bodies)
        if not n:
            raise RuntimeError("mj modal: empty bodies")
        for i, body in enumerate(bodies):
            if i and sleep_between > 0:
                time.sleep(sleep_between)
            try:
                return self._post_modal(body, api_key, lcon_mj_modal_request_ids=lcon_mj_modal_request_ids)
            except RuntimeError as e:
                last = e
                if i >= n - 1:
                    raise
                es = str(e)
                ok = _mj_modal_hs_retryable_upstream(es) or (
                    treat_http_400_as_retryable and _mj_modal_inpaint_http_400_retryable(es)
                )
                if not ok:
                    logger.warning(
                        "mj modal inpaint: variant %s/%s non-retryable, skip remaining — %s",
                        i + 1,
                        n,
                        es[:400],
                    )
                    raise
                logger.debug(
                    "mj modal inpaint: variant %s/%s not accepted, trying next — %s",
                    i + 1,
                    n,
                    es[:300],
                )
        raise last or RuntimeError("mj modal try bodies")

    def _mj_inpaint_recover_after_modal_http_errors(
        self, *, api_key: str, action_rid: str | None, parent_tid: str, log_err: str
    ) -> tuple[dict[str, Any] | None, str]:
        """Lcon 偶发：控制台 MODAL 已「成功」，但 ``POST /mj/submit/modal`` 仍返回 HTTP 400；用 code=21 的 ``result`` 轮询 fetch 对齐网关真实状态。

        返回 ``(payload, reason)``：成功时 ``payload`` 为 ``{code, result}`` 且 ``reason==""``；
        失败时 ``payload is None``，``reason`` 为 ``action_failure`` | ``timeout`` | ``disabled`` | ``no_action_result``。
        """
        s = get_settings()
        if not bool(getattr(s, "mj_modal_inpaint_recover_poll_on_http_error", True)):
            return None, "disabled"
        ar = (action_rid or "").strip()
        if not ar:
            return None, "no_action_result"
        deadline = time.monotonic() + float(getattr(s, "mj_modal_inpaint_recover_poll_deadline_sec", 90.0) or 90.0)
        iv = float(getattr(s, "mj_modal_inpaint_recover_poll_interval_sec", 0.35) or 0.35)
        interval = max(0.2, min(2.5, iv))
        p = (parent_tid or "").strip()
        extra_n = max(0, int(getattr(s, "mj_modal_inpaint_failure_confirm_extra_polls", 2) or 0))
        extra_sleep = max(0.0, float(getattr(s, "mj_modal_inpaint_failure_confirm_sleep_sec", 1.2) or 0.0))

        logger.info(
            "mj modal inpaint: all modal POSTs returned HTTP 400 (common Lcon quirk); polling taskId=%s parent=%s; "
            "若侧栏有词且全程无 modal HTTP 200，该词**未**进 Discord，成图多等同仅 Outpaint",
            ar,
            p or "-",
        )
        logger.debug("mj modal inpaint: last modal error detail: %s", log_err[:400])
        while time.monotonic() < deadline:
            raw = self._get_task_fetch(ar, api_key)
            task = _unwrap_task_payload(raw)
            st = (task.get("status") or "").strip().upper()
            if st == "SUCCESS":
                if _mj_collect_result_image_urls(task):
                    logger.info(
                        "mj modal inpaint: recovered SUCCESS with image(s) on taskId=%s after HTTP error on submit/modal",
                        ar,
                    )
                    return {"code": 1, "result": ar}, ""
            elif st == "FAILURE":
                detail = ""
                for fk in ("failReason", "fail_reason", "description", "failMsg", "remark"):
                    v = task.get(fk)
                    if isinstance(v, str) and v.strip():
                        detail = v.strip()[:400]
                        break
                confirmed = True
                for _ in range(extra_n):
                    if extra_sleep > 0:
                        time.sleep(extra_sleep)
                    raw2 = self._get_task_fetch(ar, api_key)
                    t2 = _unwrap_task_payload(raw2)
                    st2 = (t2.get("status") or "").strip().upper()
                    if st2 == "SUCCESS" and _mj_collect_result_image_urls(t2):
                        logger.info(
                            "mj modal inpaint: recovered SUCCESS after FAILURE re-check taskId=%s",
                            ar,
                        )
                        return {"code": 1, "result": ar}, ""
                    if st2 in ("IN_PROGRESS", "SUBMITTED"):
                        logger.info(
                            "mj modal inpaint: recovery sees %s after FAILURE re-check taskId=%s (code 22)",
                            st2,
                            ar,
                        )
                        return {"code": 22, "result": ar}, ""
                    if st2 != "FAILURE":
                        confirmed = False
                        break
                if confirmed:
                    logger.warning(
                        "mj modal inpaint: recovery taskId=%s FAILURE (confirmed). upstream_detail=%s",
                        ar,
                        detail or "-",
                    )
                    return None, "action_failure"
                continue
            elif st in ("IN_PROGRESS", "SUBMITTED"):
                logger.info(
                    "mj modal inpaint: recovery sees status=%s on taskId=%s; treating as accepted (code 22)",
                    st,
                    ar,
                )
                return {"code": 22, "result": ar}, ""
            time.sleep(interval)
        return None, "timeout"

    def _post_change(self, body: dict[str, Any], api_key: str) -> dict[str, Any]:
        url = f"{self._base()}/mj/submit/change"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下 Midjourney Change 没有可用的上游渠道，请检查控制台渠道与分组。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj change POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        f"LconAI Change 连续返回 HTTP {sc}，请稍后重试。MJ_BASE_URL={self._base()}"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning(
                        "mj change POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError("LconAI Change 返回 429（请求过频），请降低并发或稍后重试。")
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_http_err_with_req_id(e.response.status_code, e.response.text or "", e.response)
                    raise RuntimeError(f"LconAI Change 提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj change POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI Change 连接失败: {e}") from e
        raise RuntimeError("mj change submit exhausted retries")

    def _post_action(self, body: dict[str, Any], api_key: str) -> dict[str, Any]:
        """宫格后续：``POST /mj/submit/action``（``customId`` + ``taskId``），见 Midjourney-提交Action任务。"""
        url = f"{self._base()}/mj/submit/action"
        for attempt in range(_MJ_POST_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=120.0) as client:
                    r = client.post(url, json=body, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    raw_txt = r.text or ""
                    if _is_no_distributor_error(raw_txt):
                        detail = _lconai_upstream_error_message(raw_txt) or raw_txt[:400]
                        cb.record_failure(_CB)
                        raise RuntimeError(
                            "LconAI 提示：当前分组下 Midjourney Action 没有可用的上游渠道，请检查控制台渠道与分组。"
                            f" 上游原文：{detail}"
                        )
                    wait = min(2.0**attempt, 45.0)
                    logger.warning(
                        "mj action POST %s (transient) attempt %s/%s, retry in %.1fs — %s",
                        sc,
                        attempt + 1,
                        _MJ_POST_MAX_ATTEMPTS,
                        wait,
                        raw_txt[:160],
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(wait)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        f"LconAI Action 连续返回 HTTP {sc}，请稍后重试。MJ_BASE_URL={self._base()}"
                    )
                if sc == 429:
                    w = min(2**attempt, 30.0)
                    logger.warning(
                        "mj action POST 429 attempt %s/%s, sleep %.1fs", attempt + 1, _MJ_POST_MAX_ATTEMPTS, w
                    )
                    if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                        time.sleep(w)
                        continue
                    cb.record_failure(_CB)
                    raise RuntimeError("LconAI Action 返回 429（请求过频），请降低并发或稍后重试。")
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError as e:
                    if cb.should_trip_http_status(e.response.status_code):
                        cb.record_failure(_CB)
                    detail = _mj_http_err_with_req_id(e.response.status_code, e.response.text or "", e.response)
                    raise RuntimeError(f"LconAI Action 提交失败: {detail}") from e
            except httpx.RequestError as e:
                logger.warning("mj action POST RequestError attempt %s/%s: %s", attempt + 1, _MJ_POST_MAX_ATTEMPTS, e)
                if attempt < _MJ_POST_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 20.0))
                    continue
                cb.record_failure(_CB)
                raise RuntimeError(f"LconAI Action 连接失败: {e}") from e
        raise RuntimeError("mj action submit exhausted retries")

    def _mj_followup_api_key_resolved(self, parent_tid: str, hint_key: str) -> str:
        """父任务 ``taskId`` 的后续操作（U1、局部重绘等）必须与**能读到该任务**的 Lcon Key 一致。

        多 Key 时若 Redis 无绑定、或绑定错位（任务实为另一 Key 创建），``mj_api_key_for_task`` 的 hint 可能不对。
        依次用池中各 Key ``GET /mj/task/{id}/fetch``，选用首个 ``status=SUCCESS`` 的 Key 并写回 ``bind_mj_api_key_to_task``。
        """
        keys = mj_all_keys()
        if len(keys) <= 1:
            return hint_key
        tid = (parent_tid or "").strip()
        if not tid:
            return hint_key
        if hint_key.strip() in keys:
            ordered = [hint_key.strip()] + [k for k in keys if k != hint_key.strip()]
        else:
            ordered = list(keys)
        for k in ordered:
            raw = self._get_task_fetch(tid, k)
            task = _unwrap_task_payload(raw)
            if (task.get("status") or "").strip().upper() == "SUCCESS":
                if k != hint_key.strip():
                    logger.info(
                        "mj follow-up: taskId=%s resolved to alternate MJ key (fetch SUCCESS); updating Redis bind",
                        tid,
                    )
                bind_mj_api_key_to_task(tid, k)
                return k
        logger.warning(
            "mj follow-up: taskId=%s no key in pool returned fetch SUCCESS (tried %s); using hint key",
            tid,
            len(ordered),
        )
        return hint_key

    def _get_task_fetch(self, task_id: str, api_key: str) -> dict[str, Any]:
        tid = str(task_id).strip()
        path = f"/mj/task/{tid}/fetch"
        url = f"{self._base()}{path}"
        for attempt in range(_MJ_GET_MAX_ATTEMPTS):
            try:
                with httpx.Client(timeout=60.0) as client:
                    r = client.get(url, headers=self._headers(api_key))
                sc = r.status_code
                if sc == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else {}
                if sc in _TRANSIENT_STATUS:
                    wait = min(2.0**attempt, 30.0)
                    if attempt < _MJ_GET_MAX_ATTEMPTS - 1:
                        logger.warning(
                            "mj task fetch GET %s attempt %s/%s, retry in %.1fs",
                            sc,
                            attempt + 1,
                            _MJ_GET_MAX_ATTEMPTS,
                            wait,
                        )
                        time.sleep(wait)
                        continue
                    return {}
                if sc == 429 and attempt < _MJ_GET_MAX_ATTEMPTS - 1:
                    time.sleep(min(2**attempt, 20.0))
                    continue
                try:
                    r.raise_for_status()
                except httpx.HTTPStatusError:
                    return {}
            except httpx.RequestError:
                if attempt < _MJ_GET_MAX_ATTEMPTS - 1:
                    time.sleep(min(2.0**attempt, 15.0))
                    continue
                return {}
        return {}

    def describe_image_to_prompt(self, image_bytes: bytes, mime: str) -> str:
        """图生文：``POST /mj/submit/describe`` 后轮询 ``GET /mj/task/{id}/fetch``，与 Midjourney-提交Describe任务 一致。"""
        s = get_settings()
        cb.assert_closed(_CB)
        api_key = next_mj_api_key()
        if not api_key:
            raise RuntimeError("MJ_API_KEY or MJ_API_KEYS not set")

        raw = _mj_prepare_ref_bytes(image_bytes, "reverse-image")
        if len(raw) > _MAX_REF_BYTES:
            raise RuntimeError(f"reference image too large for MJ Describe (max {_MAX_REF_BYTES} bytes)")
        data_uri = _mj_raw_to_base64_array_item(raw)
        bot_type = (getattr(s, "mj_bot_type", None) or "MID_JOURNEY").strip() or "MID_JOURNEY"
        body = {
            "botType": bot_type,
            "base64": data_uri,
            "accountFilter": _default_account_filter(),
            "notifyHook": "",
            "state": "",
        }
        logger.info(
            "mj describe submit base64_chars=%s botType=%s",
            len(data_uri),
            bot_type,
        )
        data = self._post_describe(body, api_key)
        code = data.get("code")
        if code not in (1, 22):
            cb.record_failure(_CB)
            raise RuntimeError(str(data.get("description") or data.get("msg") or data))
        rid = data.get("result")
        task_id = str(rid).strip() if rid is not None else ""
        if not task_id or task_id == "None":
            cb.record_failure(_CB)
            raise RuntimeError("MJ Describe did not return result task id")
        cb.record_success(_CB)
        bind_mj_api_key_to_task(task_id, api_key)

        interval = float(s.job_poll_interval_sec)
        deadline = time.monotonic() + float(s.job_max_wait_sec)
        poll_n = 0
        while time.monotonic() < deadline:
            poll_n += 1
            fd = self._get_task_fetch(task_id, api_key)
            task = _unwrap_task_payload(fd)
            status = (task.get("status") or "").strip().upper()
            if status == "FAILURE":
                cb.record_failure(_CB)
                fr = task.get("failReason") or task.get("fail_reason") or ""
                raise RuntimeError(str(fr or "MJ Describe FAILURE"))
            if status == "SUCCESS":
                text = _mj_extract_describe_prompt_text(task)
                if text.strip():
                    logger.info("mj describe SUCCESS task_id=%s poll#%s text_chars=%s", task_id, poll_n, len(text))
                    return text
                url_list = _mj_collect_result_image_urls(task)
                if url_list:
                    cb.record_failure(_CB)
                    raise RuntimeError(
                        "MJ Describe 返回 SUCCESS 且含图片链接，但未解析到提示词文本；请核对上游 fetch 字段或联系 API 方。"
                    )
                cb.record_failure(_CB)
                raise RuntimeError("MJ Describe 成功但未返回可用的提示词文本（payload 无 prompt 等字段）")
            time.sleep(interval)
        cb.record_failure(_CB)
        raise RuntimeError("timeout waiting for MJ Describe result")

    def shorten_prompt_text(self, prompt: str) -> str:
        """提示词精简：``POST /mj/submit/shorten`` 后轮询 ``GET /mj/task/{id}/fetch``，与 Midjourney-提交Sshorten任务 一致。"""
        s = get_settings()
        cb.assert_closed(_CB)
        api_key = next_mj_api_key()
        if not api_key:
            raise RuntimeError("MJ_API_KEY or MJ_API_KEYS not set")

        p = (prompt or "").strip()
        if not p:
            raise RuntimeError("prompt is empty")

        bot_type = (getattr(s, "mj_bot_type", None) or "MID_JOURNEY").strip() or "MID_JOURNEY"
        body = {
            "botType": bot_type,
            "prompt": p,
            "accountFilter": _default_account_filter(),
            "notifyHook": "",
            "state": "",
        }
        logger.info("mj shorten submit prompt_chars=%s botType=%s", len(p), bot_type)
        data = self._post_shorten(body, api_key)
        code = data.get("code")
        if code not in (1, 22):
            cb.record_failure(_CB)
            raise RuntimeError(str(data.get("description") or data.get("msg") or data))
        rid = data.get("result")
        task_id = str(rid).strip() if rid is not None else ""
        if not task_id or task_id == "None":
            cb.record_failure(_CB)
            raise RuntimeError("MJ Shorten did not return result task id")
        cb.record_success(_CB)
        bind_mj_api_key_to_task(task_id, api_key)

        interval = float(s.job_poll_interval_sec)
        deadline = time.monotonic() + float(s.job_max_wait_sec)
        poll_n = 0
        while time.monotonic() < deadline:
            poll_n += 1
            fd = self._get_task_fetch(task_id, api_key)
            task = _unwrap_task_payload(fd)
            status = (task.get("status") or "").strip().upper()
            if status == "FAILURE":
                cb.record_failure(_CB)
                fr = task.get("failReason") or task.get("fail_reason") or ""
                raise RuntimeError(str(fr or "MJ Shorten FAILURE"))
            if status == "SUCCESS":
                text = _mj_extract_describe_prompt_text(task)
                if text.strip():
                    logger.info("mj shorten SUCCESS task_id=%s poll#%s text_chars=%s", task_id, poll_n, len(text))
                    return text
                cb.record_failure(_CB)
                raise RuntimeError("MJ Shorten 成功但未返回可用的精简文本（payload 无 prompt 等字段）")
            time.sleep(interval)
        cb.record_failure(_CB)
        raise RuntimeError("timeout waiting for MJ Shorten result")

    def list_followup_scale_options(self, external_job_id: str) -> list[dict[str, Any]]:
        """对已成功单张图任务的 Lcon ``taskId`` 做 fetch，解析二阶放大按钮（供 ``GET …/mj-followup-scale-options``）。"""
        tid = (external_job_id or "").strip()
        if not tid:
            return []
        api_key = mj_api_key_for_task(tid)
        if not api_key:
            return []
        raw = self._get_task_fetch(tid, api_key)
        task = _unwrap_task_payload(raw)
        if (task.get("status") or "").strip().upper() != "SUCCESS":
            return []
        return mj_followup_scale_button_options(task)

    def pick_zoom_out_button(self, external_job_id: str) -> dict[str, str] | None:
        """对已成功任务的 Lcon ``taskId`` fetch，解析 Zoom Out / 扩图按钮（供 ``GET …/mj-zoom-out-custom-id``）。"""
        tid = (external_job_id or "").strip()
        if not tid:
            return None
        api_key = mj_api_key_for_task(tid)
        if not api_key:
            return None
        raw = self._get_task_fetch(tid, api_key)
        task = _unwrap_task_payload(raw)
        if (task.get("status") or "").strip().upper() != "SUCCESS":
            return None
        return mj_pick_zoom_out_button(task)

    def list_vary_subtle_strong_options(self, external_job_id: str) -> dict[str, dict[str, str] | None]:
        """对已成功单张图任务的 Lcon ``taskId`` fetch，解析 Vary (Subtle) / Vary (Strong)（供 ``GET …/mj-vary-style-options``）。"""
        tid = (external_job_id or "").strip()
        if not tid:
            return {"subtle": None, "strong": None}
        api_key = mj_api_key_for_task(tid)
        if not api_key:
            return {"subtle": None, "strong": None}
        raw = self._get_task_fetch(tid, api_key)
        task = _unwrap_task_payload(raw)
        if (task.get("status") or "").strip().upper() != "SUCCESS":
            return {"subtle": None, "strong": None}
        return mj_pick_vary_subtle_strong_buttons(task)

    def list_zoom_quick_slots(self, external_job_id: str) -> dict[str, dict[str, str] | None]:
        """对已成功单张图任务的 Lcon ``taskId`` fetch，解析缩小 2× / 1.5× / Custom Zoom（供 ``GET …/mj-zoom-quick-options``）。"""
        tid = (external_job_id or "").strip()
        if not tid:
            return {"zoom_out_2x": None, "zoom_out_1_5x": None, "custom_zoom": None}
        api_key = mj_api_key_for_task(tid)
        if not api_key:
            return {"zoom_out_2x": None, "zoom_out_1_5x": None, "custom_zoom": None}
        raw = self._get_task_fetch(tid, api_key)
        task = _unwrap_task_payload(raw)
        if (task.get("status") or "").strip().upper() != "SUCCESS":
            return {"zoom_out_2x": None, "zoom_out_1_5x": None, "custom_zoom": None}
        return mj_followup_zoom_quick_slots(task)

    def list_mj_pan_options(self, external_job_id: str) -> dict[str, dict[str, str] | None]:
        """对已成功单张图任务的 Lcon ``taskId`` fetch，解析 Pan 四向（供 ``GET …/mj-pan-options``）。"""
        empty: dict[str, dict[str, str] | None] = {"left": None, "right": None, "up": None, "down": None}
        tid = (external_job_id or "").strip()
        if not tid:
            return empty
        api_key = mj_api_key_for_task(tid)
        if not api_key:
            return empty
        raw = self._get_task_fetch(tid, api_key)
        task = _unwrap_task_payload(raw)
        if (task.get("status") or "").strip().upper() != "SUCCESS":
            return empty
        return mj_followup_pan_options(task)

    def _mj_try_early_zoom_skip_modal(
        self,
        s: Any,
        job: Job,
        *,
        is_zoom: bool,
        action_result_task_id: str | None,
        nkeys: int,
        modal_body_task_id: str,
        api_key: str,
    ) -> dict[str, Any] | None:
        """在下载/对齐蒙版、POST modal 之前 fetch 子任务；若可跳过整段（常见：上游已 SUCCESS 快于本机 mask）则返回 code=22 合成体。"""
        if not (is_zoom and bool(getattr(s, "mj_zoom_early_fetch_skip_mask_modal", True))):
            return None
        if not bool(getattr(s, "mj_zoom_skip_modal_when_subtask_running", True)):
            return None
        if _mj_zoom_user_side_prompt_nonempty(job) and not bool(
            getattr(s, "mj_zoom_early_fetch_ignore_side_prompt", False)
        ):
            logger.info(
                "mj zoom: 侧栏有提示词（len=%s），不早取，以便 /mj/submit/modal 携带 prompt",
                len((job.prompt_submitted or job.prompt_original or "").strip()),
            )
            return None
        ar = (action_result_task_id or "").strip()
        if not ar:
            return None
        skip_omit = bool(getattr(s, "mj_zoom_skip_modal_omit_user_mask", True))
        if nkeys > 0 and not skip_omit:
            return None
        try:
            raw_e = self._get_task_fetch(ar, api_key)
            tpe = _unwrap_task_payload(raw_e)
        except Exception as ex:
            logger.warning("mj zoom: early subtask fetch: %s", ex)
            return None
        if not _mj_zoom_subtask_allows_skip_modal(tpe, modal_body_task_id):
            return None
        rmid0 = str(modal_body_task_id or "").strip()
        ridv: int | str = int(rmid0) if rmid0.isdigit() else rmid0
        st0 = (tpe.get("status") or "").strip().upper()
        if nkeys > 0 and skip_omit:
            logger.warning(
                "mj zoom: 早取可跳过，侧栏蒙版不经 modal；status=%s（可设 MJ_ZOOM_SKIP_MODAL_OMIT_USER_MASK=false 强试 modal）",
                st0 or "empty",
            )
        logger.info(
            "mj zoom: early: 子任务 %s，跳过 mask 对齐 + /mj/submit/modal，直接按 code=22 轮询",
            st0 or (str(tpe.get("action") or "ZOOM/Outpaint")[:32]),
        )
        return {
            "code": 22,
            "result": ridv,
            "description": "扩图子任务可跳过 mask+modal（早取）",
        }

    def submit(self, job: Job) -> SubmitResult:
        s = get_settings()
        cb.assert_closed(_CB)
        # 子任务（change / modal）的 taskId 归属创建父任务时所用的 Lcon Key；多 Key 时若此处再 next_mj_api_key
        # 会与 poll 不一致，上游常返回 upstream_error / 创建任务记录失败。
        parent_tid_for_key = ""
        if job.job_type == JobType.mj_change:
            parent_tid_for_key = str(job.payload.get("mj_change_task_id") or "").strip()
        elif job.job_type == JobType.inpaint:
            parent_tid_for_key = str(job.payload.get("mj_modal_task_id") or "").strip()
        api_key = mj_api_key_for_task(parent_tid_for_key) if parent_tid_for_key else next_mj_api_key()
        if not api_key:
            raise RuntimeError("MJ_API_KEY or MJ_API_KEYS not set")
        if parent_tid_for_key and len(mj_all_keys()) > 1:
            api_key = self._mj_followup_api_key_resolved(parent_tid_for_key, api_key)

        keys = list(job.payload.get("upload_keys") or [])
        base64_array: list[str] = []
        # 局部重绘蒙版单独走 _mj_modal_mask_bytes，勿经 _image_bytes_to_b64_list（会 JPEG 化破坏 alpha）
        if keys and job.job_type not in (JobType.inpaint, JobType.mj_change):
            base64_array = _image_bytes_to_b64_list(keys)

        bot_type = (getattr(s, "mj_bot_type", None) or "MID_JOURNEY").strip() or "MID_JOURNEY"
        # inpaint：是否曾收到任意一次 /mj/submit/modal 的 HTTP 200（用于扩图侧栏是否进上游的提示）
        mj_inpaint_modal_http_200 = False

        if job.job_type == JobType.mj_change:
            tid = str(job.payload.get("mj_change_task_id") or "").strip()
            if not tid:
                raise RuntimeError("缺少父宫格任务 ID（mj_change_task_id）")
            explicit_cid = str(job.payload.get("mj_change_custom_id") or "").strip()
            if explicit_cid:
                parent_raw = self._get_task_fetch(tid, api_key)
                parent_task = _unwrap_task_payload(parent_raw)
                pst = (parent_task.get("status") or "").strip().upper()
                if pst != "SUCCESS":
                    logger.warning(
                        "mj change explicit action: parent task status=%s (expected SUCCESS) job_id=%s taskId=%s",
                        pst or "?",
                        job.id,
                        tid,
                    )
                suf = explicit_cid[-56:] if len(explicit_cid) > 56 else explicit_cid
                logger.info(
                    "mj change explicit /mj/submit/action job_id=%s taskId=%s customId_suffix=%s",
                    job.id,
                    tid,
                    suf,
                )
                data = self._post_action({"taskId": tid, "customId": explicit_cid}, api_key)
                _pl_cz = job.payload if isinstance(job.payload, dict) else {}
                _cz_raw = _pl_cz.get("mj_custom_zoom_value")
                if _cz_raw is not None:
                    try:
                        zf = float(_cz_raw)
                    except (TypeError, ValueError):
                        zf = None
                    if zf is not None and 1.0 <= zf <= 2.0:
                        cz_btn = mj_pick_custom_zoom_button(parent_task)
                        exp_cz = (cz_btn or {}).get("custom_id") if isinstance(cz_btn, dict) else None
                        cid_ok = (exp_cz and exp_cz.strip() == explicit_cid) or (
                            "custom" in explicit_cid.lower() and "zoom" in explicit_cid.lower()
                        )
                        if not cid_ok:
                            logger.warning(
                                "mj change: mj_custom_zoom_value set but customId may not be Custom Zoom "
                                "job_id=%s expected_suffix=%s",
                                job.id,
                                (str(exp_cz)[-56:] if exp_cz else "-"),
                            )
                        ac0 = int(data.get("code") or 0)
                        if ac0 == 21:
                            rid0 = data.get("result")
                            modal_tid = str(rid0).strip() if rid0 is not None else tid
                            if not modal_tid or modal_tid == "None":
                                modal_tid = tid
                            z_base = float(getattr(s, "mj_zoom_modal_after_action_sleep_sec", -1.0) or -1.0)
                            if z_base < 0:
                                z_base = float(getattr(s, "mj_modal_after_action_sleep_sec", 0.65) or 0.65)
                            time.sleep(z_base)
                            ex_p = float(getattr(s, "mj_zoom_after_action_extra_sleep_if_prompt_sec", 0) or 0)
                            if ex_p > 0:
                                time.sleep(ex_p)
                            prompt_modal = _mj_build_custom_zoom_modal_prompt(parent_task, zf)
                            logger.info(
                                "mj change: Custom Zoom chain POST /mj/submit/modal job_id=%s taskId=…%s prompt_chars=%s head=%s",
                                job.id,
                                modal_tid[-12:] if len(modal_tid) > 12 else modal_tid,
                                len(prompt_modal),
                                (prompt_modal[:120] + "…") if len(prompt_modal) > 120 else prompt_modal,
                            )
                            modal_data = self._post_modal(
                                {"maskBase64": "", "prompt": prompt_modal, "taskId": modal_tid},
                                api_key,
                            )
                            mc = int(modal_data.get("code") or 0)
                            if mc in (1, 22):
                                data = modal_data
                            else:
                                cb.record_failure(_CB)
                                raise RuntimeError(
                                    f"Custom Zoom 已打开弹窗但 /mj/submit/modal 失败: {modal_data}"
                                )
                        elif ac0 not in (1, 22):
                            cb.record_failure(_CB)
                            raise RuntimeError(str(data.get("description") or data.get("msg") or data))
            else:
                action = str(job.payload.get("mj_change_action") or "").strip().upper()
                if action not in ("UPSCALE", "VARIATION", "REROLL"):
                    raise RuntimeError("mj_change_action 无效")
                idx_raw = job.payload.get("mj_change_index")
                idx_int: int | None = None
                if action in ("UPSCALE", "VARIATION"):
                    if idx_raw is None:
                        raise RuntimeError("UPSCALE/VARIATION 需要 index（1～4）")
                    idx_int = int(idx_raw)

                parent_raw = self._get_task_fetch(tid, api_key)
                parent_task = _unwrap_task_payload(parent_raw)
                custom_id = _mj_pick_action_custom_id(parent_task, action, idx_int)
                if custom_id:
                    abody: dict[str, Any] = {"taskId": tid, "customId": custom_id}
                    suf = custom_id[-56:] if len(custom_id) > 56 else custom_id
                    logger.info(
                        "mj change submit via /mj/submit/action job_id=%s taskId=%s action=%s index=%s customId_suffix=%s",
                        job.id,
                        tid,
                        action,
                        idx_raw,
                        suf,
                    )
                    data = self._post_action(abody, api_key)
                else:
                    body: dict[str, Any] = {
                        "botType": bot_type,
                        "taskId": tid,
                        "action": action,
                        "accountFilter": _default_account_filter(),
                    }
                    if action in ("UPSCALE", "VARIATION"):
                        body["index"] = int(idx_raw)
                    pst = (parent_task.get("status") or "").strip().upper()
                    logger.warning(
                        "mj change: parent fetch has no parsable buttons.customId (parent_status=%s); "
                        "falling back to /mj/submit/change job_id=%s taskId=%s action=%s",
                        pst or "?",
                        job.id,
                        tid,
                        action,
                    )
                    logger.info(
                        "mj change submit via /mj/submit/change job_id=%s taskId=%s action=%s index=%s botType=%s",
                        job.id,
                        tid,
                        action,
                        idx_raw,
                        bot_type,
                    )
                    data = self._post_change(body, api_key)
        elif job.job_type == JobType.inpaint:
            tid = str(job.payload.get("mj_modal_task_id") or "").strip()
            if not tid:
                raise RuntimeError("缺少上游任务 ID（payload.mj_modal_task_id）")
            _modal_intent = str((job.payload or {}).get("mj_modal_intent") or "inpaint").strip().lower()
            is_zoom = _modal_intent == "zoom"
            _modal_label = "扩图" if is_zoom else "局部重绘"
            keys = list(job.payload.get("upload_keys") or [])
            nkeys = len(keys)
            # 与 ``elif nkeys`` 易混淆无关：扩图 0～2 张、局部重绘必须 2 张；勿合并成「len != 2」与 ``_modal_label`` 的写法。
            if is_zoom:
                if nkeys > 2:
                    raise RuntimeError("扩图参考图最多 2 张（0～2 张；单张作蒙版，双张时第 2 张为蒙版）")
            else:
                if nkeys != 2:
                    raise RuntimeError("局部重绘需要 2 张上传：第 1 张底图参考、第 2 张蒙版")
            lcon_mj_modal_request_ids: list[str] = []
            parent_raw = self._get_task_fetch(tid, api_key)
            parent_task = _unwrap_task_payload(parent_raw)
            pst = (parent_task.get("status") or "").strip().upper()
            if pst != "SUCCESS":
                raise RuntimeError(
                    f"{_modal_label}依赖的上游 Midjourney 任务未完成（fetch status={pst or '?'}），请待该单图任务成功后再提交。"
                )
            # new-api / Lcon 文档：``POST /mj/submit/modal`` 的 ``taskId`` 常为**原始成图任务** ID；部分网关/状态下需用 action 的 ``result``。
            # code=21 仅表示「已开窗等蒙版」。若默认 body 仍报 HTTP 400 code=4，可开 ``MJ_MODAL_AUTO_FALLBACK_VARIANTS`` 自动换蒙版编码 / taskId / 扩展 JSON。
            # 扩图：与《Midjourney-提交Modal》一致用 modal；但 Discord 与局部重绘类似，**仅** ``/modal`` 无前置时易 ``upstream_error``。故在 ``is_zoom`` 时先对 **Zoom Out/扩图** 按钮 ``/mj/submit/action`` 再发 modal；勿与（非 ZOOM 的）Vary(Region) 混用。
            modal_body_task_id = tid
            action_result_task_id: str | None = None
            vary_cid: str | None = None
            if is_zoom and bool(getattr(s, "mj_zoom_prime_zoom_out_action", True)):
                prefer_cz = bool(getattr(s, "mj_zoom_prefer_custom_zoom_when_prompt_or_mask", True))
                zoom_pick, zoom_prime_kind = mj_pick_zoom_prime_button(
                    parent_task,
                    prefer_custom_when_prompt_or_mask=prefer_cz,
                    has_side_prompt=_mj_zoom_user_side_prompt_nonempty(job),
                    has_mask_upload=nkeys > 0,
                )
                zoom_cid = (zoom_pick.get("custom_id") if isinstance(zoom_pick, dict) else None) or ""
                if zoom_cid:
                    zuf = zoom_cid[-56:] if len(zoom_cid) > 56 else zoom_cid
                    logger.info(
                        "mj zoom: priming POST /mj/submit/action taskId=%s prime_kind=%s button_suffix=%s",
                        tid,
                        zoom_prime_kind,
                        zuf,
                    )
                    zprime = self._post_action({"taskId": tid, "customId": zoom_cid}, api_key)
                    zc = zprime.get("code")
                    if zc not in (1, 21, 22):
                        cb.record_failure(_CB)
                        raise RuntimeError(f"扩图前置「Zoom Out/扩图」action 失败: {zprime}")
                    zrid = zprime.get("result")
                    if zrid is not None:
                        zx = str(zrid).strip()
                        if zx and zx != "None":
                            action_result_task_id = zx
                    use_action_result_for_modal = bool(getattr(s, "mj_modal_use_action_result_task_id", False)) or bool(
                        getattr(s, "mj_modal_zoom_use_action_result_task_id", True)
                    ) or bool(getattr(s, "mj_modal_inpaint_use_action_result_task_id", True))
                    if use_action_result_for_modal and zrid is not None:
                        zalt = str(zrid).strip()
                        if zalt and zalt != "None":
                            modal_body_task_id = zalt
                            logger.info(
                                "mj zoom: modal use action result as taskId=%s (use_zoom_result=%s inpaint=%s global=%s)",
                                modal_body_task_id,
                                getattr(s, "mj_modal_zoom_use_action_result_task_id", None),
                                getattr(s, "mj_modal_inpaint_use_action_result_task_id", None),
                                getattr(s, "mj_modal_use_action_result_task_id", None),
                            )
                            bind_mj_api_key_to_task(modal_body_task_id, api_key)
                    if zc == 21:
                        logger.info(
                            "mj zoom: action code=21 after Zoom Out prime; result=%r modal_taskId=%s",
                            zrid,
                            modal_body_task_id,
                        )
                    if action_result_task_id:
                        bind_mj_api_key_to_task(action_result_task_id, api_key)
                    # 扩图单独 sleep：Outpaint 后子任务很快 ZOOM IN_PROGRESS，沿用局部重绘的 4s+3s 会导致首轮 modal 过晚、侧栏词与蒙版无法进单（HTTP 400）。
                    z_base = float(getattr(s, "mj_zoom_modal_after_action_sleep_sec", -1.0) or -1.0)
                    if z_base < 0:
                        z_base = float(getattr(s, "mj_modal_after_action_sleep_sec", 0.65) or 0.65)
                    time.sleep(z_base)
                    if zoom_cid and _mj_zoom_user_side_prompt_nonempty(job):
                        ex_p = float(getattr(s, "mj_zoom_after_action_extra_sleep_if_prompt_sec", 0) or 0)
                        if ex_p > 0:
                            logger.info(
                                "mj zoom: Outpaint 后再等 %.1fs（侧栏有词；勿过大以免错过 /mj/submit/modal 窗口）",
                                ex_p,
                            )
                            time.sleep(ex_p)
                else:
                    logger.warning(
                        "mj zoom: taskId=%s fetch 未找到 Zoom Out/扩图 按钮，将直发 ``/mj/submit/modal``；"
                        "若全 HTTP 400，请在 Lcon 成图下确认有扩图类按钮，或开前置失败排查。",
                        tid,
                    )
            elif (not is_zoom) and bool(getattr(s, "mj_inpaint_prime_vary_region", True)):
                vary_cid = _mj_pick_vary_region_custom_id(parent_task)
                if vary_cid:
                    suf = vary_cid[-56:] if len(vary_cid) > 56 else vary_cid
                    logger.info("mj inpaint priming POST /mj/submit/action taskId=%s vary_region_suffix=%s", tid, suf)
                    prime = self._post_action({"taskId": tid, "customId": vary_cid}, api_key)
                    pc = prime.get("code")
                    if pc not in (1, 21, 22):
                        cb.record_failure(_CB)
                        raise RuntimeError(f"局部重绘前置「区域重绘」按钮提交失败: {prime}")
                    rid2 = prime.get("result")
                    if rid2 is not None:
                        ax = str(rid2).strip()
                        if ax and ax != "None":
                            action_result_task_id = ax
                    # 父任务 ID 与 code=21 的 result（子任务）二选一：Lcon 多数线路需对 **子任务** 发 modal，否则常全 HTTP 400，轮询到的成图等同原图。
                    use_action_result_for_modal = bool(getattr(s, "mj_modal_use_action_result_task_id", False)) or bool(
                        getattr(s, "mj_modal_inpaint_use_action_result_task_id", True)
                    )
                    if use_action_result_for_modal and rid2 is not None:
                        alt = str(rid2).strip()
                        if alt and alt != "None":
                            modal_body_task_id = alt
                            logger.info(
                                "mj inpaint: modal taskId=code21 result %s (use_action_result: global=%s inpaint=%s)",
                                modal_body_task_id,
                                getattr(s, "mj_modal_use_action_result_task_id", None),
                                getattr(s, "mj_modal_inpaint_use_action_result_task_id", None),
                            )
                            bind_mj_api_key_to_task(modal_body_task_id, api_key)
                    if pc == 21:
                        logger.info(
                            "mj inpaint: action code=21 (waiting for window confirm); action result=%r — "
                            "modal_body_taskId=%s；若遇 HTTP 400 将按 MJ_MODAL_AUTO_FALLBACK_VARIANTS 换 body。"
                            " 若需强制只用父任务 ID，可设 MJ_MODAL_INPAINT_USE_ACTION_RESULT_TASK_ID=false。",
                            rid2,
                            modal_body_task_id,
                        )
                    if action_result_task_id:
                        # code=21 的 result 与父任务同属当前 Lcon Key；绑定后若后续用 result 作 taskId，poll 与网关一致
                        bind_mj_api_key_to_task(action_result_task_id, api_key)
                    time.sleep(float(getattr(s, "mj_modal_after_action_sleep_sec", 0.65) or 0))
                else:
                    logger.warning(
                        "mj inpaint: taskId=%s fetch 未解析到 Vary(Region)/Inpaint 按钮，将直接 POST /mj/submit/modal；"
                        "若持续失败请在 Lcon 控制台核对该任务按钮或关闭 MJ_INPAINT_PRIME_VARY_REGION 做对比",
                        tid,
                    )

            data = self._mj_try_early_zoom_skip_modal(
                s,
                job,
                is_zoom=is_zoom,
                action_result_task_id=action_result_task_id,
                nkeys=nkeys,
                modal_body_task_id=str(modal_body_task_id or ""),
                api_key=api_key,
            )
            if data is None:
                defer_zoom_probe = (
                    is_zoom
                    and nkeys > 0
                    and bool(getattr(s, "mj_zoom_defer_parent_image_probe_before_modal", True))
                )
                if defer_zoom_probe:
                    target_wh = None
                    logger.info(
                        "mj zoom: defer parent image probe before first /mj/submit/modal (faster prompt+mask handoff)"
                    )
                else:
                    target_wh = _mj_result_image_size_from_task(parent_task)
                if target_wh:
                    logger.info("mj inpaint mask align to upstream image size=%sx%s", target_wh[0], target_wh[1])
                # 扩图：OpenAPI 示例允许 ``maskBase64: ''``；0 张上传走空蒙版，1 张=蒙版，2 张=沿用第 2 张为蒙版（与局部重绘一致，第 1 张仅为对齐习惯）。
                if is_zoom and nkeys == 0:
                    mask_plain, mask_uri = "", ""
                    logger.info("mj modal zoom: upload_keys=0, using empty maskBase64 (per Modal example)")
                elif is_zoom and nkeys == 1:
                    mask_raw = get_bytes(keys[0])
                    mask_plain, mask_uri = _mj_modal_mask_b64_pair(mask_raw, target_wh)
                else:
                    mask_raw = get_bytes(keys[1])
                    mask_plain, mask_uri = _mj_modal_mask_b64_pair(mask_raw, target_wh)
                if max(len(mask_plain), len(mask_uri)) > _MAX_REF_BYTES * 2:
                    raise RuntimeError("inpaint mask base64 payload unexpectedly large")
                # Modal 继承父任务画幅；勿在 prompt 末尾追加 ``--ar``。
                # 扩图：``prompt`` 可选，仅发用户侧说明（或空）；局部重绘：``mj_modal_inpaint_prompt_mode`` 合并父场景等。
                user_inpaint = (job.prompt_submitted or job.prompt_original or "").strip()
                if is_zoom:
                    user_inpaint = _mj_inpaint_user_prompt_translate_cjk_to_en(user_inpaint)
                    prompt = _mj_sanitize_inpaint_modal_prompt(user_inpaint) if user_inpaint else ""
                    logger.info("mj modal zoom (inpaint+intent) prompt_len=%s", len(prompt))
                else:
                    # ``mj_modal_inpaint_prompt_mode``：默认 user_first，侧栏词在前、父任务场景在后，减少「长父提示词淹没局部说明」；user_only=仅发侧栏。
                    # 若全部 modal HTTP 非 200 走 recovery，侧栏可能仍不生效，见日志 WARNING。
                    # 注意：部分 Lcon 网关可能仍用父任务 Prompt 覆盖 modal 的 body，此时只能联系上游。
                    user_inpaint = _mj_inpaint_user_prompt_translate_cjk_to_en(user_inpaint)
                    parent_scene = _mj_fetch_task_display_prompt(parent_task)
                    pm = str(getattr(s, "mj_modal_inpaint_prompt_mode", "user_first") or "user_first")
                    prompt = _mj_build_inpaint_modal_prompt(user_inpaint, parent_scene, pm)
                    logger.info("mj modal inpaint prompt_mode=%s prompt_len=%s", pm, len(prompt))
                    prompt = _mj_sanitize_inpaint_modal_prompt(prompt)
                if len(prompt) > 8000:
                    prompt = prompt[:8000].rstrip()
                if bool(getattr(s, "mj_modal_inpaint_mask_data_uri", False)):
                    use_uri = True
                else:
                    use_uri = bool(getattr(s, "mj_modal_mask_base64_data_uri", False))
                mask_primary = mask_uri if use_uri else mask_plain
                mask_other = mask_plain if use_uri else mask_uri
                minimal = bool(getattr(s, "mj_modal_submit_minimal_json", True))
                # Midjourney-提交Modal：ModalDTO 仅三字段，``to_dict`` 顺序为 maskBase64、prompt、taskId
                strict_modal = bool(getattr(s, "mj_modal_inpaint_strict_modal_dto", True))

                def _mj_inpaint_minimal_dto_apifox(task_id: str, mask_b64: str) -> dict[str, Any]:
                    p0 = (prompt or "").strip() if isinstance(prompt, str) else str(prompt or "")
                    return {
                        "maskBase64": str(mask_b64),
                        "prompt": p0,
                        "taskId": str(task_id).strip(),
                    }

                def _mj_inpaint_modal_body(task_id: str, mask_b64: str, *, minimal_json: bool) -> dict[str, Any]:
                    if minimal_json:
                        return _mj_inpaint_minimal_dto_apifox(task_id, mask_b64)
                    p0 = (prompt or "").strip() if isinstance(prompt, str) else str(prompt or "")
                    return {
                        "botType": bot_type,
                        "taskId": str(task_id).strip(),
                        "prompt": p0,
                        "maskBase64": str(mask_b64),
                        "accountFilter": _default_account_filter(),
                        "notifyHook": "",
                        "state": "",
                    }

                def _build_strict_modal_bodies(mask_pl: str) -> list[dict[str, Any]]:
                    """OpenAPI 三字段 bodies；供扩图延迟探测后同一逻辑重建。"""
                    _src = str(getattr(s, "mj_modal_inpaint_strict_task_id_source", "both") or "both").strip().lower()
                    _ar = (action_result_task_id or "").strip()
                    _pt = str(tid).strip()
                    bs: list[dict[str, Any]] = []
                    if _src == "both" and _ar and _ar != _pt:
                        bs.append(_mj_inpaint_minimal_dto_apifox(_ar, mask_pl))
                        bs.append(_mj_inpaint_minimal_dto_apifox(_pt, mask_pl))
                        logger.info(
                            "mj modal inpaint strict ModalDTO: bodies=2 order=action_result(%s) then parent(%s) OpenAPI 三字段",
                            _ar[-12:] if len(_ar) > 12 else _ar,
                            _pt[-12:] if len(_pt) > 12 else _pt,
                        )
                    elif _src == "parent" or (not _ar and _src in ("action_result", "both")):
                        if _ar and _pt != _ar and _src == "parent":
                            logger.warning(
                                "mj modal inpaint: strict_task_id_source=parent 时仅用父 taskId 提交 modal，"
                                "与当前 MODAL 子任务 id 常不一致，Lcon 多返回 code=4；请删 .env 中 MJ_MODAL_INPAINT_STRICT_TASK_ID_SOURCE=parent 或改为 both"
                            )
                        _doc_tid = _pt
                        bs = [_mj_inpaint_minimal_dto_apifox(_doc_tid, mask_pl)]
                        _suf = _doc_tid[-14:] if len(_doc_tid) > 14 else _doc_tid
                        logger.info(
                            "mj modal inpaint strict ModalDTO: taskId_source=parent taskId=…%s (单 body)",
                            _suf,
                        )
                    elif _src == "action_result" and _ar:
                        bs = [_mj_inpaint_minimal_dto_apifox(_ar, mask_pl)]
                        logger.info(
                            "mj modal inpaint strict ModalDTO: taskId_source=action_result taskId=…%s (单 body)",
                            _ar[-14:] if len(_ar) > 14 else _ar,
                        )
                    else:
                        bs = [_mj_inpaint_minimal_dto_apifox(_pt, mask_pl)]
                        logger.info(
                            "mj modal inpaint strict ModalDTO: taskId_source=fallback_parent taskId=…%s (单 body)",
                            _pt[-14:] if len(_pt) > 14 else _pt,
                        )
                    if is_zoom and nkeys > 0 and bool(getattr(s, "mj_modal_zoom_prepend_empty_mask", True)):
                        empty_lead: list[dict[str, Any]] = []
                        seen_tid: set[str] = set()
                        for b in bs:
                            tid_b = str(b.get("taskId") or "").strip()
                            if tid_b and tid_b not in seen_tid:
                                seen_tid.add(tid_b)
                                empty_lead.append(_mj_inpaint_minimal_dto_apifox(tid_b, ""))
                        if empty_lead:
                            bs = empty_lead + bs
                            logger.info(
                                "mj modal zoom: prepended %s empty-mask body(ies) before user mask (nkeys=%s user_mask_chars≈%s)",
                                len(empty_lead),
                                nkeys,
                                len(mask_pl),
                            )
                    return bs

                if strict_modal:
                    bodies = _build_strict_modal_bodies(mask_plain)
                    prepend_parent = False
                else:
                    def _mj_inpaint_modal_fp(b: dict[str, Any]) -> tuple[Any, ...]:
                        m = b.get("maskBase64")
                        ms = m if isinstance(m, str) else ""
                        return (
                            str(b.get("taskId") or ""),
                            bool(b.get("botType")),
                            len(ms),
                            ms[:64],
                            ms[-24:] if len(ms) > 24 else ms,
                        )

                    bodies = []
                    seen_fp: set[tuple[Any, ...]] = set()

                    def _push_inpaint_modal(b: dict[str, Any]) -> None:
                        fp = _mj_inpaint_modal_fp(b)
                        if fp in seen_fp:
                            return
                        seen_fp.add(fp)
                        bodies.append(b)

                    pt = str(tid).strip()
                    mt = str(modal_body_task_id).strip()
                    prepend_parent = (
                        bool(getattr(s, "mj_modal_inpaint_prepend_parent_task_id", True))
                        and bool(action_result_task_id)
                        and pt
                        and mt
                        and pt != mt
                    )
                    if prepend_parent:
                        if bool(getattr(s, "mj_modal_inpaint_lead_with_extended_json", True)) and minimal:
                            _push_inpaint_modal(_mj_inpaint_modal_body(pt, mask_primary, minimal_json=False))
                        _push_inpaint_modal(_mj_inpaint_modal_body(pt, mask_primary, minimal_json=minimal))
                        if bool(getattr(s, "mj_modal_auto_fallback_variants", True)) and mask_other != mask_primary:
                            _push_inpaint_modal(_mj_inpaint_modal_body(pt, mask_other, minimal_json=minimal))

                    if bool(getattr(s, "mj_modal_inpaint_lead_with_extended_json", True)) and minimal:
                        _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_primary, minimal_json=False))
                    _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_primary, minimal_json=minimal))

                    if bool(getattr(s, "mj_modal_auto_fallback_variants", True)):
                        if mask_other != mask_primary:
                            _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_other, minimal_json=minimal))
                        ar = action_result_task_id
                        if ar and ar != str(modal_body_task_id).strip():
                            _push_inpaint_modal(_mj_inpaint_modal_body(ar, mask_primary, minimal_json=minimal))
                            if mask_other != mask_primary:
                                _push_inpaint_modal(_mj_inpaint_modal_body(ar, mask_other, minimal_json=minimal))
                        if minimal:
                            _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_primary, minimal_json=False))
                            if mask_other != mask_primary:
                                _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_other, minimal_json=False))
                            if ar and ar != str(modal_body_task_id).strip():
                                _push_inpaint_modal(_mj_inpaint_modal_body(ar, mask_primary, minimal_json=False))
                                if mask_other != mask_primary:
                                    _push_inpaint_modal(_mj_inpaint_modal_body(ar, mask_other, minimal_json=False))
                        else:
                            _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_primary, minimal_json=True))
                            if mask_other != mask_primary:
                                _push_inpaint_modal(_mj_inpaint_modal_body(modal_body_task_id, mask_other, minimal_json=True))
                            if ar and ar != str(modal_body_task_id).strip():
                                _push_inpaint_modal(_mj_inpaint_modal_body(ar, mask_primary, minimal_json=True))
                                if mask_other != mask_primary:
                                    _push_inpaint_modal(_mj_inpaint_modal_body(ar, mask_other, minimal_json=True))

                    ar_tid = (action_result_task_id or "").strip()
                    modal_target_tid = str(modal_body_task_id).strip()
                    parent_job_tid = str(tid).strip()
                    if (
                        bool(getattr(s, "mj_modal_inpaint_prefer_parent_task_id_first", True))
                        and parent_job_tid
                        and modal_target_tid
                        and parent_job_tid != modal_target_tid
                        and len(bodies) > 1
                    ):
                        bodies.sort(key=lambda b: 0 if str(b.get("taskId") or "").strip() == parent_job_tid else 1)
                    elif (
                        bool(getattr(s, "mj_modal_inpaint_order_action_result_first", True))
                        and ar_tid
                        and ar_tid != modal_target_tid
                        and len(bodies) > 1
                    ):
                        bodies.sort(key=lambda b: 0 if str(b.get("taskId") or "").strip() == ar_tid else 1)

                fb_sleep = float(getattr(s, "mj_modal_fallback_sleep_sec", 0.35) or 0)
                logger.info(
                    "mj modal inpaint submit job_id=%s modal_body_taskId=%s parent_taskId=%s action_result_taskId=%s "
                    "strict_modal_dto=%s strict_task_id_source=%s primed=%s prepend_parent_tid=%s prompt_chars=%s "
                    "mask_primary_chars=%s mask_alt_chars=%s body_variants=%s minimal_json_default=%s fallback_sleep_s=%.2f",
                    job.id,
                    modal_body_task_id,
                    tid,
                    action_result_task_id or "-",
                    strict_modal,
                    (
                        str(getattr(s, "mj_modal_inpaint_strict_task_id_source", "") or "-")
                        if strict_modal
                        else "-"
                    ),
                    bool(vary_cid),
                    prepend_parent,
                    len(prompt),
                    len(mask_primary),
                    len(mask_other),
                    len(bodies),
                    minimal,
                    fb_sleep,
                )
                tpre: dict[str, Any] | None = None
                if action_result_task_id:
                    try:
                        raw_pre = self._get_task_fetch(action_result_task_id, api_key)
                        tpre = _unwrap_task_payload(raw_pre)
                        logger.info(
                            "mj modal inpaint: pre-POST /mj/submit/modal subtask fetch status=%s action=%s desc=%s",
                            tpre.get("status"),
                            tpre.get("action"),
                            (str(tpre.get("description") or ""))[:160],
                        )
                    except Exception as ex:
                        tpre = None
                        logger.warning("mj modal inpaint: pre-modal subtask fetch failed: %s", ex)

                data: dict[str, Any] | None = None
                skip_omit = bool(getattr(s, "mj_zoom_skip_modal_omit_user_mask", True))
                allow_speed_skip_despite_prompt = bool(
                    getattr(s, "mj_zoom_early_fetch_ignore_side_prompt", False)
                )
                if (
                    is_zoom
                    and bool(getattr(s, "mj_zoom_skip_modal_when_subtask_running", True))
                    and tpre is not None
                    and (nkeys == 0 or skip_omit)
                    and _mj_zoom_subtask_allows_skip_modal(tpre, str(modal_body_task_id or ""))
                    and (allow_speed_skip_despite_prompt or not _mj_zoom_user_side_prompt_nonempty(job))
                ):
                    st0 = (tpre.get("status") or "").strip().upper()
                    rmid0 = str(modal_body_task_id or "").strip()
                    ridv: int | str = int(rmid0) if rmid0.isdigit() else rmid0
                    data = {
                        "code": 22,
                        "description": "扩图子任务已随 Outpaint/Zoom action 开始，已跳过 /mj/submit/modal 以减少延迟与无效 400",
                        "result": ridv,
                    }
                    if nkeys > 0 and skip_omit:
                        logger.warning(
                            "mj zoom: 侧栏有蒙版但子任务已 ZOOM/Outpaint 在跑，已按配置跳过 /mj/submit/modal；蒙版不经过 modal（Lcon 常 400 code=4）"
                        )
                    if st0 in (
                        "SUCCESS",
                        "SUCCEEDED",
                        "COMPLETE",
                        "COMPLETED",
                        "FINISHED",
                        "DONE",
                    ):
                        logger.info(
                            "mj zoom: subtask %s 已是终态 %s（action=%s），跳过后续 modal/二轮/ salvage，直接取图/轮询",
                            rmid0,
                            st0,
                            tpre.get("action"),
                        )
                    else:
                        logger.info(
                            "mj zoom: subtask %s 已 running（status=%s action=%s），跳过 modal 二轮/ salvage，直接按 code=22 轮询",
                            rmid0,
                            st0,
                            tpre.get("action"),
                        )

                got_modal_http_200: bool = False
                e_last: RuntimeError | None = None
                if data is None:
                    treat_h400 = bool(getattr(s, "mj_modal_inpaint_try_all_bodies_on_http_400", True))
                    sec2 = max(0.0, float(getattr(s, "mj_modal_inpaint_second_round_sleep_sec", 0) or 0.0))
                    rounds: list[tuple[str, float]] = [("1st", 0.0)]
                    if sec2 > 0:
                        rounds.append(("2nd", sec2))
                    for rname, sleep_b in rounds:
                        if sleep_b > 0:
                            logger.warning(
                                "mj modal inpaint: %s batch of bodies after sleep=%.1fs (last_error=%s)",
                                rname,
                                sleep_b,
                                str(e_last)[:200] if e_last else "-",
                            )
                            time.sleep(sleep_b)
                        try:
                            data = self._post_modal_try_bodies(
                                bodies,
                                api_key,
                                sleep_between=fb_sleep,
                                treat_http_400_as_retryable=treat_h400,
                                lcon_mj_modal_request_ids=lcon_mj_modal_request_ids,
                            )
                            got_modal_http_200 = True
                            mj_inpaint_modal_http_200 = True
                            if rname == "2nd":
                                logger.info("mj modal inpaint: second batch of bodies got HTTP 200 on /mj/submit/modal")
                            e_last = None
                            break
                        except RuntimeError as e:
                            e_last = e
                if (
                    data is None
                    and not got_modal_http_200
                    and defer_zoom_probe
                    and target_wh is None
                    and strict_modal
                    and is_zoom
                    and nkeys > 0
                    and e_last is not None
                ):
                    try:
                        target_wh = _mj_result_image_size_from_task(parent_task)
                        if target_wh:
                            logger.info(
                                "mj zoom: deferred probe — align mask to upstream image size=%sx%s then retry modal",
                                target_wh[0],
                                target_wh[1],
                            )
                        mask_raw_r = get_bytes(keys[0]) if is_zoom and nkeys == 1 else get_bytes(keys[1])
                        mask_plain, mask_uri = _mj_modal_mask_b64_pair(mask_raw_r, target_wh)
                        if max(len(mask_plain), len(mask_uri)) > _MAX_REF_BYTES * 2:
                            raise RuntimeError("inpaint mask base64 payload unexpectedly large")
                        mask_primary = mask_uri if use_uri else mask_plain
                        mask_other = mask_plain if use_uri else mask_uri
                        bodies = _build_strict_modal_bodies(mask_plain)
                        data = self._post_modal_try_bodies(
                            bodies,
                            api_key,
                            sleep_between=fb_sleep,
                            treat_http_400_as_retryable=treat_h400,
                            lcon_mj_modal_request_ids=lcon_mj_modal_request_ids,
                        )
                        got_modal_http_200 = True
                        mj_inpaint_modal_http_200 = True
                        e_last = None
                        logger.info("mj zoom: modal HTTP 200 after deferred parent-image probe + mask rebuild")
                    except RuntimeError as e3:
                        e_last = e3
                if data is None and not got_modal_http_200:
                    salv: dict[str, Any] | None = None
                    if bool(getattr(s, "mj_modal_inpaint_salvage_retry_enabled", True)) and bodies and e_last is not None:
                        se = float(getattr(s, "mj_modal_inpaint_salvage_extra_sleep_sec", 2.5) or 0.0)
                        max_salv = max(1, int(getattr(s, "mj_modal_inpaint_salvage_max_bodies", 4) or 4))
                        gap = float(getattr(s, "mj_modal_inpaint_salvage_between_sec", 0.75) or 0.0)
                        bt = bodies[: min(max_salv, len(bodies))]
                        logger.info(
                            "mj modal inpaint: all variant POSTs failed; salvage initial sleep=%.2fs then try up to %s /mj/submit/modal (of %s bodies)",
                            se,
                            len(bt),
                            len(bodies),
                        )
                        if se > 0:
                            time.sleep(se)
                        for i, b in enumerate(bt):
                            if i and gap > 0:
                                time.sleep(gap)
                            try:
                                salv = self._post_modal(
                                    b, api_key, lcon_mj_modal_request_ids=lcon_mj_modal_request_ids
                                )
                                ts = str(b.get("taskId") or "")
                                logger.info("mj modal inpaint: salvage HTTP 200 on body index %s taskId=…%s", i, ts[-8:] if len(ts) > 8 else ts)
                                got_modal_http_200 = True
                                mj_inpaint_modal_http_200 = True
                                break
                            except RuntimeError as e2:
                                e_last = e2
                    if salv is not None:
                        data = salv
                        logger.info("mj modal inpaint: salvage POST returned HTTP 200; mask+prompt 应已提交上游")
                    else:
                        if lcon_mj_modal_request_ids:
                            logger.error(
                                "mj modal inpaint: for Lcon support — all POST /mj/submit/modal failed; "
                                "X-Api-Request-Id(s): %s",
                                ", ".join(lcon_mj_modal_request_ids),
                            )
                        recovered, recover_note = self._mj_inpaint_recover_after_modal_http_errors(
                            api_key=api_key,
                            action_rid=action_result_task_id,
                            parent_tid=tid,
                            log_err=str(e_last),
                        )
                        if recovered is not None:
                            rec_c = int(recovered.get("code") or 0)
                            # Lcon 常见：/mj/submit/modal 全 400，但子任务 fetch 已为 SUCCESS+成图 或 22 排队，仍应继续，勿仅因无 modal HTTP 200 而失败
                            recovery_allows_job = rec_c in (1, 22)
                            if bool(getattr(s, "mj_modal_inpaint_fail_if_no_modal_http_200", True)) and not got_modal_http_200 and not recovery_allows_job:
                                e_src = e_last or RuntimeError("unknown")
                                raise RuntimeError(_mj_inpaint_no_modal_200_error_message(e_src)) from e_src
                            data = recovered
                            if not got_modal_http_200 and rec_c == 1:
                                logger.warning(
                                    "mj modal inpaint: 未收到 /mj/submit/modal 的 HTTP 200，但轮询子任务 taskId=%s 已是 SUCCESS+成图（Lcon/HTTP 不一致）。"
                                    "任务按成功继续；若画面未体现蒙版/侧栏（如仍像原图），即 modal 面体未进 Discord，可试 user_only 提示词、MAX_MASK_EDGE 或联系 Lcon。",
                                    recovered.get("result"),
                                )
                            elif not got_modal_http_200 and rec_c == 22:
                                logger.info(
                                    "mj modal inpaint: 无 modal HTTP 200，轮询以 code=22 继续子任务 taskId=%s",
                                    recovered.get("result"),
                                )
                            else:
                                logger.warning(
                                    "mj modal inpaint: 未收到 /mj/submit/modal 的 HTTP 200（含本次 salvage），"
                                    "仅靠轮询 taskId=%s 继续。若出图与蒙版/侧栏词几乎无变化，通常表示蒙版+prompt 未进 Discord；"
                                    "请调大 MJ_MODAL_INPAINT_SALVAGE_*、MJ_MODAL_AFTER_ACTION_SLEEP_SEC、"
                                    "MJ_MODAL_USE_ACTION_RESULT_TASK_ID=true，"
                                    "或设 MJ_MODAL_INPAINT_PROMPT_MODE=user_only 仅发侧栏词做对比。",
                                    recovered.get("result"),
                                )
                        elif recover_note == "action_failure":
                            raise RuntimeError(
                                "局部重绘失败：在打开区域重绘（code=21）后，所有 POST /mj/submit/modal 均为 HTTP 400，"
                                "且轮询 code=21 返回的任务已处于 FAILURE（上游已拒绝本次请求）。"
                                "若 Lcon 说明里含 ``--stylize`` / ``strconv.ParseUint`` 与数字后逗号，多为父提示词末尾参数后拼接了逗号导致，"
                                "本仓库已改为空格拼接并清理 ``--stylize 100,`` 类写法；请更新 Worker 后重试。"
                                "另请确认：蒙版为灰度 PNG、白=重绘区且与底图同尺寸；可尝试缩短提示词、调大 MJ_MODAL_AFTER_ACTION_SLEEP_SEC；"
                                "或 MJ_MODAL_USE_ACTION_RESULT_TASK_ID=true；并在 Lcon 控制台核对渠道。"
                            ) from e_last
                        elif recover_note == "timeout":
                            raise RuntimeError(
                                "局部重绘：modal 全为 HTTP 400 后，在轮询时限内上游任务未进入可继续状态。"
                                "可调大 MJ_MODAL_INPAINT_RECOVER_POLL_DEADLINE_SEC 后重试。"
                            ) from e_last
                        else:
                            raise e_last
        elif job.job_type == JobType.blend:
            if len(base64_array) < 2 or len(base64_array) > 5:
                raise RuntimeError("Midjourney 混图（blend）需要 2～5 张图片")
            dim = _mj_blend_dimensions(job.aspect_ratio)
            body = {
                "botType": bot_type,
                "base64Array": base64_array,
                "dimensions": dim,
                "accountFilter": _default_account_filter(),
                "notifyHook": "",
                "state": "",
            }
            b64_chars = sum(len(x) for x in base64_array)
            logger.info(
                "mj blend submit job_id=%s upload_keys=%s base64Array_items=%s base64_total_chars=%s dimensions=%s botType=%s",
                job.id,
                len(keys),
                len(base64_array),
                b64_chars,
                dim,
                bot_type,
            )
            data = self._post_blend(body, api_key)
        else:
            prompt = _prompt_with_aspect(
                (job.prompt_submitted or job.prompt_original or "").strip(),
                job.aspect_ratio,
            )
            if job.job_type == JobType.image_to_image and len(base64_array) != 1:
                raise RuntimeError("Midjourney 垫图（image_to_image）需要恰好 1 张垫图")
            if job.job_type == JobType.multi_image and len(base64_array) < 2:
                raise RuntimeError("Midjourney 多垫图（multi_image）至少需要 2 张垫图")

            body = {
                "botType": bot_type,
                "prompt": prompt,
                "base64Array": base64_array,
                "accountFilter": _default_account_filter(),
                "notifyHook": "",
                "state": "",
            }

            b64_chars = sum(len(x) for x in base64_array) if base64_array else 0
            logger.info(
                "mj imagine submit job_id=%s upload_keys=%s base64Array_items=%s base64_total_chars=%s prompt_chars=%s botType=%s",
                job.id,
                len(keys),
                len(base64_array),
                b64_chars,
                len(prompt),
                bot_type,
            )

            data = self._post_imagine(body, api_key)
        # 文档：code 1 提交成功，22 排队中；result 为任务 ID（整型）（Imagine / blend / modal 通用）
        code = data.get("code")
        if code not in (1, 22):
            cb.record_failure(_CB)
            raise RuntimeError(str(data.get("description") or data.get("msg") or data))

        rid = data.get("result")
        task_id = str(rid).strip() if rid is not None else ""
        if not task_id or task_id == "None":
            logger.warning("mj imagine unexpected response: %s", data)
            cb.record_failure(_CB)
            raise RuntimeError("MJ Imagine did not return result task id")

        cb.record_success(_CB)
        bind_mj_api_key_to_task(task_id, api_key)
        user_notice: str | None = None
        if job.job_type == JobType.inpaint:
            _mz = str((job.payload or {}).get("mj_modal_intent") or "inpaint").strip().lower() == "zoom"
            if _mz and _mj_zoom_user_side_prompt_nonempty(job) and not mj_inpaint_modal_http_200:
                user_notice = (
                    "扩图任务将继续并可能成功出图，但本次 Lcon/Discord 对 /mj/submit/modal 未返回 HTTP 200，"
                    "侧栏提示词与蒙版**可能未进入上游**，成图**未必**符合侧栏。"
                    "若前置点是固定 Outpaint/Zoom Out 而非 **Custom zoom**，Discord 常已直接 ZOOM，modal 无法带词。"
                    "请确认成图任务 fetch 上有 Custom zoom 按钮，并保持 MJ_ZOOM_PREFER_CUSTOM_ZOOM_WHEN_PROMPT_OR_MASK=true；"
                    "亦可微调 MJ_ZOOM_MODAL_AFTER_ACTION_SLEEP_SEC、MJ_ZOOM_AFTER_ACTION_EXTRA_SLEEP_IF_PROMPT_SEC；"
                    "可设 MJ_MODAL_INPAINT_MAX_MASK_EDGE 或关 MJ_MODAL_INPAINT_AUTO_TRANSLATE_CJK。仍失败时带 X-Api-Request-Id 询 Lcon。"
                )
        return SubmitResult(external_job_id=task_id, user_notice=user_notice)

    def _mj_try_poll_download_task_images(self, task: dict[str, Any], external_job_id: str) -> PollResult | None:
        """若 fetch 中已有可访问的成图 URL，下载并返回终态 ``PollResult``；无 URL 或下载暂不可用时返回 ``None``。"""
        url_list = _mj_collect_result_image_urls(task)
        if not url_list:
            return None
        try:
            s = get_settings()
            trust = getattr(s, "nano_result_fetch_trust_env", True)
            downloaded: list[tuple[bytes, str]] = []
            with httpx.Client(timeout=120.0, follow_redirects=True, trust_env=trust) as c2:
                for img_url in url_list[:8]:
                    ir = c2.get(str(img_url))
                    ir.raise_for_status()
                    raw = ir.content
                    mime = ir.headers.get("content-type", "image/png") or "image/png"
                    downloaded.append((raw, mime))
            if not downloaded:
                return None
            cb.record_success(_CB)
            if len(downloaded) == 1:
                r0, m0 = downloaded[0]
                return PollResult(True, 1.0, r0, m0, None, None, None)
            logger.info(
                "mj poll: %s image(s) for task_id=%s (urls_collected=%s)",
                len(downloaded),
                external_job_id,
                len(url_list),
            )
            return PollResult(True, 1.0, None, None, None, None, images=downloaded)
        except Exception as e:
            logger.info("mj poll download deferred task_id=%s: %s", external_job_id, e)
            return None

    def poll(self, external_job_id: str, job: Job) -> PollResult:
        api_key = mj_api_key_for_task(external_job_id)
        if not api_key:
            return PollResult(False, 0.12, None, None, None, None)

        data = self._get_task_fetch(external_job_id, api_key)
        task = _unwrap_task_payload(data)

        status = (task.get("status") or "").strip().upper()
        prog = _parse_progress_pct(task.get("progress"))
        progress = prog if prog is not None else 0.35

        fail_reason = task.get("failReason") or task.get("fail_reason") or ""
        if status == "FAILURE":
            cb.record_failure(_CB)
            return PollResult(True, 1.0, None, None, None, str(fail_reason or "MJ task FAILURE"))

        if status == "SUCCESS":
            if not _mj_collect_result_image_urls(task):
                cb.record_failure(_CB)
                return PollResult(True, 1.0, None, None, None, "SUCCESS but no image URL in task payload")
            pr = self._mj_try_poll_download_task_images(task, external_job_id)
            if pr is not None:
                return pr
            cb.record_failure(_CB)
            return PollResult(True, 1.0, None, None, None, "download MJ image(s) failed")

        if bool(getattr(get_settings(), "mj_inpaint_poll_early_when_image_urls", True)) and job.job_type == JobType.inpaint:
            if status in ("IN_PROGRESS", "SUBMITTED"):
                pr_early = self._mj_try_poll_download_task_images(task, external_job_id)
                if pr_early is not None:
                    logger.info(
                        "mj poll inpaint early-complete task_id=%s status=%s",
                        external_job_id,
                        status,
                    )
                    return pr_early

        # NOT_START / SUBMITTED / IN_PROGRESS / 空
        return PollResult(False, min(max(progress, 0.08), 0.95), None, None, None, None)

    def cancel(self, external_job_id: str) -> bool:
        _ = external_job_id
        return False
