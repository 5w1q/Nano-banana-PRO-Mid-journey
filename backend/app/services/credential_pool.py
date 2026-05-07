"""Round-robin API key pools (Redis) to spread load across multiple keys.

池名（各 provider 独立计数器，与 Midjourney 一致）：
``credpool:nano``（Lite Lcon）、``credpool:nano_grsai``（Lite Grsai）、
``credpool:nano_max``（Max Lcon）、``credpool:nano_max_grsai``（Max Grsai）、
``credpool:mj``、``credpool:gpt_image_2``、``credpool:gpt_image_2_max``、``credpool:bailian``。
任务绑定：``credpool:*:task:{id}``，TTL 86400×3 秒。

- **Grsai（Lite/Max）**：``task_id`` 为上游 ``/v1/draw/nano-banana`` 返回的任务 id，submit 与 ``/v1/draw/result`` 轮询须同一 Key。
- **Lcon（Lite/Max）**：``task_id`` 为本仓库 ``job_id``（同步 generateContent）。
- **MJ**：``task_id`` 为 Imagine 返回的上游任务 id；多 Key 时子操作（U1、局部重绘）须在 ``submit`` 内用 fetch 探测可访问该任务的 Key 并绑定（见 ``midjourney._mj_followup_api_key_resolved``）。
 - **GPT-Image-2 Lite/Max**：``task_id`` 为本仓库 ``job_id``（同步 ``/v1/images/generations``）。

Max Grsai 与 Lite **密钥与 Host 隔离**：Key 仅 ``NANO_MAX_GRSAI_*`` → ``NANO_MAX_*``；Host 仅 ``NANO_MAX_GRSAI_BASE_URL``（不用 ``NANO_BASE_URL``）。轮询 ``credpool:nano_max_grsai``（与 ``credpool:nano_grsai`` 分离）。
"""

from __future__ import annotations

import zlib

import redis

from app.config import get_settings


def has_bailian_credentials() -> bool:
    s = get_settings()
    return bool(_keys_from_csv(s.bailian_api_keys, s.bailian_api_key))


def _keys_from_csv(csv: str, single: str) -> list[str]:
    raw = (csv or "").strip()
    if raw:
        return [k.strip() for k in raw.split(",") if k.strip()]
    if (single or "").strip():
        return [single.strip()]
    return []


def next_nano_api_key() -> str:
    """Lite Lcon（及非 Grsai 的 nano 路径）：``NANO_API_KEY`` / ``NANO_API_KEYS``，Redis ``credpool:nano``。"""
    keys = _keys_from_csv(get_settings().nano_api_keys, get_settings().nano_api_key)
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:nano")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def bind_nano_api_key_to_task(task_id: str, api_key: str) -> None:
    """Lite Lcon：按本仓库 job_id 绑定，submit 与 poll 使用同一 Key（多 Key 轮询时否则会鉴权失败）。"""
    keys = _keys_from_csv(get_settings().nano_api_keys, get_settings().nano_api_key)
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:nano:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def nano_api_key_for_task(task_id: str) -> str:
    """Lite Lcon：与 submit 时 bind 的 Key 一致；无绑定或单 Key 时与 next_nano_api_key 行为兼容。"""
    keys = _keys_from_csv(get_settings().nano_api_keys, get_settings().nano_api_key)
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_nano_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:nano:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    return next_nano_api_key()


def _nano_grsai_effective_keys() -> list[str]:
    """Grsai 专用池；未配置时回退 ``NANO_API_KEY`` / ``NANO_API_KEYS``（兼容旧部署）。"""
    s = get_settings()
    own = _keys_from_csv(s.nano_grsai_api_keys, s.nano_grsai_api_key)
    if own:
        return own
    return _keys_from_csv(s.nano_api_keys, s.nano_api_key)


def next_nano_grsai_api_key() -> str:
    keys = _nano_grsai_effective_keys()
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:nano_grsai")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def bind_nano_grsai_api_key_to_task(task_id: str, api_key: str) -> None:
    """Grsai：按上游任务 id 绑定，submit 与 /v1/draw/result 轮询须用同一 Key。"""
    keys = _nano_grsai_effective_keys()
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:nano_grsai:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def nano_grsai_api_key_for_task(task_id: str) -> str:
    keys = _nano_grsai_effective_keys()
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_nano_grsai_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:nano_grsai:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    return next_nano_grsai_api_key()


def _nano_max_effective_keys() -> list[str]:
    """Max 专用池；未配置时回退到 Nano 池（与单 key 时 NANO_MAX_API_KEY 空则沿用 NANO_API_KEY 一致）。"""
    s = get_settings()
    own = _keys_from_csv(s.nano_max_api_keys, s.nano_max_api_key)
    if own:
        return own
    return _keys_from_csv(s.nano_api_keys, s.nano_api_key)


def next_nano_max_api_key() -> str:
    keys = _nano_max_effective_keys()
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:nano_max")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def bind_nano_max_api_key_to_task(task_id: str, api_key: str) -> None:
    """generateContent 同步调用：同一任务多次 poll 须用 submit 时选定的 Key（与 Grsai/MJ 池一致）。"""
    keys = _nano_max_effective_keys()
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:nano_max:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def nano_max_api_key_for_task(task_id: str) -> str:
    keys = _nano_max_effective_keys()
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_nano_max_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:nano_max:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    return next_nano_max_api_key()


def _nano_max_grsai_effective_keys() -> list[str]:
    """Max Grsai：``NANO_MAX_GRSAI_*``；空则仅 ``NANO_MAX_*``（不回退 ``NANO_GRSAI_*`` / ``NANO_*``，与 Lite 独立）。"""
    s = get_settings()
    own = _keys_from_csv(s.nano_max_grsai_api_keys, s.nano_max_grsai_api_key)
    if own:
        return own
    return _keys_from_csv(s.nano_max_api_keys, s.nano_max_api_key)


def next_nano_max_grsai_api_key() -> str:
    keys = _nano_max_grsai_effective_keys()
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:nano_max_grsai")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def bind_nano_max_grsai_api_key_to_task(task_id: str, api_key: str) -> None:
    """Max Grsai：与 Lite ``bind_nano_grsai_api_key_to_task``、MJ ``bind_mj_api_key_to_task`` 相同（上游任务 id → 固定 Key）。"""
    keys = _nano_max_grsai_effective_keys()
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:nano_max_grsai:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def nano_max_grsai_api_key_for_task(task_id: str) -> str:
    keys = _nano_max_grsai_effective_keys()
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_nano_max_grsai_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:nano_max_grsai:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    return next_nano_max_grsai_api_key()


def next_mj_api_key() -> str:
    keys = _keys_from_csv(get_settings().mj_api_keys, get_settings().mj_api_key)
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:mj")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def mj_all_keys() -> list[str]:
    """当前配置的 Midjourney（Lcon）API Key 列表（``MJ_API_KEYS`` / ``MJ_API_KEY``）。"""
    return _keys_from_csv(get_settings().mj_api_keys, get_settings().mj_api_key)


def bind_mj_api_key_to_task(task_id: str, api_key: str) -> None:
    """LconAI Imagine 等：提交与轮询须用同一 Key（多 Key 轮询时否则会查不到任务）。"""
    keys = _keys_from_csv(get_settings().mj_api_keys, get_settings().mj_api_key)
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:mj:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def mj_api_key_for_task(task_id: str) -> str:
    """按上游 ``task_id`` 取应用 submit 时写入 Redis 的 Key；无绑定时**不得**用 ``next_mj_api_key``（会递增计数器，同一 task 多次调用可能落到不同 Key）。

    多 Key 且无绑定：用 ``task_id`` 的 CRC 稳定映射到池中某一 Key，便于与后续 probe 对齐；子任务（U1/局部重绘）仍应在 ``submit`` 里用 fetch 探测真正可访问该任务的 Key 并 ``bind_mj_api_key_to_task``。
    """
    keys = _keys_from_csv(get_settings().mj_api_keys, get_settings().mj_api_key)
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_mj_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:mj:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    idx = zlib.crc32(tid.encode("utf-8", errors="replace")) & 0xFFFFFFFF
    return keys[idx % len(keys)]


def _gpt_image_2_keys() -> list[str]:
    return _keys_from_csv(get_settings().gpt_image_2_api_keys, get_settings().gpt_image_2_api_key)


def next_gpt_image_2_api_key() -> str:
    keys = _gpt_image_2_keys()
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:gpt_image_2")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def bind_gpt_image_2_api_key_to_task(task_id: str, api_key: str) -> None:
    """同步 images/generations：submit 与 poll 须同一 Key（多 Key 轮询时否则会鉴权失败）。"""
    keys = _gpt_image_2_keys()
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:gpt_image_2:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def gpt_image_2_api_key_for_task(task_id: str) -> str:
    keys = _gpt_image_2_keys()
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_gpt_image_2_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:gpt_image_2:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    return next_gpt_image_2_api_key()


def _gpt_image_2_max_keys() -> list[str]:
    return _keys_from_csv(get_settings().gpt_image_2_max_api_keys, get_settings().gpt_image_2_max_api_key)


def next_gpt_image_2_max_api_key() -> str:
    keys = _gpt_image_2_max_keys()
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:gpt_image_2_max")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]


def bind_gpt_image_2_max_api_key_to_task(task_id: str, api_key: str) -> None:
    """同步 images/generations：submit 与 poll 须同一 Key（多 Key 轮询时否则会鉴权失败）。"""
    keys = _gpt_image_2_max_keys()
    if not keys or not (task_id or "").strip() or not (api_key or "").strip():
        return
    try:
        idx = keys.index(api_key.strip())
    except ValueError:
        idx = 0
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        r.setex(f"credpool:gpt_image_2_max:task:{task_id.strip()}", 86400 * 3, str(idx))
    except Exception:
        pass


def gpt_image_2_max_api_key_for_task(task_id: str) -> str:
    keys = _gpt_image_2_max_keys()
    if not keys:
        return ""
    tid = (task_id or "").strip()
    if not tid:
        return next_gpt_image_2_max_api_key()
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        raw = r.get(f"credpool:gpt_image_2_max:task:{tid}")
        if raw is not None:
            return keys[int(raw) % len(keys)]
    except Exception:
        pass
    if len(keys) == 1:
        return keys[0]
    return next_gpt_image_2_max_api_key()


def next_bailian_api_key() -> str:
    """Round-robin for DashScope / 百炼 (反推、优化等)."""
    keys = _keys_from_csv(get_settings().bailian_api_keys, get_settings().bailian_api_key)
    if not keys:
        return ""
    try:
        r = redis.Redis.from_url(get_settings().redis_url, decode_responses=True)
        idx = int(r.incr("credpool:bailian")) - 1
        return keys[idx % len(keys)]
    except Exception:
        return keys[0]
