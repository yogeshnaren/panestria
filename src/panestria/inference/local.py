"""Pinned local streaming; a terminal frame is required and no cloud adapter is reachable."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any

import httpx2 as httpx

from panestria.contracts.inference import InferenceRequest, InferenceResult, InferenceUnavailable, Usage
from panestria.contracts.model_manifest import ModelManifest
from panestria.inference.runtime import MODEL, MODEL_CONTEXT_TOKENS, MODEL_DIGEST
from panestria.telemetry.tracing import metadata_span


@dataclass(frozen=True)
class InferenceDelta:
    text: str


def only_text(prompt: str) -> str:
    """The model's format has marks such as ``<|im_end|>``. With a space in it, one in a prompt is ordinary text.

    ``< |`` is two tokens, so the model still never reads more tokens than ``prompt`` has bytes.
    """
    return prompt.replace("<|", "< |")


# More than the model has. With -1, Ollama chooses the number itself, but then it also leaves a model where it is that a
# plan has loaded for the processor.
ALL_LAYERS = 99


class LocalProvider:
    capabilities = ("chat", "generate", "stream")

    def __init__(
        self,
        socket_path: Path,
        *,
        gpu: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        json_output: bool = False,
        threads: int,
    ) -> None:
        # ``threads`` belongs to the running model. Its bridge refuses any other number.
        self.socket_path, self.gpu, self.transport, self.threads = socket_path, gpu, transport, threads
        self.capacity = BoundedSemaphore(1)
        if type(json_output) is not bool:
            raise ValueError("invalid_local_output_format")
        self.json_output = json_output
        # Slower than any computer that we measured. Each longer answer replaces it.
        self.tokens_per_second, self.reading_seconds = 2.5 * threads, 0.0
        self._manifest: ModelManifest | None = None
        self._require_engine: Callable[[], None] = lambda: None

    @property
    def model_manifest(self) -> ModelManifest | None:
        return self._manifest

    def bind_manifest(self, manifest: ModelManifest, require_engine: Callable[[], None]) -> None:
        """One-time startup binding; never replace a running provider in place.

        ``require_engine`` raises if the engine is no longer the described one. Each answer asks before and after.
        """
        if not self.capacity.acquire(blocking=False):
            raise InferenceUnavailable("model_busy")
        try:
            manifest = ModelManifest.model_validate_json(manifest.model_dump_json())
            if (
                self._manifest is not None
                or self.gpu
                or manifest.threads != self.threads
                or manifest.model_ref != MODEL
                or manifest.tools
                or manifest.runtime_profile != ("CPU_JSON_V1" if self.json_output else "CPU_RAW_TEXT_V1")
            ):
                raise InferenceUnavailable("model_manifest_not_supported")
            if manifest.model_bundle_sha256 != MODEL_DIGEST:
                raise InferenceUnavailable("model_manifest_not_supported")
            self._manifest, self._require_engine = manifest, require_engine
        finally:
            self.capacity.release()

    def _require_manifest(self, request: InferenceRequest) -> str | None:
        manifest = self._manifest
        if manifest is None:
            if request.model_manifest_sha256 is not None:
                raise InferenceUnavailable("model_manifest_mismatch")
            return None
        if (
            request.model_manifest_sha256 != manifest.sha256()
            or request.context_tokens > manifest.max_context_tokens
            or self.gpu
            or manifest.runtime_profile != ("CPU_JSON_V1" if self.json_output else "CPU_RAW_TEXT_V1")
        ):
            raise InferenceUnavailable("model_manifest_mismatch")
        self._require_engine()
        return manifest.sha256()

    def _client(self, deadline: float) -> httpx.AsyncClient:
        transport = self.transport or httpx.AsyncHTTPTransport(uds=str(self.socket_path), retries=0, trust_env=False)
        return httpx.AsyncClient(
            base_url="http://local-model",
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=deadline,
        )

    def within_deadline(self, request: InferenceRequest) -> InferenceRequest:
        """On a slow computer a long answer is cut before the time is over. Otherwise nothing of it would count."""
        seconds = request.deadline_seconds
        # The last question may have been a shorter one, so at least a third of the time is for reading the next.
        possible = int(self.tokens_per_second * min(seconds * 2 / 3, seconds * 0.9 - self.reading_seconds))
        return request.model_copy(update={"max_output_tokens": min(request.max_output_tokens, max(128, possible))})

    def generate(self, request: InferenceRequest) -> InferenceResult:
        return asyncio.run(self.agenerate(request))

    async def agenerate(
        self, request: InferenceRequest, on_text: Callable[[str], None] | None = None
    ) -> InferenceResult:
        """The complete answer. ``on_text`` gets each piece as soon as it is there, also of an answer that fails."""
        terminal = None
        async for event in self.stream(request):
            if isinstance(event, InferenceResult):
                terminal = event
            elif on_text is not None:
                on_text(event.text)
        if terminal is None:
            raise InferenceUnavailable("model_output_incomplete")
        return terminal

    async def _pinned(self, client: httpx.AsyncClient, wait_seconds: float = 0) -> None:
        deadline = time.monotonic() + wait_seconds
        while (tags := await client.get("/api/tags")).status_code == 429 and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        if tags.status_code != 200 or len(tags.content) > 65536:
            raise InferenceUnavailable("model_catalog_unavailable")
        body = tags.json()
        if not isinstance(body, dict) or not isinstance(body.get("models"), list):
            raise InferenceUnavailable("model_catalog_invalid")
        if not any(m.get("name") == MODEL and m.get("digest") == MODEL_DIGEST for m in body["models"]):
            raise InferenceUnavailable("model_missing_or_digest_mismatch")

    async def stream(self, request: InferenceRequest) -> AsyncIterator[InferenceDelta | InferenceResult]:
        with metadata_span(
            "inference.local",
            **{
                "panestria.owner_id": request.owner_id,
                "panestria.project_id": request.project_id,
                "panestria.privacy_label": request.label,
                "panestria.provider": "local-ollama",
            },
        ):
            async with aclosing(self._stream(request)) as stream:
                async for event in stream:
                    yield event

    async def _stream(self, request: InferenceRequest) -> AsyncGenerator[InferenceDelta | InferenceResult, None]:
        if request.model_ref != MODEL:
            raise InferenceUnavailable("model_not_pinned")
        if request.label == "UNKNOWN":
            raise InferenceUnavailable("classification_required")
        if len(request.prompt.encode()) + request.max_output_tokens + 128 > request.context_tokens:
            raise InferenceUnavailable("context_budget_exceeded")
        binding = self._require_manifest(request)
        if not self.capacity.acquire(blocking=False):
            raise InferenceUnavailable("model_capacity")
        began, first = time.monotonic(), None
        text, terminal, pieces = "", None, 0
        try:
            async with self._client(request.deadline_seconds) as client, asyncio.timeout(request.deadline_seconds):
                # The model may still be at the next word of an answer that was just cancelled.
                await self._pinned(client, wait_seconds=1)
                async with client.stream(
                    "POST",
                    "/api/generate",
                    json={
                        "model": MODEL,
                        "prompt": only_text(request.prompt),
                        "stream": True,
                        "keep_alive": "5m",
                        **({"format": "json"} if self.json_output else {}),
                        "options": self._options(request.max_output_tokens),
                    },
                ) as response:
                    if response.status_code == 429:
                        raise InferenceUnavailable("model_capacity")
                    if response.status_code != 200:
                        raise InferenceUnavailable("model_request_rejected")
                    total = 0
                    async for line in response.aiter_lines():
                        total += len(line.encode())
                        if total > 1024 * 1024 or len(line.encode()) > 65536 or terminal is not None:
                            raise InferenceUnavailable("model_stream_invalid")
                        frame = json.loads(line)
                        allowed = {
                            "model",
                            "created_at",
                            "response",
                            "done",
                            "done_reason",
                            "context",
                            "error",
                            "total_duration",
                            "load_duration",
                            "prompt_eval_count",
                            "prompt_eval_duration",
                            "eval_count",
                            "eval_duration",
                        }
                        if not isinstance(frame, dict) or set(frame) - allowed:
                            raise InferenceUnavailable("model_stream_invalid")
                        if frame.get("model") != MODEL:
                            raise InferenceUnavailable("model_version_mismatch")
                        if "error" in frame:
                            raise InferenceUnavailable("model_unavailable")
                        if type(frame.get("done")) is not bool or not isinstance(frame.get("response"), str):
                            raise InferenceUnavailable("model_stream_invalid")
                        delta = frame["response"]
                        text += delta
                        if delta:
                            pieces += 1
                            first = first if first is not None else time.monotonic() - began
                            yield InferenceDelta(delta)
                        if frame["done"]:
                            terminal = frame
                if terminal is None or not text or terminal.get("done_reason") not in {"stop", "length"}:
                    raise InferenceUnavailable("model_output_incomplete")
                counts = (terminal.get("prompt_eval_count"), terminal.get("eval_count"))
                if type(counts[0]) is not int or type(counts[1]) is not int:
                    raise InferenceUnavailable("model_usage_invalid")
                if counts[0] < 0 or counts[1] < 0:
                    raise InferenceUnavailable("model_usage_invalid")
                if counts[1] > request.max_output_tokens or counts[0] > request.context_tokens:
                    raise InferenceUnavailable("model_token_limit_exceeded")
                # A changed controller configuration cannot publish a result for
                # the prior exact manifest, even after the model has returned.
                if self._require_manifest(request) != binding:
                    raise InferenceUnavailable("model_manifest_mismatch")
                eval_ns = terminal.get("eval_duration")
                tps = counts[1] * 1e9 / eval_ns if type(eval_ns) is int and eval_ns > 0 else None
                if tps is not None and counts[1] >= 16:
                    self.tokens_per_second, self.reading_seconds = tps, first or 0.0
                yield InferenceResult(
                    MODEL,
                    text,
                    Usage(*counts, cash_actual_microusd=0),
                    time.monotonic() - began,
                    first,
                    finish_reason=terminal["done_reason"],
                    decode_tokens_per_second=tps,
                    model_manifest_sha256=binding,
                )
        except (TimeoutError, httpx.HTTPError):
            if first is not None:  # The next answer is shorter, so that it ends in time.
                self.reading_seconds = first
                if pieces >= 16:  # Each piece is about a token.
                    self.tokens_per_second = pieces / max(time.monotonic() - began - first, 0.001)
            raise InferenceUnavailable("model_timeout_or_response_unknown") from None
        except (ValueError, TypeError, KeyError):
            raise InferenceUnavailable("model_stream_invalid") from None
        finally:
            self.capacity.release()

    def _options(self, output_tokens: int) -> dict[str, int]:
        return {
            "num_ctx": MODEL_CONTEXT_TOKENS,
            "num_predict": output_tokens,
            "temperature": 0,
            "seed": 7,
            "num_thread": self.threads,
            "num_gpu": ALL_LAYERS if self.gpu else 0,
        }

    async def is_loaded(self) -> bool:
        return any(model.get("name") == MODEL for model in (await self.status()).get("models") or ())

    async def is_on_card(self) -> bool:
        """Whether the model is in the memory of the graphics card already, so that it needs no more room there."""
        models = (await self.status()).get("models") or ()
        return any(model.get("name") == MODEL and model.get("size_vram", 0) > 0 for model in models)

    async def load(self, prompt: str | None, seconds: float) -> None:
        """Load the model and let it read ``prompt``. A question that begins with the same text needs neither again.

        Without a prompt, a loaded model only stays longer, and still knows the last question.
        """
        if not self.capacity.acquire(blocking=False):
            raise InferenceUnavailable("model_busy")
        try:
            async with self._client(seconds) as client, asyncio.timeout(seconds):
                await self._pinned(client)
                text = {} if prompt is None else {"prompt": only_text(prompt)}
                body = {"model": MODEL, **text, "stream": False, "keep_alive": "5m", "options": self._options(1)}
                result = await client.post("/api/generate", json=body)
                if result.status_code != 200:
                    raise InferenceUnavailable("model_request_rejected")
        except (TimeoutError, httpx.HTTPError):
            raise InferenceUnavailable("model_timeout_or_response_unknown") from None
        finally:
            self.capacity.release()

    async def unload(self) -> None:
        if not self.capacity.acquire(blocking=False):
            raise InferenceUnavailable("model_busy")
        try:
            async with self._client(10) as client, asyncio.timeout(10):
                result = await client.post("/api/generate", json={"model": MODEL, "keep_alive": 0, "stream": False})
                if result.status_code != 200:
                    raise InferenceUnavailable("model_unload_failed")
        except (TimeoutError, httpx.HTTPError):
            raise InferenceUnavailable("model_unload_unknown") from None
        finally:
            self.capacity.release()

    async def status(self) -> dict[str, Any]:
        try:
            async with self._client(5) as client, asyncio.timeout(5):
                await self._pinned(client)
                response = await client.get("/api/ps")
                if response.status_code != 200 or len(response.content) > 65536:
                    raise InferenceUnavailable("model_status_unavailable")
                body: dict[str, Any] = response.json()
                return body
        except (TimeoutError, httpx.HTTPError):
            raise InferenceUnavailable("model_status_unavailable") from None

    async def embed(self, text: str) -> None:
        raise InferenceUnavailable("embedding_model_not_configured")
