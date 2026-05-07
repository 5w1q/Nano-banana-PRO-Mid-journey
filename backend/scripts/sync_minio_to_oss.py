"""
将旧 MinIO（或任意 S3 兼容源）桶内对象按相同 Key 复制到阿里云 OSS（或任意 S3 兼容目标）。

应用 DB 只存 storage_key（如 uploads/、results/），不存桶名；迁完后把 backend/.env 的 S3_* 指到新桶并重启 API + Celery 即可。

用法（PowerShell 示例，源=旧 MinIO，目标=OSS）：

  cd backend
  .\\.venv\\Scripts\\activate
  $env:MIGRATE_SRC_ENDPOINT="http://192.168.3.64:19000"
  $env:MIGRATE_SRC_ACCESS_KEY="minio"
  $env:MIGRATE_SRC_SECRET_KEY="minio123456"
  $env:MIGRATE_SRC_BUCKET="genimg"
  $env:MIGRATE_SRC_REGION="us-east-1"

  $env:MIGRATE_DST_ENDPOINT="https://oss-cn-shanghai.aliyuncs.com"
  $env:MIGRATE_DST_ACCESS_KEY="<RAM_AK>"
  $env:MIGRATE_DST_SECRET_KEY="<RAM_SK>"
  $env:MIGRATE_DST_BUCKET="gpt-image-2-nanobanana-pro"
  $env:MIGRATE_DST_REGION="cn-shanghai"

  python scripts/sync_minio_to_oss.py

可选：MIGRATE_WORKERS=8  MIGRATE_DRY_RUN=1  MIGRATE_PREFIX=uploads/

阿里云 OSS 对 PutObject 等要求 virtual-hosted 访问；脚本对 *.aliyuncs.com 目标端会自动开启（避免 SecondLevelDomainForbidden）。

注意：本仓库 docker-compose 里 MinIO「S3 API」映射为宿主机 19000，「控制台 Web」为 19001。
若源端写成 19001，会报 InvalidArgument: S3 API Requests must be made to API port。
若源端写成 127.0.0.1:9000，在宿主机上通常不是 MinIO（compose 未映射 9000），ListBuckets 会 404；请用 19000。
"""

from __future__ import annotations

import io
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlparse

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def _cfg(*, virtual_hosted: bool = False) -> Config:
    """OSS 等要求 bucket 在 Host 上（virtual style）；MinIO 等用默认 path style 即可。"""
    base = dict(
        signature_version="s3v4",
        connect_timeout=60,
        read_timeout=600,
        retries={"max_attempts": 8, "mode": "adaptive"},
    )
    if virtual_hosted:
        base["s3"] = {"addressing_style": "virtual"}
    return Config(**base)


def _dst_wants_virtual_hosted(endpoint: str) -> bool:
    return "aliyuncs.com" in endpoint.lower()


def _client(endpoint: str, ak: str, sk: str, region: str, *, virtual_hosted: bool = False) -> Any:
    return boto3.client(
        "s3",
        endpoint_url=endpoint.rstrip("/"),
        aws_access_key_id=ak,
        aws_secret_access_key=sk,
        config=_cfg(virtual_hosted=virtual_hosted),
        region_name=region,
    )


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _minio_wrong_port_hint(endpoint: str) -> str | None:
    """docker-compose 将控制台暴露为 19001、API 为 19000；误用 19001 会触发 MinIO 的 API port 报错。"""
    try:
        port = urlparse(endpoint).port
    except Exception:  # noqa: BLE001
        return None
    if port == 19001:
        return (
            "MIGRATE_SRC_ENDPOINT 使用了端口 19001：这是 MinIO 控制台（Web UI），不是 S3 API。\n"
            "请改为 API 端口，例如：http://127.0.0.1:19000（本仓库 compose 映射）。"
        )
    return None


def _compose_minio_api_port_hint(endpoint: str) -> str:
    """本仓库 compose：容器内 API=9000，映射到宿主机 19000。连 127.0.0.1:9000 常得到 ListBuckets 404。"""
    try:
        p = urlparse(endpoint.rstrip("/"))
        host = (p.hostname or "").lower()
        if host in ("127.0.0.1", "localhost") and p.port == 9000:
            return (
                "\n若 MinIO 来自本仓库 docker-compose：宿主机 S3 API 是 19000，不是 9000（9000 仅在容器内）。\n"
                '请改为: $env:MIGRATE_SRC_ENDPOINT="http://127.0.0.1:19000"\n'
                "能打开控制台（常见 19001）只说明 Web 可达；boto3 迁移脚本必须连 API 端口。"
            )
    except Exception:  # noqa: BLE001
        pass
    return ""


def _copy_one(
    src: Any,
    dst: Any,
    src_bucket: str,
    dst_bucket: str,
    key: str,
    dry_run: bool,
) -> tuple[str, bool, str]:
    try:
        if dry_run:
            return key, True, "dry-run"
        head = src.head_object(Bucket=src_bucket, Key=key)
        ct = head.get("ContentType") or "application/octet-stream"
        meta = head.get("Metadata") or {}
        buf = io.BytesIO()
        src.download_fileobj(src_bucket, key, buf)
        buf.seek(0)
        extra: dict[str, Any] = {"ContentType": ct}
        if meta:
            extra["Metadata"] = meta
        dst.upload_fileobj(buf, dst_bucket, key, ExtraArgs=extra)
        return key, True, "ok"
    except ClientError as e:
        return key, False, str(e)
    except Exception as e:  # noqa: BLE001
        return key, False, repr(e)


def main() -> int:
    src_ep = _env("MIGRATE_SRC_ENDPOINT")
    src_ak = _env("MIGRATE_SRC_ACCESS_KEY")
    src_sk = _env("MIGRATE_SRC_SECRET_KEY")
    src_bucket = _env("MIGRATE_SRC_BUCKET")
    src_region = _env("MIGRATE_SRC_REGION", "us-east-1")

    dst_ep = _env("MIGRATE_DST_ENDPOINT")
    dst_ak = _env("MIGRATE_DST_ACCESS_KEY")
    dst_sk = _env("MIGRATE_DST_SECRET_KEY")
    dst_bucket = _env("MIGRATE_DST_BUCKET")
    dst_region = _env("MIGRATE_DST_REGION", "cn-shanghai")

    prefix = _env("MIGRATE_PREFIX")
    workers = max(1, int(_env("MIGRATE_WORKERS", "6") or "6"))
    dry = _env("MIGRATE_DRY_RUN", "").lower() in ("1", "true", "yes", "y")

    missing = [
        n
        for n, v in [
            ("MIGRATE_SRC_ENDPOINT", src_ep),
            ("MIGRATE_SRC_ACCESS_KEY", src_ak),
            ("MIGRATE_SRC_SECRET_KEY", src_sk),
            ("MIGRATE_SRC_BUCKET", src_bucket),
            ("MIGRATE_DST_ENDPOINT", dst_ep),
            ("MIGRATE_DST_ACCESS_KEY", dst_ak),
            ("MIGRATE_DST_SECRET_KEY", dst_sk),
            ("MIGRATE_DST_BUCKET", dst_bucket),
        ]
        if not v
    ]
    if missing:
        print("缺少环境变量:", ", ".join(missing), file=sys.stderr)
        return 2

    wrong_port = _minio_wrong_port_hint(src_ep)
    if wrong_port:
        print(wrong_port, file=sys.stderr)
        return 2

    src = _client(src_ep, src_ak, src_sk, src_region, virtual_hosted=False)
    dst = _client(
        dst_ep,
        dst_ak,
        dst_sk,
        dst_region,
        virtual_hosted=_dst_wants_virtual_hosted(dst_ep),
    )

    try:
        src.head_bucket(Bucket=src_bucket)
    except ClientError as e:
        err = e.response.get("Error", {}) or {}
        code = err.get("Code", "")
        print(
            f"源端无法访问桶 {src_bucket!r}（endpoint={src_ep!r}）。"
            f" ListObjects 若直接调用会得到 404 Not Found。\n"
            f"S3 错误码: {code or '(无)'} {err.get('Message', '')}",
            file=sys.stderr,
        )
        print(
            "常见原因：1) 桶尚未创建（本仓库 compose 需先跑起 minio-init 才会建 genimg）；"
            "2) MIGRATE_SRC_BUCKET 拼写与 MinIO 里不一致；"
            "3) 连到的不是有数据的那个 MinIO（换了机器/清空过 volume）。",
            file=sys.stderr,
        )
        try:
            resp = src.list_buckets()
            names = [b["Name"] for b in resp.get("Buckets", [])]
            print("源端 list_buckets 可见桶:", ", ".join(names) if names else "(空)", file=sys.stderr)
        except ClientError as e2:
            print("源端 list_buckets 失败（凭证或 endpoint 仍有问题）:", e2, file=sys.stderr)
        hint = _compose_minio_api_port_hint(src_ep)
        if hint:
            print(hint, file=sys.stderr)
        return 2

    paginator = src.get_paginator("list_objects_v2")
    keys: list[str] = []
    try:
        for page in paginator.paginate(Bucket=src_bucket, Prefix=prefix):
            for o in page.get("Contents") or []:
                k = o.get("Key") or ""
                if k and not k.endswith("/"):
                    keys.append(k)
    except ClientError as e:
        err = e.response.get("Error", {}) or {}
        print(
            f"ListObjectsV2 失败: {err.get('Code', '')} {err.get('Message', '')}\n"
            f"若仍为 404，请核对源桶名与 endpoint。",
            file=sys.stderr,
        )
        hint = _compose_minio_api_port_hint(src_ep)
        if hint:
            print(hint, file=sys.stderr)
        return 2

    print(f"源桶 {src_bucket} 共 {len(keys)} 个对象（prefix={prefix!r}）；workers={workers} dry_run={dry}")

    ok, fail = 0, 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [
            ex.submit(_copy_one, src, dst, src_bucket, dst_bucket, k, dry_run=dry) for k in keys
        ]
        for i, fut in enumerate(as_completed(futs), start=1):
            key, success, msg = fut.result()
            if success:
                ok += 1
            else:
                fail += 1
                print(f"FAIL {key}: {msg}", file=sys.stderr)
            if i % 200 == 0 or i == len(futs):
                print(f"进度 {i}/{len(futs)} ok={ok} fail={fail}")

    print(f"完成 ok={ok} fail={fail}")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
