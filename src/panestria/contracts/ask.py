"""Offline Ask inputs; prompts cannot grant cloud or retention permission."""

from __future__ import annotations

import hashlib
import json
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from panestria.contracts.policy import DataLabel
from panestria.contracts.profile_context import ProfileSelectionRequest


class AskSubmission(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    request_id: str
    project_id: str
    question: str = Field(min_length=1, max_length=4096, repr=False)
    privacy_label: DataLabel = "PRIVATE"
    offline: Literal[True] = True
    retain_response: Literal[False] = False
    # The model always has room for 4,096 tokens. The question and its memories may fill what the answer leaves.
    context_tokens: int = Field(default=4096, ge=512, le=4096)
    max_output_tokens: int = Field(default=512, ge=16, le=1024)
    deadline_seconds: float = Field(default=60.0, ge=0.1, le=60.0)

    @model_validator(mode="after")
    def bounded(self) -> Self:
        UUID(self.request_id)
        UUID(self.project_id)
        if len(self.question.encode()) > 4096 or self.privacy_label == "UNKNOWN":
            raise ValueError("ask_classification_or_size_invalid")
        if "context_tokens" in self.model_fields_set and "max_output_tokens" not in self.model_fields_set:
            # Older clients know the length of the answer that belonged to their context. A longer one may not fit.
            object.__setattr__(self, "max_output_tokens", 128)
        return self

    def sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ProfileAskSubmission(AskSubmission):
    schema_version: Literal[2]
    privacy_label: Literal["RESTRICTED"] = "RESTRICTED"
    profile: ProfileSelectionRequest

    @field_validator("offline", "retain_response", mode="before")
    @classmethod
    def exact_flags(cls, value: object) -> object:
        if type(value) is not bool:
            raise ValueError("invalid_profile_ask_flag")
        return value

    @field_validator("schema_version", mode="before")
    @classmethod
    def explicit_version(cls, value: object) -> object:
        if type(value) is not int or value != 2:
            raise ValueError("invalid_profile_ask_version")
        return value
