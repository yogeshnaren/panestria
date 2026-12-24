"""E24: a browser may keep the dashboard's script and stylesheet, and nothing else."""

from __future__ import annotations

import gzip
import time

import pytest
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient

from panestria.api.mission_web import MissionAssets, accepts_gzip
from panestria.api.security import _SECURITY_HEADERS, KEEP_FILE, BrowserSecurity
from panestria.api.sessions import BrowserAccess
from panestria.kernel.sessions import SessionService

ORIGIN = "http://127.0.0.1:8766"
SCRIPT = b"const text = 'dashboard';" * 200
PAGE = b'<script type="module" src="/ui/mission.js"></script><link href="/ui/mission.css"><div id="root"></div>'


def client(script: bytes = SCRIPT) -> TestClient:
    app = FastAPI()
    MissionAssets({"index.html": PAGE, "mission.js": script, "mission.css": b"body{}"}).mount(app)

    @app.get("/v1/careless")
    @app.get("/ui/other.js")
    def careless() -> Response:
        """A route that wrongly allows a browser to keep its reply."""
        return Response("private", headers={"cache-control": KEEP_FILE})

    return protected(app)


def protected(app: FastAPI) -> TestClient:
    access = BrowserAccess(ORIGIN, SessionService(b"synthetic-session-key-32-bytes!!!"), "postgresql://unused")
    app.add_middleware(BrowserSecurity, access=access)
    return TestClient(app, base_url=ORIGIN)


def address(browser: TestClient, name: str) -> str:
    page = browser.get("/")
    assert page.headers["cache-control"] == "no-store"
    return next(part for part in page.text.split('"') if part.startswith(f"/ui/{name}?v="))


def test_the_files_are_kept_under_an_address_that_names_their_content() -> None:
    browser = client()
    for name, content, media in (("mission.js", SCRIPT, "text/javascript"), ("mission.css", b"body{}", "text/css")):
        reply = browser.get(address(browser, name))
        assert reply.status_code == 200 and reply.content == content
        assert reply.headers["cache-control"] == KEEP_FILE and reply.headers["vary"] == "accept-encoding"
        assert reply.headers["content-type"].startswith(media)
        for header, value in _SECURITY_HEADERS.items():
            assert header == "cache-control" or reply.headers[header] == value
    assert address(browser, "mission.js") == address(client(), "mission.js")
    assert address(browser, "mission.js") != address(client(SCRIPT + b"//"), "mission.js")


def test_another_address_works_but_is_never_kept() -> None:
    """For example, a page that was loaded before an update asks for the older version."""
    browser = client()
    older, current = address(client(SCRIPT + b"//"), "mission.js"), address(browser, "mission.js")
    others = (older, older + "&v=0", current + "&x=1", current.replace("?", "?v=0&"), current + "0")
    for path in ("/ui/mission.js", "/ui/mission.js?v=", *others, "/ui/mission.css?v=1"):
        reply = browser.get(path)
        assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store", path


def test_no_other_reply_can_be_kept() -> None:
    browser = client()
    for path in ("/", "/v1/careless", "/v1/careless?v=1", "/missing", "/ui/missing.js", "/ui/other.js"):
        assert browser.get(path).headers["cache-control"] == "no-store", path
    assert browser.post(address(browser, "mission.js"), json={}).headers["cache-control"] == "no-store"
    denied = browser.get(address(browser, "mission.js"), headers={"Origin": "https://elsewhere.invalid"})
    assert denied.status_code == 403 and denied.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    ("status", "asked", "sent"),
    [
        (200, KEEP_FILE, "private, max-age=31536000, immutable"),
        (404, KEEP_FILE, "no-store"),
        (500, KEEP_FILE, "no-store"),
        (200, "public, max-age=31536000", "no-store"),
        (200, None, "no-store"),
    ],
)
def test_only_the_file_itself_can_be_kept(status: int, asked: str | None, sent: str) -> None:
    app = FastAPI()

    @app.get("/ui/mission.js")
    def script() -> Response:
        return Response("text", status, headers={} if asked is None else {"cache-control": asked})

    assert protected(app).get("/ui/mission.js").headers["cache-control"] == sent


def test_the_files_are_compressed_for_browsers_that_ask_for_it() -> None:
    browser = client()
    path = address(browser, "mission.js")
    with browser.stream("GET", path, headers={"Accept-Encoding": "br, gzip"}) as reply:
        sent = b"".join(reply.iter_raw())
    assert reply.headers["content-encoding"] == "gzip" and int(reply.headers["content-length"]) == len(sent)
    assert gzip.decompress(sent) == SCRIPT and len(sent) < len(SCRIPT) / 10
    lines = [("Accept-Encoding", "br"), ("Accept-Encoding", "gzip")]
    assert browser.get(path, headers=lines).headers["content-encoding"] == "gzip"
    plain = browser.get(path, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.content == SCRIPT


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        *((header, True) for header in ("gzip", "GZip", "deflate, gzip;q=0.5", "br;q=1.0, gzip; q=1")),
        *((header, False) for header in ("", "*", "br", "x-gzip", "gzip;q=0", "gzip; q=0.000")),
        *((header, True) for header in ("gzip;\tq=0.5", "gzip;q=0.001", "gzip;q=1.000")),
        *((header, False) for header in ("gzip;\tq=0", "gzip;foo=1;q=0", "gzip, gzip;q=0", "gzip;q=")),
        *((header, False) for header in ("gzip;q=1;q=0", "gzip;q=0.0001", "gzip;q=0." + "1" * 8000 + "x")),
    ],
)
def test_what_a_browser_accepts(header: str, expected: bool) -> None:
    began = time.perf_counter()
    assert accepts_gzip(header) is expected
    assert time.perf_counter() - began < 0.05  # Also for the longest header that the server reads.
