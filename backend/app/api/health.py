"""无鉴权自检：排查「任务卡住、无图」时 Redis / DB / MinIO 是否可达。"""

import os
from pathlib import Path
from urllib.parse import urlparse

import redis
from fastapi import APIRouter
from sqlalchemy import text

from app.config import get_settings, resolved_env_file
from app.db import engine
from app.services.storage import _s3
from app.workers.celery_app import celery_app

router = APIRouter(tags=["health"])

# Compose 常见服务名：API 在容器内用这些主机名时，与宿主机 localhost 连的往往不是同一 Redis
_DOCKER_SERVICE_HOSTS = frozenset({"redis", "postgres", "minio", "rabbitmq"})


def _url_hostname(url: str) -> str | None:
    try:
        h = (urlparse(url).hostname or "").strip().lower()
        return h or None
    except Exception:
        return None


def _health_alerts(s) -> list[str]:
    out: list[str] = []
    if os.environ.get("CELERY_BROKER_URL"):
        out.append(
            "已设置操作系统环境变量 CELERY_BROKER_URL：pydantic-settings 会用它覆盖 backend/.env 里的同名项。"
            "若本机 Worker 横幅里是 redis://localhost:6379/1，而此处 redis_celery_broker.target 却是 redis 主机名，"
            "则 API 的 publish 与 Worker 不在同一 broker。请在终端执行 "
            "`set CELERY_BROKER_URL=`（PowerShell: `$env:CELERY_BROKER_URL=$null`）后重启 uvicorn。"
        )
    broker_h = _url_hostname(s.celery_broker_url)
    if broker_h == "redis" and not Path("/.dockerenv").exists():
        out.append(
            "CELERY_BROKER 解析为「redis」主机名：在 Windows 宿主机上通常无法解析（getaddrinfo failed），"
            "uvicorn 调用 Celery publish 会失败；若误用 Docker 下发的环境变量，请改为 redis://127.0.0.1:6379/1 或清除该变量。"
        )
    if broker_h in _DOCKER_SERVICE_HOSTS:
        out.append(
            "【混用 Docker API + 本机 Celery？】当前 CELERY_BROKER 主机名为 "
            f"「{broker_h}」，表示任务进 Docker 网络内的 Redis。"
            "本机 Worker 若连 redis://127.0.0.1:6379/1，通常与容器内 Redis 不是同一数据，故 Worker 无 Task received。"
            "请二选一：① docker compose up -d worker，并停掉本机 celery；"
            "② docker compose stop api worker，在 backend 使用 backend/.env（REDIS/CELERY/DB/S3 全部改为 127.0.0.1 与映射端口），本机同时跑 uvicorn + celery。"
        )
    env_msg = resolved_env_file()
    if env_msg.startswith("(") and not Path("/.dockerenv").exists():
        out.append(
            "未找到 backend/.env：请在 backend 目录执行 copy .env.example .env 并填写；"
            "CELERY_BROKER_URL 须与本机 Celery 终端里 transport 一致（常见 redis://127.0.0.1:6379/1）。"
            "也可设置环境变量 GENIMG_DOTENV 指向绝对路径的 .env 文件。"
        )
    return out


def _redis_safe_display(url: str) -> str:
    try:
        p = urlparse(url)
        host = p.hostname or "?"
        port = f":{p.port}" if p.port else ""
        db = (p.path or "/").rstrip("/") or "/"
        return f"{p.scheme}://{host}{port}{db}"
    except Exception:
        return "?"


def _celery_inspect_summary() -> dict[str, object]:
    """谁在消费当前 broker 上的队列（本机 Worker 无日志时重点看这里）。"""
    try:
        insp = celery_app.control.inspect(timeout=2.0)
        if insp is None:
            return {
                "ok": False,
                "ping": None,
                "active": None,
                "detail": "inspect 返回 None（极少见）",
            }
        ping = insp.ping()
        active = insp.active()
        return {
            "ok": bool(ping),
            "ping": ping,
            "active": active,
            "detail": ""
            if ping
            else "ping 无响应：此 broker 上当前没有可应答的 Worker，或网络阻断。若任务仍变为 running，说明曾有过 Worker 或连到了别的 Redis。",
        }
    except Exception as e:
        return {"ok": False, "ping": None, "active": None, "detail": f"{type(e).__name__}: {e}"}


def _celery_queue_depth() -> dict[str, object]:
    """Celery 使用 Redis broker 时，待处理任务大致在队列同名 list 上（Kombu）。"""
    s = get_settings()
    q = str(celery_app.conf.task_default_queue or "celery")
    try:
        r = redis.Redis.from_url(s.celery_broker_url, socket_connect_timeout=2)
        depth = int(r.llen(q))
        r.close()
        return {"queue": q, "depth": depth, "ok": True, "error": ""}
    except Exception as e:
        return {"queue": q, "depth": None, "ok": False, "error": f"{type(e).__name__}: {e}"}


def _ping_redis(url: str) -> tuple[bool, str]:
    try:
        r = redis.Redis.from_url(url, socket_connect_timeout=2)
        r.ping()
        r.close()
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


@router.get("/health")
def health() -> dict:
    s = get_settings()
    app_ok, app_err = _ping_redis(s.redis_url)
    broker_ok, broker_err = _ping_redis(s.celery_broker_url)
    backend_ok, backend_err = _ping_redis(s.celery_result_backend)

    db_ok, db_err = False, ""
    try:
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
        db_ok = True
    except Exception as e:
        db_err = f"{type(e).__name__}: {e}"

    s3_ok, s3_err = False, ""
    try:
        cl = _s3()
        cl.head_bucket(Bucket=s.s3_bucket)
        s3_ok = True
    except Exception as e:
        s3_err = f"{type(e).__name__}: {e}"

    ok = app_ok and broker_ok and backend_ok and db_ok and s3_ok
    qinfo = _celery_queue_depth()
    alerts = _health_alerts(s)
    if not s3_ok:
        alerts.append(
            "S3/MinIO 检测失败（HeadBucket）。若在 Windows 本机跑 API/Worker，且 MinIO 由 Docker 映射为 19000:9000，"
            "请把 backend/.env 的 S3_ENDPOINT_URL 改为 http://127.0.0.1:19000；localhost:9000 仅当主机 9000 端口真有 MinIO 时才用。"
            f" 当前错误：{s3_err}"
        )
    celery_insp = _celery_inspect_summary()
    if isinstance(celery_insp.get("ping"), dict) and celery_insp["ping"]:
        names = ", ".join(sorted(celery_insp["ping"].keys()))
        broker_h = _url_hostname(s.celery_broker_url)
        multi = len(celery_insp["ping"]) > 1
        docker_broker = broker_h in _DOCKER_SERVICE_HOSTS
        if multi or docker_broker:
            alerts.append(
                f"inspect.ping 见 Worker：{names}。"
                "若 broker 为 Docker 内网名或存在多个节点，而本机 celery 无 Task received，请停止其它 worker 容器并统一 broker/DATABASE_URL。"
            )
        else:
            alerts.append(f"当前在线 Celery Worker：{names}（与本机 worker 同名属正常）。")
    elif not celery_insp.get("ok"):
        alerts.append(
            "inspect.ping 无在线 Worker，但数据库里若仍有 running 任务，多半是曾连过别的 broker、或 Worker 已崩溃。"
            f"详情：{celery_insp.get('detail', '')}"
        )

    mj_mode = (s.provider_mode_mj or "").strip().lower()
    nano_mode = (s.provider_mode_nano or "").strip().lower()
    nano_max_mode = (s.provider_mode_nano_max or "").strip().lower()
    gpt_image_2_mode = (s.provider_mode_gpt_image_2 or "").strip().lower()
    gpt_image_2_max_mode = (s.provider_mode_gpt_image_2_max or "").strip().lower()
    if mj_mode == "mock":
        alerts.append(
            "PROVIDER_MODE_MJ=mock：选 Midjourney 时不会请求上游（LconAI Imagine），"
            "任务会「完成」但得到约 512×512 本地占位色块。真实生图请设 PROVIDER_MODE_MJ=midapi，并配置 MJ_API_KEY 或 MJ_API_KEYS，重启 API 与 Celery Worker。"
        )
    if nano_mode == "mock":
        alerts.append(
            "PROVIDER_MODE_NANO=mock：NanoBanana-Pro Lite 为本地占位图，不会调用上游。"
            "真实生图可设 PROVIDER_MODE_NANO=grsai（Grsai）或 PROVIDER_MODE_NANO=lcon（LconAI generateContent，见 NanoBanana-Pro Lite-文生图），并配置 NANO_API_KEY，重启 Worker。"
        )
    if nano_max_mode == "mock":
        alerts.append(
            "PROVIDER_MODE_NANO_MAX=mock：NanoBanana-Pro Max 为本地占位图，不会调用上游。"
            "真实生图可设 PROVIDER_MODE_NANO_MAX=grsai（Grsai /v1/draw/nano-banana，见 NanoBanana-Pro Max-接口文档）"
            "或 lcon（LconAI generateContent）；Grsai 须 NANO_MAX_GRSAI_BASE_URL（与 Lite 的 NANO_BASE_URL 隔离）及 Max 侧密钥（NANO_MAX_GRSAI_* / NANO_MAX_*），重启 API 与 Worker。"
        )
    if gpt_image_2_mode == "mock":
        alerts.append(
            "PROVIDER_MODE_GPT_IMAGE_2=mock：GPT-Image-2 为本地占位图（日志里 external_id 形如 mock-{job_id}-…），不会读 GPT_IMAGE_2_API_KEY。"
            "真实生图请改为 PROVIDER_MODE_GPT_IMAGE_2=http，并配置 GPT_IMAGE_2_API_KEY 或 GPT_IMAGE_2_API_KEYS（Redis credpool:gpt_image_2），"
            "图生图参考图预签名 URL 须对上游公网可达（见 S3_PRESIGN_ENDPOINT_URL）；重启 API 与 Worker。"
        )
    if gpt_image_2_max_mode == "mock":
        alerts.append(
            "PROVIDER_MODE_GPT_IMAGE_2_MAX=mock：GPT-Image-2-Max 为本地占位图，不会读 GPT_IMAGE_2_MAX_API_KEY。"
            "真实生图请改为 PROVIDER_MODE_GPT_IMAGE_2_MAX=http，并配置 GPT_IMAGE_2_MAX_API_KEY 或 GPT_IMAGE_2_MAX_API_KEYS（Redis credpool:gpt_image_2_max）；"
            "图生图参考图预签名 URL 须对上游公网可达（见 S3_PRESIGN_ENDPOINT_URL）；重启 API 与 Worker。"
        )

    return {
        "ok": ok,
        "env_file": resolved_env_file(),
        "providers": {
            "nano": nano_mode,
            "nano_max": nano_max_mode,
            "midjourney": mj_mode,
            "gpt_image_2": gpt_image_2_mode,
            "gpt_image_2_max": gpt_image_2_max_mode,
        },
        "alerts": alerts,
        "celery_inspect": celery_insp,
        "celery_effective": {
            "broker_from_os_environ": bool(os.environ.get("CELERY_BROKER_URL")),
            "result_backend_from_os_environ": bool(os.environ.get("CELERY_RESULT_BACKEND")),
            "settings_broker": _redis_safe_display(s.celery_broker_url),
            "celery_app_broker": _redis_safe_display(str(celery_app.conf.broker_url or "")),
        },
        "celery_broker_queue": qinfo,
        "redis_app": {"ok": app_ok, "target": _redis_safe_display(s.redis_url), "error": app_err},
        "redis_celery_broker": {"ok": broker_ok, "target": _redis_safe_display(s.celery_broker_url), "error": broker_err},
        "redis_celery_result": {"ok": backend_ok, "target": _redis_safe_display(s.celery_result_backend), "error": backend_err},
        "database": {"ok": db_ok, "error": db_err},
        "s3_bucket": {"ok": s3_ok, "bucket": s.s3_bucket, "endpoint": (s.genimg_s3_io_endpoint or s.s3_endpoint_url or "").strip(), "error": s3_err},
        "hints": (
            "任一项为 false 时，任务会卡住或无法出图："
            "redis_app 失败则 SSE/限流/Key 轮询异常；"
            "redis_celery_broker 失败则 Worker 收不到任务；"
            "s3_bucket 失败则生成完无法写入缩略图。"
            " 若 /health 为 404：多半是连到旧进程或 Docker 旧镜像占用的宿主机 API 端口（当前 compose 映射为 8001），请重启本机 uvicorn 或 docker compose up --build api。"
            " 若 celery_broker_queue.depth 提交任务后增加而 Worker 无 Task received：API 与 Worker 读的 CELERY_BROKER_URL 不一致（已固定优先 backend/.env）；或另有容器 Worker 在消费同一 Redis。"
        ),
    }