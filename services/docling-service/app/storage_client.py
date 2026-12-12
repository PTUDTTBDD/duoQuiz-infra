"""Boto3 client wrapper for Cloudflare R2 / MinIO / S3-compatible object storage."""

from __future__ import annotations

import inspect
from pathlib import Path

import boto3
from botocore.client import Config


def _build_s3_config(force_path_style: bool) -> Config:
    kwargs: dict[str, object] = {
        "signature_version": "s3v4",
        "s3": {"addressing_style": "path" if force_path_style else "auto"},
    }
    # Boto3/Botocore >= 1.36 tự chèn CRC32 checksum khi upload khiến Cloudflare R2 từ chối
    # nếu không đặt request_checksum_calculation="when_required".
    sig = inspect.signature(Config.__init__)
    if "request_checksum_calculation" in sig.parameters:
        kwargs["request_checksum_calculation"] = "when_required"
    if "response_checksum_validation" in sig.parameters:
        kwargs["response_checksum_validation"] = "when_required"
    return Config(**kwargs)


class S3StorageClient:
    def __init__(
        self,
        endpoint_url: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        region_name: str = "auto",
        force_path_style: bool = True,
    ) -> None:
        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=_build_s3_config(force_path_style),
            region_name=region_name or "auto",
        )

    def download_file(self, key: str, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        self.client.download_file(self.bucket, key, str(destination))

    def upload_file(self, source: Path, key: str, content_type: str) -> None:
        self.client.upload_file(
            str(source),
            self.bucket,
            key,
            ExtraArgs={"ContentType": content_type},
        )

