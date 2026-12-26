"""Claude Code threads against a stand-in program. No Claude, account or model is used here."""

import json
import sys
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from test_codex_threads import stops, until

from panestria.brokers.harness import claude_threads
from panestria.brokers.harness.agent_thread import AgentLaunch, ThreadProtocolError
from panestria.brokers.harness.claude_threads import CAPABILITIES, CLAUDE_VERSION, ClaudeThread
from panestria.contracts.threads import CAN_ADD

FAKE = Path(__file__).parents[1] / "fixtures" / "fake_claude.py"
OPEN = [["expect", "initialize"], ["done"]]
SETUP = {
    "claude_code_version": CLAUDE_VERSION,
    "permissionMode": "default",
    "tools": ["Bash", "Edit", "Read", "Write"],
    "mcp_servers": [],
    "plugins": [],
}


def say(kind, **values):
    return ["say", {"type": kind, "session_id": "$THREAD"} | values]


def begins(**values):
    return say("system", subtype="init", **SETUP | values)


GO = [["expect", "user"], begins(), ["read"]]


def said(*content, **values):
    return say("assistant", message={"content": list(content)}, **values)


def text(words):
    return {"type": "text", "text": words}


def tool(name="Bash", number="tool-1", **given):
    return said({"type": "tool_use", "id": number, "name": name, "input": given})


def result(number="tool-1", failed=False, told=None):
    part = {"type": "tool_result", "tool_use_id": number, "is_error": failed}
    return say("user", message={"content": [part]}, tool_use_result=told)


def ask(name="Bash", number="tool-1", request="r-1", **given):
    asked = {"subtype": "can_use_tool", "tool_name": name, "input": given, "tool_use_id": number}
    suggestions = [{"type": "setMode", "mode": "acceptEdits", "destination": "session"}]
    return [
        "say",
        {"type": "control_request", "request_id": request, "request": asked | {"permission_suggestions": suggestions}},
    ]


def wants(name="Bash", **given):
    return [tool(name, **given), ask(name, **given)]


def ended(reason="completed", failed=False, **values):
    return say("result", terminal_reason=reason, is_error=failed, **values)


def tasks(*names):
    return say("system", subtype="background_tasks_changed", tasks=[{"task_id": name} for name in names])


class Play:
    def __init__(self, folder):
        self.folder, self.record, self.threads = folder, folder / "record", []

    def start(self, *steps, continues=None, seconds=10.0):
        script = self.folder / "steps.json"
        script.write_text(json.dumps(steps))
        launch = AgentLaunch((sys.executable, "-I", str(FAKE), str(script), str(self.record)), self.folder, {})
        self.threads.append(ClaudeThread(launch, continues=continues, answer_seconds=seconds))
        return self.threads[-1]

    def turn(self, *steps):
        thread = self.start(*OPEN, *GO, *steps)
        thread.open()
        thread.send("Fix the test")
        return thread

    def sent(self, count):
        deadline = time.monotonic() + 10
        while len(lines := [json.loads(line) for line in self.record.read_text().splitlines()]) < count:
            assert time.monotonic() < deadline, lines
            time.sleep(0.01)
        return lines


@pytest.fixture
def play(tmp_path):
    play = Play(tmp_path)
    yield play
    for thread in play.threads:
        thread.close()
        assert thread._process.poll() is not None


def request_of(thread):
    return until(thread, "REQUEST")[-1].request


def kinds(thread, last="TURN_ENDED"):
    return [event.kind for event in until(thread, last)]


def test_a_whole_turn(play):
    thread = play.turn(said(text("I test it.")), tool(command="make"), result(), said(text("Done.")), ended())
    seen = until(thread, "TURN_ENDED")
    assert [(event.kind, event.text) for event in seen] == [
        ("TURN_STARTED", ""),
        ("MESSAGE", "I test it."),
        ("COMMAND", "make"),
        ("MESSAGE", "Done."),
        ("TURN_ENDED", ""),
    ]
    assert seen[-1].result == "DONE" and thread.state == "IDLE" and {event.turn_id for event in seen} == {"1"}
    first, message = play.sent(2)
    assert first == {"type": "control_request", "request_id": "1", "request": {"subtype": "initialize", "hooks": None}}
    assert message["message"] == {"role": "user", "content": "Fix the test"} and UUID(message["uuid"])
    thread.close()
    assert thread.state == "CLOSED"


def test_the_program_starts_without_anything_that_a_project_could_set(play):
    thread = play.start(*OPEN)
    thread_id = thread.open()
    arguments = thread._process.args[5:]
    assert arguments[-2:] == ("--session-id", thread_id) and UUID(thread_id)
    fixed = " ".join(arguments[:-2])
    for part in (
        "--permission-mode manual --permission-prompt-tool stdio",
        "--restricted --setting-sources  --strict-mcp-config --disable-slash-commands",
        "--tools Bash,Edit,Read,Write",
    ):
        assert part in fixed
    assert "bypass" not in fixed and "dangerously" not in fixed


def test_a_thread_is_continued_by_its_own_id(play):
    known = str(uuid4())
    thread = play.start(*OPEN, *GO, ended(), continues=known)
    for wrong in (thread.open, lambda: thread.resume(str(uuid4()))):
        with pytest.raises(ThreadProtocolError, match="other_thread_expected"):
            wrong()
    assert thread.resume(known) == known and thread._process.args[-2:] == ("--resume", known)
    with pytest.raises(ThreadProtocolError, match="thread_already_open"):
        thread.resume(known)
    with pytest.raises(ThreadProtocolError, match="other_thread_expected"):
        play.start().resume(known)
    with pytest.raises(ThreadProtocolError, match="name_expected"):
        play.start(continues="--dangerously-skip-permissions")


@pytest.mark.parametrize("step", [["say", {"type": "result", "is_error": True}], ["refuse"]])
def test_a_program_that_does_not_open_fails(play, step):
    thread = play.start(["expect", "initialize"], step)
    with pytest.raises(ThreadProtocolError, match="thread_refused"):
        thread.open()
    assert (thread.state, thread.stop_reason) == ("FAILED", "thread_refused")


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"claude_code_version": "2.1.274"}, "version_not_tested"),
        ({"permissionMode": "acceptEdits"}, "settings_not_accepted"),
        ({"permissionMode": "bypassPermissions"}, "settings_not_accepted"),
        ({"tools": ["Bash", "WebFetch"]}, "settings_not_accepted"),
        ({"tools": None}, "settings_not_accepted"),
        ({"mcp_servers": [{"name": "x"}]}, "settings_not_accepted"),
        ({"plugins": [{"name": "x"}]}, "settings_not_accepted"),
        ({"session_id": "other"}, "other_thread_reported"),
    ],
)
def test_another_setup_stops_the_thread(play, values, reason):
    thread = play.start(*OPEN, ["expect", "user"], begins(**values))
    thread.open()
    thread.send("Go")
    stops(thread, reason, "UNKNOWN")


@pytest.mark.parametrize("allow", [True, False])
def test_the_owner_answers_a_command(play, allow):
    given = {"command": "make\ntest", "description": "Runs it", "timeout": 1000}
    told = "Error: Exit code 2\nExit code 7" if allow else "Error: The owner did not allow this."
    thread = play.turn(*wants(**given), ["expect", "answer"], result(failed=True, told=told), ended())
    asked = request_of(thread)
    assert (asked.kind, asked.command, asked.reason, asked.folder) == (
        "COMMAND",
        "make\ntest",
        "Runs it",
        str(play.folder),
    )
    assert not asked.folder_is_told and asked.can_leave_agent_sandbox and thread.state == "NEEDS_YOU"
    with pytest.raises(ThreadProtocolError, match="request_changed"):
        thread.answer(asked.request_id, "0" * 64, True)
    thread.answer(asked.request_id, asked.sha256(), allow)
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):
        thread.answer(asked.request_id, asked.sha256(), allow)
    answer = play.sent(3)[2]["response"]
    assert (answer["subtype"], answer["request_id"]) == ("success", "r-1")
    if allow:
        # Exactly what was shown, and nothing that allows more.
        assert answer["response"] == {"behavior": "allow", "updatedInput": given}
    else:
        assert answer["response"]["behavior"] == "deny"
    seen = until(thread, "TURN_ENDED")
    assert [event.exit_code for event in seen if event.kind == "COMMAND"] == ([2] if allow else [])
    assert seen[-1].still_running == 0


@pytest.mark.parametrize(
    ("name", "given", "change", "diff"),
    [
        (
            "Write",
            {"file_path": "a", "content": "x\ny"},
            "add",
            "@@ the whole file @@\n+x\n+y\n\\ No line feed at the end\n",
        ),
        ("Write", {"file_path": "a", "content": "x\n"}, "add", "@@ the whole file @@\n+x\n"),
        ("Write", {"file_path": "a", "content": ""}, "add", "@@ the whole file @@\n"),
        ("Edit", {"file_path": "a", "old_string": "", "new_string": "x\n"}, "add", "@@ the whole file @@\n+x\n"),
        (
            "Edit",
            {"file_path": "a", "old_string": "x\r", "new_string": "y"},
            "update",
            "@@ in the one place that has it @@\n-x\r\n+y\n",
        ),
        (
            "Edit",
            {"file_path": "a", "old_string": "x\n", "new_string": "x", "replace_all": False},
            "update",
            "@@ in the one place that has it @@\n-x\n+x\n\\ No line feed at the end\n",
        ),
        (
            "Edit",
            {"file_path": "a", "old_string": "x", "new_string": "", "replace_all": True},
            "update",
            "@@ in every place that has it @@\n-x\n",
        ),
    ],
)
def test_a_change_is_shown_whole(play, name, given, change, diff):
    thread = play.turn(*wants(name, **given), ["expect", "answer"], result(), ended())
    asked = request_of(thread)
    (file,) = asked.files
    assert (file.path, file.change, file.diff) == ("a", change, diff)
    assert not file.replaces_a_file and not file.outside_the_project
    thread.answer(asked.request_id, asked.sha256(), True)
    found = [(event.files, event.text) for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]
    assert found == [(("a",), "completed")]


def test_a_replaced_file_and_a_file_outside_are_marked(play):
    (play.folder / "there").write_text("x")
    (play.folder / "link").symlink_to("/etc")
    (file,) = request_of(play.turn(*wants("Write", file_path="there", content="new"))).files
    assert file.replaces_a_file and not file.outside_the_project
    for path in ("link/passwd", "../b", "/etc/passwd"):
        (file,) = request_of(play.turn(*wants("Edit", file_path=path, old_string="a", new_string="b"))).files
        assert file.outside_the_project and not file.replaces_a_file


@pytest.mark.parametrize(
    ("name", "given"),
    [
        ("WebFetch", {"url": "https://example.org"}),
        ("Read", {"file_path": "/etc/passwd"}),
        ("Bash", {"command": ""}),
        ("Bash", {"command": 5}),
        ("Bash", {"command": "x" * 65_537}),
        ("Bash", {"command": "ls", "description": 5}),
        ("Bash", {"command": "ls", "something_new": True}),
        ("Write", {"file_path": "a"}),
        ("Write", {"file_path": "", "content": "x"}),
        ("Write", {"file_path": "a", "content": "x" * 65_537}),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": 5}),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": "y", "replace_all": "no"}),
    ],
)
def test_what_cannot_be_shown_whole_is_declined(play, name, given):
    thread = play.turn(*wants(name, **given), ["expect", "answer"], result(failed=True), ended())
    assert kinds(thread) == ["TURN_STARTED", "NOTICE", "TURN_ENDED"]
    assert play.sent(3)[2]["response"]["response"]["behavior"] == "deny"


def test_a_request_for_an_unknown_tool_use_or_of_another_kind_is_declined(play):
    other = ["say", {"type": "control_request", "request_id": "h", "request": {"subtype": "hook_callback"}}]
    thread = play.turn(ask(command="ls"), ["expect", "answer"], other, ["expect", "answer"], ended())
    assert kinds(thread) == ["TURN_STARTED", "NOTICE", "NOTICE", "TURN_ENDED"]
    first, second = play.sent(4)[2:]
    assert first["response"]["response"]["behavior"] == "deny" and second["response"]["subtype"] == "error"


def test_a_stop_takes_back_what_was_not_read_yet(play):
    cancelled = say("command_lifecycle", command_uuid="other", state="cancelled")
    rejected = result(failed=True, told="User rejected tool use")
    thread = play.turn(
        *wants(command="ls"),
        ["expect", "user"],
        ["expect", "cancel_async_message"],
        cancelled,
        ["done"],
        ["expect", "interrupt"],
        ["say", {"type": "control_cancel_request", "request_id": "r-1"}],
        ["done"],
        rejected,
        ended("aborted_tools", failed=True),
    )
    request_of(thread)
    thread.steer("Also this")
    thread._unread.add("other")  # Its id is random, and the stand-in cannot know it.
    message = play.sent(3)[2]
    thread._unread.discard(message["uuid"])
    thread.interrupt()
    seen = until(thread, "TURN_ENDED")
    assert [event.kind for event in seen] == ["REQUEST_CLOSED", "TURN_ENDED"]
    assert seen[-1].result == "INTERRUPTED" and thread.state == "IDLE" and thread.requests() == ()
    take_back, stop = [line["request"] for line in play.sent(5)[3:]]
    assert take_back == {"subtype": "cancel_async_message", "message_uuid": "other"}
    assert stop == {"subtype": "interrupt"}
    with pytest.raises(ThreadProtocolError, match="no_turn_running"):
        thread.interrupt()


def test_a_command_that_a_stop_ended_had_run(play):
    # Claude Code calls it rejected all the same.
    rejected = result(failed=True, told="User rejected tool use")
    thread = play.turn(tool(command="sleep 9"), rejected, ended("aborted_tools", failed=True))
    assert kinds(thread) == ["TURN_STARTED", "COMMAND", "TURN_ENDED"]


def test_a_stop_before_the_turn_began(play):
    thread = play.start(*OPEN, ["expect", "user"], ["read"], ["expect", "interrupt"], ["done"])
    thread.open()
    thread.send("Go")
    while thread._unread:
        time.sleep(0.01)
    thread.interrupt()
    assert thread.state == "IDLE"


@pytest.mark.parametrize("refused", ["cancel_async_message", "interrupt"])
def test_a_refused_stop_is_told(play, refused):
    steps = [["expect", "cancel_async_message"], ["done"], ["expect", "interrupt"], ["refuse"]]
    if refused == "cancel_async_message":
        steps = [["expect", "cancel_async_message"], ["refuse"]]
    thread = play.start(*OPEN, ["expect", "user"], begins(), *steps)
    thread.open()
    thread.send("Go")
    until(thread, "TURN_STARTED")
    with pytest.raises(ThreadProtocolError, match="interrupt_refused"):
        thread.interrupt()
    assert thread.state == "WORKING" and not thread.stop_reason


def test_a_message_that_was_not_read_starts_a_turn_of_its_own(play):
    thread = play.turn(["expect", "user"], ended(), ["sleep", 0.3], begins(), ["read"], ended())
    until(thread, "TURN_STARTED")
    thread.steer("Late")
    until(thread, "TURN_ENDED")
    assert thread.state == "WORKING"
    assert [event.turn_id for event in until(thread, "TURN_ENDED")] == ["2", "2"]
    assert thread.state == "IDLE"


def test_a_command_in_the_background(play):
    again = [["sleep", 0.3], tasks(), ["sleep", 0.3], begins(), said(text("It ended")), ended()]
    thread = play.turn(tool(command="serve"), tasks("b"), result(), ended(), *again)
    assert until(thread, "TURN_ENDED")[-1].still_running == 1
    assert thread.state == "STILL_RUNNING"
    second = until(thread, "TURN_ENDED")  # Claude Code goes on by itself.
    assert [event.kind for event in second] == ["TURN_STARTED", "MESSAGE", "TURN_ENDED"]
    assert second[-1].still_running == 0 and thread.state == "IDLE"


@pytest.mark.parametrize(
    ("error", "end", "result_"),
    [
        ("authentication_failed", ended("api_error", failed=True, result="Sign in"), "SIGN_IN_NEEDED"),
        ("rate_limit", ended("api_error", failed=True, result="Sign in"), "LIMIT_REACHED"),
        ("billing_error", ended("api_error", failed=True, result="Sign in"), "LIMIT_REACHED"),
        ("server_error", ended("api_error", failed=True, result="Sign in"), "FAILED"),
        (None, ended("max_turns", result="Sign in"), "FAILED"),
        (None, ended("completed", failed=None, result="Sign in"), "FAILED"),
    ],
)
def test_how_a_turn_ends(play, error, end, result_):
    thread = play.turn(*wants(command="ls"), said(text("No"), error=error), end)
    seen = until(thread, "TURN_ENDED")
    assert (seen[-1].result, seen[-1].text) == (result_, "Sign in") and seen[-2].kind == "REQUEST_CLOSED"
    assert thread.requests() == ()


@pytest.mark.parametrize(
    ("steps", "reason"),
    [
        ([tool(), tool()], "tool_id_reused"),
        ([*wants(command="ls"), tool(number="b"), ask(number="b", command="ls")], "request_id_reused"),
        ([begins()], "unexpected_turn"),
        ([ended(), said(text("x"))], "unexpected_turn"),
        ([ended(), ended()], "unexpected_turn"),
        ([["raw", "no json"]], "message_invalid"),
        ([["say", {"no": "type"}]], "method_invalid"),
        ([["say", {"type": "control_response", "response": {}}]], "answer_invalid"),
        ([say("system", subtype="background_tasks_changed")], "tasks_invalid"),
        ([say("assistant", session_id="other")], "other_thread_reported"),
        ([["exit", 0]], "process_ended"),
    ],
)
def test_what_does_not_fit_stops_the_thread(play, steps, reason):
    stops(play.turn(*steps), reason, "UNKNOWN")


def test_too_many_tools_and_requests(play, monkeypatch):
    monkeypatch.setattr(claude_threads, "ITEMS", 1)
    stops(play.turn(tool(), tool(number="b")), "too_many_tools", "UNKNOWN")
    monkeypatch.undo()
    monkeypatch.setattr(claude_threads, "WAITING", 1)
    two = [tool(number="b", command="ls"), ask(number="b", request="r-2", command="ls")]
    assert kinds(play.turn(*wants(command="ls"), *two, ["expect", "answer"], ended()))[1:3] == ["REQUEST", "NOTICE"]


@pytest.mark.parametrize("ends", [True, False])
def test_what_was_allowed_after_a_refusal_is_in_the_history(play, ends):
    again, last = ask(request="r-2", command="make"), [result()] if ends else []
    thread = play.turn(*wants(command="make"), ["expect", "answer"], again, ["expect", "answer"], *last, ended())
    for allow in (False, True):
        request = request_of(thread)
        thread.answer(request.request_id, request.sha256(), allow)
    seen = until(thread, "TURN_ENDED")
    assert [event.text for event in seen if event.kind == "COMMAND"] == ["make"] * ends
    assert seen[-1].still_running == (0 if ends else 1)


def test_one_tool_asks_for_one_thing_at_a_time(play):
    others = [ask(request=number, command="other") for number in ("r-2", "r-3")]
    thread = play.turn(
        *wants(command="make"),
        others[0],
        ["expect", "answer"],
        ["expect", "answer"],
        others[1],
        ["expect", "answer"],
        result(failed=True),
        ended(),
    )
    request = request_of(thread)
    assert play.sent(3)[2]["response"]["request_id"] == "r-2"  # Declined while the first one waits.
    thread.answer(request.request_id, request.sha256(), True)
    seen = until(thread, "TURN_ENDED")
    assert [event.text for event in seen if event.kind == "COMMAND"] == ["make"]
    assert "REQUEST" not in [event.kind for event in seen]
    behaviors = [message["response"]["response"]["behavior"] for message in play.sent(5)[2:]]
    assert behaviors == ["deny", "allow", "deny"]


def test_a_request_with_half_a_letter_is_declined(play):
    thread = play.turn(*wants(command="make \ud800"), ["expect", "answer"], ended())
    assert "REQUEST" not in kinds(thread)
    assert play.sent(3)[2]["response"]["response"]["behavior"] == "deny"


def test_a_stop_and_an_answer_arrive_in_the_order_in_which_they_were_noted(play, monkeypatch):
    """Otherwise a yes that came first could reach the program after the stop."""
    thread = play.turn(
        *wants(command="make"), ["expect", "answer"], ["expect", "interrupt"], ["done"], ended("aborted_tools")
    )
    request, writes, inside = request_of(thread), thread._write, threading.Event()

    def write_slowly(message):
        inside.set()
        time.sleep(0.2 if "response" in message else 0)
        writes(message)

    monkeypatch.setattr(thread, "_write", write_slowly)
    owner = threading.Thread(target=thread.answer, args=(request.request_id, request.sha256(), True))
    owner.start()
    assert inside.wait(5)
    thread.interrupt()
    owner.join(5)
    answer, stop = play.sent(4)[2:]
    assert answer["response"]["response"]["behavior"] == "allow" and stop["request"]["subtype"] == "interrupt"


def test_what_the_owner_cannot_do(play):
    thread = play.start(*OPEN, *GO, ["expect", "user"], ended())
    with pytest.raises(ThreadProtocolError, match="thread_not_idle"):
        thread.send("Too early")
    thread.open()
    for early in (lambda: thread.steer("Too early"), thread.interrupt):
        with pytest.raises(ThreadProtocolError, match="no_turn_running"):
            early()
    thread.send("Go")
    with pytest.raises(ThreadProtocolError, match="thread_not_idle"):
        thread.send("More")
    for words in ("", "  ", "x" * 32_769):
        with pytest.raises(ValueError, match="invalid_thread_message"):
            thread.steer(words)


def test_the_owner_is_told_that_it_takes_a_message_during_a_turn():
    assert CAPABILITIES.steer == (CAPABILITIES.agent in CAN_ADD)
