"""User-submitted memory and explicit usage observations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from panestria.contracts.classification import CanonicalClass
from panestria.contracts.policy import DataLabel

# Every time zone has to be able to show a time. Closer to the ends of the calendar some would need the year 0 or
# 10000, which Python does not have, and then nobody could read the stored memory again.
EARLIEST = datetime.min.replace(tzinfo=UTC) + timedelta(days=1)
LATEST = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)
# The source of a note that Panestria itself wrote begins with this.
DERIVED_SOURCE = "panestria:"


class MemorySubmission(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    body: str = Field(min_length=1, max_length=8192, repr=False)
    label: DataLabel
    kind: Literal["fact", "preference", "procedure"] = "fact"
    pinned: bool = False
    source_uri: str = Field(default="user-submitted", min_length=1, max_length=512)
    conflict_key: str | None = Field(default=None, min_length=1, max_length=128)
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    retain_until: datetime | None = None

    @model_validator(mode="after")
    def validity(self) -> Self:
        if len(self.body.encode()) > 8192 or self.label == "UNKNOWN":
            raise ValueError("memory_requires_classification")
        for when in (self.valid_from, self.valid_until, self.retain_until):
            if when is not None and when.tzinfo is None:
                raise ValueError("memory_requires_timezone")
            if when is not None and not EARLIEST <= when <= LATEST:
                raise ValueError("memory_time_out_of_range")
        if self.valid_from and self.valid_until and self.valid_from >= self.valid_until:
            raise ValueError("invalid_validity")
        return self


class MemorySubmissionV2(MemorySubmission):
    schema_version: Literal[2]
    label: CanonicalClass

    @field_validator("schema_version", mode="before")
    @classmethod
    def explicit_version(cls, value: object) -> object:
        if type(value) is not int or value != 2:
            raise ValueError("invalid_memory_schema_version")
        return value


class MemoryRecord(BaseModel):
    """One memory as its owner sees it: the text that counts now, and everything a correction has to keep."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    item_id: str
    revision_id: str
    revision: int
    row_version: int
    source_id: str
    sha256: str
    body: str = Field(repr=False)
    label: DataLabel
    kind: Literal["fact", "preference", "procedure"]
    pinned: bool
    conflict_key: str | None
    source_uri: str
    state: Literal["ACTIVE", "SUPPRESSED"]
    validity: Literal["LATER", "CURRENT", "ENDED"]
    valid_from: datetime
    valid_until: datetime | None
    retain_until: datetime | None
    written_at: datetime


class PurgedMemory(BaseModel):
    """What stays of a memory that its owner deleted for good: that it existed, and how much went with it."""

    model_config = ConfigDict(frozen=True)
    item_id: str
    state: Literal["PURGED"] = "PURGED"
    texts: int
    answers: int
    corrections: int
    examples: int
    purged_by: str
    purged_at: datetime


class MemoryPage(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)
    owner_id: str
    project_id: str
    memories: tuple[MemoryRecord, ...]
    next_cursor: str | None
    purged: tuple[PurgedMemory, ...] = ()  # Only for a search by id.
    # The ids of memories whose deletion has begun, but is not finished: those of this page first, then the newest.
    purging: tuple[str, ...] = ()


MemoryStage = Literal["retrieved", "included", "used_by_worker", "judged_unused", "candidate_helped"]


class MemoryObservation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    stage: MemoryStage
    observer_kind: Literal["application", "worker_report", "human", "verifier"]
    observer_id: str = Field(min_length=1, max_length=128)
    confidence: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    evidence_ref: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def causality(self) -> Self:
        if self.stage == "candidate_helped" and (
            self.observer_kind not in {"human", "verifier"} or not self.evidence_ref
        ):
            raise ValueError("help_requires_explicit_assessment")
        if self.observer_kind == "worker_report" and self.confidence is not None and self.confidence > 0.5:
            raise ValueError("worker_report_is_not_verification")
        return self
