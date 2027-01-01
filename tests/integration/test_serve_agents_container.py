"""A rehearsal of the first thread: `panestria serve`, its page's requests, a real container and a stand-in for Codex.

No Codex, no account, no model and no internet is used here.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx2 as httpx
import pytest
from test_codex_threads import ID, TURN_STARTS, Play, command, ended
from test_owner_serve import Owner, _pair, owner_setup, running  # noqa: F401

from agent_container_support import FIXTURES, SMALL, docker, soon, stand_in
from panestria.cli.owner import _launcher
from panestria.execution.agent_launcher import ContainerLauncher
from panestria.execution.agent_programs import AgentPrograms
from panestria.sandbox import agent_container

pytestmark = pytest.mark.docker_boundary
WHO = ("-c", "user.name=owner", "-c", "user.email=owner@example.invalid")


class Page:
    """What the page asks and orders."""

    def __init__(self, owner: Owner) -> None:
        paired, origin = _pair(owner, "agents"), owner.config.origin
        # The answer deletes an old cookie first.
        (cookie,) = re.findall(r'panestria_owner_agents_\w+=[^";]+', paired["cookie"])
        headers = {"Origin": origin, "Cookie": cookie, "X-Panestria-CSRF": paired["csrf_token"]}
        self.client = httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=30)

    def get(self, path: str = "") -> Any:
        return self.done(self.client.get(f"/v1/agents{path}"))

    def post(self, path: str, body: Any = None) -> Any:
        return self.done(self.client.post(f"/v1/agents{path}", json=body or {}))

    def done(self, response: Any) -> Any:
        assert response.status_code == 200, response.text
        return response.json()


def _containers(launcher: ContainerLauncher) -> int:
    """Those of agents and those of their gates."""
    return len(docker("ps", "--all", "--quiet", "--filter", f"label=panestria.project={launcher._project_id}").split())


@pytest.fixture
def home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    home = tmp_path_factory.mktemp("h")  # A short path, because sockets are in it.
    monkeypatch.setenv("PANESTRIA_HOME", str(home))
    yield home


def test_the_owner_starts_answers_and_closes_a_thread(
    home: Path,
    tmp_path: Path,
    owner_setup: Owner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project, thread_id = tmp_path / "work", str(uuid4())
    project.mkdir()
    copy = home / "agent-copies" / thread_id / "project"  # Codex says where it works, and Panestria compares.
    steps = [*Play(copy).opening(), *TURN_STARTS, command(), ["expect", None], ["run", "echo done > result"]]
    # Codex gives every conversation an id of its own, and the database takes each only once.
    (project / "steps.json").write_text(json.dumps([*steps, ended()]).replace(ID, f"of-codex-{thread_id}"))
    for args in (("init", "-q"), ("add", "."), (*WHO, "commit", "-q", "-m", "One")):
        subprocess.run(["git", *args], cwd=project, check=True)
    launcher = owner_setup.launcher = _launcher(owner_setup.path, owner_setup.build)
    monkeypatch.setattr(launcher, "_agents", {"codex": stand_in(sign_in="auth.json")})
    monkeypatch.setattr(launcher, "_limits", SMALL)
    with running(owner_setup, monkeypatch):
        page = Page(owner_setup)

        def ready() -> Any:
            return {one["agent"]: one["reason"] for one in page.get()["agents"]}

        assert ready() == dict.fromkeys(("claude-code", "cursor", "copilot"), "agent_not_supported") | {
            "codex": "agent_program_missing"
        }
        AgentPrograms(home / "agents" / "programs").keep(stand_in().versions, FIXTURES)
        assert ready()["codex"] == "agent_sign_in_missing"
        sign_in = home / "agents" / "sign-in" / "codex"
        sign_in.mkdir(parents=True, mode=0o700)
        sign_in.parent.chmod(0o700)
        (sign_in / "auth.json").touch(0o600)
        (sign_in / "auth.json").write_text("made up")
        assert ready()["codex"] == ""

        new = {"thread_id": thread_id, "agent": "codex", "title": "Work", "folder": str(project)}
        made = page.post("/threads", new)
        assert made["open_changes"] == [], made
        page.post(f"/threads/{thread_id}/run")
        page.post(f"/threads/{thread_id}/orders", {"order_id": str(uuid4()), "kind": "MESSAGE", "text": "Go"})
        (asked,) = soon(lambda: page.get()["waiting"])
        assert (copy / "steps.json").exists() and not (copy / "result").exists() and _containers(launcher) == 2
        wish = page.get(f"/requests/{asked['id']}")
        page.post(f"/requests/{asked['id']}/decision", {"sha256": wish["sha256"], "allow": True})

        def state() -> str:
            (thread,) = page.get()["threads"]
            return str(thread["state"])

        soon(lambda: state() == "IDLE")
        assert (copy / "result").read_text() == "done\n" and not (project / "result").exists()
    assert _containers(launcher) == 0 and not agent_container.using(home / "agents")
