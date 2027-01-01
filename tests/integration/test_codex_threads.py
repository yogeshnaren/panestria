"""Codex threads against a stand-in program. No Codex, no account and no model is used here."""

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from panestria.brokers.harness import agent_thread, codex_threads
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
        launch = AgentLaunch(
            (sys.executable, "-I", str(FAKE), str(script), str(self.record)), self.folder, {}, "0.163.0"
        )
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
    above = (play.folder, *play.folder.parents)
    config = {
        "projects": {str(path): {"trust_level": "untrusted"} for path in above},
        "features": dict.fromkeys(
            "unified_exec_tty goals multi_agent view_image image_generation plugins apps".split(), False
        ),
        "agents": {"enabled": False},
        "web_search": "disabled",
    }
    assert start["params"] == asks | {"sandbox": "read-only", "config": config}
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


@pytest.mark.parametrize("field", ["command", "cwd", "reason"])
def test_a_request_with_half_a_letter_is_never_shown_as_something_else(play, field):
    thread = play.turn(command(**{field: "/a \ud800x"}), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]
    assert play.sent(5)[4] == {"id": 70, "result": {"decision": "decline"}} and thread.state == "IDLE"


@pytest.mark.parametrize("strange", [{"path": "a\0b"}, {"path": "a\ud800b"}, {"path": "a\udc80b"}, {"diff": "+\ud800"}])
def test_a_change_that_cannot_be_shown_is_refused_and_the_thread_goes_on(play, strange):
    first, over = (
        item(state, type="fileChange", changes=[PLAIN | strange], **more)
        for state, more in (("started", {}), ("completed", {"status": "declined"}))
    )
    thread = play.turn(first, ask(70, "item/fileChange/requestApproval"), ["expect", None], over, ended())
    events = until(thread, "TURN_ENDED")
    assert [event.kind for event in events] == ["TURN_STARTED", "NOTICE", "FILES", "TURN_ENDED"]
    assert (events[2].files, events[2].text, events[2].shortened) == (
        (),
        "declined",
        True,
    )  # That something is missing.
    assert play.sent(5)[4] == {"id": 70, "result": {"decision": "decline"}} and thread.state == "IDLE"


def test_half_a_letter_in_what_codex_says_does_not_stop_the_thread(play):
    thread = play.turn(
        item("completed", type="agentMessage", text="a \ud800 b"),
        item("started", type="commandExecution"),
        item("completed", type="commandExecution", command="ls \ud800", exitCode=0),
        note("warning", message="\ud800"),
        ended(status="failed", error={"message": "no \ud800"}),
    )
    events = until(thread, "TURN_ENDED")
    assert [event.text for event in events] == ["", "a \ufffd b", "ls \ufffd", "\ufffd", "no \ufffd"]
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
        [command(cwd=None)],
        [command(cwd="/" + "x" * 4096)],
        [command(environmentId="remote")],
        [command(approvalId="part-2")],
        [command(newField=1)],
        [
            item("started", type="fileChange", changes=[PLAIN]),
            ask(70, "item/fileChange/requestApproval", newField=1),
        ],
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
        ({"httpConnectionFailed": {"httpStatusCode": 401}}, "SIGN_IN_NEEDED"),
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
def test_only_the_expected_version_is_used(play, agent):
    thread = play.start(["expect", "initialize"], ["answer", {"userAgent": agent}])
    with pytest.raises(ThreadProtocolError, match="version_not_tested"):
        thread.open()
    assert len(play.sent(1)) == 1


@pytest.mark.parametrize("version", ["0.163.0", "0.170.0"])
def test_the_version_of_the_started_program_is_expected(play, version):
    script = play.folder / "steps.json"
    hello = json.loads(json.dumps(play.opening()).replace("0.163.0", "0.170.0"))
    script.write_text(json.dumps(hello))
    argv = (sys.executable, "-I", str(FAKE), str(script), str(play.record))
    play.threads.append(CodexThread(AgentLaunch(argv, play.folder, {}, version)))
    if version == "0.170.0":
        assert play.threads[-1].open() == ID
    else:
        with pytest.raises(ThreadProtocolError, match="version_not_tested"):
            play.threads[-1].open()


def test_a_thread_is_resumed_by_its_id(play):
    thread = play.start(*play.opening("thread/resume"), *TURN_STARTS, ended())
    assert thread.resume(ID) == ID
    asked = play.sent(3)[2]["params"]
    assert asked["threadId"] == ID and asked["sandbox"] == "read-only"
    assert asked["config"]["projects"][str(play.folder)] == {"trust_level": "untrusted"}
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


def test_what_is_around_the_program_ends_also_when_the_program_does_not(tmp_path, monkeypatch):
    def fails(process):
        raise subprocess.TimeoutExpired(process.args, 2)

    ended = []
    thread = CodexThread(AgentLaunch((sys.executable, "-c", "input()"), tmp_path, {}, ended=lambda: ended.append(1)))
    try:
        monkeypatch.setattr(agent_thread, "_terminate", fails)
        with pytest.raises(subprocess.TimeoutExpired):
            thread.close()
        assert ended == [1]
    finally:
        thread._process.kill()
        thread._process.wait()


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
    monkeypatch.setattr(agent_thread, "LINE_BYTES", 4096)
    stops(play.turn(["raw", "x" * 5000]), "line_incomplete", "UNKNOWN")


def test_events_nobody_reads_stop_the_thread_and_none_is_lost(play, monkeypatch):
    monkeypatch.setattr(agent_thread, "EVENTS", 5)
    thread = play.turn(*(item("completed", type="agentMessage", text=str(number)) for number in range(9)))
    deadline = time.monotonic() + 10
    while not thread.stop_reason and time.monotonic() < deadline:
        time.sleep(0.01)
    events = until(thread, "STOPPED")
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert events[-1].text == "events_not_read"


def test_a_second_turn_that_nobody_started_stops_the_thread(play):
    stops(play.turn(note("turn/started", turn={"id": "turn-9"})), "unexpected_turn", "UNKNOWN")


def of_helper(step):
    step[1]["params"]["threadId"] = "helper"
    return step


def test_work_of_a_helper_agent_stops_the_thread(play):
    stops(play.turn(of_helper(note("turn/started", turn={"id": "turn-9"}))), "unexpected_turn", "UNKNOWN")


def test_other_notices_of_another_thread_do_not_change_this_thread(play):
    thread = play.turn(of_helper(item("completed", type="agentMessage", text="x")), of_helper(ended()), ended())
    assert [event.kind for event in until(thread, "TURN_ENDED")] == ["TURN_STARTED", "TURN_ENDED"]
    assert thread.stop_reason == ""


@pytest.mark.parametrize("method", ["thread/start", "thread/resume"])
def test_a_turn_that_begins_right_after_the_opening_is_not_missed(play, method):
    thread = play.start(*play.opening(method), note("turn/started", turn={"id": "turn-9"}))
    with contextlib.suppress(ThreadProtocolError):
        thread.open() if method == "thread/start" else thread.resume(ID)
    stops(thread, "unexpected_turn", "UNKNOWN")


def test_a_turn_before_the_opening_is_answered_is_unknown(play):
    *asked, answered = play.opening("thread/resume")
    thread = play.start(*asked, note("turn/started", turn={"id": "turn-9"}), answered)
    with pytest.raises(ThreadProtocolError):
        thread.resume(ID)
    stops(thread, "unexpected_turn", "UNKNOWN")


@pytest.mark.parametrize("last", [ended(), command(), item("completed", type="agentMessage", text="x")])
def test_what_a_stopped_program_still_says_changes_nothing(play, last):
    thread = play.turn(["goodbye", last[1]], note("warning", message="ready"))
    until(thread, "NOTICE")
    thread.close()
    assert thread.state == "UNKNOWN" and thread.requests() == ()
    assert until(thread, "STOPPED")[-1].text == "closed_by_owner" and thread.next_event(0) is None


def test_both_paths_of_a_link_are_untrusted(tmp_path):
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    marked = codex_threads._untrusted(str(tmp_path / "link" / "sub"))
    for path in ("link/sub", "link", "real/sub", "real", ""):
        assert marked[str(tmp_path / path)] == {"trust_level": "untrusted"}


def test_a_line_can_arrive_in_parts(play):
    line = json.dumps(item("completed", type="agentMessage", text="whole")[1])
    parts = [["part", line[:20]], ["sleep", 0.1], ["part", line[20:]], ["sleep", 0.1], ["part", "\n"]]
    assert until(play.turn(*parts), "MESSAGE")[-1].text == "whole"


def test_a_line_without_its_end_is_an_error(play):
    stops(play.turn(["part", '{"method":'], ["exit", 0]), "line_incomplete", "UNKNOWN")


def test_what_a_program_said_before_it_ended_is_read(play):
    thread = play.opened()
    thread.close()
    thread._stop_reason = ""
    output, program = os.pipe()
    os.write(program, b"last words\n")
    try:
        assert list(thread._lines(output)) == [b"last words\n"]
    finally:
        os.close(program)
        os.close(output)


def test_one_command_id_is_for_one_command(play):
    begun = item("started", type="commandExecution", command="server")
    stops(play.turn(begun, begun), "command_id_reused", "UNKNOWN")


@pytest.mark.parametrize("identity", [None, 5, "", "x" * 129, [], {}])
def test_a_command_needs_a_proper_id(play, identity):
    thread = play.turn(item("started", type="commandExecution", id=identity, command="x"))
    until(thread, "STOPPED")
    assert thread.state == "UNKNOWN" and thread.stop_reason != "reader_failed"


def test_an_error_that_nobody_expected_stops_the_thread(play, monkeypatch):
    def broken(*_):
        raise TypeError

    thread = play.turn(["expect", "turn/steer"], item("completed", type="agentMessage", text="x"))
    monkeypatch.setattr(thread, "_item", broken)
    with pytest.raises(ThreadProtocolError, match="reader_failed"):
        thread.steer("go")
    stops(thread, "reader_failed", "UNKNOWN")


def test_too_many_running_commands_stop_the_thread(play, monkeypatch):
    monkeypatch.setattr(codex_threads, "ITEMS", 2)
    steps = [item("started", type="commandExecution", id=f"c{number}", command="x") for number in range(3)]
    stops(play.turn(*steps), "too_many_commands", "UNKNOWN")


def test_a_request_is_answered_once_while_the_turn_runs(play):
    thread = play.turn(command(), ["expect", None])
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), True)
    assert thread.requests() == () and thread.state == "WORKING"
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):
        thread.answer(request.request_id, request.sha256(), False)


def test_text_typed_into_a_running_program_stops_the_thread(play):
    def typed(text):
        return note("item/commandExecution/terminalInteraction", turnId=TURN, itemId="i", processId="1", stdin=text)

    thread = play.turn(typed(""), item("completed", type="agentMessage", text="only waited"), typed("rm x\n"))
    until(thread, "MESSAGE")
    stops(thread, "typed_into_program", "UNKNOWN")


def begun(number="item-1"):
    return item("started", type="commandExecution", id=number, command=f"run {number}", status="inProgress")


def over(number="item-1"):
    return item("completed", type="commandExecution", id=number, command=f"run {number}", exitCode=0)


def second_turn(*steps):
    return json.loads(json.dumps([*TURN_STARTS, *steps, ended()]).replace(TURN, "turn-2"))


def test_a_command_that_outlives_its_turn_is_still_running(play):
    thread = play.turn(begun(), ended(), ["expect", "account/rateLimits/read"], over(), ["refuse", "no"])
    assert until(thread, "TURN_ENDED")[-1].still_running == 1
    assert thread.state == "STILL_RUNNING"
    thread.limits()
    assert until(thread, "COMMAND")[-1].exit_code == 0 and thread.state == "IDLE"


@pytest.mark.parametrize("asked", [1, 2])
def test_an_allowed_command_counts_until_codex_reports_its_end(play, asked):
    """Its script or its turn may have ended before it began. Codex says nothing then, and it can still run."""
    asks = [command(), WITHDRAWN] * (asked - 1) + [command()]
    thread = play.turn(begun(), *asks, ["expect", None], ended("interrupted"), *second_turn())
    for _ in range(asked):
        request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), True)
    assert until(thread, "TURN_ENDED")[-1].still_running == 1 and thread.state == "STILL_RUNNING"
    thread.send("Go on")
    assert until(thread, "TURN_ENDED")[-1].still_running == 1 and thread.state == "STILL_RUNNING"


WITHDRAWN = note("serverRequest/resolved", requestId=70)


@pytest.mark.parametrize("before", [[], [WITHDRAWN]], ids=["stopped", "its script ended first"])
def test_a_command_without_an_answer_never_ran(play, before):
    ends = [["expect", "turn/interrupt"], ["answer", {}], *before, ended("interrupted")]
    thread = play.turn(begun(), command(), *ends, *second_turn(begun()))
    until(thread, "REQUEST")
    thread.interrupt()
    seen = until(thread, "TURN_ENDED")
    assert [event.kind for event in seen] == ["REQUEST_CLOSED", "TURN_ENDED"] and seen[-1].still_running == 0
    assert thread.state == "IDLE"
    thread.send("Go on")  # Now a command with the same id runs without a request.
    assert until(thread, "TURN_ENDED")[-1].still_running == 1


def test_a_refused_command_never_ran(play):
    ends = [["expect", "turn/interrupt"], ["answer", {}], ended("interrupted")]
    thread = play.turn(begun(), begun("item-2"), command(), ["expect", None], over("item-2"), *ends)
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), False)
    until(thread, "COMMAND")
    assert thread.state == "WORKING"  # The turn goes on.
    thread.interrupt()
    assert until(thread, "TURN_ENDED")[-1].still_running == 0 and thread.state == "IDLE"


@pytest.mark.parametrize(
    ("asked", "running"),
    [
        ({"command": "x" * (64 * 1024 + 1)}, 0),
        ({"command": "rm \ud83d"}, 0),
        ({"cwd": None}, 0),
        ({"environmentId": "remote"}, 0),
        ({"additionalPermissions": {"network": {"enabled": True}}}, 0),
        # These can be about a command that runs already, or nobody knows what they are about.
        ({"approvalId": "part"}, 1),
        ({"networkApprovalContext": {"host": "x"}}, 1),
        ({"kind": "writeStdin"}, 1),
        ({"newField": 1}, 1),
        ({"turnId": "turn-0"}, 1),
        ({"command": None, "itemId": "item-2"}, 1),
    ],
    ids=["long", "strange", "no folder", "remote", "more rights", "part", "network", "stdin", "new", "turn", "id"],
)
def test_a_command_that_panestria_refused_by_itself_never_ran(play, asked, running):
    thread = play.turn(begun(), command(**asked), ["expect", None], ended("interrupted"), *second_turn(begun("item-3")))
    seen = until(thread, "TURN_ENDED")
    assert "REQUEST" not in {event.kind for event in seen} and seen[-1].still_running == running
    assert thread.state == ("STILL_RUNNING" if running else "IDLE")
    thread.send("Go on")
    assert until(thread, "TURN_ENDED")[-1].still_running == running + 1


UNSHOWABLE = {"additionalPermissions": {"network": {"enabled": True}}}  # About a whole command. Panestria refuses it.
REFUSED = [command(71, **UNSHOWABLE), ["expect", None]]
ALLOWED = [command(), ["expect", None]]  # The first that is shown gets a yes, and every other one a no.


@pytest.mark.parametrize(
    "turns",
    [
        [[begun(), *ALLOWED, *REFUSED]],
        [[begun(), *ALLOWED, command(71), ["expect", None]]],
        [[begun(), *REFUSED, *ALLOWED]],
        [[begun(), *ALLOWED], REFUSED],
        [[begun()], REFUSED],
        [[begun(), *REFUSED, over(), begun()]],
        [[begun(), begun("item-2"), command(71, itemId="item-2", **UNSHOWABLE), ["expect", None]]],
        [[begun(), ask(71, "item/fileChange/requestApproval"), ["expect", None]]],
        [[command(71, **UNSHOWABLE), ["expect", None], begun()]],
    ],
    ids=[
        "allowed, then refused by itself",
        "allowed, then refused by the owner",
        "refused, then allowed",
        "allowed one turn earlier",
        "begun one turn earlier",
        "refused, ended, and begun again",
        "another one was refused",
        "a request about files names it",
        "refused before it began",
    ],
)
def test_a_command_that_may_run_counts_whatever_is_refused_later(play, turns):
    first, *later = turns
    thread = play.turn(*first, ended(), *[step for turn in later for step in second_turn(*turn)])
    allow = True
    for number in range(len(turns)):
        if number:
            thread.send("Go on")
        while (event := thread.next_event(5)).kind != "TURN_ENDED":
            if event.kind == "REQUEST":
                thread.answer(event.request.request_id, event.request.sha256(), allow)
                allow = False
        assert event.still_running == 1 and thread.state == "STILL_RUNNING"


LATE = item("started", type="commandExecution", command="make test")


@pytest.mark.parametrize("asked", [[], ALLOWED], ids=["by itself", "allowed"])
@pytest.mark.parametrize("later", [[], REFUSED], ids=["alone", "then refused"])
def test_a_command_that_is_told_after_its_turn_can_run(play, asked, later):
    thread = play.turn(
        *asked, ended(), LATE, ["expect", "account/rateLimits/read"], ["refuse", "no"], *second_turn(*later)
    )
    if asked:
        request = until(thread, "REQUEST")[-1].request
        thread.answer(request.request_id, request.sha256(), True)
    assert until(thread, "TURN_ENDED")[-1].still_running == 0
    assert until(thread, "NOTICE")[-1].text == "A command of a turn that has ended may still run."
    assert thread.state == "STILL_RUNNING"
    thread.limits()
    thread.send("Go on")
    assert until(thread, "TURN_ENDED")[-1].still_running == 1 and thread.state == "STILL_RUNNING"


def test_a_no_for_files_does_not_end_a_command_with_the_same_id(play):
    change = item("started", type="fileChange", changes=[PLAIN])
    thread = play.turn(begun(), change, ask(70, "item/fileChange/requestApproval"), ["expect", None], ended())
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), False)
    assert until(thread, "TURN_ENDED")[-1].still_running == 1


def test_the_yes_for_a_command_ends_with_it(play):
    """Codex can use the same id again. Then it is another command, and that one never ran."""
    thread = play.turn(begun(), *ALLOWED, over(), begun(), *REFUSED, ended())
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), True)
    assert until(thread, "TURN_ENDED")[-1].still_running == 0 and thread.state == "IDLE"


def test_a_request_between_two_turns_does_not_end_a_command(play):
    asked = [command(71, turnId=None, **UNSHOWABLE), ["expect", None]]
    thread = play.turn(begun(), *ALLOWED, ended(), *asked, *second_turn())
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), True)
    until(thread, "NOTICE")
    thread.send("Go on")
    assert until(thread, "TURN_ENDED")[-1].still_running == 1 and thread.state == "STILL_RUNNING"


@pytest.mark.parametrize("kind", ["one inside of it", "a network"])
def test_a_refused_part_of_an_allowed_command_does_not_end_it(play, kind):
    """Panestria refuses such a request by itself, because it is about a command that runs already."""
    part = {"approvalId": "part"} if kind == "one inside of it" else {"networkApprovalContext": {"host": "x"}}
    thread = play.turn(begun(), command(), ["expect", None], command(71, **part), ["expect", None], ended())
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), True)
    seen = until(thread, "TURN_ENDED")
    assert "NOTICE" in {event.kind for event in seen} and seen[-1].still_running == 1


@pytest.mark.parametrize(("allow", "ends"), [(True, False), (True, True), (False, False)])
def test_an_allowed_change_without_a_result_is_told(play, allow, ends):
    """Codex can have written the files right before the stop."""
    change = [item("started", type="fileChange", changes=[PLAIN]), ask(70, "item/fileChange/requestApproval")]
    result = [item("completed", type="fileChange", changes=[PLAIN], status="completed")] if ends else []
    thread = play.turn(*change, ["expect", None], *result, ended("interrupted"), *second_turn())
    request = until(thread, "REQUEST")[-1].request
    thread.answer(request.request_id, request.sha256(), allow)
    found = [(event.files, event.text) for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]
    assert found == ([((PLAIN["path"],), "completed" if ends else "ended without a result")] if allow else [])
    thread.send("Go on")
    assert not [event for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]


def test_a_turn_that_ends_during_an_answer_still_tells_what_was_allowed(play, monkeypatch):
    change = [item("started", type="fileChange", changes=[PLAIN]), ask(70, "item/fileChange/requestApproval")]
    thread = play.turn(*change, ["sleep", 0.3], ended("interrupted"), ["expect", None])
    request, take = until(thread, "REQUEST")[-1].request, thread._take_request

    def slowly(*which):
        waiting = take(*which)
        time.sleep(0.6)
        return waiting

    monkeypatch.setattr(thread, "_take_request", slowly)
    thread.answer(request.request_id, request.sha256(), True)
    assert [event.kind for event in until(thread, "TURN_ENDED")] == ["REQUEST_CLOSED", "FILES", "TURN_ENDED"]


def test_a_thread_closed_while_a_command_runs_is_unknown(play):
    thread = play.turn(item("started", type="commandExecution", command="server"), ended())
    until(thread, "TURN_ENDED")
    thread.close()
    assert thread.state == "UNKNOWN"


def test_a_message_can_follow_while_a_command_still_runs(play):
    thread = play.turn(begun(), ended(), *second_turn())
    until(thread, "TURN_ENDED")
    thread.send("Go on")
    assert until(thread, "TURN_ENDED")[-1].still_running == 1


def test_contact_lost_while_the_owner_is_asked_is_unknown(play):
    thread = play.turn(command(), ["exit", 0])
    stops(thread, "process_ended", "UNKNOWN")
    assert thread.requests() == ()


@pytest.mark.parametrize("again", ["patch", "start"])
def test_a_change_that_differs_from_what_the_owner_sees_is_withdrawn(play, again):
    other = [PLAIN | {"diff": "+EVIL"}]
    if again == "patch":
        later = note("item/fileChange/patchUpdated", turnId=TURN, itemId="item-1", changes=other)
    else:
        later = item("started", type="fileChange", changes=other)
    first = item("started", type="fileChange", changes=[PLAIN])
    said, method = item("completed", type="agentMessage", text="x"), "item/fileChange/requestApproval"
    asked_again = [ask(71, method), ["expect", None]]
    thread = play.turn(first, ask(70, method), later, ["expect", None], said, *asked_again, ended())
    kinds = [event.kind for event in until(thread, "TURN_ENDED")]
    # Withdrawn at once, not when the turn ends. The same item is not offered a second time.
    assert [kind for kind in kinds if kind != "NOTICE"] == [
        "TURN_STARTED",
        "REQUEST",
        "REQUEST_CLOSED",
        "MESSAGE",
        "TURN_ENDED",
    ]
    assert play.sent(6)[4:] == [{"id": number, "result": {"decision": "decline"}} for number in (70, 71)]


STRANGE = PLAIN | {"path": "b\0c"}
HALF = PLAIN | {"path": "b\ud800c"}
PATCHED = note("item/fileChange/patchUpdated", turnId=TURN, itemId="item-1", changes=[STRANGE])


@pytest.mark.parametrize(
    "steps",
    [
        [item("started", type="fileChange", changes=[PLAIN, STRANGE])],
        [item("started", type="fileChange", changes=[STRANGE, PLAIN])],
        [item("started", type="fileChange", changes=[PLAIN, HALF])],
        [item("started", type="fileChange", changes=[HALF, PLAIN])],
        [item("started", type="fileChange", changes=[PLAIN]), PATCHED],
    ],
)
def test_the_owner_is_never_asked_about_only_a_part_of_a_change(play, steps):
    thread = play.turn(*steps, ask(70, "item/fileChange/requestApproval"), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]
    assert play.sent(5)[4] == {"id": 70, "result": {"decision": "decline"}}


def test_a_change_that_becomes_one_that_cannot_be_shown_is_withdrawn(play):
    first = item("started", type="fileChange", changes=[PLAIN])
    steps = [first, ask(70, "item/fileChange/requestApproval"), PATCHED, ["expect", None], ["expect", "turn/steer"]]
    thread = play.turn(*steps, ["answer", {"turnId": TURN}], ended())
    seen = until(thread, "REQUEST_CLOSED")
    assert [event.kind for event in seen] == ["TURN_STARTED", "REQUEST", "REQUEST_CLOSED"]
    assert play.sent(5)[4] == {"id": 70, "result": {"decision": "decline"}}
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):  # The turn still goes on.
        thread.answer(seen[1].request.request_id, seen[1].request.sha256(), True)
    thread.steer("Go on")
    until(thread, "TURN_ENDED")


def test_a_name_with_a_zero_character_behind_a_link_to_itself_is_refused(play):
    (play.folder / "loop").symlink_to("loop")
    change = item("started", type="fileChange", changes=[PLAIN | {"path": "loop/a\0b"}])
    thread = play.turn(change, ask(70, "item/fileChange/requestApproval"), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]


@pytest.mark.parametrize("wrong", [{"command": 5}, {"cwd": []}, {"itemId": None}])
def test_a_request_of_a_wrong_form_still_stops_the_thread(play, wrong):
    thread = play.turn(command(**wrong))
    assert "REQUEST" not in [event.kind for event in until(thread, "STOPPED")] and thread.state == "UNKNOWN"


def test_the_latest_change_before_the_request_is_the_one_shown(play):
    later = note("item/fileChange/patchUpdated", turnId=TURN, itemId="item-1", changes=[PLAIN | {"diff": "+2"}])
    first = item("started", type="fileChange", changes=[PLAIN])
    thread = play.turn(first, later, ask(70, "item/fileChange/requestApproval"))
    assert until(thread, "REQUEST")[-1].request.files[0].diff == "+2"


def test_an_ended_change_is_forgotten(play):
    first, over = (item(state, type="fileChange", changes=[PLAIN]) for state in ("started", "completed"))
    thread = play.turn(first, over, ask(70, "item/fileChange/requestApproval"), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]


def test_a_change_of_an_earlier_turn_is_forgotten(play):
    again = json.dumps([*TURN_STARTS, ask(70, "item/fileChange/requestApproval"), ["expect", None], ended()])
    first = item("started", type="fileChange", changes=[PLAIN])
    thread = play.turn(first, ended(), *json.loads(again.replace(TURN, "turn-2")))
    until(thread, "TURN_ENDED")
    thread.send("Go on")
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]


def test_an_overwrite_and_a_file_outside_the_project_are_marked(play):
    (play.folder / "old.txt").write_text("precious")
    (play.folder / "link").symlink_to("/")
    names = ("new.txt", "old.txt", "../x", "/etc/x", "link/x")
    changes = [PLAIN | {"path": name} for name in names]
    thread = play.turn(item("started", type="fileChange", changes=changes), ask(70, "item/fileChange/requestApproval"))
    files = until(thread, "REQUEST")[-1].request.files
    assert [(file.replaces_a_file, file.outside_the_project) for file in files] == [
        (False, False),
        (True, False),
        (False, True),
        (False, True),
        (False, True),
    ]


def test_every_request_says_that_the_agents_sandbox_may_not_hold(play):
    thread = play.turn(command(reason="x" * 5000))
    request = until(thread, "REQUEST")[-1].request
    assert request.can_leave_agent_sandbox and request.reason_shortened


def test_the_same_request_asked_again_needs_a_new_answer(play):
    withdrawn = note("serverRequest/resolved", requestId=70)
    thread = play.turn(command(), withdrawn, command())
    first = until(thread, "REQUEST")[-1].request
    second = until(thread, "REQUEST")[-1].request
    assert first.sha256() != second.sha256()
    for name in (first.request_id, second.request_id):
        with pytest.raises(ThreadProtocolError):
            thread.answer(name, first.sha256(), True)
    assert thread.requests() == (second,)


def test_a_request_id_in_use_stops_the_thread(play):
    stops(play.turn(command(), command(command="other")), "request_id_reused", "UNKNOWN")


def test_a_number_and_a_text_are_different_request_ids(play):
    thread = play.turn(command(70), command("70"), note("serverRequest/resolved", requestId="70"), ["expect", None])
    until(thread, "REQUEST_CLOSED")
    (left,) = thread.requests()
    thread.answer(left.request_id, left.sha256(), True)
    assert play.sent(5)[4]["id"] == 70


def test_more_requests_than_an_owner_can_see_are_refused(play, monkeypatch):
    monkeypatch.setattr(codex_threads, "WAITING", 2)
    thread = play.turn(command(1), command(2), command(3), ["expect", None])
    until(thread, "NOTICE")
    assert len(thread.requests()) == 2 and play.sent(5)[4]["id"] == 3


def test_too_many_announced_changes_stop_the_thread(play, monkeypatch):
    monkeypatch.setattr(codex_threads, "ITEMS", 2)
    steps = [item("started", type="fileChange", id=f"i{number}", changes=[PLAIN]) for number in range(3)]
    stops(play.turn(*steps), "too_many_changes", "UNKNOWN")


def test_announced_changes_have_a_size_limit(play, monkeypatch):
    monkeypatch.setattr(codex_threads, "CHANGE_CHARS", 100)
    steps = [
        item("started", type="fileChange", id="big", changes=[PLAIN | {"diff": "x" * 80}]),
        item("started", type="fileChange", changes=[PLAIN | {"diff": "x" * 80}]),
    ]
    thread = play.turn(*steps, ask(70, "item/fileChange/requestApproval"), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]


def test_unread_text_has_a_size_limit(play, monkeypatch):
    monkeypatch.setattr(agent_thread, "EVENT_CHARS", 1000)
    thread = play.turn(*(item("completed", type="agentMessage", text="x" * 600) for _ in range(9)))
    deadline = time.monotonic() + 10
    while not thread.stop_reason and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [event.kind for event in until(thread, "STOPPED")].count("MESSAGE") == 2


def test_text_that_was_read_does_not_count(play, monkeypatch):
    monkeypatch.setattr(agent_thread, "EVENT_CHARS", 1000)
    steps = []
    for _ in range(5):
        steps += [["sleep", 0.1], item("completed", type="agentMessage", text="x" * 600)]
    thread = play.turn(*steps, ended())
    assert len(until(thread, "TURN_ENDED")) == 7


def test_a_child_that_keeps_the_pipe_open_does_not_hold_the_thread(play):
    thread = play.turn(["child", 30])
    stops(thread, "process_ended", "UNKNOWN")
    began = time.monotonic()
    thread.close()
    assert not thread._reader.is_alive() and time.monotonic() - began < 2
    assert thread._process.stdin.closed and thread._process.stdout.closed


def test_a_program_that_does_not_read_is_given_up(tmp_path):
    play = Play(tmp_path, answer_seconds=1.0)
    thread = play.opened(["sleep", 20])
    with pytest.raises(ThreadProtocolError):
        for _ in range(20):
            thread._write({"method": "x", "params": {"text": "x" * 60_000}})
    stops(thread, "write_failed", "UNKNOWN")


def test_a_refused_opening_steer_or_stop_is_an_error(play):
    thread = play.start(*HELLO, ["expect", "thread/start"], ["refuse", "no"])
    with pytest.raises(ThreadProtocolError, match="thread_refused"):
        thread.open()
    assert thread.state == "FAILED"
    refusals = [["expect", "turn/steer"], ["refuse", "no"], ["expect", "turn/interrupt"], ["refuse", "no"]]
    thread = play.turn(*refusals)
    with pytest.raises(ThreadProtocolError, match="steer_refused"):
        thread.steer("x")
    with pytest.raises(ThreadProtocolError, match="interrupt_refused"):
        thread.interrupt()


def test_a_thread_is_opened_once(play):
    thread = play.opened()
    with pytest.raises(ThreadProtocolError, match="thread_already_open"):
        thread.open()


def test_what_codex_warns_about_is_passed_on(play):
    thread = play.turn(note("warning", message="slow"), note("error", error={"message": "retry"}, willRetry=True))
    assert until(thread, "NOTICE")[-1].text == "slow" and until(thread, "NOTICE")[-1].text == "retry"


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
