import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.api import auth, health, jobs, storage, stream, uploads, users
from app.config import get_settings, resolved_env_file
from app.db import Base, engine


def _redis_safe_display(url: str) -> str:
    try:
        p = urlparse(url)
        host = p.hostname or "?"
        port = f":{p.port}" if p.port else ""
        db = (p.path or "/").rstrip("/") or "/"
        return f"{p.scheme}://{host}{port}{db}"
    except Exception:
        return "?"


@asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    log = logging.getLogger("uvicorn.error")
    log.warning(
        "GenImg startup: resolved_env=%s CELERY_BROKER_URL=%s%s",
        resolved_env_file(),
        _redis_safe_display(s.celery_broker_url),
        " [CELERY_BROKER_URL 来自操作系统环境变量，会覆盖 .env 同名字段]"
        if os.environ.get("CELERY_BROKER_URL")
        else "",
    )
    Base.metadata.create_all(bind=engine)
    yield


class _GenimgJobsPostLogMiddleware(BaseHTTPMiddleware):
    """新建/入队等 POST /jobs* 打 WARNING，便于区分「未连到本 uvicorn」与 Celery 侧问题。"""

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.method == "POST" and request.url.path.startswith("/jobs"):
            hint = " | 新建任务若始终无此行：浏览器未请求到此进程（检查 Network 里 POST 的完整 URL）"
            if request.url.path != "/jobs":
                hint = ""
            logging.getLogger("uvicorn.error").warning(
                "GenImg HTTP POST %s -> %s%s",
                request.url.path,
                response.status_code,
                hint,
            )
        return response


app = FastAPI(title="GenImg API", lifespan=lifespan)
_genimg_celery_headers = [
    "X-Genimg-Celery-Enqueued",
    "X-Genimg-Celery-Task-Id",
    "X-Genimg-Celery-Skip",
]
app.add_middleware(_GenimgJobsPostLogMiddleware)
app.add_middleware(
    CORSMiddleware,
    expose_headers=_genimg_celery_headers,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
        "http://localhost:5175",
        "http://127.0.0.1:5175",
        "http://localhost:5176",
        "http://127.0.0.1:5176",
        "http://localhost",
        "http://127.0.0.1",
    ],
    # 局域网用 IP 打开前端（如 http://192.168.3.64:5175）时允许调 API
    allow_origin_regex=r"^http://(localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3})(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(jobs.router)
app.include_router(storage.router)
app.include_router(uploads.router)
app.include_router(stream.router)
