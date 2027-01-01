"""Supported local Ask lifecycle, separate from the historical R0 synthetic server."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import resource
import signal
import socket
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

import psycopg
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from panestria.api.app import Activity, AppProfile, Ask, Browser, Feature, Profiles, build_app, scope_dependencies
from panestria.api.auth import GoalApi, LoopbackDenied, authorized, error_body
from panestria.api.db import UNAVAILABLE, DatabaseUnavailable, open_database, unavailable
from panestria.api.local_protocol import LocalHttpProtocol
from panestria.api.local_web import LocalWeb
from panestria.api.routes.ask import AskApi
from panestria.api.routes.profiles import ProfileApi
from panestria.api.serving import owned_socket
from panestria.api.serving import server_config as server_config  # Re-exported for existing callers.
from panestria.api.sessions import BrowserAccess, SessionScope
from panestria.assets import skills_archive
from panestria.config import Settings, ValidatedSettings
from panestria.config_activity import ActivitySettings
from panestria.config_local import LocalApplicationRejected, LocalApplicationSettings, load_local_settings
from panestria.contracts.hardware import HardwareManifest
from panestria.contracts.inference import InferenceUnavailable
from panestria.contracts.policy import PolicyContext
from panestria.fsutil import make_private_folders
from panestria.inference import graphics_card
from panestria.inference.local import LocalProvider
from panestria.inference.runtime import ModelRuntime, threads_for
from panestria.inference.shared import ModelShare
from panestria.kernel.ask import AskService
from panestria.kernel.errors import KernelDenied
from panestria.kernel.goals import Actor
from panestria.kernel.local_setup import ask_policy
from panestria.kernel.sessions import SessionService
from panestria.kernel.uow import UnitOfWork
from panestria.resources.admission import PASSING_REASONS, admit, local_model_refusal, on_volumes
from panestria.resources.hardware import HardwareProbe, ProbeUnavailable, read_host_capacity
from panestria.resources.primary import PrimaryLease

SCHEMA_HEAD = "0048_phone_reads_agents"
_LATE_SECONDS = 10.0  # A server that runs ends each question much sooner than this after its deadline.


def _require_schema(c: psycopg.Connection[Any]) -> None:
    if c.execute("SELECT version_num FROM alembic_version").fetchall() != [(SCHEMA_HEAD,)]:
        raise KernelDenied("local_schema_migration_required")


def require_schema(settings: ValidatedSettings) -> None:
    with open_database(settings.database_url.get_secret_value()) as c:
        _require_schema(c)


def require_setup(settings: ValidatedSettings, actor: Actor, *, accept_successor: bool = False) -> PolicyContext:
    """The current schema and the policy Ask runs under (``local_setup.ask_policy``)."""
    with open_database(settings.database_url.get_secret_value()) as c:
        _require_schema(c)
        return ask_policy(UnitOfWork(c), actor, accept_successor=accept_successor)


def end_lost_questions(settings: ValidatedSettings, actor: Actor) -> float:
    """End the questions that a server left without an answer when it was killed. Each gets its event, like every other.

    Another server, also on another computer, may still work on a question until its deadline. So only those that are
    long past it are lost. Returns the seconds until the next look, or 0 if no question is without an answer.
    """
    later = []
    try:
        with open_database(settings.database_url.get_secret_value()) as c:
            uow, service = UnitOfWork(c), AskService()
            for identity, seconds in service.unfinished(uow, actor).items():
                if seconds > -_LATE_SECONDS:
                    later.append(seconds + _LATE_SECONDS)
                    continue
                try:
                    with c.transaction():
                        service.stop(uow, actor, identity, cancelled=False, code="server_stopped_before_answer")
                except (KernelDenied, psycopg.Error):  # Somebody holds a lock on it. The others do not wait for that.
                    later.append(_LATE_SECONDS)
    except (DatabaseUnavailable, psycopg.Error):
        return _LATE_SECONDS
    return min(later, default=0.0)


def notice(what: str, code: str) -> None:
    print(json.dumps({"notice": what, "code": code}), file=sys.stderr, flush=True)


def owned_listener(config: LocalApplicationSettings) -> socket.socket:
    return owned_socket(config.bind_host, config.bind_port)


@dataclass(frozen=True)
class AskRuntime:
    """The owned model, its provider and the Ask API for one local configuration."""

    actor: Actor
    model: ModelRuntime
    provider: LocalProvider
    ask: AskApi
    # What the server's start is admitted on: the pinned probe, in a process of its own.
    observe_start: Callable[[], HardwareManifest]
    card_problem: str | None = None  # The owner wants the graphics card, and it cannot be used.

    @classmethod
    def create(cls, config: LocalApplicationSettings) -> AskRuntime:
        refusal = local_model_refusal()
        # If the card cannot be used, for example after an update of its driver, the model runs on the processor, and
        # the start, the status and doctor say so. Without that, one update would take the whole page away.
        wanted = config.graphics_card is True and refusal is None
        card_problem = graphics_card.problem() if wanted else None
        gpu = wanted and card_problem is None
        model = ModelRuntime(
            config.model_cache,
            config.runtime_directory / "model",
            gpu=gpu,
            preserve_existing=True,
            threads=threads_for(),
        )
        provider = LocalProvider(model.socket_path, gpu=gpu, threads=model.threads)
        probe = HardwareProbe(skills_archive())
        volumes = (config.runtime_directory, config.model_cache)

        # Disk is admitted on the volumes that Ask uses. Each Ask reads the current state directly.
        ask = AskApi(
            provider,
            lambda: on_volumes(read_host_capacity(), volumes),
            include_charter=config.assistant_charter,
            lossless_presentation=config.lossless_presentation,
            pin_model_manifest=config.pin_model_manifest,
            require_ac_power=config.require_ac_power,
            allow_battery=config.allow_battery,
            refusal=refusal,
            card=graphics_card.seen,
        )
        actor = Actor(str(config.owner_id), str(config.project_id))
        return cls(actor, model, provider, ask, lambda: on_volumes(probe.collect_cpu(), volumes), card_problem)

    def lifecycle(
        self,
        config: LocalApplicationSettings,
        settings: ValidatedSettings,
        api: GoalApi,
        *,
        profiles_enabled: bool = False,
        scope: tuple[SessionScope, ...] = (),
        accept_successor_policy: bool = False,
    ) -> LocalAskRuntime:
        return LocalAskRuntime(
            config,
            settings,
            self.actor,
            api,
            self.model,
            self.provider,
            self.ask,
            self.observe_start,
            profiles_enabled=profiles_enabled,
            scope=scope,
            accept_successor_policy=accept_successor_policy,
            card_problem=self.card_problem,
        )


def local_profile(
    config: LocalApplicationSettings,
    settings: ValidatedSettings,
    token: str,
    *,
    profiles: ProfileApi | None = None,
    mission_assets: Path | None = None,
) -> AppProfile:
    """Offline Ask with its owned model; the Ask page or Mission Control, never both."""
    if mission_assets is not None and (profiles is not None or config.bind_host != "127.0.0.1"):
        raise LocalApplicationRejected("mission_ask_scope_unavailable")
    runtime = AskRuntime.create(config)
    actor = runtime.actor
    # Scope without exposing unrelated synthetic goal/merge/tool routes.
    api = GoalApi(token, actor.owner_id, actor.project_id, settings.database_url.get_secret_value())
    features: list[Feature] = [Activity(), Ask(runtime.ask)]
    if profiles is not None:
        features.append(Profiles(profiles))
    if mission_assets is None:
        session_secret = hmac.digest(token.encode(), b"panestria.local-browser-session.v1", hashlib.sha256)
        access = BrowserAccess(config.origin, SessionService(session_secret), api.database_url)
        features += [Browser(access), LocalWeb()]
    else:
        from panestria.api.mission_web import MissionControl

        observation = ActivitySettings(
            schema_version=1,
            owner_id=config.owner_id,
            project_id=config.project_id,
            bind_port=config.bind_port,
            token_file=config.token_file,
        )
        features.append(MissionControl(observation, token, mission_assets, offline_ask=True))
    features.append(runtime.lifecycle(config, settings, api, profiles_enabled=profiles is not None))
    return AppProfile(settings, api, tuple(features))


def build_local_app(
    config: LocalApplicationSettings,
    settings: ValidatedSettings,
    token: str,
    *,
    profiles: ProfileApi | None = None,
    mission_assets: Path | None = None,
) -> FastAPI:
    return build_app(local_profile(config, settings, token, profiles=profiles, mission_assets=mission_assets))


@dataclass(frozen=True)
class LocalAskRuntime:
    """The owned model's lifecycle, if this computer can run one, and ``/v1/local/status``.

    Mount it last: it wraps every lifespan.
    """

    config: LocalApplicationSettings
    settings: ValidatedSettings
    actor: Actor
    api: GoalApi = field(repr=False)
    model: ModelRuntime
    provider: LocalProvider
    ask: AskApi
    observe_start: Callable[[], HardwareManifest]
    profiles_enabled: bool = False
    scope: tuple[SessionScope, ...] = ()
    # The owner app: Ask also runs under an owner-applied successor policy (``local_setup.ask_policy``).
    accept_successor_policy: bool = False
    card_problem: str | None = None

    def mount(self, app: FastAPI) -> None:
        config, settings, actor, api = self.config, self.settings, self.actor, self.api
        model, provider, ask = self.model, self.provider, self.ask
        profiles_enabled, successor = self.profiles_enabled, self.accept_successor_policy
        app.state.local_model = model
        app.state.local_failure = None
        if ask.refusal is None:  # Ask answers only while the owned model's socket does.
            app.state.health.require(model_socket=model.socket_path)
        # The model has one lock for all installations of this user. This one says that this installation's server runs.
        running = PrimaryLease(config.runtime_directory)
        base_lifespan = app.router.lifespan_context
        cleaning: list[asyncio.Task[None]] = []

        async def clean_up() -> None:
            while seconds := await asyncio.to_thread(end_lost_questions, settings, actor):
                await asyncio.sleep(seconds)

        async def start_model() -> None:
            # Every Ask is admitted by the same rules again, on the state at that moment.
            admission = admit(
                await asyncio.to_thread(self.observe_start),
                gpu=False,
                require_ac_power=config.require_ac_power,
                allow_battery=config.allow_battery,
            )
            if admission.decision != "PERMIT":
                if admission.reasons[0] not in PASSING_REASONS:
                    raise InferenceUnavailable(admission.reasons[0])
                notice("ask_waits", admission.reasons[0])
            if self.card_problem is not None:
                notice("graphics_card_not_used", self.card_problem)
            await asyncio.to_thread(model.start)
            if config.pin_model_manifest:
                descriptor = await asyncio.to_thread(model.describe_manifest)
                provider.bind_manifest(descriptor, model.require_first_engine)

        @asynccontextmanager
        async def lifespan(application: FastAPI) -> AsyncIterator[None]:
            try:
                await asyncio.to_thread(require_setup, settings, actor, accept_successor=successor)
                make_private_folders(config.runtime_directory)
                info = config.runtime_directory.stat()
                if config.runtime_directory.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
                    raise LocalApplicationRejected("local_runtime_directory_not_private")
                # Another server may have it. If there is a model, that one says why this server cannot start.
                with suppress(InferenceUnavailable) if ask.refusal is None else nullcontext():
                    running.acquire()
                if ask.refusal is None:
                    await start_model()
                else:
                    notice("ask_is_off", ask.refusal)
                # Plans and research ask through here too. They never run on battery, and always on the processor.
                room = partial(replace(ask, allow_battery=False).require_capacity, on_card=False)
                share = ModelShare(model, ask.governor, room)
                async with base_lifespan(application), share.open() if ask.refusal is None else nullcontext():
                    cleaning.append(asyncio.create_task(clean_up()))  # A lock or an error there stops no start.
                    ask.load_early()
                    yield
            except (KernelDenied, InferenceUnavailable, LocalApplicationRejected) as exc:
                app.state.local_failure = exc.code
                raise
            except (psycopg.Error, DatabaseUnavailable):
                app.state.local_failure = "database_unavailable"
                raise LocalApplicationRejected("database_unavailable") from None
            except (OSError, ProbeUnavailable):
                app.state.local_failure = "local_runtime_unavailable"
                raise LocalApplicationRejected("local_runtime_unavailable") from None
            finally:
                ask.governor.stop_admissions()
                active: list[asyncio.Task[Any]] = [
                    *ask.active.values(),
                    *cleaning,
                    *([ask.loading] if ask.loading else []),
                ]
                for task in active:
                    task.cancel()
                await asyncio.gather(*active, return_exceptions=True)
                try:
                    await asyncio.to_thread(model.stop)
                except InferenceUnavailable:
                    app.state.local_failure = "local_owned_runtime_cleanup_failed"
                running.release()
                app.state.health.shutdown()

        app.router.lifespan_context = lifespan

        @app.get("/v1/local/status", dependencies=scope_dependencies(self.scope))
        async def status(request: Request) -> JSONResponse:
            try:
                await authorized(request, api)
                policy = await asyncio.to_thread(require_setup, settings, actor, accept_successor=successor)
                return JSONResponse(
                    content={
                        "schema_version": 1,
                        "owner_id": actor.owner_id,
                        "project_id": actor.project_id,
                        "policy_ref": f"project-policy:{policy.version}:{policy.sha256()}",
                        "trust_profile": policy.trust.profile,
                        "runtime_certified": False,
                        "model_socket_present": model.socket_path.is_socket(),
                        "model_refusal": ask.refusal,
                        "graphics_card": "ENABLED" if provider.gpu else self.card_problem or "DISABLED",
                        "model_catalog": "checked_per_inference",
                        "admission": ask.governor.status(),
                        "profiles": "EXPLICITLY_ENABLED" if profiles_enabled else "DISABLED",
                        "assistant_charter": "SHARED_DATA_FREE_V1" if config.assistant_charter else "LEGACY_CONTEXT",
                        "lossless_presentation": "STRUCTURED_PROFILE_ONLY"
                        if config.lossless_presentation
                        else "DISABLED",
                        "model_manifest": provider.model_manifest.model_dump(mode="json")
                        if config.pin_model_manifest and provider.model_manifest is not None
                        else None,
                        "cloud_routes": "UNMOUNTED",
                        "resource_headroom": "rechecked_per_inference",
                        "power_admission": "AC_REQUIRED"
                        if config.require_ac_power
                        else "BATTERY_ALLOWED"
                        if config.allow_battery
                        else "UNKNOWN_ALLOWED",
                        "release_gate": "NOT_EVALUATED",
                    }
                )
            except LoopbackDenied as exc:
                return JSONResponse(status_code=exc.status_code, content=error_body(exc.code))
            except KernelDenied as exc:
                return JSONResponse(status_code=503, content=error_body(exc.code))
            except UNAVAILABLE as exc:
                unavailable(exc)
                return JSONResponse(status_code=503, content=error_body("database_unavailable"))


def serve_local(path: Path, *, profiles: ProfileApi | None = None, mission_assets: Path | None = None) -> None:
    config, token = load_local_settings(path)
    settings = Settings(
        database_url=os.environ.get("PANESTRIA_DATABASE_URL", ""),
        bind_host=config.bind_host,
        bind_port=config.bind_port,
    ).validate_profile()
    # No personal prompt, key or token can be included in a core dump.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    listener = owned_listener(config)
    app = None
    try:
        app = build_local_app(
            config, settings, token.get_secret_value(), profiles=profiles, mission_assets=mission_assets
        )
        run_owned(app, listener, {"schema_version": 1, "status": "STARTING", "origin": config.origin})
    finally:
        listener.close()
        if app is not None:
            app.state.health.shutdown()


@contextmanager
def _closed_terminal_ends(server: uvicorn.Server) -> Iterator[None]:
    """Whoever closes the window of the server ends it like Ctrl+C. Otherwise its model would stay."""
    # A program that `nohup` has started ignores this signal, and shall go on.
    if threading.current_thread() is not threading.main_thread() or signal.getsignal(signal.SIGHUP) == signal.SIG_IGN:
        yield
        return
    before = signal.signal(signal.SIGHUP, server.handle_exit)
    try:
        yield
    finally:
        signal.signal(signal.SIGHUP, before)


class _TerminalServer(uvicorn.Server):
    """Says in a terminal when the server answers. A program that starts it gets the announcement at the start."""

    def __init__(self, config: uvicorn.Config, origin: str) -> None:
        super().__init__(config)
        self.origin = origin

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if self.started and not self.should_exit:  # Ctrl+C during the start lets the start finish.
            said = f"Panestria runs at {self.origin} until you press Ctrl+C or close this window.\n"
            with suppress(OSError):  # A terminal that is gone does not end a server that was told to stay.
                os.write(sys.stdout.fileno(), said.encode())


def run_owned(
    app: FastAPI,
    listener: socket.socket,
    announcement: dict[str, Any],
    *,
    http: type[LocalHttpProtocol] = LocalHttpProtocol,
) -> None:
    """Serve an app with a ``LocalAskRuntime`` on its owned listener until stopped.

    A startup or shutdown failure raises with the runtime's fixed reason.
    """
    server = uvicorn.Server(server_config(app, http=http))
    if sys.stdout and sys.stdout.isatty():
        server = _TerminalServer(server.config, announcement["origin"])
        print("Panestria is starting.", flush=True)
    else:
        print(json.dumps(announcement), flush=True)
    try:
        with _closed_terminal_ends(server):
            server.run(sockets=[listener])
    except SystemExit:
        raise LocalApplicationRejected(app.state.local_failure or "local_startup_failed") from None
    if app.state.local_failure:
        raise LocalApplicationRejected(app.state.local_failure)
    if not server.started:
        raise LocalApplicationRejected("local_startup_failed")
