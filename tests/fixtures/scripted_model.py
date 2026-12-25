"""Starts Codex with a scripted stand-in for its model on the loopback of a namespace without a network.

Run it inside `unshare -rn`: scripted_model.py <steps.json> <record> <codex>. Each step is what the model answers to one
request: a list of tool calls. After the last step it says "done". It is not a model.
"""

import http.server
import json
import os
import re
import socket
import subprocess
import sys
import time

PORT = 8099


class Model(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    steps, record, asked = [], "", 0

    def log_message(self, *_):
        pass

    def _send(self, status, body=b"", kind="application/json"):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send(404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("content-length", 0))).decode(errors="replace")
        if not self.path.endswith("/responses"):
            return self._send(404)
        with open(self.record, "a") as record:
            record.write(body.replace("\n", " ") + "\n")
        number, Model.asked = Model.asked, Model.asked + 1
        done = {"type": "message", "role": "assistant", "id": "m", "content": [{"type": "output_text", "text": "done"}]}
        items = self.steps[number] if number < len(self.steps) else [done]
        # A step cannot know the number of a program that Codex started, so it is filled in here.
        sessions = re.findall(r"session ID (\d+)", body)
        if sessions:
            items = json.loads(json.dumps(items).replace("SESSION", sessions[-1]))
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        events = [
            {"type": "response.created", "response": {"id": f"r{number}"}},
            *({"type": "response.output_item.done", "item": item} for item in items),
            {"type": "response.completed", "response": {"id": f"r{number}", "usage": usage}},
        ]
        text = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        self._send(200, text.encode(), "text/event-stream")


if __name__ == "__main__":
    steps, Model.record, codex = sys.argv[1:]
    with open(steps) as file:
        Model.steps = json.load(file)
    subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
    if os.fork() == 0:
        os.close(0)
        os.close(1)
        http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Model).serve_forever()
    for _ in range(200):
        try:
            socket.create_connection(("127.0.0.1", PORT), 1).close()
            break
        except OSError:
            time.sleep(0.05)
    os.execv(codex, [codex, "app-server"])
