"""Offline Ask uses the local provider only; cancellation closes the active stream."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, TypeVar

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from panestria.api.answer_stream import AnswerStream, LiveText, wants_events
from panestria.api.auth import (
    GoalApi,
    LoopbackDenied,
    authorized,
    error_body,
    no_input,
    read_capped_body,
    reauthorize_mutation,
)
from panestria.api.db import UNAVAILABLE, DatabaseUnavailable, may_pass, open_database, unavailable
from panestria.contracts.ask import AskSubmission, ProfileAskSubmission
from panestria.contracts.ask_observation import AskAnswer, AskCancellation, AskReceipt, ModelLoading
from panestria.contracts.hardware import Accelerator, HardwareManifest, HostCapacity
from panestria.contracts.inference import InferenceResult, InferenceUnavailable
from panestria.contracts.style import StyleProfile
from panestria.failure_log import report
from panestria.inference.local import LocalProvider
from panestria.kernel.ask import AskService, PreparedAsk
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.uow import UnitOfWork
from panestria.memory.context import ContextCompiler
from panestria.memory.presentation import present
from panestria.resources.admission import RuntimeGovernor, admit
from panestria.resources.hardware import ProbeUnavailable

T = TypeVar("T")
router = APIRouter()
_SERVICE = AskService()
_LOAD_SECONDS = 30.0
_LOADED_GIB = 1.5  # What the loaded model takes from the free memory. Measured: 0.9 to 1.3.


@dataclass
class AskApi:
    provider: LocalProvider
    probe: Callable[[], HardwareManifest | HostCapacity]
    governor: RuntimeGovernor = field(default_factory=RuntimeGovernor)
    active: dict[str, asyncio.Task[InferenceResult]] = field(default_factory=dict)
    include_charter: bool = False
    lossless_presentation: bool = False
    pin_model_manifest: bool = False
    require_ac_power: bool = False
    allow_battery: bool = False
    # The app runs without a model, and each question gets this code. See ``admission.local_model_refusal``.
    refusal: str | None = None
    # The graphics card at this moment. Only for a provider that uses it.
    card: Callable[[], Accelerator | None] = lambda: None
    loading: asyncio.Task[None] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.provider, LocalProvider):
            raise TypeError("Ask requires the registered local provider")
        if type(self.include_charter) is not bool:
            raise TypeError("invalid_context_renderer")
        if type(self.lossless_presentation) is not bool:
            raise TypeError("invalid_presentation_setting")
        if type(self.pin_model_manifest) is not bool:
            raise TypeError("invalid_model_manifest_setting")
        if type(self.require_ac_power) is not bool or type(self.allow_battery) is not bool:
            raise TypeError("invalid_power_setting")

    def load_early(self) -> bool:
        """Begin to load the model for a question that will probably follow. False if somebody uses it already."""
        ticket = self.governor.begin_loading() if self.refusal is None else None
        if ticket is None:
            return False
        self.loading = asyncio.create_task(self._load(ticket))
        return True

    async def _load(self, ticket: str) -> None:
        try:
            async with asyncio.timeout(_LOAD_SECONDS):
                if await self.provider.is_loaded():
                    # It only stays longer. The next question may be like the last one, which it still knows.
                    await self.require_capacity(0)
                    await self.provider.load(None, _LOAD_SECONDS)
                    return
                # The question has to find room beside the loaded model, or it would fail because of the head start.
                await self.require_capacity(0, spare_gib=_LOADED_GIB)
                # An ordinary question begins with the same rules, and with the charter if that is on.
                rules = ContextCompiler(include_charter=self.include_charter).render("", [])
                await self.provider.load(rules, _LOAD_SECONDS)
        except Exception:
            pass  # Nobody waits for this. A question tries again and says what is wrong.
        finally:
            self.governor.release(ticket)

    async def _is_on_card(self) -> bool:
        try:
            return await self.provider.is_on_card()
        except InferenceUnavailable:  # The question itself says what is wrong.
            return False

    async def require_capacity(
        self,
        wait_seconds: float = 5.0,
        still_wanted: Callable[[], Awaitable[None]] | None = None,
        *,
        spare_gib: float = 0.0,
        on_card: bool = True,
    ) -> None:
        """Wait until the computer has room for the model. ``still_wanted`` may raise between two looks.

        ``on_card``: False for work that runs on the processor also if questions use the graphics card.
        """
        if self.refusal is not None:
            raise InferenceUnavailable(self.refusal)
        deadline = time.monotonic() + wait_seconds
        while True:
            # A model that is there already has its room, and would otherwise count as another program's.
            needs_card, lost = on_card and self.provider.gpu and not await self._is_on_card(), False
            snapshot = await asyncio.to_thread(self.probe)
            if needs_card:
                card = await asyncio.to_thread(self.card)
                snapshot, lost = snapshot.model_copy(update={"accelerators": (card,) if card else ()}), card is None
            admission = admit(
                snapshot,
                gpu=needs_card,
                require_ac_power=self.require_ac_power,
                allow_battery=self.allow_battery,
                spare_gib=spare_gib,
            )
            if admission.decision == "PERMIT":
                return
            if admission.decision == "UNAVAILABLE" or time.monotonic() >= deadline:
                # With a driver that was updated while the server runs, no program that is closed can help.
                broken = lost and admission.reasons == ("gpu_pressure_or_unknown",)
                raise InferenceUnavailable("gpu_initialization_unavailable" if broken else admission.reasons[0])
            if still_wanted is not None:
                await still_wanted()
            await asyncio.sleep(0.2)


async def _configured(request: Request) -> tuple[GoalApi, AskApi, Actor]:
    api, ask = getattr(request.app.state, "goal_api", None), getattr(request.app.state, "ask_api", None)
    if not isinstance(api, GoalApi) or not isinstance(ask, AskApi):
        raise LoopbackDenied("ask_not_configured", 503)
    return api, ask, await authorized(request, api)


def _transaction(request: Request, api: GoalApi, operation: Callable[[UnitOfWork], T], *, auth: bool = True) -> T:
    try:
        with open_database(api.database_url) as connection:
            if auth:
                reauthorize_mutation(request, api, connection)
            return operation(UnitOfWork(connection))
    except UNAVAILABLE as exc:
        raise unavailable(exc) from None


def _status(code: str) -> int:
    return {"not_found": 404, "idempotency_conflict": 409, "unauthorized": 401, "csrf_denied": 403}.get(code, 422)


@router.post(
    "/v1/ask",
    responses={
        200: {
            "model": AskAnswer,
            "description": "The complete answer. With `Accept: text/event-stream`, events as soon as there is text: "
            'a `text` with `{"text": "..."}` for each new part, and at the end one `answer` with the complete answer, '
            "or one `error` with an error body. A stream without one of these two is incomplete. A request that ends "
            "before there is any text gets the ordinary reply.",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": AskSubmission.model_json_schema()}},
        }
    },
)
async def ask_question(request: Request) -> Response:
    ask = getattr(request.app.state, "ask_api", None)
    service = AskService(include_charter=True) if isinstance(ask, AskApi) and ask.include_charter else _SERVICE
    if wants_events(request):
        live = LiveText()
        return AnswerStream(live, lambda: _execute_ask(request, service, AskSubmission, live))
    return await _execute_ask(request, service, AskSubmission)


@router.get("/v2/ask/status")
async def profile_ask_status(request: Request) -> JSONResponse:
    """Configured scope only: never read a key/profile or qualify inference readiness."""
    from panestria.api.routes.profiles import ProfileApi

    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    try:
        _, _, actor = await _configured(request)
        profiles = getattr(request.app.state, "profile_api", None)
        if not isinstance(profiles, ProfileApi):
            raise LoopbackDenied("profile_not_configured", 503)
        profiles.vault._enabled()
        return JSONResponse(
            {
                "schema_version": 2,
                "owner_id": actor.owner_id,
                "project_id": actor.project_id,
                "profiles": "EXPLICITLY_ENABLED",
                "privacy_label": "RESTRICTED",
                "offline": True,
                "cloud_fallback": "NONE",
                "readiness": "KEY_MODEL_CHECKED_PER_REQUEST",
                "assistant_charter": "SHARED_DATA_FREE_V1"
                if getattr(request.app.state.ask_api, "include_charter", False)
                else "PROFILE_RENDERER_ONLY",
            },
            headers=headers,
        )
    except LoopbackDenied as exc:
        return JSONResponse(error_body(exc.code), status_code=exc.status_code, headers=headers)
    except KernelDenied as exc:
        return JSONResponse(error_body(exc.code), status_code=503, headers=headers)


@router.post("/v2/ask")
async def profile_ask_question(request: Request) -> JSONResponse:
    from panestria.api.routes.profiles import ProfileApi
    from panestria.memory.profile import ProfileContext

    profiles = getattr(request.app.state, "profile_api", None)
    if not isinstance(profiles, ProfileApi):
        return JSONResponse(status_code=503, content=error_body("profile_not_configured"))
    response = await _execute_ask(
        request,
        AskService(
            profile_context=ProfileContext(profiles.vault),
            include_charter=getattr(getattr(request.app.state, "ask_api", None), "include_charter", False),
        ),
        ProfileAskSubmission,
    )
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
    return response


async def _to_its_end(work: Coroutine[Any, Any, None]) -> None:
    """Wait for this also while someone cancels the waiting task, and let the cancellation go on afterwards."""
    task, cancelled = asyncio.ensure_future(work), False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError()


async def _execute_ask(
    request: Request, service: AskService, submission_type: type[AskSubmission], live: LiveText | None = None
) -> JSONResponse:
    """``live`` gets the text while the model writes it. The reply is the same with and without it."""
    prepared: PreparedAsk | None = None
    ticket, model_task = None, None
    client_disconnected = False

    async def still_connected() -> None:
        nonlocal client_disconnected
        if await request.is_disconnected():
            client_disconnected = True
            raise asyncio.CancelledError()

    async def record_end(code: str, *, cancelled: bool = False) -> None:
        """Stop the model, then record why there is no answer."""

        async def end() -> None:
            if model_task:
                if not model_task.cancelling():  # A second time would interrupt its own cleaning up.
                    model_task.cancel()
                await asyncio.gather(model_task, return_exceptions=True)
            if prepared:
                request_id = prepared.submission.request_id
                stop = partial(service.stop, actor=actor, request_id=request_id, cancelled=cancelled, code=code)
                await asyncio.to_thread(_transaction, request, api, stop, auth=False)

        # Both this function and the response look for a client that has gone, and the second one to notice it cancels
        # while the first one cleans up. Without its end, the question would count as running for good.
        await _to_its_end(end())

    async def close_after_failure(code: str) -> None:
        """An accepted question must not stay open. The answer is about the failure, whatever happens here."""
        try:
            await record_end(code)
        except DatabaseUnavailable:
            pass  # Retain the durable admission for deadline reconciliation.
        except Exception as exc:
            report("ask_not_closed", exc)

    try:
        api, ask, actor = await _configured(request)
        if ask.pin_model_manifest and ask.refusal is None:
            if ask.provider.model_manifest is None:
                raise InferenceUnavailable("model_manifest_unavailable")
            service = AskService(
                profile_context=service.profile_context,
                include_charter=service.compiler.include_charter,
                model_manifest=ask.provider.model_manifest,
            )
        raw = await read_capped_body(request)
        if isinstance(raw, JSONResponse):
            return raw
        try:
            submission = submission_type.model_validate_json(raw)
        except ValidationError:
            return JSONResponse(status_code=422, content=error_body("invalid_ask"))
        prepared = await asyncio.to_thread(_transaction, request, api, lambda u: service.prepare(u, actor, submission))
        until = time.monotonic() + submission.deadline_seconds  # It counts while the model is loading, too.

        async def still_wanted() -> None:
            # Not asyncio.timeout: is_disconnected can swallow its cancellation, and the question would wait on.
            if time.monotonic() >= until:
                raise InferenceUnavailable("queued_deadline_exceeded")
            await still_connected()

        ticket = await ask.governor.acquire(
            wait_seconds=min(5.0, submission.deadline_seconds), still_wanted=still_wanted
        )
        await ask.require_capacity(min(5.0, submission.deadline_seconds), still_connected)
        inference = await asyncio.to_thread(_transaction, request, api, lambda u: service.claim(u, actor, prepared))
        inference = ask.provider.within_deadline(inference)
        model_task = asyncio.create_task(
            ask.provider.agenerate(inference, live.add) if live else ask.provider.agenerate(inference)
        )
        ask.active[submission.request_id] = model_task
        while not model_task.done():
            # The first text goes out at once, and then all new text about every 0.1 s.
            awaited: set[asyncio.Future[Any]] = {model_task}
            if live and not live.begun.done():
                awaited.add(live.begun)
            await asyncio.wait(awaited, timeout=0.1, return_when=asyncio.FIRST_COMPLETED)
            if not model_task.done() and await request.is_disconnected():
                client_disconnected = True
                model_task.cancel()
                raise asyncio.CancelledError()
            if live and not model_task.done():
                try:
                    await live.allow(request, api)
                except BaseException:  # Usually the session has ended. The model stops before anything else happens.
                    model_task.cancel()
                    await asyncio.gather(model_task, return_exceptions=True)
                    raise
        result = await model_task

        def finish(uow: UnitOfWork) -> InferenceResult:
            published, observation = result, None
            # Expired qualification, locked keys, withdrawal or changed selected
            # content also fences publication after the actual model has returned.
            if prepared is not None and prepared.profile is not None:
                if service.profile_context is None:
                    raise KernelDenied("profile_disabled")
                selected = service.profile_context.revalidate(uow, actor, prepared.profile)
                if ask.lossless_presentation and selected.request.purpose == "STRUCTURED_RESPONSE_STYLE":
                    fields = json.loads(selected.content.get_secret_value())["fields"]
                    layout = present(
                        result.text,
                        StyleProfile.model_validate_json(fields["communication"]),
                        complete=result.finish_reason == "stop",
                    )
                    published, observation = replace(result, text=layout.text), layout.observation
            service.finish(uow, actor, submission.request_id, published, presentation=observation)
            return published

        result = await asyncio.to_thread(_transaction, request, api, finish)
        receipt = await asyncio.to_thread(
            _transaction, request, api, lambda u: service.receipt(u, actor, submission.request_id)
        )
        version = {"schema_version": 2} if isinstance(submission, ProfileAskSubmission) else {}
        return JSONResponse(status_code=200, content={**receipt, **version, "text": result.text})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        code = exc.code
        if code == "request_already_admitted":
            receipt = await asyncio.to_thread(
                _transaction, request, api, lambda u: service.receipt(u, actor, submission.request_id)
            )
            version = {"schema_version": 2} if isinstance(submission, ProfileAskSubmission) else {}
            return JSONResponse(status_code=200, content={**receipt, **version, "replayed_receipt": True})
        await record_end(code)
        return JSONResponse(status_code=_status(exc.code), content=error_body(exc.code))
    except InferenceUnavailable as exc:
        await record_end(exc.code)
        return JSONResponse(status_code=503, content=error_body(exc.code))
    except (DatabaseUnavailable, ProbeUnavailable, OSError) as exc:
        unavailable(exc, "ask_resource_unavailable")
        if not isinstance(exc, DatabaseUnavailable):
            await close_after_failure("database_or_resource_unavailable")
        # Once the question is accepted, the same request only gets its receipt.
        again = prepared is None and may_pass(exc)
        return JSONResponse(status_code=503, content=error_body("database_or_resource_unavailable", retryable=again))
    except Exception as exc:
        if prepared is None:
            raise
        try:
            await close_after_failure("internal_error")  # Whatever the kind of ``exc``, this fault is not the client's.
        finally:  # Also if the client leaves meanwhile.
            raise RuntimeError("ask_failed") from exc
    except asyncio.CancelledError:
        await record_end("request_cancelled", cancelled=True)
        current = asyncio.current_task()
        if not client_disconnected and current is not None and current.cancelling() == 0:
            return JSONResponse(status_code=409, content=error_body("ask_cancelled"))
        raise
    finally:
        if prepared:
            ask.active.pop(prepared.submission.request_id, None)
        if ticket:
            ask.governor.release(ticket)


@router.get("/v1/ask/{request_id}", responses={200: {"model": AskReceipt}})
async def ask_receipt(request_id: str, request: Request) -> JSONResponse:
    try:
        api, _ask, actor = await _configured(request)
        receipt = await asyncio.to_thread(_transaction, request, api, lambda u: _SERVICE.receipt(u, actor, request_id))
        return JSONResponse(status_code=200, content=receipt)
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_status(exc.code), content=error_body(exc.code))
    except DatabaseUnavailable:
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))


@router.post("/v1/ask/load", responses={200: {"model": ModelLoading}}, dependencies=[Depends(no_input)])
async def load_model(request: Request) -> JSONResponse:
    """The owner begins to write a question. Load the model now, so that the answer comes sooner."""
    try:
        api, ask, _ = await _configured(request)
        await asyncio.to_thread(_transaction, request, api, lambda _: None)  # The checks of a mutation.
        return JSONResponse(content={"state": "LOADING" if ask.load_early() else "IN_USE"})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_status(exc.code), content=error_body(exc.code))
    except DatabaseUnavailable:
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))


@router.post("/v1/ask/{request_id}/cancel", responses={200: {"model": AskCancellation}})
async def cancel_ask(request_id: str, request: Request) -> JSONResponse:
    try:
        api, ask, actor = await _configured(request)
        raw = await read_capped_body(request)
        if isinstance(raw, JSONResponse):
            return raw
        try:
            valid = json.loads(raw) == {}
        except ValueError:
            valid = False
        if not valid:
            return JSONResponse(status_code=422, content=error_body("invalid_cancel"))
        state = await asyncio.to_thread(
            _transaction,
            request,
            api,
            lambda u: _SERVICE.stop(
                u,
                actor,
                request_id,
                cancelled=True,
                code="owner_cancelled",
            ),
        )
        if state == "CANCELLED" and (active := ask.active.get(request_id)):
            active.cancel()
        return JSONResponse(status_code=200, content={"request_id": request_id, "state": state})
    except LoopbackDenied as exc:
        return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
    except KernelDenied as exc:
        return JSONResponse(status_code=_status(exc.code), content=error_body(exc.code))
    except DatabaseUnavailable:
        return JSONResponse(status_code=503, content=error_body("database_unavailable"))
