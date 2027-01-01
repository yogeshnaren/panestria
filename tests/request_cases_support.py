"""Requests for every route of every server mode: a valid document for each, and many ways to spoil one.

A new route with a body needs an entry in ``DOCUMENTS``; the tests that use this fail without it. Everything
else (addresses, queries, broken JSON, wrong values) is made from the routes themselves.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

from fastapi import FastAPI

from connection_support import manifest, proposal
from quota_support import observation
from server_modes_support import RESEARCH_TEMPLATE, Env, flat_routes, policy_ref, public_contract

ID = "00000000-0000-4000-8000-0000000000ff"
SHA = "ab" * 32
Document = dict[str, Any]


def _memory(version: int) -> Document:
    text = {"body": "synthetic", "label": "PUBLIC", "kind": "fact", "source_uri": "owner"}
    # A key of its own: next to a pinned memory with the same key, a valid one may be refused.
    return {
        **text,
        "conflict_key": f"synthetic-{uuid4()}",
        "pinned": False,
        **({"schema_version": 2} if version == 2 else {}),
    }


def _correction(version: int, **more: Any) -> Document:
    return {"expected_version": 0, "document": _memory(version), **more}


def _profile(**more: Any) -> Document:
    document = {"schema_version": 1, "fields": {"goals": "synthetic"}, "approved_for_local_context": ["goals"]}
    return {"schema_version": 1, "key_id": ID, "intent": "SAVE_RESTRICTED_PROFILE", "document": document, **more}


def _connection(env: Env) -> Document:
    change = proposal(policy_ref(env.owner, env.project), manifest(env.owner, env.project))
    return {"schema_version": 1, "task_id": ID, "change": json.loads(change.model_dump_json())}


def _question(env: Env, **more: Any) -> Document:
    return {"request_id": str(uuid4()), "project_id": env.project, "question": "synthetic", **more}


def _nothing(env: Env) -> Document:
    del env
    return {}


# By address, for every route with a body. The identifiers name nothing that exists.
DOCUMENTS: dict[str, Callable[[Env], Document]] = {
    "/v1/goals": lambda env: public_contract(env.owner, env.project, str(uuid4())),
    "/v1/goals/{goal_id}/cancel": lambda env: {"expected_version": 0, "reason": "synthetic"},
    "/v1/approvals/{approval_id}/decision": lambda env: {
        "effect_digest": SHA,
        "expected_version": 0,
        "decision": "approve",
    },
    "/v2/quota/observations": lambda env: {
        "schema_version": 1,
        "task_id": ID,
        "observation": json.loads(observation().model_dump_json()),
    },
    "/v2/quota/current": lambda env: {
        "schema_version": 1,
        "scope": json.loads(observation().scope.model_dump_json()),
    },
    "/v2/connections/reviews": _connection,
    "/v2/connections/reviews/{proposal_id}/decision": lambda env: {
        "schema_version": 1,
        "effect_digest": SHA,
        "decision": "approve",
    },
    "/v1/mission/goals/{goal_id}/build-review/decision": lambda env: {
        "approval_id": ID,
        "effect_digest": SHA,
        "expected_version": 0,
        "review_sha256": SHA,
        "decision": "approve",
        "idempotency_key": ID,
    },
    "/v1/ask": lambda env: _question(env, privacy_label="PUBLIC", deadline_seconds=0.5),
    "/v2/ask": lambda env: _question(
        env,
        schema_version=2,
        profile={
            "profile_id": ID,
            "expected_row_version": 0,
            "purpose": "OWNER_ASSISTANCE",
            "fields": ["goals"],
            "destination": "OFFLINE_LOCAL_MODEL",
        },
    ),
    "/v1/ask/load": _nothing,
    "/v1/ask/{request_id}/cancel": _nothing,
    "/v1/corrections": lambda env: {
        "request_id": ID,
        "output_sha256": SHA,
        "kind": "diff",
        "body": "synthetic",
        "label": "PUBLIC",
    },
    "/v1/memory": lambda env: _memory(1),
    "/v2/memory": lambda env: _memory(2),
    "/v1/memory/{item_id}/correct": lambda env: _correction(1, review_id=ID),
    "/v2/memory/{item_id}/correct": lambda env: _correction(2, review_id=ID),
    "/v1/memory/{item_id}/privacy-review": lambda env: _correction(1),
    "/v2/memory/{item_id}/privacy-review": lambda env: _correction(2),
    "/v1/memory/{item_id}/suppress": lambda env: {"expected_version": 0},
    "/v2/memory/{item_id}/suppress": lambda env: {"expected_version": 0},
    "/v2/memory/{item_id}/unsuppress": lambda env: {"expected_version": 0},
    "/v2/memory/{item_id}/purge": lambda env: {"expected_version": 0, "rewrite": False},
    "/v1/memory-reviews/{review_id}/decision": lambda env: {"effect_digest": SHA, "decision": "approve"},
    "/v2/memory-reviews/{review_id}/decision": lambda env: {"effect_digest": SHA, "decision": "approve"},
    "/v2/profiles": lambda env: _profile(profile_id=ID),
    "/v2/profiles/{profile_id}/correct": lambda env: _profile(expected_version=0),
    "/v2/profiles/{profile_id}/view": lambda env: {
        "schema_version": 1,
        "expected_version": 0,
        "purpose": "OWNER_REVIEW",
    },
    "/v2/profiles/{profile_id}/suppress": lambda env: {"schema_version": 1, "expected_version": 0},
    "/v1/mission/build/plans": lambda env: {
        "contract_document": public_contract(env.owner, env.project, ID),
        "proposal": {"plan_id": ID},
        "inventory": {"schema_version": 1},
        "public_plan": True,
    },
    "/v1/mission/build/plans/{plan_id}/accept": lambda env: {"effect_digest": SHA, "accept_plan": True},
    "/v1/mission/build/plans/{plan_id}/run": lambda env: {
        "request_id": ID,
        "plan_sha256": SHA,
        "public_subscription_run": True,
    },
    "/v1/mission/build/plans/{plan_id}/run/cancel": lambda env: {
        "request_id": ID,
        "plan_sha256": SHA,
        "cancel_plan": True,
    },
    "/v1/mission/research/questions": lambda env: {
        "goal_id": str(uuid4()),
        "template_sha256": RESEARCH_TEMPLATE,
        "question": "synthetic",
        "public_question": True,
    },
    "/v1/agents/threads": lambda env: {
        "thread_id": str(uuid4()),
        "agent": "codex",
        "title": "synthetic",
        "folder": "/synthetic",
    },
    "/v1/agents/threads/{thread_id}/run": _nothing,
    "/v1/agents/threads/{thread_id}/delete-files": _nothing,
    "/v1/agents/handovers/{handover_id}/remove": _nothing,
    "/v1/agents/threads/{thread_id}/take-changes": lambda env: {"tree": "0" * 40},
    "/v1/agents/threads/{thread_id}/orders": lambda env: {
        "order_id": str(uuid4()),
        "kind": "MESSAGE",
        "text": "synthetic",
    },
    "/v1/agents/requests/{request_id}/decision": lambda env: {"sha256": SHA, "allow": True},
    **{
        f"/v1/session{scope}/{action}": document
        for scope in ("", "/agents", "/activity", "/ask", "/build")
        for action, document in (
            ("code", _nothing),
            ("pair", lambda env: {"code": "0" * 8}),
            ("logout", _nothing),
        )
    },
}

# Never a document of any route, whatever it accepts. ``None`` as the content type means that there is none.
SPOILED_BODIES: dict[str, bytes] = {
    "broken": b"{",
    "a list": b"[]",
    "null": b"null",
    "a string": b'"x"',
    "a number": b"1",
    "the same key twice": b'{"a":1,"a":2}',
    "deep lists, unfinished": b"[" * 30_000,
    "deep lists": b"[" * 30_000 + b"]" * 30_000,
    "deep objects": b'{"a":' * 9_000 + b"1" + b"}" * 9_000,
    "a deep value": b'{"a":' + b"[" * 100 + b"]" * 100 + b"}",
    "not a number": b'{"a":NaN}',
    "infinity": b'{"a":-Infinity}',
    "a number over the range": b'{"a":1e999}',
    "a number of 5000 digits": b'{"a":' + b"9" * 5_000 + b"}",
    "a NUL character": b'{"a":"\\u0000"}',
    "a raw NUL byte": b'{"a":"\x00"}',
    "half a character": b'{"a":"\\ud800"}',
    "invalid UTF-8": b'{"a":"\xff"}',
    "UTF-16": '{"a":1}'.encode("utf-16"),
    "over the limit": b'{"a":"' + b"x" * 70_000 + b'"}',
}
WRONG_TYPES = ("text/plain", "application/x-www-form-urlencoded", "application/jsonp", "")

# In place of an identifier in the address.
SPOILED_IDS = (
    "not-an-id",
    ID.upper(),
    "{" + ID + "}",
    "-1",
    "%00",
    ID + "%00",
    "%0a",
    "%20",
    "%ff",
    "%ed%a0%80",
    "%f0%9f%98%80",
    "..%2f..%2fetc",
    "x" * 3_000,
)
SPOILED_QUERIES = (
    *(f"limit={value}" for value in ("abc", "-1", "0", "", "1e400", "9" * 40, "9" * 5_000, "1&limit=2")),
    *(f"q={value}" for value in ("", "%00", "%ff", "%F0%9F%98%80", "x" * 5_000, f"x&limit={2**63}")),
    *(f"after={value}" for value in ("abc", "%00", "-1", "9" * 30, f"PLAN:{ID}")),
    *(f"after_revision={value}" for value in (-1, 2**31, 2**63, "9" * 5_000)),
    *(f"before={value}" for value in ("x", "%00", f"ASK:{ID}")),
    f"q=x&after_revision={2**70}",
    "%00=1",
    "=",
    "&&&",
)
# In place of every value of a valid document, one at a time.
SPOILED_VALUES: tuple[Any, ...] = (
    *(None, True, [], {}, "", -1, 1.5, 2**31, 2**63, 2**70, 10**400, 1e308),
    *("\x00", "a\x00b", "\x1b[2J", "x" * 5_000, "not-an-id"),
    *("0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"),
)


def routes(app: FastAPI) -> Iterator[tuple[str, str]]:
    """Method and address of every route that ``app`` mounts."""
    for entry in flat_routes(app.routes):
        methods, path = entry.split(" ")[:2]
        for method in methods.split(","):
            yield method, path


def address(path: str, identifier: str = ID) -> str:
    return re.sub(r"\{[^}]+\}", identifier, path)


def spoiled(document: Document) -> Iterator[tuple[str, Document]]:
    """``document`` with one of its values replaced, for each value and each replacement."""
    for place in _places(document):
        for value in SPOILED_VALUES:
            changed = copy.deepcopy(document)
            holder: Any = changed
            for step in place[:-1]:
                holder = holder[step]
            holder[place[-1]] = value
            yield f"{'.'.join(map(str, place))} = {str(value)[:20]!r}", changed


def _places(value: Any, at: tuple[Any, ...] = ()) -> Iterator[tuple[Any, ...]]:
    items = value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ()
    for key, inner in items:
        yield (*at, key)
        yield from _places(inner, (*at, key))
