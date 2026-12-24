"""Application-owned model identity; no prompt, private profile or readiness grant."""

import hashlib
import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MIN_MODEL_THREADS, MAX_MODEL_THREADS = 2, 6


def model_threads(logical_cores: int | None) -> int:
    """CPU threads for the local model: up to six, and at most half of the machine's logical cores.

    The model's container gets the same number of CPUs, and the Build scheduler keeps as many
    cores free. Admission refuses a machine with fewer than four cores.
    """
    return max(MIN_MODEL_THREADS, min(MAX_MODEL_THREADS, (logical_cores or 0) // 2))


class ModelManifest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    model_ref: str = Field(min_length=1, max_length=128)
    model_bundle_sha256: Digest
    weights_sha256: Digest
    # The tokenizer is inside GGUF. Its containing artifact is identified exactly;
    # no separately extracted tokenizer identity or cross-model equivalence claimed.
    tokenizer_container_sha256: Digest
    tokenizer_identity: Literal["GGUF_CONTAINER_NOT_SEPARATELY_EXTRACTED"] = "GGUF_CONTAINER_NOT_SEPARATELY_EXTRACTED"
    template_sha256: Digest
    system_sha256: Digest
    quantization: str = Field(min_length=1, max_length=64)
    runtime_image: str = Field(pattern=r"^[a-z0-9]+@sha256:[0-9a-f]{64}$")
    engine_sha256: Digest
    libraries_sha256: Digest
    bridge_sha256: Digest
    runtime_profile: Literal["CPU_RAW_TEXT_V1", "CPU_JSON_V1"] = "CPU_RAW_TEXT_V1"
    modalities: tuple[Literal["TEXT"]] = ("TEXT",)
    tools: tuple[str, ...] = Field(default=(), max_length=16)
    max_context_tokens: int = Field(default=4096, ge=512, le=4096)
    token_bound: Literal["UTF8_BYTES_WITH_OUTPUT_RESERVE_V1"] = "UTF8_BYTES_WITH_OUTPUT_RESERVE_V1"
    # Both name the number of threads that the model really has. Older records say two.
    generation: Literal[
        "TEMPERATURE_0_SEED_7_THREADS_2_V1",
        "TEMPERATURE_0_SEED_7_THREADS_3_V1",
        "TEMPERATURE_0_SEED_7_THREADS_4_V1",
        "TEMPERATURE_0_SEED_7_THREADS_5_V1",
        "TEMPERATURE_0_SEED_7_THREADS_6_V1",
    ] = "TEMPERATURE_0_SEED_7_THREADS_2_V1"
    capacity_ref: Literal[
        "LOCAL_PRIMARY_2CPU_2560MIB_FOREGROUND_RECHECK_V1",
        "LOCAL_PRIMARY_3CPU_2560MIB_FOREGROUND_RECHECK_V1",
        "LOCAL_PRIMARY_4CPU_2560MIB_FOREGROUND_RECHECK_V1",
        "LOCAL_PRIMARY_5CPU_2560MIB_FOREGROUND_RECHECK_V1",
        "LOCAL_PRIMARY_6CPU_2560MIB_FOREGROUND_RECHECK_V1",
    ] = "LOCAL_PRIMARY_2CPU_2560MIB_FOREGROUND_RECHECK_V1"
    license_refs: tuple[Digest, ...] = Field(min_length=1, max_length=8)
    evaluation: Literal["NOT_EVALUATED"] = "NOT_EVALUATED"

    @field_validator("schema_version", mode="before")
    @classmethod
    def explicit_version(cls, value: object) -> object:
        if type(value) is not int or value != 1:
            raise ValueError("invalid_model_manifest_version")
        return value

    @model_validator(mode="after")
    def one_thread_count(self) -> Self:
        if f"_{self.threads}CPU_" not in self.capacity_ref:
            raise ValueError("model_manifest_threads_inconsistent")
        return self

    @property
    def threads(self) -> int:
        return int(self.generation.removesuffix("_V1").rsplit("_", 1)[1])

    def with_threads(self, threads: int) -> "ModelManifest":
        """The same model, run with ``threads`` CPU threads and as many CPUs."""
        names = {
            "generation": f"TEMPERATURE_0_SEED_7_THREADS_{threads}_V1",
            "capacity_ref": f"LOCAL_PRIMARY_{threads}CPU_2560MIB_FOREGROUND_RECHECK_V1",
        }
        return ModelManifest.model_validate({**self.model_dump(), **names})

    def sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def for_json_output(self) -> "ModelManifest":
        """Derive a format expectation; this grants no fresh runtime qualification."""
        return self.model_copy(update={"runtime_profile": "CPU_JSON_V1"})

    def context_compatible(self, other: "ModelManifest") -> bool:
        """Conservative reconstruction compatibility, never permission to repin.

        A different runtime/weight identity still requires its own exact request
        binding. Unknown tokenizer equivalence is incompatible, not guessed.
        """
        names = (
            "tokenizer_container_sha256",
            "tokenizer_identity",
            "template_sha256",
            "system_sha256",
            "quantization",
            "runtime_profile",
            "modalities",
            "tools",
            "max_context_tokens",
            "token_bound",
        )
        return all(getattr(self, name) == getattr(other, name) for name in names)
