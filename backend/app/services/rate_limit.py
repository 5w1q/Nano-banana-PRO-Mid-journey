"""Per-user and global rate limits (Redis) for ~100 concurrent users."""

from __future__ import annotations

import time

import redis
from fastapi import HTTPException

from app.config import get_settings


def _r() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url, decode_responses=True)


def check_user_minute(scope: str, user_id: int, limit: int) -> None:
    if limit <= 0:
        return
    bucket = int(time.time() // 60)
    key = f"rl:{scope}:u:{user_id}:{bucket}"
    try:
        r = _r()
        n = int(r.incr(key))
        if n == 1:
            r.expire(key, 90)
        if n > limit:
            raise HTTPException(status_code=429, detail=f"rate limit: max {limit} {scope} per minute")
    except HTTPException:
        raise
    except Exception:
        pass


def check_global_per_second(scope: str, limit: int) -> None:
    if limit <= 0:
        return
    bucket = int(time.time())
    key = f"rl:{scope}:g:{bucket}"
    try:
        r = _r()
        n = int(r.incr(key))
        if n == 1:
            r.expire(key, 3)
        if n > limit:
            raise HTTPException(status_code=429, detail="server busy, try again shortly")
    except HTTPException:
        raise
    except Exception:
        pass
