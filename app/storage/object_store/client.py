"""S3-compatible private object storage operations.

The API signs browser uploads against the optional public endpoint while all
server-side reads and copies use the private service endpoint. Completion pins
the uploaded object version so a later PUT cannot change an accepted document.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.config.object_storage import ObjectStorageSettings


class ObjectStoreUnavailable(RuntimeError):
    """Storage cannot safely serve the requested operation."""


@dataclass(frozen=True)
class UploadedObject:
    version_id: str
    size_bytes: int


class S3ObjectStore:
    """Bounded async wrapper around the synchronous boto3 S3 client."""

    def __init__(self, settings: ObjectStorageSettings) -> None:
        if not settings.object_storage_endpoint or not settings.object_storage_bucket:
            raise ValueError("Object storage endpoint and bucket are required")
        self._settings = settings
        self._bucket = settings.object_storage_bucket
        self._client = self._make_client(settings.object_storage_endpoint)
        self._signer = (
            self._client
            if not settings.object_storage_public_endpoint
            else self._make_client(settings.object_storage_public_endpoint)
        )
        self._semaphore = asyncio.Semaphore(16)

    def _make_client(self, endpoint: str):
        kwargs = {
            "service_name": "s3",
            "endpoint_url": endpoint,
            "region_name": self._settings.object_storage_region,
            "config": Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=self._settings.object_storage_timeout_seconds,
                read_timeout=self._settings.object_storage_timeout_seconds,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        }
        access = self._settings.object_storage_access_key
        secret = self._settings.object_storage_secret_key
        if access and secret:
            kwargs["aws_access_key_id"] = access.get_secret_value()
            kwargs["aws_secret_access_key"] = secret.get_secret_value()
        return boto3.client(**kwargs)

    async def _call(self, function, *args, **kwargs):
        try:
            async with self._semaphore:
                return await asyncio.to_thread(function, *args, **kwargs)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise ObjectStoreUnavailable("Object storage request failed") from exc

    async def presign_put(self, key: str) -> str:
        return await self._call(
            self._signer.generate_presigned_url,
            "put_object",
            Params={"Bucket": self._bucket, "Key": key, "ContentType": "application/pdf"},
            ExpiresIn=self._settings.object_storage_signed_url_ttl_seconds,
            HttpMethod="PUT",
        )

    async def presign_get(self, key: str, version_id: str) -> str:
        return await self._call(
            self._signer.generate_presigned_url,
            "get_object",
            Params={"Bucket": self._bucket, "Key": key, "VersionId": version_id},
            ExpiresIn=self._settings.object_storage_signed_url_ttl_seconds,
            HttpMethod="GET",
        )

    async def inspect_upload(self, key: str) -> UploadedObject:
        response = await self._call(self._client.head_object, Bucket=self._bucket, Key=key)
        version = response.get("VersionId")
        if not version or version == "null":
            raise ObjectStoreUnavailable("Versioned object storage is required")
        return UploadedObject(version_id=version, size_bytes=int(response["ContentLength"]))

    async def read_version(self, key: str, version_id: str, max_bytes: int) -> bytes:
        response = await self._call(
            self._client.get_object,
            Bucket=self._bucket,
            Key=key,
            VersionId=version_id,
        )
        body = response["Body"]
        try:
            data = await asyncio.to_thread(body.read, max_bytes + 1)
        finally:
            await asyncio.to_thread(body.close)
        if len(data) > max_bytes:
            raise ObjectStoreUnavailable("Uploaded object exceeds the permitted size")
        return data

    async def promote_version(self, source_key: str, version_id: str, target_key: str) -> str:
        response = await self._call(
            self._client.copy_object,
            Bucket=self._bucket,
            Key=target_key,
            CopySource={"Bucket": self._bucket, "Key": source_key, "VersionId": version_id},
            MetadataDirective="REPLACE",
            ContentType="application/pdf",
        )
        target_version = response.get("VersionId")
        if not target_version or target_version == "null":
            raise ObjectStoreUnavailable("Versioned object storage is required")
        return target_version

    async def delete_version(self, key: str, version_id: str) -> None:
        def delete_exact_version() -> None:
            try:
                self._client.delete_object(
                    Bucket=self._bucket, Key=key, VersionId=version_id
                )
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in {
                    "NoSuchVersion",
                    "NoSuchKey",
                    "404",
                }:
                    raise

        await self._call(delete_exact_version)

    async def put_private(self, key: str, contents: bytes) -> str:
        response = await self._call(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=contents,
            ContentType="application/octet-stream",
            ServerSideEncryption="AES256",
        )
        version_id = response.get("VersionId")
        if not version_id or version_id == "null":
            raise ObjectStoreUnavailable("Versioned object storage is required")
        return version_id

    async def read_private(self, key: str, version_id: str, max_bytes: int) -> bytes:
        response = await self._call(
            self._client.get_object,
            Bucket=self._bucket,
            Key=key,
            VersionId=version_id,
        )
        body = response["Body"]
        try:
            contents = await asyncio.to_thread(body.read, max_bytes + 1)
        finally:
            await asyncio.to_thread(body.close)
        if len(contents) > max_bytes:
            raise ObjectStoreUnavailable("Private payload exceeds the configured limit")
        return contents
