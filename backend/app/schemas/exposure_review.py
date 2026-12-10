from typing import Literal
from uuid import UUID
from pydantic import BaseModel, Field, model_validator

class ExposureSelection(BaseModel):
    id: UUID
    revision: str = Field(min_length=1, max_length=200)

class ExposureBatch(BaseModel):
    scope_id: UUID | None = None
    items: list[ExposureSelection] = Field(min_length=1, max_length=100)
    decision: Literal["INCLUDED", "EXCLUDED", "PENDING"]
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def validate_batch(self):
        self.reason = self.reason.strip()
        if not self.reason or len({x.id for x in self.items}) != len(self.items):
            raise ValueError("需填写原因，且时段不可重复")
        return self
