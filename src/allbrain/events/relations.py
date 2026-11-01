from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class KnowledgeRelation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    subject: str = Field(min_length=1, max_length=255)
    predicate: str = Field(min_length=1, max_length=100)
    object: str = Field(min_length=1, max_length=255)
    valid_from: datetime
    valid_to: datetime | None = None
    cardinality: Literal["one", "many"] = "many"

    @model_validator(mode="after")
    def validate_interval(self):
        self.valid_from = self.valid_from.replace(tzinfo=UTC) if self.valid_from.tzinfo is None else self.valid_from
        if self.valid_to is not None:
            self.valid_to = self.valid_to.replace(tzinfo=UTC) if self.valid_to.tzinfo is None else self.valid_to
            if self.valid_to <= self.valid_from:
                raise ValueError("valid_to must be after valid_from")
        if not all(value.strip() for value in (self.subject, self.predicate, self.object)):
            raise ValueError("relation fields must not be blank")
        return self


class KnowledgeRelationRetraction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_event_id: str = Field(min_length=1, max_length=255)
    valid_from: datetime

    @model_validator(mode="after")
    def validate_effective_time(self):
        if not self.source_event_id.strip():
            raise ValueError("source_event_id must not be blank")
        if self.valid_from.tzinfo is None:
            self.valid_from = self.valid_from.replace(tzinfo=UTC)
        return self
