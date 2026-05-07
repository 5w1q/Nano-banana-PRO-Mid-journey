import json
import logging
import time

import redis
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.config import get_settings
from app.db import SessionLocal
from app.models.user import User
from app.security import decode_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/events", tags=["events"])


@router.get("/stream")
def stream_events(token: str = Query(..., description="JWT access_token")) -> StreamingResponse:
    sub = decode_token(token)
    if sub is None:
        raise HTTPException(401, "invalid token")

    def gen():
        r: redis.Redis | None = None
        pubsub = None
        ldb = SessionLocal()
        try:
            user = ldb.query(User).filter(User.email == sub).first()
            if user is None:
                yield "event: error\ndata: {\"detail\":\"user not found\"}\n\n"
                return
            try:
                r = redis.Redis.from_url(
                    get_settings().redis_url,
                    decode_responses=True,
                    socket_connect_timeout=5,
                    socket_keepalive=True,
                    health_check_interval=30,
                )
                pubsub = r.pubsub()
                pubsub.subscribe(f"user:{user.id}")
            except Exception as e:
                logger.exception("sse redis subscribe failed")
                yield f"event: error\ndata: {json.dumps({'detail': f'redis: {e!s}'})}\n\n"
                return
            yield "event: hello\ndata: {}\n\n"
            last_ping = time.monotonic()
            while True:
                try:
                    msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if msg and msg.get("type") == "message":
                        yield f"data: {msg['data']}\n\n"
                    if time.monotonic() - last_ping > 15:
                        yield "event: ping\ndata: {}\n\n"
                        # 注释行：部分代理只认字节流，避免长时间无数据被掐断
                        yield ": hb\n\n"
                        last_ping = time.monotonic()
                except Exception as e:
                    logger.warning("sse loop error: %s", e)
                    yield f"event: error\ndata: {json.dumps({'detail': str(e)[:240]})}\n\n"
                    time.sleep(1.0)
        finally:
            if pubsub is not None:
                try:
                    pubsub.close()
                except Exception:
                    pass
            if r is not None:
                try:
                    r.close()
                except Exception:
                    pass
            ldb.close()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
