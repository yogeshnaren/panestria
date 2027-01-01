"""How often an open event stream asks the database."""

import asyncio
from types import SimpleNamespace

import pytest

from panestria.api import event_stream
from panestria.kernel.event_replay import ReplayPage

EVENT_AT = 20.0


def test_a_stream_without_news_asks_less_often_until_something_happens(monkeypatch: pytest.MonkeyPatch) -> None:
    now, asked, sent = 0.0, [], False

    def page(*_: object, **__: object) -> ReplayPage:
        nonlocal sent
        asked.append(now)
        events: list[dict[str, object]] = []
        if now >= EVENT_AT and not sent:
            sent, events = True, [{"seq": "1", "kind": "task.changed"}]
        return ReplayPage(events=tuple(events), snapshot={}, resync=False)

    async def sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    async def here(*_: object) -> str:
        return "actor"

    async def connected() -> bool:
        return False

    monkeypatch.setattr(event_stream, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(event_stream, "asyncio", SimpleNamespace(sleep=sleep, to_thread=_at_once))
    monkeypatch.setattr(event_stream, "authorized", here)
    monkeypatch.setattr(event_stream, "_page", page)
    monkeypatch.setattr(event_stream, "sse_event", lambda _: b"event")

    async def read() -> list[bytes]:
        request = SimpleNamespace(headers={}, is_disconnected=connected)
        response = await event_stream.stream_events(request, None, "goal", "0")  # type: ignore[arg-type]
        return [frame async for frame in response.body_iterator]

    frames = asyncio.run(read())
    assert frames.count(b"event") == 1 and b": keepalive\n\n" in frames
    pauses = [(before, round(after - before, 6)) for before, after in zip(asked, asked[1:], strict=False)]
    lively = {pause for at, pause in pauses if at < 1.9 or 20.4 < at < 21.9}
    quiet = {pause for at, pause in pauses if 2.1 < at < 19.6 or at > 22.5}
    assert lively == {0.1} and quiet == {0.3}
    assert len(asked) < 150  # 300 with one pace.


async def _at_once(function, *arguments, **options):  # type: ignore[no-untyped-def]
    return function(*arguments, **options)
