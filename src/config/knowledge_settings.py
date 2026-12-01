"""Configuration for a single Dify dataset stored in PostgreSQL."""

from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl, SecretStr, field_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class KnowledgeSettings(BaseModel):
    database_url: SecretStr
    dataset_id: UUID
    vector_table: str = Field(pattern=r"^[a-z_][a-z0-9_]{0,62}$")
    embedding_url: HttpUrl
    embedding_dimensions: int | None = Field(default=None, ge=1, le=3072)
    top_k: int = Field(default=5, ge=1, le=20)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            driver = make_url(value.get_secret_value()).drivername
        except ArgumentError:
            raise ValueError("Expected a postgresql+asyncpg connection URL") from None
        if driver != "postgresql+asyncpg":
            raise ValueError("Expected a postgresql+asyncpg connection URL")
        return value

    @field_validator("embedding_url")
    @classmethod
    def validate_embedding_url(cls, value: HttpUrl) -> HttpUrl:
        if value.scheme != "https" or value.username or value.password:
            raise ValueError("Expected an HTTPS embedding URL without credentials")
        return value
