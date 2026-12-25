"""Codex threads against a stand-in program. No Codex, no account and no model is used here."""

import contextlib
import json
import sys
import time
from pathlib import Path

import pytest

from panestria.brokers.harness import codex_threads
from panestria.brokers.harness.codex_threads import AgentLaunch, CodexThread, ThreadProtocolError

FAKE = Path(__file__).parents[1] / "fixtures" / "fake_codex.py"
ID, TURN = "thread-1", "turn-1"
HELLO = [["expect", "initialize"], ["answer", {"userAgent": "panestria/0.163.0 (Linux) x"}], ["expect", "initialized"]]
READ_ONLY = {"type": "readOnly", "networkAccess": False}
WRITES_HERE = {
    "type": "workspaceWrite",
    "writableRoots": [],
    "networkAccess": False,
    "excludeSlashTmp": True,
    "excludeTmpdirEnvVar": True,
}


def note(method, **params):
    return ["say", {"method": method, "params": {"threadId": ID} | params}]


def ask(number, method, **params):
    body = {"threadId": ID, "turnId": TURN, "itemId": "item-1", "startedAtMs": 1} | params
    return ["say", {"id": number, "method": method, "params": body}]


def command(number=70, **params):
    return ask(number, "item/commandExecution/requestApproval", **{"command": "make test", "cwd": "/work"} | params)


def item(state, **values):
    return note(f"item/{state}", turnId=TURN, item={"id": "item-1"} | values)


def ended(status="completed", **values):
    return note("turn/completed", turn={"id": TURN, "items": [], "status": status} | values)


TURN_STARTS = [
    ["expect", "turn/start"],
    ["answer", {"turn": {"id": TURN, "items": [], "status": "inProgress"}}],
    note("turn/started", turn={"id": TURN, "items": [], "status": "inProgress"}),
]


class Play:
    def __init__(self, folder, answer_seconds=10.0):
        self.folder, self.record, self.seconds, self.threads = folder, folder / "record", answer_seconds, []

    def limits(self, sandbox=READ_ONLY, **changed):
        base = {"approvalPolicy": "untrusted", "approvalsReviewer": "user", "cwd": str(self.folder)}
        return base | {"sandbox": sandbox} | changed

    def opening(self, method="thread/start", **changed):
        return [*HELLO, ["expect", method], ["answer", {"thread": {"id": ID}} | self.limits(**changed)]]

    def start(self, *steps):
        script = self.folder / "steps.json"
        script.write_text(json.dumps(steps))
        launch = AgentLaunch((sys.executable, "-I", str(FAKE), str(script), str(self.record)), self.folder, {})
        self.threads.append(CodexThread(launch, answer_seconds=self.seconds))
        return self.threads[-1]

    def opened(self, *steps):
        thread = self.start(*self.opening(), *steps)
        assert thread.open() == ID
        return thread

    def turn(self, *steps):
        thread = self.opened(*TURN_STARTS, *steps)
        thread.send("Fix the test")
        return thread

    def sent(self, count=0):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            lines = [json.loads(line) for line in self.record.read_text().splitlines()]
            if len(lines) >= count:
                break
            time.sleep(0.01)
        return lines


@pytest.fixture
def play(tmp_path):
    play = Play(tmp_path)
    yield play
    for thread in play.threads:
        thread.close()
        assert thread._process.poll() is not None


def until(thread, kind):
    seen = []
    while not seen or seen[-1].kind != kind:
        event = thread.next_event(10)
        assert event is not None, seen
        seen.append(event)
    return seen


def stops(thread, reason, state):
    assert until(thread, "STOPPED")[-1].text == reason
    assert (thread.stop_reason, thread.state) == (reason, state)


def test_a_thread_starts_read_only_and_each_turn_carries_its_limits(play):
    thread = play.turn(ended())
    until(thread, "TURN_ENDED")
    _, _, start, turn = play.sent(4)
    asks = {"approvalPolicy": "untrusted", "approvalsReviewer": "user", "cwd": str(play.folder)}
    assert start["params"] == asks | {"sandbox": "read-only"}
    message = [{"type": "text", "text": "Fix the test"}]
    assert turn["params"] == asks | {"threadId": ID, "input": message, "sandboxPolicy": WRITES_HERE}


def test_a_turn_in_the_common_form(play):
    thread = play.turn(
        item("completed", type="agentMessage", text="I will run the tests."),
        item("completed", type="commandExecution", command="make test", exitCode=2, status="failed"),
        item("completed", type="reasoning", summary=[]),
        item("started", type="fileChange", changes=[{"path": "a.py", "kind": {"type": "update"}, "diff": "+1"}]),
        item(
            "completed",
            type="fileChange",
            status="completed",
            changes=[{"path": "a.py", "kind": {"type": "update"}, "diff": "+1"}],
        ),
        ended(),
    )
    events = until(thread, "TURN_ENDED")
    assert [(event.kind, event.text, event.exit_code, event.files) for event in events] == [
        ("TURN_STARTED", "", None, ()),
        ("MESSAGE", "I will run the tests.", None, ()),
        ("COMMAND", "make test", 2, ()),
        ("FILES", "completed", None, ("a.py",)),
        ("TURN_ENDED", "", None, ()),
    ]
    assert [event.seq for event in events] == [1, 2, 3, 4, 5]
    assert events[-1].result == "DONE" and thread.state == "IDLE"


def test_a_second_message_starts_a_second_turn(play):
    again = json.loads(json.dumps([*TURN_STARTS, ended()]).replace(TURN, "turn-2"))
    thread = play.turn(ended(), *again)
    until(thread, "TURN_ENDED")
    thread.send("Now the docs")
    assert until(thread, "TURN_ENDED")[-1].turn_id == "turn-2"


@pytest.mark.parametrize("order", [(1, 2, 0), (1, 0, 2), (0, 1, 2)])
def test_the_answer_and_the_notices_arrive_in_any_order(play, order):
    steps = [TURN_STARTS[1], TURN_STARTS[2], ended()]
    thread = play.opened(TURN_STARTS[0], *(steps[index] for index in order))
    thread.send("Go")
    assert [event.kind for event in until(thread, "TURN_ENDED")] == ["TURN_STARTED", "TURN_ENDED"]
    assert thread.state == "IDLE"


@pytest.mark.parametrize("allow,decision", [(True, "accept"), (False, "decline")])
def test_the_owner_answers_exactly_one_command(play, allow, decision):
    thread = play.turn(command(reason="to check"), ["expect", None], ended())
    request = until(thread, "REQUEST")[-1].request
    assert (request.kind, request.command, request.folder, request.reason) == (
        "COMMAND",
        "make test",
        "/work",
        "to check",
    )
    assert thread.state == "NEEDS_YOU" and thread.requests() == (request,)
    thread.answer(request.request_id, request.sha256(), allow)
    until(thread, "TURN_ENDED")
    assert play.sent(5)[4] == {"id": 70, "result": {"decision": decision}}
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):
        thread.answer(request.request_id, request.sha256(), True)


def test_an_answer_to_another_request_text_is_refused(play):
    thread = play.turn(command())
    request = until(thread, "REQUEST")[-1].request
    seen = request.model_copy(update={"command": "make clean"})
    with pytest.raises(ThreadProtocolError, match="request_changed"):
        thread.answer(request.request_id, seen.sha256(), True)
    assert thread.requests() == (request,)


def test_a_file_change_is_shown_with_the_change_itself(play):
    change = {"path": "a.py", "kind": {"type": "add"}, "diff": "+print(1)"}
    thread = play.turn(item("started", type="fileChange", changes=[change]), ask(71, "item/fileChange/requestApproval"))
    request = until(thread, "REQUEST")[-1].request
    assert [(file.path, file.change, file.diff) for file in request.files] == [("a.py", "add", "+print(1)")]


MOVED = {"path": "a.py", "kind": {"type": "update", "move_path": "/etc/x"}, "diff": "+1"}
PLAIN = {"path": "a.py", "kind": {"type": "add"}, "diff": "+1"}


@pytest.mark.parametrize(
    "steps",
    [
        [command(command=None)],
        [command(command="x" * (64 * 1024 + 1))],
        [command(kind="writeStdin")],
        [command(networkApprovalContext={"host": "example.com", "protocol": "https"})],
        [command(additionalPermissions={"network": {"enabled": True}})],
        [command(turnId="turn-0")],
        [command(threadId="another")],
        [ask(70, "item/fileChange/requestApproval")],
        [item("started", type="fileChange", changes=[MOVED]), ask(70, "item/fileChange/requestApproval")],
        [
            item("started", type="fileChange", changes=[PLAIN | {"diff": "x" * (64 * 1024 + 1)}]),
            ask(70, "item/fileChange/requestApproval"),
        ],
        [item("started", type="fileChange", changes=[PLAIN] * 201), ask(70, "item/fileChange/requestApproval")],
        [
            item("started", type="fileChange", changes=[PLAIN]),
            ask(70, "item/fileChange/requestApproval", grantRoot="/"),
        ],
    ],
)
def test_what_the_owner_cannot_see_completely_is_refused(play, steps):
    thread = play.turn(*steps, ["expect", None], ended())
    events = until(thread, "TURN_ENDED")
    assert "REQUEST" not in [event.kind for event in events]
    assert any(event.text.startswith("refused: item/") for event in events)
    assert play.sent(5)[4] == {"id": 70, "result": {"decision": "decline"}}


@pytest.mark.parametrize(
    "method",
    ["account/chatgptAuthTokens/refresh", "item/permissions/requestApproval", "item/tool/requestUserInput", "new/one"],
)
def test_other_requests_get_an_error_and_never_a_value(play, method):
    thread = play.turn(ask(70, method), ["expect", None], ended())
    until(thread, "TURN_ENDED")
    assert play.sent(5)[4] == {"id": 70, "error": {"code": -32601, "message": "not supported"}}


def test_a_request_that_codex_withdraws_is_closed(play):
    thread = play.turn(command(), note("serverRequest/resolved", requestId=70), ended())
    kinds = [event.kind for event in until(thread, "TURN_ENDED")]
    assert kinds == ["TURN_STARTED", "REQUEST", "REQUEST_CLOSED", "TURN_ENDED"]
    assert thread.requests() == ()


def test_the_end_of_the_turn_closes_what_was_waiting(play):
    thread = play.turn(command(), ended("interrupted"))
    assert until(thread, "TURN_ENDED")[-1].result == "INTERRUPTED"
    assert thread.requests() == () and thread.state == "IDLE"


@pytest.mark.parametrize(
    "info,result",
    [
        ("unauthorized", "SIGN_IN_NEEDED"),
        ("usageLimitExceeded", "LIMIT_REACHED"),
        ("rateLimitExceeded", "LIMIT_REACHED"),
        ("other", "FAILED"),
        ({"httpConnectionFailed": {"httpStatusCode": 500}}, "FAILED"),
        (None, "FAILED"),
    ],
)
def test_why_a_turn_failed(play, info, result):
    thread = play.turn(ended("failed", error={"message": "no", "codexErrorInfo": info}))
    end = until(thread, "TURN_ENDED")[-1]
    assert (end.result, end.text, thread.state) == (result, "no", "IDLE")


@pytest.mark.parametrize(
    "changed",
    [
        {"sandbox": WRITES_HERE | {"networkAccess": True}},
        {"sandbox": WRITES_HERE | {"writableRoots": ["/home"]}},
        {"sandbox": {"type": "dangerFullAccess"}},
        {"sandbox": READ_ONLY | {"networkAccess": True}},
        {"approvalPolicy": "never"},
        {"approvalsReviewer": "auto_review"},
        {"cwd": "/"},
    ],
)
def test_a_thread_with_other_limits_is_stopped(play, changed):
    thread = play.start(*play.opening(**changed))
    with pytest.raises(ThreadProtocolError, match="other_limits_reported"):
        thread.open()
    stops(thread, "other_limits_reported", "FAILED")


def test_limits_that_widen_during_a_turn_stop_the_thread(play):
    settings = play.limits()
    del settings["sandbox"]
    same = settings | {"sandboxPolicy": WRITES_HERE}
    wider = settings | {"sandboxPolicy": WRITES_HERE | {"networkAccess": True}}
    thread = play.turn(
        note("thread/settings/updated", threadSettings=same), note("thread/settings/updated", threadSettings=wider)
    )
    stops(thread, "other_limits_reported", "UNKNOWN")


@pytest.mark.parametrize("agent", ["panestria/0.164.0 (Linux)", "panestria/0.163.01 (Linux)", "0.163.0", None])
def test_only_the_tested_version_is_used(play, agent):
    thread = play.start(["expect", "initialize"], ["answer", {"userAgent": agent}])
    with pytest.raises(ThreadProtocolError, match="version_not_tested"):
        thread.open()
    assert len(play.sent(1)) == 1


def test_a_thread_is_resumed_by_its_id(play):
    thread = play.start(*play.opening("thread/resume"), *TURN_STARTS, ended())
    assert thread.resume(ID) == ID
    assert play.sent(3)[2]["params"]["threadId"] == ID
    thread.send("Go on")
    until(thread, "TURN_ENDED")


def test_another_thread_than_the_one_asked_for_is_not_used(play):
    thread = play.start(*play.opening("thread/resume"))
    with pytest.raises(ThreadProtocolError, match="other_thread_resumed"):
        thread.resume("thread-2")


def test_steer_and_interrupt_name_the_running_turn(play):
    thread = play.turn(
        ["expect", "turn/steer"], ["answer", {"turnId": TURN}], ["expect", "turn/interrupt"], ["answer", {}]
    )
    thread.steer("Only the unit tests")
    thread.interrupt()
    steer, stop = play.sent(6)[4:6]
    assert steer["params"]["expectedTurnId"] == TURN and stop["params"] == {"threadId": ID, "turnId": TURN}
    assert thread.state == "WORKING"  # Not stopped before Codex says so.


def test_a_stop_right_after_a_message_waits_until_the_turn_has_begun(play):
    # Codex 0.163.0 refuses it before that, about 40 ms after its answer to the message.
    thread = play.opened(
        *TURN_STARTS[:2], ["sleep", 0.3], TURN_STARTS[2], ["expect", "turn/interrupt"], ["answer", {}], ended()
    )
    thread.send("Go")
    thread.interrupt()
    assert [event.kind for event in until(thread, "TURN_ENDED")] == ["TURN_STARTED", "TURN_ENDED"]


def test_another_turn_than_the_one_answered_stops_the_thread(play):
    thread = play.opened(*TURN_STARTS[:2], note("turn/started", turn={"id": "turn-9"}))
    with contextlib.suppress(ThreadProtocolError):  # The notice may be read before `send` has its answer.
        thread.send("Go")
    stops(thread, "unexpected_turn", "UNKNOWN")


def test_nothing_can_be_steered_or_stopped_between_turns(play):
    thread = play.opened()
    for act in (lambda: thread.steer("x"), thread.interrupt):
        with pytest.raises(ThreadProtocolError, match="no_turn_running"):
            act()


def test_a_second_message_during_a_turn_is_refused(play):
    thread = play.turn()
    with pytest.raises(ThreadProtocolError, match="thread_not_idle"):
        thread.send("Again")


def test_a_refused_turn_leaves_the_thread_usable(play):
    thread = play.opened(["expect", "turn/start"], ["refuse", "no"], *TURN_STARTS, ended())
    with pytest.raises(ThreadProtocolError, match="turn_refused"):
        thread.send("Go")
    assert thread.state == "IDLE"
    thread.send("Go")
    until(thread, "TURN_ENDED")


def test_contact_lost_during_a_turn_is_unknown_and_not_finished(play):
    stops(play.turn(["exit", 0]), "process_ended", "UNKNOWN")


def test_no_answer_to_a_message_is_unknown(tmp_path):
    play = Play(tmp_path, answer_seconds=1.0)
    thread = play.opened(["expect", "turn/start"])
    with pytest.raises(ThreadProtocolError, match="answer_missing"):
        thread.send("Go")
    stops(thread, "answer_missing", "UNKNOWN")
    with pytest.raises(ThreadProtocolError, match="thread_not_idle"):
        thread.send("Go")


def test_the_end_between_turns_is_closed(play):
    stops(play.opened(["exit", 0]), "process_ended", "CLOSED")


@pytest.mark.parametrize(
    "line,reason",
    [
        ("not json", "message_invalid"),
        ("[]", "object_expected"),
        ('{"id": 1, "result": NaN}', "message_invalid"),
        ("[" * 100_000, "message_invalid"),
        ('{"id": true, "result": {}}', "answer_invalid"),
        ('{"id": 99}', "answer_invalid"),
        ('{"id": 1.5, "method": "x"}', "request_invalid"),
        ('{"method": 5}', "method_invalid"),
    ],
)
def test_a_line_outside_the_protocol_stops_the_thread(play, line, reason):
    stops(play.turn(["raw", line]), reason, "UNKNOWN")


def test_an_endless_line_stops_the_thread(play, monkeypatch):
    monkeypatch.setattr(codex_threads, "LINE_BYTES", 4096)
    stops(play.turn(["raw", "x" * 5000]), "line_incomplete", "UNKNOWN")


def test_events_nobody_reads_stop_the_thread_and_none_is_lost(play, monkeypatch):
    monkeypatch.setattr(codex_threads, "EVENTS", 5)
    thread = play.turn(*(item("completed", type="agentMessage", text=str(number)) for number in range(9)))
    deadline = time.monotonic() + 10
    while not thread.stop_reason and time.monotonic() < deadline:
        time.sleep(0.01)
    events = until(thread, "STOPPED")
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert events[-1].text == "events_not_read"


def test_a_second_turn_that_nobody_started_stops_the_thread(play):
    stops(play.turn(note("turn/started", turn={"id": "turn-9"})), "unexpected_turn", "UNKNOWN")


def test_a_helper_thread_does_not_change_this_thread(play):
    other = note("turn/started", turn={"id": "turn-9"})
    other[1]["params"]["threadId"] = "helper"
    thread = play.turn(other, ended())
    assert [event.kind for event in until(thread, "TURN_ENDED")] == ["TURN_STARTED", "TURN_ENDED"]


def test_long_text_is_marked_as_shortened(play):
    thread = play.turn(item("completed", type="agentMessage", text="x" * 70_000), ended())
    message = until(thread, "MESSAGE")[-1]
    assert message.shortened and len(message.text) == 64 * 1024


def test_quota_windows_as_codex_reports_them(play):
    window = {"usedPercent": 101, "windowDurationMins": 300, "resetsAt": 1798230000}
    report = {"rateLimits": {}, "rateLimitsByLimitId": {"codex": {"primary": window, "secondary": {"usedPercent": 7}}}}
    thread = play.opened(["expect", "account/rateLimits/read"], ["answer", report])
    assert [(limit.name, limit.used_percent, limit.resets_at) for limit in thread.limits()] == [
        ("codex primary", 100, 1798230000),
        ("codex secondary", 7, None),
    ]


@pytest.mark.parametrize("step", [["refuse", "sign in"], ["answer", {"rateLimits": {"primary": None}}]])
def test_an_unknown_quota_stays_unknown(play, step):
    thread = play.opened(["expect", "account/rateLimits/read"], step)
    assert thread.limits() is None


@pytest.mark.parametrize("text", ["", "  \n", "x" * (32 * 1024 + 1)])
def test_an_empty_or_too_long_message_is_not_sent(play, text):
    thread = play.opened()
    with pytest.raises(ValueError, match="invalid_thread_message"):
        thread.send(text)
    assert thread.state == "IDLE"
