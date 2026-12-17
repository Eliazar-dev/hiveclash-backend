"""Cloudflare R2 (S3-compatible) helpers for proctoring recordings.

Only used when settings.USE_R2 is true (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME all set). Locally, chunks go through
Django's default file storage instead and the presign endpoint returns 404.
"""
import boto3
from botocore.config import Config
from django.conf import settings

_client = None


def client():
    global _client
    if _client is None:
        _client = boto3.client(
            "s3",
            endpoint_url=f"https://{settings.R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
            aws_access_key_id=settings.R2_ACCESS_KEY_ID,
            aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4"),
        )
    return _client


def chunk_key(contest_slug, registration_uid, kind, seq, ext="webm", session=""):
    base = f"proctor/{contest_slug}/{registration_uid}/{kind}"
    return f"{base}/{session}/{seq}.{ext}" if session else f"{base}/{seq}.{ext}"


def presign_put(key, content_type, expires=300):
    return client().generate_presigned_url(
        "put_object",
        Params={"Bucket": settings.R2_BUCKET_NAME, "Key": key, "ContentType": content_type},
        ExpiresIn=expires,
    )


def head_size(key):
    """Object size in bytes, or None if the key does not exist."""
    try:
        return client().head_object(Bucket=settings.R2_BUCKET_NAME, Key=key)["ContentLength"]
    except Exception:
        return None


def presign_get(key, expires=300):
    return client().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.R2_BUCKET_NAME, "Key": key},
        ExpiresIn=expires,
    )
