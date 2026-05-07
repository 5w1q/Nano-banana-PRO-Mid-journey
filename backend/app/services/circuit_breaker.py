"""Redis-backed circuit breaker for upstream APIs (MidAPI / Grsai / Bailian)."""

from __future__ import annotations

import redis

from app.config import get_settings


class CircuitOpenError(RuntimeError):
    pass


def _r() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url, decode_responses=True)


def is_open(name: str) -> bool:
    s = get_settings()
    if not s.circuit_breaker_enabled:
        return False
    try:
        return bool(_r().exists(f"cb:{name}"))
    except Exception:
        return False


def assert_closed(name: str) -> None:
    if is_open(name):
        raise CircuitOpenError(f"upstream {name} is temporarily unavailable (circuit open)")


def record_success(name: str) -> None:
    s = get_settings()
    if not s.circuit_breaker_enabled:
        return
    try:
        r = _r()
        r.delete(f"cb:{name}:streak")
    except Exception:
        pass


def record_failure(name: str) -> None:
    s = get_settings()
    if not s.circuit_breaker_enabled:
        return
    try:
        r = _r()
        streak = int(r.incr(f"cb:{name}:streak"))
        r.expire(f"cb:{name}:streak", max(s.circuit_open_seconds * 4, 120))
        if streak >= max(1, s.circuit_failure_threshold):
            r.setex(f"cb:{name}", int(s.circuit_open_seconds), "1")
            r.delete(f"cb:{name}:streak")
    except Exception:
        pass


def should_trip_http_status(status_code: int) -> bool:
    return status_code >= 500
