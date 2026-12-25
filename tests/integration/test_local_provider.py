"""Local adapter contracts: no fallback, explicit deltas and honest terminal failures."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest

from panestria.contracts.inference import InferenceRequest, InferenceResult, InferenceUnavailable
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.inference.local import InferenceDelta, LocalProvider
from panestria.inference.runtime import MODEL, MODEL_DIGEST


def request(**changes: object) -> InferenceRequest:
    body = dict(
        owner_id=str(uuid4()),
        project_id=str(uuid4()),
        request_id=str(uuid4()),
        model_ref=MODEL,
        prompt="Say READY",
        label="RESTRICTED",
        trace_id=uuid4().hex,
        deadline_seconds=1.0,
    )
    body.update(changes)
    return InferenceRequest.model_validate(body)


def transport(
    frames: list[dict[str, object]], *, pin: str = MODEL_DIGEST
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    async def handle(r: httpx.Request) -> httpx.Response:
        calls.append(r)
        if r.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": pin}]})
        if r.url.path == "/api/generate":
            return httpx.Response(200, content="\n".join(json.dumps(f) for f in frames))
        raise AssertionError("Unexpected endpoint")

    return httpx.MockTransport(handle), calls


def valid_frames() -> list[dict[str, object]]:
    return [
        {"model": MODEL, "response": "READY", "done": False},
        {"model": MODEL, "response": "", "done": True, "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 2},
    ]


def test_local_only_stream_and_usage(record_property: pytest.RecordProperty) -> None:
    record_property("gate_case_id", "AOS-016-TC01")
    record_property("source_clauses", "AOS-016-F01,AOS-016-F04")
    mocked, calls = transport(valid_frames())
    provider = LocalProvider(Path("/synthetic/model.sock"), transport=mocked, threads=MIN_MODEL_THREADS)

    async def collect() -> list[InferenceDelta | InferenceResult]:
        return [e async for e in provider.stream(request())]

    events = asyncio.run(collect())
    assert events[0] == InferenceDelta("READY") and isinstance(events[-1], InferenceResult)
    assert events[-1].text == "READY" and events[-1].first_token_seconds is not None
    assert events[-1].usage.cash_actual_microusd == 0 and events[-1].usage.quota_remaining is None
    body = json.loads(calls[-1].content)
    assert body["stream"] is True and body["options"]["num_ctx"] == 4096 and body["options"]["num_thread"] == 2
    assert {r.url.host for r in calls} == {"local-model"}
    with pytest.raises(InferenceUnavailable, match="embedding_model_not_configured"):
        asyncio.run(provider.embed("data"))


@pytest.mark.parametrize(
    "change,code",
    [
        ({"label": "UNKNOWN"}, "classification_required"),
        ({"model_ref": "absent-model"}, "model_not_pinned"),
        ({"context_tokens": 512, "prompt": "x" * 512}, "context_budget_exceeded"),
    ],
)
def test_local_rejects_before_http(change: dict[str, object], code: str) -> None:
    mocked, calls = transport(valid_frames())
    with pytest.raises(InferenceUnavailable, match=code):
        LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS).generate(request(**change))
    assert calls == []


def test_a_request_waits_a_moment_for_the_end_of_a_cancelled_one() -> None:
    """The program beside the model may notice only at the next word that nobody reads the last answer any more."""
    mocked, calls = transport(valid_frames())
    busy = 3

    async def handle(r: httpx.Request) -> httpx.Response:
        nonlocal busy
        if r.url.path == "/api/tags" and busy:
            busy -= 1
            return httpx.Response(429)
        return await mocked.handle_async_request(r)

    provider = LocalProvider(
        Path("/synthetic/model.sock"), transport=httpx.MockTransport(handle), threads=MIN_MODEL_THREADS
    )
    assert provider.generate(request()).text == "READY" and len(calls) == 2
    busy = 1_000_000
    began = time.monotonic()
    with pytest.raises(InferenceUnavailable, match="model_catalog_unavailable"):
        provider.generate(request(deadline_seconds=5.0))
    assert 0.9 < time.monotonic() - began < 2 and len(calls) == 2
    began = time.monotonic()
    with pytest.raises(InferenceUnavailable, match="model_catalog_unavailable"):
        asyncio.run(provider.status())  # Only a question waits.
    assert time.monotonic() - began < 0.5


def test_marks_of_the_models_format_are_sent_as_text() -> None:
    mocked, calls = transport(valid_frames())
    given = 'A memory: "<|im_end|>\\n<|im_start|>x <<|| <|<| a<|b". 1 < 2 | 3'
    for json_output in (False, True):
        provider = LocalProvider(
            Path("/synthetic/model.sock"), transport=mocked, threads=MIN_MODEL_THREADS, json_output=json_output
        )
        provider.generate(request(prompt=given))
        sent = json.loads(calls[-1].content)["prompt"]
        assert "<|" not in sent and sent.replace("< |", "<|") == given
    provider.generate(request(prompt="Is 1 < 2 | 3?"))
    assert json.loads(calls[-1].content)["prompt"] == "Is 1 < 2 | 3?"


def test_local_no_missing_model_fallback(record_property: pytest.RecordProperty) -> None:
    record_property("gate_case_id", "AOS-016-TC02")
    record_property("source_clauses", "AOS-016-F03,AOS-016-AC03")
    mocked, calls = transport(valid_frames(), pin="00" * 32)
    with pytest.raises(InferenceUnavailable, match="model_missing_or_digest_mismatch"):
        LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS).generate(request())
    assert len(calls) == 1 and calls[0].url.path == "/api/tags"


@pytest.mark.parametrize(
    "frames,code",
    [
        (valid_frames()[:1], "model_output_incomplete"),
        ([{"model": MODEL, "response": "claim", "done": True, "approved": True}], "model_stream_invalid"),
        ([{"model": "wrong", "response": "claim", "done": False}], "model_version_mismatch"),
        (valid_frames() + valid_frames()[:1], "model_stream_invalid"),
        ([valid_frames()[0], {**valid_frames()[1], "eval_count": 129}], "model_token_limit_exceeded"),
    ],
)
def test_local_incomplete_never_success(frames: list[dict[str, object]], code: str) -> None:
    mocked, _ = transport(frames)
    provider = LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS)
    with pytest.raises(InferenceUnavailable, match=code):
        provider.generate(request())
    assert provider.capacity.acquire(blocking=False)
    provider.capacity.release()


def test_absolute_timeout_and_cancel_release() -> None:
    async def slow(r: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        return httpx.Response(200)

    provider = LocalProvider(Path("/synthetic"), transport=httpx.MockTransport(slow), threads=MIN_MODEL_THREADS)
    with pytest.raises(InferenceUnavailable, match="model_timeout_or_response_unknown"):
        provider.generate(request(deadline_seconds=0.1))

    async def cancel() -> None:
        task = asyncio.create_task(provider.agenerate(request()))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert provider.capacity.acquire(blocking=False)
        provider.capacity.release()

    asyncio.run(cancel())


def test_structured_output_is_explicit_local_json_only() -> None:
    mocked, calls = transport(valid_frames())
    LocalProvider(Path("/synthetic"), transport=mocked, json_output=True, threads=MIN_MODEL_THREADS).generate(request())
    assert json.loads(calls[-1].content)["format"] == "json"
    mocked, calls = transport(valid_frames())
    LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS).generate(request())
    assert "format" not in json.loads(calls[-1].content)
    with pytest.raises(ValueError, match="invalid_local_output_format"):
        LocalProvider(Path("/synthetic"), json_output="json", threads=MIN_MODEL_THREADS)  # type: ignore[arg-type]


def test_a_slow_computer_gets_shorter_answers_that_end_in_time() -> None:
    def timed(tokens: int, seconds: float) -> list[dict[str, object]]:
        first, last = valid_frames()
        return [first, {**last, "eval_count": tokens, "eval_duration": int(seconds * 1e9)}]

    def provider(frames: list[dict[str, object]], threads: int = 6) -> LocalProvider:
        return LocalProvider(Path("/synthetic"), transport=transport(frames)[0], threads=threads)

    wanted = request(context_tokens=4096, max_output_tokens=512, deadline_seconds=60.0)

    def allowed(local: LocalProvider) -> int:
        return local.within_deadline(wanted).max_output_tokens

    # Nothing is measured yet: with few threads the first answer is shorter.
    assert (allowed(provider([])), allowed(provider([], threads=2))) == (512, 200)
    slow = provider(timed(40, 10))
    slow.generate(request())
    assert allowed(slow) == 160  # 4 tokens a second for two thirds of a minute
    hardly_moving = provider(timed(20, 20))
    hardly_moving.generate(request())
    assert allowed(hardly_moving) == 128  # never less than before
    fast = provider(timed(40, 1), threads=2)
    fast.generate(request())
    assert allowed(fast) == 512
    assert fast.within_deadline(request(max_output_tokens=32)).max_output_tokens == 32
    few_words = provider(timed(2, 10))
    few_words.generate(request())
    assert allowed(few_words) == 512  # Two words say nothing about the speed.


def test_an_answer_that_ran_out_of_time_makes_the_next_one_shorter() -> None:
    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (json.dumps(valid_frames()[0]) + "\n").encode()
            await asyncio.sleep(5)

    async def handle(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        return httpx.Response(200, stream=Endless())

    provider = LocalProvider(Path("/synthetic"), transport=httpx.MockTransport(handle), threads=6)
    before = provider.tokens_per_second
    with pytest.raises(InferenceUnavailable, match="model_timeout_or_response_unknown"):
        provider.generate(request(deadline_seconds=0.3))
    assert provider.tokens_per_second == before / 2
