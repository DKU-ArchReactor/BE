from functools import lru_cache
from urllib.parse import quote

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from fastapi import HTTPException

from app.core.config import settings
from app.core.redis_client import get_redis

ARTIFACT_TTL_SECONDS = 3600


@lru_cache(maxsize=1)
def _client() -> BaseClient:
    kwargs: dict = {
        "region_name": settings.AWS_REGION,
        "config": Config(
            signature_version="s3v4",
            s3={"addressing_style": "virtual"},
        ),
    }
    if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
        kwargs["aws_access_key_id"] = settings.AWS_ACCESS_KEY_ID
        kwargs["aws_secret_access_key"] = settings.AWS_SECRET_ACCESS_KEY
    return boto3.client("s3", **kwargs)


def upload_bytes(key: str, data: bytes, content_type: str) -> None:
    if not settings.AWS_S3_BUCKET:
        client = get_redis()
        if client is None:
            raise HTTPException(503, "Artifact storage is not configured")
        client.set(f"artifact:{key}", data, ex=ARTIFACT_TTL_SECONDS)
        return
    _client().put_object(
        Bucket=settings.AWS_S3_BUCKET,
        Key=key,
        Body=data,
        ContentType=content_type,
    )


def presigned_get_url(key: str, expires: int | None = None) -> str:
    if not settings.AWS_S3_BUCKET:
        return f"/api/v1/build/artifact?key={quote(key, safe='')}"
    return _client().generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": settings.AWS_S3_BUCKET, "Key": key},
        ExpiresIn=expires or settings.S3_PRESIGN_EXPIRES_SECONDS,
    )


def download_bytes(key: str, max_bytes: int) -> bytes:
    if not settings.AWS_S3_BUCKET:
        client = get_redis()
        if client is None:
            raise HTTPException(503, "Artifact storage is not configured")
        data = client.get(f"artifact:{key}")
        if data is None:
            raise HTTPException(404, "Artifact not found or expired")
        if len(data) > max_bytes:
            raise ValueError("Artifact exceeds input limit")
        return data
    response = _client().get_object(Bucket=settings.AWS_S3_BUCKET, Key=key)
    with response['Body'] as body:
        if response['ContentLength'] > max_bytes:
            raise ValueError('Artifact exceeds input limit')
        data = body.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError('Artifact exceeds input limit')
        return data
