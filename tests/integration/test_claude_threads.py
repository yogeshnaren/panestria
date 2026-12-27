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
from panestria.contracts.threads import CAN_ADD, ThreadEvent

FAKE = Path(__file__).parents[1] / "fixtures" / "fake_claude.py"
OPEN = [["expect", "initialize"], ["done"]]
SETUP = {
    "claude_code_version": CLAUDE_VERSION,
    "permissionMode": "default",
    "tools": ["Bash", "Edit", "Read", "Write"],
    "mcp_servers": [],
    "plugins": [],
    "skills": [],
    "slash_commands": [],
}
FINE = {"stdout": "", "stderr": "", "interrupted": False}  # What the program says of a command that ended well.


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


def late_again():
    return [tool(number="c", command="later"), ask(number="c", request="r-3", command="later")]


def no_reason(step):
    del step[1]["terminal_reason"]
    return step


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


def until_read(thread):
    """Before that, a stop also takes the message back."""
    deadline = time.monotonic() + 10
    while thread._unread:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def kinds(thread, last="TURN_ENDED"):
    return [event.kind for event in until(thread, last)]


def test_a_whole_turn(play):
    thread = play.turn(said(text("I test it.")), tool(command="make"), result(told=FINE), said(text("Done.")), ended())
    seen = until(thread, "TURN_ENDED")
    assert [(event.kind, event.text) for event in seen] == [
        ("TURN_STARTED", ""),
        ("MESSAGE", "I test it."),
        ("COMMAND", "make"),
        ("MESSAGE", "Done."),
        ("TURN_ENDED", ""),
    ]
    assert seen[2].exit_code == 0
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
    # Every word counts: without `--replay-user-messages`, for example, nobody knows what the agent has read.
    assert " ".join(arguments[:-2]) == (
        "--print --verbose --input-format stream-json --output-format stream-json --replay-user-messages"
        " --permission-mode manual --permission-prompt-tool stdio"
        " --restricted --setting-sources  --strict-mcp-config --disable-slash-commands --tools Bash,Edit,Read,Write"
    )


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
        ({"plugins": None}, "settings_not_accepted"),
        ({"skills": ["x"]}, "settings_not_accepted"),
        ({"slash_commands": ["x"]}, "settings_not_accepted"),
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
    shown = {"command": "make\ntest", "description": "Runs it"}
    given = shown | {"timeout": 1000, "run_in_background": True, "dangerouslyDisableSandbox": True}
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
        assert answer["response"] == {"behavior": "allow", "updatedInput": shown}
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
            {"file_path": "a", "old_string": "x\n", "new_string": "", "replace_all": True},
            "update",
            "@@ in every place that has it @@\n-x\n",
        ),
        (  # What the real program does.
            "Edit",
            {"file_path": "a", "old_string": "x", "new_string": ""},
            "update",
            "@@ in the one place that has it @@\n-x\n\\ No line feed at the end\n"
            "\\ If a line feed follows, it goes too\n",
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


def test_two_different_changes_never_look_the_same(play):
    parts = [
        *((old, new, True) for old, new in (("1", "2"), ("1\n", "2\n"), ("1", "2\n"), ("1\n", "2"))),
        *((old, new, False) for old, new in (("1", "2"), ("1", "2\n"), ("1\n", "2"), ("1", ""), ("1\n", ""))),
    ]
    seen = set()
    for old, new, everywhere in parts:
        given = {"file_path": "a", "old_string": old, "new_string": new, "replace_all": everywhere}
        seen.add(request_of(play.turn(*wants("Edit", **given))).files[0].diff)
    assert len(seen) == len(parts)


def test_a_replaced_file_and_a_file_outside_are_marked(play):
    (play.folder / "there").write_text("x")
    (play.folder / "link").symlink_to("/etc")
    (file,) = request_of(play.turn(*wants("Write", file_path="there", content="new"))).files
    assert file.replaces_a_file and not file.outside_the_project
    (play.folder / "nowhere").symlink_to("missing")
    assert request_of(play.turn(*wants("Write", file_path="nowhere", content="new"))).files[0].replaces_a_file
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
        ("Bash", {"command": "ls", "timeout": {"any": "thing"}}),
        ("Bash", {"command": "ls", "run_in_background": 1}),
        ("Bash", {"command": "ls", "dangerouslyDisableSandbox": "yes"}),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": "y", "something_new": True}),
        ("Write", {"file_path": "a", "content": "x", "something_new": True}),
        ("Write", {"file_path": "a"}),
        ("Write", {"file_path": "", "content": "x"}),
        ("Write", {"file_path": "a", "content": "x" * 65_537}),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": 5}),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": "y", "replace_all": "no"}),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": "", "replace_all": True}),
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


def test_a_stop_takes_every_question_back(play):
    late = [tool(number="b", command="ls"), ask(number="b", request="r-2", command="ls")]
    done = ["say", {"type": "control_response", "response": {"subtype": "success", "request_id": "2"}}]
    stop = [["expect", "interrupt"], *late, ["expect", "answer"], done, ended("aborted_tools", failed=True)]
    thread = play.turn(*wants(command="make"), *stop, ["expect", "user"], begins(), ["read"], *late_again())
    request = request_of(thread)
    thread.interrupt()
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):
        thread.answer(request.request_id, request.sha256(), True)
    assert [event.kind for event in until(thread, "TURN_ENDED")] == ["REQUEST_CLOSED", "NOTICE", "TURN_ENDED"]
    assert play.sent(4)[3]["response"]["response"]["behavior"] == "deny"
    thread.send("Go on")
    assert request_of(thread).command == "later"  # The next turn asks again.


def test_a_question_of_the_next_turn_that_overtakes_the_stop_is_taken_back_too(play):
    late = [begins(), tool(number="b", command="ls"), ask(number="b", request="r-2", command="ls"), ["sleep", 0.3]]
    thread = play.turn(["expect", "interrupt"], ended("aborted_tools"), *late, ["done"], ["expect", "answer"], ended())
    until(thread, "TURN_STARTED")
    until_read(thread)
    owner = threading.Thread(target=thread.interrupt)
    owner.start()
    request = request_of(thread)
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):
        thread.answer(request.request_id, request.sha256(), True)  # It waits until the stop is confirmed.
    owner.join(5)
    assert play.sent(4)[3]["response"]["response"]["behavior"] == "deny"
    assert kinds(thread) == ["REQUEST_CLOSED", "TURN_ENDED"] and thread.state == "IDLE"


def test_a_refused_second_stop_leaves_the_first_one_in_force(play):
    stops = [["expect", "interrupt"], ["done"], ["expect", "interrupt"], ["refuse"], ["sleep", 0.3]]
    again = [["expect", "user"], begins(), ["read"], *late_again()]
    thread = play.turn(*stops, *wants(command="ls"), ["expect", "answer"], ended("aborted_tools"), *again)
    until(thread, "TURN_STARTED")
    until_read(thread)
    thread.interrupt()
    with pytest.raises(ThreadProtocolError, match="interrupt_refused"):
        thread.interrupt()
    assert kinds(thread) == ["NOTICE", "TURN_ENDED"]
    assert play.sent(5)[4]["response"]["response"]["behavior"] == "deny"
    thread.send("Go on")
    assert request_of(thread).command == "later"


def test_a_stop_that_is_refused_after_its_turn_does_not_touch_the_next_one(play):
    stops = [["expect", "interrupt"], ["done"], ["expect", "interrupt"]]
    late = [ended("aborted_tools"), begins(), ["refuse"], ["sleep", 0.3]]
    thread = play.turn(*stops, *late, *wants(command="ls"), ["sleep", 60])
    until(thread, "TURN_STARTED")
    until_read(thread)
    thread.interrupt()
    with pytest.raises(ThreadProtocolError, match="interrupt_refused"):
        thread.interrupt()
    assert request_of(thread).command == "ls"  # The owner is asked, because this turn was not stopped.


def test_a_question_that_the_program_takes_back_is_closed(play):
    back = ["say", {"type": "control_cancel_request", "request_id": "r-1"}]
    thread = play.turn(*wants(command="make"), back, result(failed=True), ended())
    assert kinds(thread) == ["TURN_STARTED", "REQUEST", "REQUEST_CLOSED", "TURN_ENDED"] and thread.requests() == ()


def test_a_refused_stop_answers_the_open_question_with_no(play):
    steps = [["expect", "interrupt"], ["refuse"], ["expect", "answer"], result(failed=True), *late_again()]
    thread = play.turn(*wants(command="make"), *steps)
    request_of(thread)
    with pytest.raises(ThreadProtocolError, match="interrupt_refused"):
        thread.interrupt()
    assert play.sent(4)[3]["response"]["response"]["behavior"] == "deny"
    assert request_of(thread).command == "later"


def test_a_message_that_the_program_answers_itself_does_not_block(play):
    done = say("command_lifecycle", command_uuid="own", state="completed")
    thread = play.start(*OPEN, ["expect", "user"], begins(), ended(), ["sleep", 0.5], done, ["sleep", 60])
    thread.open()
    thread.send("/etc/hosts is wrong")
    assert play.sent(2)[1]["message"]["content"] == "\n/etc/hosts is wrong"  # With a slash first it would be a command.
    until(thread, "TURN_ENDED")
    assert thread.state == "WORKING"
    thread._unread = {"own"}  # Its id is random, and the stand-in cannot know it.
    waits_for(thread, "IDLE")


def about(message_id, state):
    return say("command_lifecycle", command_uuid=message_id, state=state)


def test_only_a_message_that_is_done_or_taken_back_counts_as_read(play):
    more = [["expect", "user"], ["read"]]
    waits = [about("other", "queued"), about("other", "started"), said(text("One"))]
    thread = play.turn(*more, *waits, *more, about("other", "cancelled"), said(text("Two")), ["sleep", 60])
    until(thread, "TURN_STARTED")
    thread._unread.add("other")
    thread.steer("More")
    until(thread, "MESSAGE")
    assert "other" in thread._unread
    thread.steer("And more")
    until(thread, "MESSAGE")
    assert not thread._unread and thread.state == "WORKING"  # The turn still runs.


def test_a_message_that_is_taken_back_leaves_the_others(play):
    thread = play.start(*OPEN, ["expect", "user"], ["expect", "user"], about("other", "cancelled"), ["sleep", 60])
    thread.open()
    thread.send("Go")
    thread._unread.add("other")
    thread.steer("More")
    while "other" in thread._unread:
        time.sleep(0.01)
    with thread._changed:
        assert len(thread._unread) == 2 and thread.state == "WORKING"


def test_the_end_of_an_earlier_message_does_not_make_a_new_one_idle(play, monkeypatch):
    thread = play.turn(ended(), ["sleep", 0.3], about("earlier", "completed"), ["sleep", 60])
    until(thread, "TURN_ENDED")

    def slow_id():
        time.sleep(0.6)
        return uuid4()

    monkeypatch.setattr(claude_threads, "uuid4", slow_id)
    thread.send("Go on")
    with thread._changed:
        assert thread.state == "WORKING"


def test_a_turn_that_ends_while_a_message_is_added_does_not_make_the_thread_idle(play, monkeypatch):
    thread = play.turn(["sleep", 60])
    until(thread, "TURN_STARTED")
    until_read(thread)
    _, end = ended()
    end["session_id"] = str(thread._own_id)
    program = threading.Thread(target=thread._receive, args=(end,))

    def slow_id():
        program.start()
        program.join(0.3)  # The end arrives now. It has to wait until the message is noted.
        return uuid4()

    monkeypatch.setattr(claude_threads, "uuid4", slow_id)
    thread.steer("More")
    program.join(10)
    assert kinds(thread) == ["TURN_ENDED"] and thread.state == "WORKING"


def waits_for(thread, state):
    deadline = time.monotonic() + 10
    while thread.state != state:
        assert time.monotonic() < deadline, thread.state
        time.sleep(0.01)


@pytest.mark.parametrize(
    ("failed", "told", "code"),
    [
        (False, FINE, 0),
        (False, FINE | {"interrupted": True}, None),
        (False, FINE | {"backgroundTaskId": "b"}, None),
        (False, FINE | {"returnCodeInterpretation": "No matches found"}, None),
        (False, None, None),
        (True, FINE, None),
        (True, "Error: Exit code 3", 3),
        (True, "User rejected tool use", None),
    ],
)
def test_success_is_told_only_when_the_program_says_so(play, failed, told, code):
    thread = play.turn(tool(command="make"), result(failed=failed, told=told), ended())
    assert [event.exit_code for event in until(thread, "TURN_ENDED") if event.kind == "COMMAND"] == [code]


def test_a_refused_command_with_an_exit_code_had_run(play):
    ran = result(failed=True, told="Error: Exit code 3")
    thread = play.turn(*wants(command="make"), ["expect", "answer"], ran, ended())
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), False)
    assert [event.exit_code for event in until(thread, "TURN_ENDED") if event.kind == "COMMAND"] == [3]


@pytest.mark.parametrize("allow", [True, False])
def test_an_allowed_change_without_a_result_is_told(play, allow):
    steps = wants("Write", file_path="a", content="x")
    thread = play.turn(*steps, ["expect", "answer"], ended("aborted_tools", failed=True))
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), allow)
    found = [(event.files, event.text) for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]
    assert found == ([(("a",), "ended without a result")] if allow else [])


def test_an_allowed_command_without_a_result_is_not_a_change(play):
    thread = play.turn(*wants(command="make"), ["expect", "answer"], ended("aborted_tools", failed=True))
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), True)
    end = until(thread, "TURN_ENDED")
    assert [event.kind for event in end] == ["REQUEST_CLOSED", "TURN_ENDED"] and end[-1].still_running == 1


def test_a_failed_change_is_told(play):
    thread = play.turn(tool("Write", file_path="a", content="x"), result(failed=True), ended())
    assert [event.text for event in until(thread, "TURN_ENDED") if event.kind == "FILES"] == ["failed"]


def test_a_command_that_is_reported_after_the_turn_still_runs(play):
    thread = play.turn(ended(), tasks("b"), ["sleep", 0.5], tasks(), ["expect", "user"], begins(), ["read"], ended())
    until(thread, "TURN_ENDED")
    waits_for(thread, "STILL_RUNNING")
    waits_for(thread, "IDLE")


def test_the_owner_goes_on_while_a_command_still_runs(play):
    thread = play.turn(tasks("b"), ended(), ["expect", "user"], begins(), ["read"], ended())
    until(thread, "TURN_ENDED")
    assert thread.state == "STILL_RUNNING"
    thread.send("Go on")
    assert until(thread, "TURN_ENDED")[-1].still_running == 1


def test_a_turn_cannot_end_between_an_answer_and_its_note(play, monkeypatch):
    thread = play.turn(*wants("Write", file_path="a", content="x"), ["sleep", 0.3], ended())
    request, notes = request_of(thread), thread._allow

    def note_slowly(allowed):
        time.sleep(0.8)
        notes(allowed)

    monkeypatch.setattr(thread, "_allow", note_slowly)
    thread.answer(request.request_id, request.sha256(), True)
    # The file may have changed, so the history has to say so.
    assert [event.text for event in until(thread, "TURN_ENDED") if event.kind == "FILES"] == ["ended without a result"]


def test_a_question_outside_of_a_turn_is_declined(play):
    early = ask(command="ls")
    thread = play.turn(tool(command="ls"), tasks("b"), ended(), early, ["expect", "answer"])
    until(thread, "TURN_ENDED")
    assert play.sent(3)[2]["response"]["response"]["behavior"] == "deny" and not thread.requests()


def test_a_long_reason_is_marked_as_shortened(play):
    request = request_of(play.turn(*wants(command="ls", description="x" * 4097)))
    assert (len(request.reason), request.reason_shortened) == (4096, True)


def test_an_error_counts_for_its_own_turn_only(play):
    limit = [said(text("No"), error="rate_limit"), ended("api_error", failed=True)]
    again = [["expect", "user"], begins(), ["read"], ended("api_error", failed=True)]
    thread = play.turn(*limit, *again)
    assert until(thread, "TURN_ENDED")[-1].result == "LIMIT_REACHED"
    thread.send("Again")
    assert until(thread, "TURN_ENDED")[-1].result == "FAILED"


def test_half_a_letter_does_not_stop_the_thread(play):
    thread = play.turn(said(text("a \ud800 b")), ended())
    assert [event.text for event in until(thread, "TURN_ENDED") if event.kind == "MESSAGE"] == ["a \ufffd b"]


def test_a_file_name_with_half_a_letter_leaves_a_history_that_can_be_read(play):
    thread = play.turn(tool("Write", file_path="a\ud800b", content="x"), result(), ended())
    (change,) = [event for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]
    assert (change.files, change.text, change.shortened) == ((), "completed", True)
    assert ThreadEvent.model_validate_json(json.dumps(change.model_dump(mode="json"))) == change


@pytest.mark.parametrize("name", ["\U0001f600/\U0001d4b3 \u00e9.py", "a" * 4096])
def test_an_ordinary_file_name_stays_in_the_history(play, name):
    thread = play.turn(tool("Write", file_path=name, content="x"), result(), ended())
    (change,) = [event for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]
    assert (change.files, change.shortened) == ((name,), False)


def test_a_file_name_that_is_too_long_is_told_as_missing(play):
    thread = play.turn(tool("Write", file_path="a" * 4097, content="x"), result(), ended())
    (change,) = [event for event in until(thread, "TURN_ENDED") if event.kind == "FILES"]
    assert (change.files, change.shortened) == ((), True)


def test_a_file_name_with_a_zero_character_is_never_asked_about(play):
    (play.folder / "loop").symlink_to("loop")
    thread = play.turn(*wants("Write", file_path="loop/a\0b", content="x"), ["expect", "answer"], ended())
    assert "REQUEST" not in kinds(thread)
    assert play.sent(3)[2]["response"]["response"]["behavior"] == "deny"


def test_a_command_that_a_stop_ended_had_run(play):
    # Claude Code calls it rejected all the same.
    rejected = result(failed=True, told="User rejected tool use")
    thread = play.turn(tool(command="sleep 9"), rejected, ended("aborted_tools", failed=True))
    assert kinds(thread) == ["TURN_STARTED", "COMMAND", "TURN_ENDED"]


def test_a_stop_before_the_turn_began(play):
    stop = [["read"], ["expect", "interrupt"], ["done"]]
    thread = play.start(*OPEN, ["expect", "user"], *stop, ["expect", "user"], begins(), ["read"], *late_again())
    thread.open()
    thread.send("Go")
    until_read(thread)
    thread.interrupt()
    assert thread.state == "IDLE"
    thread.send("Go on")
    assert request_of(thread).command == "later"  # The stop does not count for the next turn.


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
        (None, no_reason(ended(result="Sign in")), "FAILED"),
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


@pytest.mark.parametrize("during_a_turn", [True, False])
def test_a_message_and_a_stop_arrive_in_their_order(play, monkeypatch, during_a_turn):
    """Otherwise a message could follow the stop that was meant for it, and start a turn."""
    steps = [["expect", "user"], ["expect", "cancel_async_message"], ["done"], ["expect", "interrupt"], ["done"]]
    thread = play.start(*OPEN, *(GO if during_a_turn else ()), *steps)
    thread.open()
    if during_a_turn:
        thread.send("Go")
        until(thread, "TURN_STARTED")
        until_read(thread)
    writes, inside = thread._write, threading.Event()

    def write_slowly(message):
        if message["type"] == "user":
            inside.set()
            time.sleep(0.2)
        writes(message)

    monkeypatch.setattr(thread, "_write", write_slowly)
    owner = threading.Thread(target=thread.steer if during_a_turn else thread.send, args=("More",))
    owner.start()
    assert inside.wait(5)
    thread.interrupt()
    owner.join(5)
    message, take_back, stop = play.sent(5 if during_a_turn else 4)[-3:]
    assert message["type"] == "user" and take_back["request"]["message_uuid"] == message["uuid"]
    assert stop["request"]["subtype"] == "interrupt"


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
