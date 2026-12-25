"""Runs in a real model container instead of Ollama and the bridge, and answers at once. Only for tests.

It creates its socket after ``/bridge/hold`` is gone. It never answers a question with the word NEVER, and one with the
word SLOW only after ``/bridge/slow`` is gone.
"""

import json
import os
import socketserver
import time
from http.server import BaseHTTPRequestHandler

MODEL = "qwen2.5:1.5b-instruct"
DIGEST = "65ec06548149b04c096a120e4a6da9d4017ea809c91734ea5631e89f96ddc57b"


class Handler(BaseHTTPRequestHandler):
    def reply(self, *lines):
        self.send_response(200)
        self.end_headers()
        for line in lines:
            self.wfile.write(json.dumps({"model": MODEL, **line}).encode() + b"\n")

    def do_GET(self):
        self.reply({"models": [{"name": MODEL, "digest": DIGEST}]})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        while b"NEVER" in body or (b"SLOW" in body and os.path.exists("/bridge/slow")):
            time.sleep(0.1)
        counts = {"prompt_eval_count": 9, "eval_count": 1, "eval_duration": 1_000_000}
        self.reply(
            {"response": "READY", "done": False}, {"response": "", "done": True, "done_reason": "stop", **counts}
        )

    def log_message(self, format, *args):
        pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


while os.path.exists("/bridge/hold"):
    time.sleep(0.05)
with Server("/bridge/model.sock", Handler) as server:
    server.serve_forever()
