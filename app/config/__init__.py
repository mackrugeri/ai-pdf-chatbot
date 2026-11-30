"""Component settings; loading configuration performs no service I/O."""

from pydantic import model_validator

from app.config.auth import AuthSettings
from app.config.broker import BrokerSettings
from app.config.chroma import ChromaSettings
from app.config.database import DatabaseSettings
from app.config.ingestion import IngestionSettings
from app.config.models import ModelSettings
from app.config.object_storage import ObjectStorageSettings
from app.config.redis import RedisSettings


class Settings(
    DatabaseSettings,
    BrokerSettings,
    RedisSettings,
    ModelSettings,
    AuthSettings,
    ChromaSettings,
    ObjectStorageSettings,
    IngestionSettings,
):
    """Validated, hardware-neutral application settings."""

    @model_validator(mode="after")
    def validate_worker_lease(self):
        if self.job_lease_seconds <= self.model_timeout_seconds + 30:
            raise ValueError("JOB_LEASE_SECONDS must exceed MODEL_TIMEOUT_SECONDS by at least 30 seconds")
        return self
