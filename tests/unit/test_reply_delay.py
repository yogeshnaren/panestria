"""Each server sends small replies at once. Without TCP_NODELAY, the second reply on a connection takes 40 ms more."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from panestria.api import activity_server, phone
from panestria.api.serving import owned_socket


async def sends_at_once(listener: socket.socket) -> bool:
    """Accept one connection with asyncio, as uvicorn does, and ask how it sends."""
    seen: asyncio.Future[int] = asyncio.get_running_loop().create_future()

    def connected(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.set_result(writer.get_extra_info("socket").getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        writer.close()

    async with await asyncio.start_server(connected, sock=listener):
        _, client = await asyncio.open_connection(*listener.getsockname()[:2])
        answer = await asyncio.wait_for(seen, 5)
        client.close()
    return bool(answer)


@pytest.mark.parametrize("host", ("127.0.0.1", "::1"))
def test_the_owner_and_goal_servers_send_at_once(host: str) -> None:
    try:
        socket.create_server((host, 0), family=socket.AF_INET6 if ":" in host else socket.AF_INET).close()
    except OSError:
        pytest.skip(f"This machine has no {host}")
    with owned_socket(host, 0) as listener:
        assert asyncio.run(sends_at_once(listener))


@pytest.mark.parametrize("name", ("activity", "phone"))
def test_the_activity_and_phone_servers_send_at_once(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    answers: list[bool] = []

    class Server:
        started = True

        def __init__(self, _config: object) -> None:
            pass

        def run(self, sockets: list[socket.socket]) -> None:
            answers.append(asyncio.run(sends_at_once(sockets[0])))

    def app(*_args: object, **_options: object) -> Any:
        return SimpleNamespace(state=SimpleNamespace(health=SimpleNamespace(shutdown=lambda: None)))

    module = {"activity": activity_server, "phone": phone}[name]
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]  # The activity server refuses port 0.
    config = SimpleNamespace(bind_address="127.0.0.1", bind_port=port, origin="http://127.0.0.1", agents=None)
    monkeypatch.setenv("PANESTRIA_DATABASE_URL", "postgresql://synthetic:synthetic@127.0.0.1:1/synthetic")
    monkeypatch.setattr(module, f"load_{name}_settings", lambda _path: (config, SecretStr("synthetic")))
    monkeypatch.setattr(module, f"build_{name}_app", app)
    monkeypatch.setattr(module, "uvicorn", SimpleNamespace(Server=Server))
    monkeypatch.setattr(module, "resource", SimpleNamespace(setrlimit=lambda *_: None, RLIMIT_CORE=0))
    monkeypatch.setattr(phone, "tls_server_config", lambda *_: None)
    if name == "activity":
        activity_server.serve_activity(Path("activity.json"))
    else:
        phone.serve_phone(Path("phone.json"), Path("assets"))
    assert answers == [True]
