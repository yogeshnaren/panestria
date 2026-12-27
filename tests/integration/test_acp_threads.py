"""Threads through the Agent Client Protocol, against a stand-in program. No agent, account or model is used here."""

import json
import sys
import threading
import time

import pytest
from test_codex_threads import FAKE, stops, until

from panestria.brokers.harness import acp_threads
from panestria.brokers.harness.acp_threads import CURSOR, AcpThread
from panestria.brokers.harness.agent_thread import AgentLaunch, ThreadProtocolError
from panestria.brokers.harness.codex_threads import CAPABILITIES
from panestria.contracts.threads import CAN_ADD, ThreadEvent

ID, PROMPT = "session-1", 4
OFFER = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}, "authMethods": [{"id": "cursor_login"}]}
HELLO = [["expect", "initialize"], ["answer", OFFER], ["expect", "authenticate"], ["answer", {}]]
NEW = [*HELLO, ["expect", "session/new"], ["answer", {"sessionId": ID, "modes": {"currentModeId": "agent"}}]]
OPTIONS = [
    {"optionId": "allow-once", "name": "Allow once", "kind": "allow_once"},
    {"optionId": "allow-always", "name": "Allow always", "kind": "allow_always"},
    {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
]
GO = ["expect", "session/prompt"]


def update(what, session=ID, **values):
    params = {"sessionId": session, "update": {"sessionUpdate": what} | values}
    return ["say", {"jsonrpc": "2.0", "method": "session/update", "params": params}]


def said(text):
    return update("agent_message_chunk", content={"type": "text", "text": text})


def tool(kind="execute", number="tool-1", **given):
    return update("tool_call", toolCallId=number, title="x", kind=kind, status="pending", rawInput=given)


def tool_ended(number="tool-1", status="completed", **values):
    return update("tool_call_update", toolCallId=number, status=status, **values)


def ask(number=70, title="`make test`", kind="execute", options=OPTIONS, session=ID, **values):
    call = {"toolCallId": "tool-1", "title": title, "kind": kind, "status": "pending"} | values
    params = {"sessionId": session, "toolCall": call, "options": options}
    return ["say", {"jsonrpc": "2.0", "id": number, "method": "session/request_permission", "params": params}]


def write(title, path, old, new):
    return ask(title=title, kind="edit", content=[{"type": "diff", "path": path, "oldText": old, "newText": new}])


def ended(reason="end_turn"):
    return ["say", {"jsonrpc": "2.0", "id": PROMPT, "result": {"stopReason": reason}}]


def chose(option, number=70):
    return {"jsonrpc": "2.0", "id": number, "result": {"outcome": {"outcome": "selected", "optionId": option}}}


DIFF = {"type": "diff", "path": "a", "oldText": "x", "newText": "y"}
CANCELLED = {"jsonrpc": "2.0", "id": 70, "result": {"outcome": {"outcome": "cancelled"}}}


class Play:
    def __init__(self, folder):
        self.folder, self.record, self.threads = folder, folder / "record", []

    def start(self, *steps, seconds=10.0):
        script = self.folder / "steps.json"
        script.write_text(json.dumps(steps))
        launch = AgentLaunch((sys.executable, "-I", str(FAKE), str(script), str(self.record)), self.folder, {})
        self.threads.append(AcpThread(CURSOR, launch, answer_seconds=seconds))
        return self.threads[-1]

    def turn(self, *steps):
        thread = self.start(*NEW, GO, *steps)
        assert thread.open() == ID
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


def test_a_whole_turn(play):
    thread = play.turn(
        said("I will "), said("test it."), tool(command="make test"), tool_ended(), said("Done."), ended()
    )
    seen = until(thread, "TURN_ENDED")
    assert [(event.kind, event.text) for event in seen] == [
        ("TURN_STARTED", ""),
        ("MESSAGE", "I will test it."),
        ("COMMAND", "make test"),
        ("MESSAGE", "Done."),
        ("TURN_ENDED", ""),
    ]
    assert seen[-1].result == "DONE" and thread.state == "IDLE" and {event.turn_id for event in seen} == {"1"}
    hello, sign_in, new, prompt = play.sent(4)
    assert hello["params"]["clientCapabilities"] == {
        "fs": {"readTextFile": False, "writeTextFile": False},
        "terminal": False,
    }
    assert sign_in["params"] == {"methodId": "cursor_login"}
    assert new["params"] == {"cwd": str(play.folder), "mcpServers": []}
    assert prompt["params"] == {"sessionId": ID, "prompt": [{"type": "text", "text": "Fix the test"}]}
    assert {message["jsonrpc"] for message in play.sent(4)} == {"2.0"}
    thread.close()
    assert thread.state == "CLOSED"


def test_a_resumed_thread_does_not_repeat_its_history(play):
    old = [said("From before"), tool(command="old"), ask()]
    thread = play.start(*HELLO, ["expect", "session/load"], *old[:2], ["answer", None], GO, said("New"), ended())
    assert thread.resume(ID) == ID
    assert play.sent(3)[2]["params"] == {"sessionId": ID, "cwd": str(play.folder), "mcpServers": []}
    thread.send("Go on")
    assert [event.text for event in until(thread, "TURN_ENDED")] == ["", "New", ""]


@pytest.mark.parametrize(
    ("steps", "reason"),
    [
        ([["expect", "initialize"], ["answer", OFFER | {"protocolVersion": 2}]], "version_not_tested"),
        ([["expect", "initialize"], ["answer", OFFER | {"agentCapabilities": {}}]], "version_not_tested"),
        ([["expect", "initialize"], ["refuse", "no"]], "object_expected"),
        ([*HELLO[:3], ["refuse", "no"]], "sign_in_needed"),
        ([*HELLO, ["expect", "session/new"], ["refuse", "no"]], "thread_refused"),
        ([*HELLO, ["expect", "session/new"], ["answer", {}]], "name_expected"),
        (
            [
                *HELLO,
                ["expect", "session/new"],
                ["say", {"id": 3, "error": {"code": -32000, "message": "Authentication required"}}],
            ],
            "sign_in_needed",
        ),
    ],
)
def test_a_program_that_does_not_open_fails(play, steps, reason):
    thread = play.start(*steps)
    with pytest.raises(ThreadProtocolError, match=reason):
        thread.open()
    assert (thread.state, thread.stop_reason) == ("FAILED", reason)


@pytest.mark.parametrize("allow", [True, False])
@pytest.mark.parametrize("command", ["make test", "echo `id` \\` \\\\", "a\nb", "`"])
def test_the_owner_answers_a_command(play, allow, command):
    title = "`" + command.replace("`", "\\`") + "`"
    # The announcement is not complete yet. The request is.
    thread = play.turn(
        tool(command=command[:1]), ask(title=title), ["expect", None], tool_ended(rawOutput={"exitCode": 2}), ended()
    )
    asked = request_of(thread)
    assert (asked.kind, asked.command, asked.folder, asked.folder_is_told) == (
        "COMMAND",
        command,
        str(play.folder),
        False,
    )
    assert asked.can_leave_agent_sandbox and thread.state == "NEEDS_YOU"
    with pytest.raises(ThreadProtocolError, match="request_changed"):
        thread.answer(asked.request_id, "0" * 64, True)
    thread.answer(asked.request_id, asked.sha256(), allow)
    with pytest.raises(ThreadProtocolError, match="request_not_waiting"):
        thread.answer(asked.request_id, asked.sha256(), allow)
    assert play.sent(5)[4] == chose("allow-once" if allow else "reject-once")
    # Whoever refused it must hear when it ran all the same.
    closed, ran, end = until(thread, "TURN_ENDED")
    assert (closed.kind, ran.kind, ran.text, ran.exit_code, ran.shortened) == (
        "REQUEST_CLOSED",
        "COMMAND",
        command,
        2,
        False,
    )
    assert end.still_running == 0


@pytest.mark.parametrize("what", ["the owner", "a stop", "the adapter"])
@pytest.mark.parametrize("kind", ["execute", "edit"])
def test_what_was_refused_did_not_happen(play, what, kind):
    asked = ask() if kind == "execute" else ask(title="Delete `a`", kind="edit")
    if what == "the adapter":
        asked = ask(title="Something", kind=kind)
    steps = [["expect", None], tool_ended(), ended()]
    thread = play.turn(
        tool(kind, command="make", path="a"),
        asked,
        *([["expect", "session/cancel"]] if what == "a stop" else []),
        *steps,
    )
    if what != "the adapter":
        request = request_of(thread)
        if what == "a stop":
            thread.interrupt()
        else:
            thread.answer(request.request_id, request.sha256(), False)
    seen = until(thread, "TURN_ENDED")
    assert not {"COMMAND", "FILES"} & {event.kind for event in seen}
    assert seen[-1].still_running == 0 and thread.state == "IDLE"


@pytest.mark.parametrize("announced", [True, False])
def test_what_ran_although_it_was_refused_is_in_the_history(play, announced):
    later = [tool(command="make")] if announced else []
    ran = [tool_ended(rawOutput={"exitCode": 0}), ended()]
    thread = play.turn(ask(title="Something"), ["expect", None], *later, *ran)
    seen = [(event.text, event.shortened, event.exit_code) for event in until(thread, "TURN_ENDED")[1:-1][1:]]
    assert seen == [("make" if announced else "", True, 0)]


def test_a_command_that_nobody_confirmed_may_be_shortened(play):
    thread = play.turn(tool(command="mak"), tool_ended(rawOutput={"exitCode": True}), ended())
    ran = until(thread, "TURN_ENDED")[1]
    assert (ran.text, ran.shortened, ran.exit_code) == ("mak", True, None)


def test_the_reason_is_the_agents_own_text(play):
    parts = [{"type": "content", "content": {"type": "text", "text": "r" * 5_000}}]
    asked = request_of(play.turn(ask(content=parts), ["expect", None]))
    assert (len(asked.reason), asked.reason_shortened) == (4096, True)


@pytest.mark.parametrize("other", [{"type": "image", "data": "x"}, {"type": "text"}])
def test_a_part_of_the_reason_that_is_no_text_is_told(play, other):
    parts = [{"type": "content", "content": part} for part in ({"type": "text", "text": "Why"}, other)]
    asked = request_of(play.turn(ask(content=parts), ["expect", None]))
    assert (asked.reason, asked.reason_shortened) == ("Why", True)


OLD = "".join(f"line {number}\n" for number in range(10))


@pytest.mark.parametrize(
    ("title", "path", "old", "new", "change", "diff"),
    [
        ("Write a.py", "a.py", None, "x\ny", "add", "@@ -1,0 +1,2 @@\n+x\n+y\n\\ No newline at end of file\n"),
        ("Write a.py", "a.py", "", "x\n", "add", "@@ -1,0 +1,1 @@\n+x\n"),
        (
            "Edit `a.py`",
            "a.py",
            OLD,
            OLD.replace("line 5", "other"),
            "update",
            "@@ -3,7 +3,7 @@\n line 2\n line 3\n line 4\n-line 5\n+other\n line 6\n line 7\n line 8\n",
        ),
        ("Edit `a.py`", "a.py", "a\n", "a", "update", "@@ -1,1 +1,1 @@\n-a\n+a\n\\ No newline at end of file\n"),
        ("Edit `a.py`", "a.py", "a\r\nb\n", "a\nb\n", "update", "@@ -1,2 +1,2 @@\n-a\r\n+a\n b\n"),
        ("Edit `a.py`", "a.py", "a\n", "", "update", "@@ -1,1 +1,0 @@\n-a\n"),
    ],
)
def test_a_change_is_shown_whole(play, title, path, old, new, change, diff):
    (file,) = request_of(play.turn(tool("edit"), write(title, path, old, new), ["expect", None])).files
    assert (file.path, file.change, file.diff) == (path, change, diff)
    assert not file.replaces_a_file and not file.outside_the_project


def test_a_deletion_a_replaced_file_and_a_file_outside_are_marked(play):
    (play.folder / "there").write_text("x")
    deleted = ask(70, title="Delete `src/a.py`", kind="edit")
    replaced = write("Write there", "there", None, "new")
    outside = write("Edit `../b`", "../b", "a", "b")
    for number, asked in ((71, replaced), (72, outside)):
        asked[1]["id"] = number
        asked[1]["params"]["toolCall"]["toolCallId"] = f"tool-{number}"
    thread = play.turn(deleted, replaced, outside, ["expect", None])
    first, second, third = (request_of(thread).files[0] for _ in range(3))
    assert (first.path, first.change, first.diff) == ("src/a.py", "delete", "")
    assert second.replaces_a_file and not second.outside_the_project
    assert third.outside_the_project


@pytest.mark.parametrize(
    "request_",
    [
        ask(title="make test"),
        ask(title="`echo `id``"),
        ask(title="``"),
        ask(title=None),
        ask(title="Terminal"),
        ask(title="`" + "x" * 65_537 + "`"),
        ask(kind="other"),
        ask(kind="fetch"),
        ask(title="Delete `a`", kind="edit", content=[{"type": "content", "content": {"type": "text", "text": "x"}}]),
        ask(title="Delete a", kind="edit"),
        write("Edit `a`", "a", None, "new"),  # Nobody knows what would be lost.
        write("Write a", "a", "old", "new"),
        write("Edit `b`", "a", "old", "new"),
        write("Edit `a`", "a", "old", "x" * 65_537),
        write("Edit `a`", "a", "old", None),
        write("Edit `a`", "a", 5, "new"),
        write("Write a", "a", None, ""),  # Cursor also says this when it does not know the text.
        ask(session="other"),
        ask(rawInput={"command": "make test", "env": "X"}),  # Something that the owner would not see.
        ask(content={"type": "diff"}),
        ask(
            title="Edit `a`",
            kind="edit",
            content=[{"type": "diff", "path": path, "oldText": "x", "newText": "y"} for path in ("a", "b")],
        ),
        ask(content="text"),
        ask(title="Delete `a`", kind="edit", content={"type": "diff"}),
        ask(title="`make \ud800`"),
        ask(title="Edit `a`", kind="edit", content=[DIFF | {"mode": "0777"}]),
        ["say", ask()[1] | {"params": ask()[1]["params"] | {"cwd": "/etc"}}],
    ],
)
def test_what_cannot_be_shown_whole_is_declined(play, request_):
    thread = play.turn(request_, ["expect", None], ended())
    seen = until(thread, "TURN_ENDED")
    assert [event.kind for event in seen] == ["TURN_STARTED", "NOTICE", "TURN_ENDED"]
    assert play.sent(5)[4] == chose("reject-once")


@pytest.mark.parametrize(
    "options",
    [
        [],
        OPTIONS[1:2],
        [OPTIONS[0], OPTIONS[0] | {"optionId": "b"}],  # A question with several answers.
        [OPTIONS[0], OPTIONS[1] | {"optionId": "allow-once"}, OPTIONS[2]],  # One name for two answers.
        [OPTIONS[0], OPTIONS[2] | {"optionId": "allow-once"}],
    ],
)
def test_without_one_way_to_allow_once_it_is_cancelled(play, options):
    thread = play.turn(ask(options=options), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]
    assert play.sent(5)[4] == CANCELLED


@pytest.mark.parametrize(
    "method", ["fs/read_text_file", "fs/write_text_file", "terminal/create", "cursor/ask_question"]
)
def test_the_agent_gets_nothing_of_this_computer(play, method):
    call = ["say", {"jsonrpc": "2.0", "id": "a", "method": method, "params": {"sessionId": ID}}]
    thread = play.turn(call, ["expect", None], ended())
    until(thread, "TURN_ENDED")
    assert play.sent(5)[4] == {"jsonrpc": "2.0", "id": "a", "error": {"code": -32601, "message": "not supported"}}


def test_a_stop_answers_every_request(play):
    late = ask(71)
    thread = play.turn(
        ask(), ["expect", "session/cancel"], ["expect", None], late, ["expect", None], ended("cancelled")
    )
    request_of(thread)
    thread.interrupt()
    seen = until(thread, "TURN_ENDED")
    assert [event.kind for event in seen] == ["REQUEST_CLOSED", "NOTICE", "TURN_ENDED"]
    assert seen[-1].result == "INTERRUPTED" and thread.state == "IDLE" and thread.requests() == ()
    cancel, first, second = play.sent(7)[4:]
    assert cancel == {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": ID}}
    assert first == CANCELLED and second == chose("reject-once", 71)
    with pytest.raises(ThreadProtocolError, match="no_turn_running"):
        thread.interrupt()


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        *(({"result": {"stopReason": reason}}, result) for reason, result in acp_threads._RESULTS.items()),
        ({"error": {"code": -32000, "message": "Sign in"}}, "SIGN_IN_NEEDED"),
        ({"error": {"code": -32603, "message": "Broken"}}, "FAILED"),
    ],
)
def test_how_a_turn_ends(play, answer, result):
    thread = play.turn(ask(), ["say", {"id": PROMPT} | answer])
    end = until(thread, "TURN_ENDED")[-1]
    assert (end.result, end.text) == (result, answer.get("error", {}).get("message", ""))
    assert thread.state == "IDLE" and thread.requests() == ()


def test_a_command_without_a_reported_end_still_runs(play):
    thread = play.turn(tool(command="serve"), tool(number="b", command="sleep"), ended())
    end = until(thread, "TURN_ENDED")[-1]
    assert end.still_running == 2 and thread.state == "STILL_RUNNING"


def test_a_running_command_that_ends_later(play):
    thread = play.turn(tool(command="sleep"), ended(), ["sleep", 0.3], tool_ended())
    until(thread, "TURN_ENDED")
    until(thread, "COMMAND")
    assert thread.state == "IDLE"


def test_files_that_changed(play):
    parts = [{"type": "diff", "path": "src/a.py", "oldText": None, "newText": "x"}]
    steps = [
        tool("edit", path="src/"),
        tool_ended(content=parts),
        tool("edit", "b", path="c"),
        tool_ended("b", "failed"),
    ]
    thread = play.turn(*steps, tool("read", "c", path="d"), tool_ended("c"), ended())
    found = [(e.kind, e.files, e.text, e.shortened) for e in until(thread, "TURN_ENDED")[1:-1]]
    assert found == [("FILES", ("src/a.py",), "completed", False), ("FILES", ("c",), "failed", True)]


def test_a_file_name_with_half_a_letter_leaves_a_history_that_can_be_read(play):
    parts = [{"type": "diff", "path": "a\ud800b", "oldText": None, "newText": "x"}]
    thread = play.turn(tool("edit", path="src/"), tool_ended(content=parts), ended())
    (change,) = until(thread, "TURN_ENDED")[1:-1]
    assert (change.files, change.text, change.shortened) == ((), "completed", True)
    assert ThreadEvent.model_validate_json(json.dumps(change.model_dump(mode="json"))) == change


@pytest.mark.parametrize(
    "names,files,missing",
    [
        (["\U0001f600/\U0001d4b3.py"], ("\U0001f600/\U0001d4b3.py",), False),
        (["a", "b", "a"], ("a", "b"), False),
        (["a", "b\ud800"], ("a",), True),
        (["b\ud800", "a"], ("a",), True),
        ([str(number) for number in range(201)], tuple(str(number) for number in range(200)), True),
    ],
)
def test_every_changed_file_is_in_the_history_or_told_as_missing(play, names, files, missing):
    parts = [{"type": "diff", "path": name, "oldText": None, "newText": "x"} for name in names]
    thread = play.turn(tool("edit", path="src/"), tool_ended(content=parts), ended())
    (change,) = until(thread, "TURN_ENDED")[1:-1]
    assert (change.files, change.shortened) == (files, missing)


def test_a_file_name_with_a_zero_character_is_never_asked_about(play):
    (play.folder / "loop").symlink_to("loop")
    thread = play.turn(write("Edit `loop/a\0b`", "loop/a\0b", "x", "y"), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]


def test_a_change_without_a_result_is_not_called_completed(play):
    thread = play.turn(tool("edit", path="a"), tool_ended(), ended())
    (change,) = until(thread, "TURN_ENDED")[1:-1]
    assert (change.files, change.text) == (("a",), "ended without a result")


def test_a_refused_change_that_has_a_result_is_in_the_history(play):
    parts = [{"type": "diff", "path": "a", "oldText": "x", "newText": "y"}]
    thread = play.turn(write("Edit `a`", "a", "x", "y"), ["expect", None], tool_ended(content=parts), ended())
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), False)
    assert [(event.kind, event.files) for event in until(thread, "TURN_ENDED")[1:-1]] == [("FILES", ("a",))]


@pytest.mark.parametrize("announced", ["before", "after", "never"])
@pytest.mark.parametrize("ends", [True, False])
def test_what_was_allowed_is_in_the_history(play, announced, ends):
    """Cursor does not announce what its helper agents do."""
    thread = play.turn(
        *([tool(command="mak")] if announced == "before" else []),
        ask(),
        ["expect", None],
        *([tool(command="mak")] if announced == "after" else []),
        *([tool_ended(rawOutput={"exitCode": 0})] if ends else []),
        ended(),
    )
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), True)
    seen = until(thread, "TURN_ENDED")
    ran = [(event.text, event.shortened, event.exit_code) for event in seen if event.kind == "COMMAND"]
    assert ran == ([("make test", False, 0)] if ends else [])
    assert seen[-1].still_running == (0 if ends else 1)
    assert thread.state == ("IDLE" if ends else "STILL_RUNNING")


def test_what_was_allowed_after_a_refusal_is_in_the_history(play):
    thread = play.turn(tool(command="make"), ask(), ["expect", None], ask(71), ["expect", None], tool_ended(), ended())
    for allow in (False, True):
        request = request_of(thread)
        thread.answer(request.request_id, request.sha256(), allow)
    assert [event.text for event in until(thread, "TURN_ENDED") if event.kind == "COMMAND"] == ["make test"]


def test_one_tool_asks_for_one_thing_at_a_time(play):
    other = ask(71, title="`other`")
    thread = play.turn(ask(), other, ["expect", None], ["expect", None], other, ["expect", None], tool_ended(), ended())
    request = request_of(thread)
    assert play.sent(5)[4] == chose("reject-once", 71)  # While the first one waits.
    thread.answer(request.request_id, request.sha256(), True)
    seen = until(thread, "TURN_ENDED")
    assert [event.text for event in seen if event.kind == "COMMAND"] == ["make test"]
    assert "REQUEST" not in [event.kind for event in seen]
    assert [play.sent(7)[number] for number in (4, 6)] == [chose("reject-once", 71)] * 2


def test_a_refusal_before_the_announcement_is_remembered(play):
    steps = [ask(title="Something"), ["expect", None], tool(command="make"), tool_ended(), ended()]
    seen = until(play.turn(*steps), "TURN_ENDED")
    assert [event.kind for event in seen] == ["TURN_STARTED", "NOTICE", "TURN_ENDED"] and seen[-1].still_running == 0


def test_a_request_of_another_session_changes_nothing_here(play):
    steps = [tool(command="make"), ask(session="other"), ["expect", None], tool_ended(), ended()]
    seen = until(play.turn(*steps), "TURN_ENDED")
    assert [event.kind for event in seen] == ["TURN_STARTED", "NOTICE", "COMMAND", "TURN_ENDED"]


def test_what_was_announced_as_a_command_and_asked_as_a_change_ends(play):
    done = tool_ended(content=[DIFF])
    thread = play.turn(tool(command="x"), write("Edit `a`", "a", "x", "y"), ["expect", None], done, ended())
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), True)
    seen = until(thread, "TURN_ENDED")
    assert [event.kind for event in seen] == ["REQUEST_CLOSED", "FILES", "TURN_ENDED"] and thread.state == "IDLE"


def test_a_turn_cannot_end_between_an_answer_and_its_note(play, monkeypatch):
    thread = play.turn(ask(), ["sleep", 0.3], ended())
    request, notes = request_of(thread), thread._allow

    def note_slowly(allowed):
        time.sleep(0.8)
        notes(allowed)

    monkeypatch.setattr(thread, "_allow", note_slowly)
    thread.answer(request.request_id, request.sha256(), True)
    assert until(thread, "TURN_ENDED")[-1].still_running == 1 and thread.state == "STILL_RUNNING"


def test_an_answer_after_the_reported_end_is_not_lost(play):
    thread = play.turn(ask(), tool_ended(), ["expect", None], ended())
    request = request_of(thread)
    until(thread, "COMMAND")
    thread.answer(request.request_id, request.sha256(), True)
    assert until(thread, "TURN_ENDED")[-1].still_running == 1


def test_the_next_turn_after_a_stop_can_ask_again(play):
    second = ["say", {"jsonrpc": "2.0", "id": PROMPT + 1, "result": {"stopReason": "end_turn"}}]
    steps = [["expect", "session/cancel"], ended("cancelled"), GO, ask(), ["expect", None], second]
    thread = play.turn(*steps)
    until(thread, "TURN_STARTED")
    thread.interrupt()
    until(thread, "TURN_ENDED")
    thread.send("Again")
    request = request_of(thread)
    thread.answer(request.request_id, request.sha256(), True)
    until(thread, "TURN_ENDED")


def test_the_last_words_come_before_the_end(play):
    thread = play.turn(said("Almost"), said(" done"), ["exit", 1])
    seen = until(thread, "STOPPED")
    found = [(event.kind, event.text) for event in seen[1:]]
    assert found == [("MESSAGE", "Almost done"), ("STOPPED", "process_ended")]


def test_half_a_letter_does_not_stop_the_thread(play):
    seen = until(play.turn(said("a\ud800b"), ended()), "TURN_ENDED")
    assert [event.text for event in seen if event.kind == "MESSAGE"] == ["a\ufffdb"]


def test_a_stop_and_an_answer_arrive_in_the_order_in_which_they_were_noted(play, monkeypatch):
    """Otherwise a yes that came first could reach the program after the stop."""
    thread = play.turn(ask(), ["expect", None], ["expect", None], ended("cancelled"))
    request, writes, inside = request_of(thread), thread._write, threading.Event()

    def write_slowly(message):
        inside.set()
        time.sleep(0.2 if "id" in message else 0)
        writes(message)

    monkeypatch.setattr(thread, "_write", write_slowly)
    owner = threading.Thread(target=thread.answer, args=(request.request_id, request.sha256(), True))
    owner.start()
    assert inside.wait(5)
    thread.interrupt()
    owner.join(5)
    answer, stop = play.sent(6)[4:]
    assert answer == chose("allow-once") and stop["method"] == "session/cancel"


@pytest.mark.parametrize(
    ("steps", "reason"),
    [
        ([update("agent_message_chunk", "other", content={"type": "text", "text": "x"})], "other_thread_reported"),
        ([tool(), tool()], "tool_id_reused"),
        ([ended("something")], "turn_status_unknown"),
        ([["raw", "no json"]], "message_invalid"),
        ([["exit", 0]], "process_ended"),
        ([ask(options=None)], "options_invalid"),
        ([ask(), ask(toolCallId="tool-2")], "request_id_reused"),
        ([ask(), tool(), tool()], "tool_id_reused"),
        ([ask("a"), ask("a", options=[])], "request_id_reused"),
    ],
)
def test_what_does_not_fit_stops_the_thread(play, steps, reason):
    stops(play.turn(*steps), reason, "UNKNOWN")


@pytest.mark.parametrize("step", [said("x"), tool()])
def test_work_that_nobody_asked_for_stops_the_thread(play, step):
    stops(play.turn(ended(), step), "unexpected_turn", "UNKNOWN")


def test_too_many_tools_and_requests(play, monkeypatch):
    monkeypatch.setattr(acp_threads, "ITEMS", 1)
    stops(play.turn(tool(), tool(number="b")), "too_many_tools", "UNKNOWN")
    monkeypatch.setattr(acp_threads, "WAITING", 1)
    thread = play.turn(ask(), ask(71), ["expect", None], ended())
    assert [event.kind for event in until(thread, "TURN_ENDED")][1:3] == ["REQUEST", "NOTICE"]


def test_a_request_without_an_announcement_counts_as_a_tool(play, monkeypatch):
    monkeypatch.setattr(acp_threads, "ITEMS", 1)
    thread = play.turn(tool(command="x"), ask(toolCallId="tool-2"), ["expect", None], ended())
    assert "REQUEST" not in [event.kind for event in until(thread, "TURN_ENDED")]
    assert play.sent(5)[4] == chose("reject-once")


def test_a_very_long_message_is_shortened(play):
    thread = play.turn(said("x" * 60_000), said("y" * 60_000), said("z"), ended())
    message = until(thread, "TURN_ENDED")[1]
    assert (len(message.text), message.shortened) == (65_536, True)


def test_what_the_owner_cannot_do(play):
    thread = play.turn(["expect", None], ended())
    with pytest.raises(ThreadProtocolError, match="thread_not_idle"):
        thread.send("More")
    with pytest.raises(ThreadProtocolError, match="steer_not_supported"):
        thread.steer("More")
    for text in ("", "  ", "x" * 32_769):
        with pytest.raises(ValueError, match="invalid_thread_message"):
            thread.send(text)
    with pytest.raises(ThreadProtocolError, match="thread_already_open"):
        thread.open()


def test_the_owner_is_told_who_takes_a_message_during_a_turn():
    for one in (CURSOR.capabilities, CAPABILITIES):
        assert one.steer == (one.agent in CAN_ADD)


def test_a_large_change_is_compared_in_one_pass(play):
    lines = [f"{number % 7}\n" for number in range(200_000)]
    began = time.monotonic()
    acp_threads._diff("".join(lines), "".join(reversed(lines)))
    assert time.monotonic() - began < 3
