"""Actual HTTP authentication/receipts while provider traffic is hermetic and local."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from test_aos_009 import _client
from test_ask_kernel import initialize
from test_local_provider import transport, valid_frames

from panestria.api import failure_log
from panestria.api.main import mount_ask_api
from panestria.api.routes.ask import AskApi
from panestria.contracts.model_manifest import MIN_MODEL_THREADS
from panestria.inference.local import LocalProvider
from panestria.kernel.ask import AskService
from panestria.resources.hardware import HardwareProbe

ARCHIVE = Path(__file__).resolve().parents[2] / "docs/specification/attachments/agentos-skills-v0.1.0.zip"
CLI = {"Authorization": "Bearer test-only-cli-token-at-least-16"}


def test_http_ask_receipts_and_closed_authority(r1_task: dict[str, str], tmp_path: Path) -> None:
    actor, _ = initialize(r1_task, tmp_path)
    mocked, calls = transport(valid_frames())
    client = _client(r1_task)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    payload = dict(request_id=str(uuid4()), project_id=actor.project_id, question="Say READY")
    for extra in [{"offline": False}, {"approved": True}, {"retain_response": True}]:
        denied = client.post("/v1/ask", json={**payload, **extra}, headers=CLI)
        assert denied.status_code == 422
    assert calls == []
    answer = client.post("/v1/ask", json=payload, headers=CLI)
    assert answer.status_code == 200, answer.text
    assert answer.json()["text"] == "READY" and answer.json()["state"] == "COMPLETED"
    assert answer.json()["response_retained"] is False and answer.json()["offline"] is True
    replay = client.post("/v1/ask", json=payload, headers=CLI)
    assert replay.status_code == 200 and "text" not in replay.json() and replay.json()["replayed_receipt"]
    assert len(calls) == 2
    receipt = client.get(f"/v1/ask/{payload['request_id']}", headers=CLI)
    assert receipt.status_code == 200 and "text" not in receipt.json()
    conflict = client.post("/v1/ask", json={**payload, "question": "changed"}, headers=CLI)
    assert conflict.status_code == 409
    assert (
        client.post(
            "/v1/ask", json={**payload, "request_id": str(uuid4()), "project_id": str(uuid4())}, headers=CLI
        ).status_code
        == 404
    )
    assert (
        client.post(f"/v1/ask/{payload['request_id']}/cancel", json={"approve": True}, headers=CLI).status_code == 422
    )
    assert client.post(f"/v1/ask/{payload['request_id']}/cancel", json={}, headers=CLI).json()["state"] == "COMPLETED"


@pytest.mark.parametrize(
    ("kind", "status", "code"),
    [(RuntimeError, 500, "internal_error"), (OSError, 503, "database_or_resource_unavailable")],
)
def test_a_question_that_fails_after_it_was_accepted_is_closed(
    kind: type[Exception],
    status: int,
    code: str,
    r1_task: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(failure_log, "_written", {})
    actor, _ = initialize(r1_task, tmp_path)

    async def broken(*_: object, **__: object) -> None:
        raise kind("the text of the question")

    monkeypatch.setattr(LocalProvider, "agenerate", broken)
    client = _client(r1_task)
    provider = LocalProvider(Path("/synthetic"), transport=transport(valid_frames())[0], threads=MIN_MODEL_THREADS)
    mount_ask_api(client.app, AskApi(provider, lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb")))
    asking = TestClient(client.app, base_url=str(client.base_url), raise_server_exceptions=False)

    def ask() -> tuple[str, list[dict[str, object]]]:
        """The state of a new question, and what the log says about it."""
        caplog.clear()
        payload = dict(request_id=str(uuid4()), project_id=actor.project_id, question="Say READY")
        answer = asking.post("/v1/ask", json=payload, headers=CLI)
        assert (answer.status_code, answer.json()["code"], answer.json()["retryable"]) == (status, code, False)
        assert "the text of the question" not in "".join(caplog.messages)
        lines = [json.loads(line) for line in caplog.messages]
        if status == 500:
            assert lines[-1]["correlation_id"] == answer.json()["correlation_id"]
        receipt = client.get(f"/v1/ask/{payload['request_id']}", headers=CLI).json()
        assert receipt["code"] == (code if receipt["state"] == "UNAVAILABLE" else None), receipt
        return receipt["state"], lines

    state, lines = ask()
    assert state == "UNAVAILABLE" and [line["error"] for line in lines] == [f"builtins.{kind.__name__}"]

    # Closing it fails too. The first failure stays the answer, and the log names both.
    def not_closed(*_: object, **__: object) -> None:
        raise TypeError("the text of the question")

    monkeypatch.setattr(failure_log, "_written", {})
    monkeypatch.setattr(AskService, "stop", not_closed)
    state, lines = ask()
    assert state == "RUNNING"
    assert {(line["event"] == "ask_not_closed", line["error"]) for line in lines} == {
        (True, "builtins.TypeError"),
        (False, f"builtins.{kind.__name__}"),
    }


def test_http_browser_requires_csrf_before_inference(r1_task: dict[str, str], tmp_path: Path) -> None:
    actor, _ = initialize(r1_task, tmp_path)
    mocked, calls = transport(valid_frames())
    client = _client(r1_task)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    code = client.post("/v1/session/code", json={}, headers=CLI).json()["code"]
    origin = {"Origin": "http://127.0.0.1:8766"}
    paired = client.post("/v1/session/pair", json={"code": code}, headers=origin)
    csrf = paired.json()["csrf_token"]
    payload = dict(request_id=str(uuid4()), project_id=actor.project_id, question="Say READY")
    assert client.post("/v1/ask", json=payload, headers=origin).status_code == 403
    assert calls == []
    answer = client.post("/v1/ask", json=payload, headers={**origin, "X-Panestria-CSRF": csrf})
    assert answer.status_code == 200 and answer.json()["text"] == "READY"
    assert client.post("/v1/session/logout", json={}, headers={**origin, "X-Panestria-CSRF": csrf}).status_code == 200
    assert client.post("/v1/ask", json={**payload, "request_id": str(uuid4())}, headers=origin).status_code == 403


def test_http_cancel_closes_active_model_and_preserves_terminal(r1_task: dict[str, str], tmp_path: Path) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from panestria.inference.runtime import MODEL, MODEL_DIGEST

    actor, _ = initialize(r1_task, tmp_path)
    started = Event()
    calls = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.sleep(10)
        return httpx.Response(200, content="\n".join(json.dumps(frame) for frame in valid_frames()))

    client = _client(r1_task)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=httpx.MockTransport(handle), threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    payload = dict(request_id=str(uuid4()), project_id=actor.project_id, question="Say READY")
    with client, ThreadPoolExecutor(max_workers=1) as pool:
        responding = pool.submit(client.post, "/v1/ask", json=payload, headers=CLI)
        assert started.wait(3)
        cancel = client.post(f"/v1/ask/{payload['request_id']}/cancel", json={}, headers=CLI)
        assert cancel.status_code == 200 and cancel.json()["state"] == "CANCELLED"
        assert responding.result(timeout=3).status_code == 409
        receipt = client.get(f"/v1/ask/{payload['request_id']}", headers=CLI).json()
        assert receipt["state"] == "CANCELLED" and receipt["response_sha256"] is None
        recovered = client.post("/v1/ask", json={**payload, "request_id": str(uuid4())}, headers=CLI)
        assert recovered.status_code == 200 and recovered.json()["text"] == "READY"


def test_http_ledger_and_explicit_correction(r1_task: dict[str, str], tmp_path: Path) -> None:
    actor, _ = initialize(r1_task, tmp_path)
    mocked, _ = transport(valid_frames())
    client = _client(r1_task)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    payload = dict(request_id=str(uuid4()), project_id=actor.project_id, question="Say READY")
    answer = client.post("/v1/ask", json=payload, headers=CLI).json()
    ledger = client.get(f"/v1/ask/{payload['request_id']}/ledger", headers=CLI)
    assert ledger.status_code == 200
    records = ledger.json()["records"]
    assert sum(r["kind"] == "route" for r in records) == 1 and sum(r["kind"] == "outcome" for r in records) == 1
    assert {r["body"]["dimension"] for r in records if r["kind"] == "exposure"} == {
        "authorized",
        "accessible",
        "observed",
    }
    correction = dict(
        request_id=payload["request_id"],
        output_sha256=answer["response_sha256"],
        kind="explicit_text",
        body="Please use PostgreSQL",
        label="PRIVATE",
    )
    assert client.post("/v1/corrections", json={**correction, "approved": True}, headers=CLI).status_code == 422
    accepted = client.post("/v1/corrections", json=correction, headers=CLI)
    assert accepted.status_code == 201 and accepted.json()["correction_id"]
    assert (
        client.get(f"/v1/ask/{payload['request_id']}", headers=CLI).json()["response_sha256"]
        == answer["response_sha256"]
    )


def test_ask_receipt_uses_server_trace(r1_task: dict[str, str], tmp_path: Path) -> None:
    from panestria.api.tracing import TraceRequests
    from panestria.telemetry.tracing import Telemetry

    actor, _ = initialize(r1_task, tmp_path)
    mocked, _ = transport(valid_frames())
    client = _client(r1_task)
    telemetry = Telemetry()
    client.app.add_middleware(TraceRequests, telemetry=telemetry)
    mount_ask_api(
        client.app,
        AskApi(
            LocalProvider(Path("/synthetic"), transport=mocked, threads=MIN_MODEL_THREADS),
            lambda: HardwareProbe(ARCHIVE).collect(preset="omen-8gb"),
        ),
    )
    response = client.post(
        "/v1/ask",
        json={"request_id": str(uuid4()), "project_id": actor.project_id, "question": "Say READY"},
        headers={**CLI, "traceparent": f"00-{'ab' * 16}-{'cd' * 8}-01"},
    )
    assert response.status_code == 200
    assert response.json()["trace_id"] == response.headers["x-panestria-trace-id"]
    assert response.json()["trace_id"] != "ab" * 16
    telemetry.shutdown()
