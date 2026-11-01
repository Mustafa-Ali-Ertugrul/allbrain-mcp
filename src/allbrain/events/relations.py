from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator


class KnowledgeRelation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    subject: str = Field(min_length=1, max_length=255)
    predicate: str = Field(min_length=1, max_length=100)
    object: str = Field(min_length=1, max_length=255)
    valid_from: datetime
    valid_to: datetime | None = None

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
