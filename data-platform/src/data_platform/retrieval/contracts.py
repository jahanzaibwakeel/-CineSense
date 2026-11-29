from __future__ import annotations

from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class RetrievalFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")
    genres: list[str] = Field(default_factory=list, max_length=10)
    release_year_from: int | None = Field(default=None, ge=1870, le=2200)
    release_year_to: int | None = Field(default=None, ge=1870, le=2200)
    language: str | None = Field(default=None, min_length=2, max_length=16)

    @model_validator(mode="after")
    def year_order(self):
        if self.release_year_from and self.release_year_to and self.release_year_from > self.release_year_to:
            raise ValueError("release_year_from must be <= release_year_to")
        return self


class RetrievalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=500)
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=1000)
    embedding_space_id: str
    mode: Literal["semantic", "lexical", "hybrid"] = "hybrid"
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)

    @field_validator("query")
    @classmethod
    def strip_query(cls, value: str) -> str:
        value = " ".join(value.split())
        if len(value) < 2:
            raise ValueError("query must contain at least two non-space characters")
        return value

    @field_validator("embedding_space_id")
    @classmethod
    def validate_space_id(cls, value: str) -> str:
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("embedding_space_id must be a UUID") from exc
