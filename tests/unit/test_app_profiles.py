"""Golden surface of every product server mode.

Each mode is built through the same public builder its server uses, without a
database, model or network. The snapshot records, per mode:

- routes in registration order (hidden ones marked), middleware order and the
  ``app.state`` slots the mounts set;
- the browser session scope: cookie namespace, cookie name, lifetime and a
  fingerprint of the derived session key, so two modes that share a key show
  the same fingerprint;
- what a fixed set of probe requests receives (status, error code, headers),
  plus the bearer-authenticated Mission Control capabilities;
- the operations and component schemas the mode would publish in OpenAPI;
- the dependencies its readiness requires (``/readyz`` checks the rest as not enabled).

A deliberate surface change regenerates the file and shows up in review:

    UPDATE_GOLDEN=1 uv run pytest tests/unit/test_app_profiles.py
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from panestria.api.security import _SECURITY_HEADERS
from panestria.api.sessions import SESSION_SCOPES, BrowserAccess, BrowserScopes
from server_modes_support import SERVER_MODES, TOKEN, Env, flat_routes, mode_origin, server_modes_env

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests/fixtures/golden/app-profiles-v1.json"

OWNER = "00000000-0000-4000-8000-0000000000a1"
PROJECT = "00000000-0000-4000-8000-0000000000a2"
DSN = "postgresql://panestria_synthetic:placeholder-not-a-secret@127.0.0.1:1/panestria_synthetic"
GOAL = "00000000-0000-4000-8000-0000000000a3"
FOREIGN_ORIGIN = "http://foreign.invalid"
_VOLATILE_HEADERS = {"date", "content-length"}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    return server_modes_env(tmp_path.resolve(), monkeypatch, dsn=DSN, owner=OWNER, project=PROJECT)


def _state(app: FastAPI) -> dict[str, str]:
    described = {}
    for key, value in sorted(app.state._state.items()):
        if isinstance(value, bool) or value is None:
            described[key] = repr(value)
        else:
            described[key] = type(value).__name__
    return described


def _browser(app: FastAPI) -> dict[str, Any] | None:
    scopes = getattr(app.state, "browser_scopes", None)
    if isinstance(scopes, BrowserScopes):
        return {"scopes": [_session(access) for access in scopes]}
    access = getattr(app.state, "browser_access", None)
    if not isinstance(access, BrowserAccess):
        return None
    return _session(access)


def _session(access: BrowserAccess) -> dict[str, Any]:
    return {
        "namespace": access.namespace,
        "cookie_name": access.cookie_name,
        "session_seconds": access.session_seconds,
        "secure": access.secure,
        "key_fingerprint": hashlib.sha256(access.service._secret).hexdigest()[:16],
    }


def _response(response: Any) -> dict[str, Any]:
    described: dict[str, Any] = {"status": response.status_code}
    if response.headers.get("content-type", "").startswith("application/json"):
        body = response.json()
        if isinstance(body, dict) and "code" in body:
            described["code"] = body["code"]
    headers = {k: v for k, v in sorted(response.headers.items()) if k not in _VOLATILE_HEADERS}
    if all(headers.get(name) == value for name, value in _SECURITY_HEADERS.items()):
        # The full browser envelope, exactly; any other value is recorded as is.
        headers = {k: v for k, v in headers.items() if k not in _SECURITY_HEADERS}
        described["security_headers"] = "standard"
    described["headers"] = headers
    return described


def _probes(app: FastAPI, origin: str) -> dict[str, Any]:
    client_address = ("10.0.0.2", 50000) if origin.startswith("https://") else ("127.0.0.1", 50000)
    client = TestClient(app, base_url=origin, client=client_address)
    bearer = {"authorization": f"Bearer {TOKEN}"}
    probes = {
        "GET /healthz": client.get("/healthz"),
        "GET /": client.get("/"),
        "GET /v1/activity (anonymous)": client.get("/v1/activity"),
        "GET /v1/goals/{id} (anonymous)": client.get(f"/v1/goals/{GOAL}"),
        "GET /v1/local/status (anonymous)": client.get("/v1/local/status"),
        "POST /v1/session/pair (foreign origin)": client.post(
            "/v1/session/pair", json={"code": "0" * 8}, headers={"origin": FOREIGN_ORIGIN}
        ),
    }
    described = {name: _response(response) for name, response in probes.items()}
    capabilities = client.get("/v1/mission/capabilities", headers=bearer)
    described["GET /v1/mission/capabilities (bearer)"] = _response(capabilities)
    if capabilities.status_code == 200:
        described["capabilities"] = capabilities.json()
    return described


def _openapi(app: FastAPI, schemas: dict[str, str]) -> dict[str, Any]:
    """Operations per mode; component schemas by name, with their digests pooled in ``schemas``."""
    document = app.openapi()
    operations = {}
    for path, methods in sorted(document.get("paths", {}).items()):
        for method, operation in sorted(methods.items()):
            responses = ",".join(sorted(operation.get("responses", {})))
            operations[f"{method.upper()} {path}"] = f"{operation.get('operationId')} -> {responses}"
    names = []
    for name, schema in sorted(document.get("components", {}).get("schemas", {}).items()):
        digest = hashlib.sha256(json.dumps(schema, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
        assert schemas.setdefault(name, digest) == digest, f"schema {name} differs between modes"
        names.append(name)
    return {"operations": operations, "schemas": names}


def snapshot(name: str, env: Env, schemas: dict[str, str]) -> dict[str, Any]:
    app = SERVER_MODES[name](env)
    try:
        return {
            "routes": flat_routes(app.routes),
            "middleware": [entry.cls.__name__ for entry in app.user_middleware],  # type: ignore[attr-defined]
            "state": _state(app),
            "browser": _browser(app),
            "probes": _probes(app, mode_origin(name, env)),
            "openapi": _openapi(app, schemas),
            "readiness": list(app.state.health.configured_dependencies),
        }
    finally:
        app.state.health.shutdown()


def test_every_server_mode_matches_its_golden_surface(env: Env) -> None:
    schemas: dict[str, str] = {}
    current = {name: snapshot(name, env, schemas) for name in SERVER_MODES}
    text = json.dumps({"schema_version": 1, "profiles": current, "schemas": schemas}, indent=2, sort_keys=True)
    text += "\n"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(text, encoding="utf-8")
        pytest.skip("golden regenerated; review the diff")
    stored = json.loads(GOLDEN.read_text(encoding="utf-8"))
    golden = stored["profiles"]
    assert sorted(golden) == sorted(current), "a server mode was added or removed"
    for name in SERVER_MODES:
        assert current[name] == golden[name], f"{name}: surface changed; regenerate only if intended"
    assert schemas == stored["schemas"], "an OpenAPI component schema changed"


def test_modes_with_different_session_namespaces_never_share_a_session_key() -> None:
    # A session minted under one key authenticates wherever that key is used,
    # whatever the cookie is called. Distinct authority needs distinct keys.
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["profiles"]
    namespaces_by_key: dict[str, set[str]] = {}
    for profile in golden.values():
        browser = profile["browser"]
        for session in [] if browser is None else browser.get("scopes", [browser]):
            namespaces_by_key.setdefault(session["key_fingerprint"], set()).add(session["namespace"])
    assert len(namespaces_by_key) > 1
    assert all(len(namespaces) == 1 for namespaces in namespaces_by_key.values()), namespaces_by_key


def test_readiness_requires_only_what_each_mode_uses() -> None:
    # Ask's owned model and Build's Docker block readiness only where they are mounted.
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))["profiles"]
    required = {name: tuple(profile["readiness"]) for name, profile in golden.items()}
    base = ("database", "schema")
    expected = dict.fromkeys(golden, base)
    expected.update(dict.fromkeys(("ask-web", "ask-profiles", "ask-mission"), (*base, "model")))
    expected["mission-build-run"] = (*base, "docker")
    expected["owner"] = (*base, "model", "docker")
    expected["owner-agents"] = (*base, "model")
    assert required == expected


_ASSETS = ("/", "/ui/mission.js", "/ui/mission.css")
_PUBLIC = {"GET /healthz", "GET /readyz"} | {f"GET {path} [hidden]" for path in _ASSETS}


@pytest.mark.parametrize("mode", ["owner", "owner-agents"])
def test_every_owner_route_accepts_only_its_own_session_scope(mode: str) -> None:
    # Checked on the golden itself, so regenerating it cannot quietly widen a scope.
    routes = json.loads(GOLDEN.read_text(encoding="utf-8"))["profiles"][mode]["routes"]
    every = set(SESSION_SCOPES)
    for entry in routes:
        if entry in _PUBLIC:
            continue
        match = re.fullmatch(r"\S+ (\S+) \{([a-z,]+)\}", entry)
        assert match is not None, f"owner route without a session scope: {entry}"
        path, scopes = match[1], set(match[2].split(","))
        if path.startswith(("/v1/mission/goals/", "/v1/mission/build/")):
            assert scopes == {"build"}, entry
        elif path.startswith("/v1/agents"):
            assert scopes == {"agents"}, entry
        elif path.startswith(("/v1/ask", "/v2/ask", "/v1/memory", "/v2/memory", "/v1/corrections", "/v1/local/")):
            assert scopes == {"ask"}, entry
        elif path.startswith("/v1/session/"):
            assert scopes == {path.split("/")[3]}, entry
        else:
            assert path.startswith(("/v1/activity", "/v1/mission/capabilities")) and scopes == every, entry
