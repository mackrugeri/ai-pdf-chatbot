"""Version-pinned S3 journal for minimal, append-only deletion intents."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.config.object_storage import ObjectStorageSettings
from app.storage.object_store.client import ObjectStoreUnavailable

MAX_INTENT_BYTES = 4096


@dataclass(frozen=True)
class DeletionIntent:
    owner_id: UUID
    document_id: UUID
    operation_id: UUID


class S3DeletionJournal:
    """Uses a separately configured bucket/account from application objects."""

    def __init__(self, settings: ObjectStorageSettings) -> None:
        if not settings.deletion_journal_endpoint or not settings.deletion_journal_bucket:
            raise ValueError("Deletion journal endpoint and bucket are required")
        self._bucket = settings.deletion_journal_bucket
        kwargs = {
            "service_name": "s3",
            "endpoint_url": settings.deletion_journal_endpoint,
            "region_name": settings.object_storage_region,
            "config": Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=settings.object_storage_timeout_seconds,
                read_timeout=settings.object_storage_timeout_seconds,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        }
        access = settings.deletion_journal_access_key
        secret = settings.deletion_journal_secret_key
        if access and secret:
            kwargs["aws_access_key_id"] = access.get_secret_value()
            kwargs["aws_secret_access_key"] = secret.get_secret_value()
        self._client = boto3.client(**kwargs)
        self._semaphore = asyncio.Semaphore(4)

    @staticmethod
    def _key(intent: DeletionIntent) -> str:
        return (
            f"deletion-intents/{intent.owner_id}/{intent.document_id}/"
            f"{intent.operation_id}.json"
        )

    async def _call(self, function, *args, **kwargs):
        try:
            async with self._semaphore:
                return await asyncio.to_thread(function, *args, **kwargs)
        except (BotoCoreError, ClientError, OSError) as exc:
            raise ObjectStoreUnavailable("Deletion journal request failed") from exc

    async def append_intent(self, intent: DeletionIntent) -> str:
        key = self._key(intent)
        body = json.dumps(
            {
                "owner_id": str(intent.owner_id),
                "document_id": str(intent.document_id),
                "operation_id": str(intent.operation_id),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        if len(body) > MAX_INTENT_BYTES:
            raise ValueError("Deletion journal intent exceeds its size limit")
        response = await self._call(
            self._client.put_object,
            Bucket=self._bucket,
            Key=key,
            Body=body,
            ContentType="application/json",
            ServerSideEncryption="AES256",
        )
        version_id = response.get("VersionId")
        if not version_id or version_id == "null":
            raise ObjectStoreUnavailable("Versioned deletion journal storage is required")
        return f"{key}#{version_id}"

    async def verify_intent(self, entry_id: str, intent: DeletionIntent) -> bool:
        if "#" not in entry_id:
            return False
        key, version_id = entry_id.rsplit("#", 1)
        if key != self._key(intent) or not version_id:
            return False
        response = await self._call(
            self._client.get_object,
            Bucket=self._bucket,
            Key=key,
            VersionId=version_id,
        )
        body = response["Body"]
        try:
            contents = await asyncio.to_thread(body.read, MAX_INTENT_BYTES + 1)
        finally:
            await asyncio.to_thread(body.close)
        if len(contents) > MAX_INTENT_BYTES:
            return False
        try:
            record = json.loads(contents)
        except (ValueError, TypeError):
            return False
        return record == {
            "owner_id": str(intent.owner_id),
            "document_id": str(intent.document_id),
            "operation_id": str(intent.operation_id),
        }
