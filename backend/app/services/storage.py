import uuid
from typing import BinaryIO

import boto3
from botocore.config import Config

from app.config import get_settings


def _s3_io_base_url() -> str:
    s = get_settings()
    internal = (s.genimg_s3_io_endpoint or "").strip()
    return internal or (s.s3_endpoint_url or "").strip()


def _boto_client_config(endpoint_url: str = "") -> Config:
    # 2K/4K 图 + 慢盘/跨机 MinIO 时默认 60s 读超时易触发 “The read operation timed out”
    # 阿里云 OSS：须 virtual-hosted（bucket 在域名中），否则 PutObject 报 SecondLevelDomainForbidden
    ep = (endpoint_url or "").lower()
    if "aliyuncs.com" in ep:
        return Config(
            signature_version="s3v4",
            connect_timeout=60,
            read_timeout=600,
            retries={"max_attempts": 8, "mode": "adaptive"},
            s3={"addressing_style": "virtual"},
        )
    return Config(
        signature_version="s3v4",
        connect_timeout=60,
        read_timeout=600,
        retries={"max_attempts": 8, "mode": "adaptive"},
    )


def _s3_region() -> str:
    r = (get_settings().s3_region or "").strip()
    return r or "us-east-1"


def _s3():
    s = get_settings()
    ep = _s3_io_base_url()
    return boto3.client(
        "s3",
        endpoint_url=ep,
        aws_access_key_id=s.s3_access_key,
        aws_secret_access_key=s.s3_secret_key,
        config=_boto_client_config(ep),
        region_name=_s3_region(),
    )


def _s3_for_presigned_reads():
    """Presigned URL 签名用 endpoint（可与内网读写 endpoint 不同）。"""
    s = get_settings()
    io_ep = _s3_io_base_url()
    ep = (s.s3_presign_endpoint_url or "").strip() or io_ep
    if ep.rstrip("/") == io_ep.rstrip("/"):
        return _s3()
    return boto3.client(
        "s3",
        endpoint_url=ep,
        aws_access_key_id=s.s3_access_key,
        aws_secret_access_key=s.s3_secret_key,
        config=_boto_client_config(ep),
        region_name=_s3_region(),
    )


def put_bytes(key: str, body: bytes, content_type: str) -> None:
    s = get_settings()
    _s3().put_object(Bucket=s.s3_bucket, Key=key, Body=body, ContentType=content_type)


def put_stream(key: str, body: BinaryIO, content_type: str, length: int | None = None) -> None:
    _ = length
    s = get_settings()
    _s3().upload_fileobj(body, s.s3_bucket, key, ExtraArgs={"ContentType": content_type})


def get_bytes(key: str) -> bytes:
    s = get_settings()
    obj = _s3().get_object(Bucket=s.s3_bucket, Key=key)
    return obj["Body"].read()


def delete_key(key: str) -> None:
    s = get_settings()
    _s3().delete_object(Bucket=s.s3_bucket, Key=key)


def presign_get(key: str, expires_in: int = 3600) -> str:
    s = get_settings()
    return _s3_for_presigned_reads().generate_presigned_url(
        "get_object",
        Params={"Bucket": s.s3_bucket, "Key": key},
        ExpiresIn=expires_in,
    )


def presign_get_public(key: str, expires_in: int = 7200) -> str:
    """Presigned URL using public endpoint (Grsai/MidAPI must fetch from internet)."""
    s = get_settings()
    return _s3_for_presigned_reads().generate_presigned_url(
        "get_object",
        Params={"Bucket": s.s3_bucket, "Key": key},
        ExpiresIn=expires_in,
    )


def presign_upload_keys(keys: list[str], expires_in: int = 7200) -> list[str]:
    return [presign_get_public(k, expires_in=expires_in) for k in keys]


def new_upload_key(user_id: int, filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "bin"
    if ext not in {"png", "jpg", "jpeg", "webp", "gif", "bin"}:
        ext = "bin"
    return f"uploads/{user_id}/{uuid.uuid4().hex}.{ext}"


def new_result_key(user_id: int, ext: str = "png") -> str:
    e = ext.lower().lstrip(".")
    if e not in {"png", "jpg", "jpeg", "webp", "gif"}:
        e = "png"
    return f"results/{user_id}/{uuid.uuid4().hex}.{e}"
