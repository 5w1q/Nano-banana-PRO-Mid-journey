import logging
import sys

from celery import Celery

from app.config import get_settings

# 避免每条 httpx 请求都打 INFO（局部重绘会连续 POST /mj/submit/modal 多路回退，刷屏且易误判为故障）
for _log_name in ("httpx", "httpcore"):
    logging.getLogger(_log_name).setLevel(logging.WARNING)

settings = get_settings()
celery_app = Celery(
    "genimg",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
)
celery_app.conf.task_default_queue = "genimg"
celery_app.conf.imports = ("app.workers.tasks",)
# Celery 6 起启动阶段重试行为变更，显式保留「启动时连不上 broker 则重试」
celery_app.conf.broker_connection_retry_on_startup = True

# Windows 下默认 prefork（billiard 多进程）常触发 semlock PermissionError(WinError 5)；线程池对本项目 I/O 型任务更合适
if sys.platform == "win32":
    celery_app.conf.worker_pool = "threads"

import importlib

importlib.import_module("app.workers.tasks")
