"""Bounded document ingestion parameters shared by API and worker processes."""

from pydantic import Field, model_validator

from app.config.base import EnvironmentSettings


class IngestionSettings(EnvironmentSettings):
    ingestion_max_pages: int = Field(default=500, ge=1, le=10000)
    ingestion_chunk_characters: int = Field(default=1600, ge=256, le=8192)
    ingestion_chunk_overlap_characters: int = Field(default=160, ge=0, le=2048)
    ingestion_embedding_batch_size: int = Field(default=32, ge=1, le=256)

    @model_validator(mode="after")
    def validate_chunk_overlap(self):
        if self.ingestion_chunk_overlap_characters >= self.ingestion_chunk_characters:
            raise ValueError("Chunk overlap must be smaller than chunk size")
        return self
