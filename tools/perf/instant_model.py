"""A model that answers at once, so that a measurement shows only what Panestria adds to an answer."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer

from panestria.inference.runtime import MODEL, MODEL_DIGEST

FRAMES: list[dict[str, object]] = [
    {"model": MODEL, "response": "The release review was moved to Friday.", "done": False},
    {
        "model": MODEL,
        "response": "",
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 400,
        "eval_count": 9,
        "eval_duration": 1_000_000,
    },
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, *lines: dict[str, object]) -> None:
        body = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self.reply({"models": [{"name": MODEL, "digest": MODEL_DIGEST}]})

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.reply(*FRAMES)

    def log_message(self, format: str, *args: object) -> None:
        pass


class Server(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True


@contextmanager
def instant_model(socket_path: Path) -> Iterator[Path]:
    with Server(str(socket_path), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield socket_path
        finally:
            server.shutdown()
