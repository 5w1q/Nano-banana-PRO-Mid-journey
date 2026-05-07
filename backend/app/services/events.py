import json
import logging

import redis

from app.config import get_settings

logger = logging.getLogger(__name__)


def _client() -> redis.Redis:
    return redis.Redis.from_url(get_settings().redis_url, decode_responses=True)


def publish_user_event(user_id: int, payload: dict) -> None:
    try:
        _client().publish(f"user:{user_id}", json.dumps(payload, default=str))
    except Exception as e:
        logger.warning("redis publish failed user=%s channel=user:%s: %s", user_id, user_id, e)
