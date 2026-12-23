"""The server: replies, work added to an Ask, one idle event stream, memory."""

from __future__ import annotations

import http.client
import threading
import time
from pathlib import Path

import psycopg
from common import CannotMeasure, Database, Report, database, timed
from history import add_history, memories
from instant_model import instant_model
from owner_app import Client, Headers, OwnerApp, new_owner, owner_app, save_memories

QUESTION = "What did we decide about the build release review yesterday?"


def measure(report: Report, folder: Path, quick: bool) -> None:
    goals, asks, saved, rounds = (12, 20, 20, 5) if quick else (1000, 5000, 200, 60)
    with database() as db:
        actor = new_owner(db.url)
        goal = add_history(db.url, actor, goals=goals, asks=asks)
        save_memories(db.url, actor, memories(saved))
        ready, memory = [], []
        with instant_model(folder / "instant.sock") as model:
            # The first start only writes the compiled files. With them, a server starts faster and uses less memory.
            for start in range(1 if quick else 3, -1, -1):
                with owner_app(folder / f"server-{start}", db.url, actor, instant=model) as app:
                    time.sleep(1 if quick else 4)
                    ready.append(app.ready_ms)
                    memory.append(app.memory_mb())
                    if start == 0:
                        report.add("server_ready", "Start of the server until its first reply", "ms", ready[1:])
                        report.add("idle_memory", "Memory of the idle server and its helper", "MB", memory[1:])
                        replies(report, app, goal, rounds)
                        idle_stream(report, app, db, goal, seconds=2 if quick else 15)


def replies(report: Report, app: OwnerApp, goal: str, rounds: int) -> None:
    client = Client(app)
    browser = client.pair("activity")
    cases: list[tuple[str, str, str, Headers]] = [
        ("second_reply", "Second reply on one connection", "/healthz", {}),
        ("activity", "Activity view with one year of history", "/v1/activity?limit=16", browser),
        ("review_list", "List of open reviews", "/v1/activity/reviews", browser),
        ("build_events", "Events of one Build", f"/v1/activity/goals/{goal}/events", browser),
        ("capabilities", "What the dashboard may show", "/v1/mission/capabilities", browser),
        ("local_status", "Status for the command line", "/v1/local/status", app.bearer),
    ]
    for name, title, path, headers in cases:
        for _ in range(3):
            client.request("GET", path, headers=headers)
        began = app.cpu_seconds()
        samples = timed(rounds, client.request, "GET", path, headers=headers)
        report.add(name, title, "ms", samples, server_CPU_ms=(app.cpu_seconds() - began) * 1000 / rounds)
    count = max(3, rounds // 3)
    client.ask(QUESTION)
    began = app.cpu_seconds()
    samples = timed(count, client.ask, QUESTION)
    used = (app.cpu_seconds() - began) * 1000 / count
    report.add("ask_work", "Work the server adds to each Ask", "ms", samples, server_CPU_ms=used)
    client.close()


def idle_stream(report: Report, app: OwnerApp, db: Database, goal: str, *, seconds: float) -> None:
    """One browser tab that shows a Build in which nothing happens."""
    client = Client(app)
    browser = client.pair("activity")
    with psycopg.connect(db.url, autocommit=True) as c:
        last = c.execute("SELECT max(seq) FROM panestria.task_event WHERE goal_id=%s", (goal,)).fetchone()
        assert last is not None
        connection = client.connect()
        headers = {"Host": f"127.0.0.1:{app.port}", "Accept": "text/event-stream", **browser}
        connection.request("GET", f"/v1/activity/goals/{goal}/events?after={last[0]}", headers=headers)
        response = connection.getresponse()
        if response.status != 200:
            raise CannotMeasure(f"the event stream answered {response.status}")
        reader = threading.Thread(target=read_all, args=(response,), daemon=True)
        reader.start()
        time.sleep(1.5)
        opened, server, postgres, began = db.sessions(c), app.cpu_seconds(), db.cpu_seconds(), time.monotonic()
        time.sleep(seconds)
        elapsed = time.monotonic() - began
        server, postgres = app.cpu_seconds() - server, db.cpu_seconds() - postgres
        opened = db.sessions(c) - opened
        if not reader.is_alive():
            raise CannotMeasure("the event stream ended during the measurement")
    share = {"server": server / elapsed * 100, "database": postgres / elapsed * 100}
    report.add("stream_cpu", "CPU for one idle event stream", "% of a core", [sum(share.values())], **share)
    report.add("stream_connections", "New database connections for it", "per second", [opened / elapsed])


def read_all(response: http.client.HTTPResponse) -> None:
    while response.readline():
        pass
