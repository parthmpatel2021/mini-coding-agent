"""Offline checks for the coding agent. No API key, no network, no cost.

This uses the real Anthropic SDK with a fake server behind it, which plays back
scripted replies and records what you send. The edits and test runs are real,
in a temporary folder. Checks run in order and stop at the first failure.
"""

import contextlib
import io
import json
import sys
import tempfile
import traceback
from pathlib import Path

import anthropic
import httpx2  # installed with the Anthropic SDK

import agent
import tools
from session import load_session, save_session

BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TESTS = """import unittest
from calc import add

class AddTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
"""
FIX = {"path": "calc.py", "old_text": "a - b", "new_text": "a + b"}
REPORT = {
    "summary": "Fixed addition.",
    "changes": [{"file": "calc.py", "problem": "It subtracted.", "fix": "Add instead."}],
    "risk": "low",
}


class CheckFailed(Exception):
    pass


def expect(condition, message):
    if not condition:
        raise CheckFailed(message)


# Helpers: a temporary project, and a fake Claude.


@contextlib.contextmanager
def project(code=BROKEN):
    """A tiny project with one test, and a session file beside it."""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder) / "project"
        root.mkdir()
        (root / "calc.py").write_text(code, encoding="utf-8")
        (root / "test_calc.py").write_text(TESTS, encoding="utf-8")
        yield root


def text(value):
    return {"type": "text", "text": value}


def call(id, name, **tool_input):
    return {"type": "tool_use", "id": id, "name": name, "input": tool_input}


THINKING = {"type": "thinking", "thinking": "", "signature": "keep-me"}


class FakeServer:
    """Plays back (stop_reason, *blocks) replies and keeps every request body."""

    def __init__(self, *replies, repeat=False):
        self.replies, self.repeat, self.requests = list(replies), repeat, []
        self.client = anthropic.Anthropic(
            api_key="fake", base_url="http://fake.invalid", max_retries=0,
            http_client=httpx2.Client(transport=httpx2.MockTransport(self._answer)),
        )

    def _answer(self, request):
        self.requests.append(json.loads(request.content))
        number = len(self.requests)
        if self.repeat:
            expect(number <= 50, "the loop never stopped: is max_steps used?")
            number = 1
        expect(number <= len(self.replies), "the API was called again after the work should have ended")
        if self.replies[number - 1] == "crash":
            return httpx2.Response(500, json={"type": "error", "error": {"type": "api_error", "message": "crash"}})
        stop_reason, *content = self.replies[number - 1]
        return httpx2.Response(200, json={
            "id": "msg_fake", "type": "message", "role": "assistant", "model": "fake",
            "content": content, "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })


def run(server, root, messages=None, approve=lambda name, tool_input: True, **options):
    if messages is None:
        messages = [{"role": "user", "content": "Fix the tests."}]
    with contextlib.redirect_stdout(io.StringIO()):
        return agent.run_agent(server.client, messages, root, approve, session_path(root), **options)


def session_path(root):
    return root.parent / "session.json"


def expect_stopped(why, call_it):
    try:
        call_it()
    except agent.AgentStopped:
        return
    raise CheckFailed(f"{why}, so it should raise AgentStopped")


def results_in(request):
    last = request["messages"][-1]
    expect(last["role"] == "user" and isinstance(last["content"], list),
           "after a tool request, the next message should be a user message with the results")
    return [block for block in last["content"] if block["type"] == "tool_result"]


# The checks.


def check_edit():
    """edit_file changes exactly one place"""
    with project() as root:
        calc = root / "calc.py"
        answer = tools.edit_file(root, "calc.py", "a - b", "a + b")
        expect(calc.read_text(encoding="utf-8") == FIXED, "the file doesn't hold the edit")
        expect(isinstance(answer, str) and answer, "return a short confirmation, so Claude knows it worked")

        outside = root.parent / "outside.py"
        outside.write_text("a - b", encoding="utf-8")
        test_file = root / "test_calc.py"
        cases = [
            ("old_text isn't in the file", calc, "calc.py", "a * b"),
            ("old_text is in the file more than once", calc, "calc.py", "a"),
            ("it's a test file, and changing the test would be cheating", test_file, "test_calc.py", "5"),
            ("the file is outside the project", outside, "../outside.py", "a - b"),
        ]
        for why, file, path, old_text in cases:
            before = file.read_text(encoding="utf-8")
            try:
                tools.edit_file(root, path, old_text, "changed")
                raised = False
            except tools.ToolError as error:
                raised = bool(str(error))
            expect(file.read_text(encoding="utf-8") == before, f"{why}, so leave the file alone")
            expect(raised, f"{why}, so raise a ToolError with a message")


def check_tests():
    """run_tests reports passing, failing and hanging tests"""
    with project(FIXED) as root:
        result = tools.run_tests(root)
        expect(isinstance(result, tuple) and len(result) == 2, f"return (passed, output), got {result!r}")
        expect(result[0] is True, "the tests pass here, so passed should be True")
    with project(BROKEN) as root:
        passed, output = tools.run_tests(root)
        expect(passed is False, "a test fails here, so passed should be False")
        expect(isinstance(output, str), f"output should be text, got {type(output).__name__}")
        expect("AssertionError" in output, "output should include the test failure (unittest prints to stderr)")
    normal, tools.TEST_TIMEOUT = tools.TEST_TIMEOUT, 1
    try:
        with project("import time\ntime.sleep(8)\n" + FIXED) as root:
            passed, output = tools.run_tests(root)
            expect(passed is False, "the tests hang here, so passed should be False")
            expect(isinstance(output, str) and output.strip(), "tell Claude that the tests timed out")
    finally:
        tools.TEST_TIMEOUT = normal


def check_approval():
    """Edits wait for a yes"""
    read, edit = call("toolu_1", "read_file", path="calc.py"), call("toolu_2", "edit_file", **FIX)
    for answer in (False, True):
        with project() as root:
            asked, messages = [], [{"role": "user", "content": "Fix the tests."}]

            def approve(name, tool_input):
                asked.append((name, tool_input))
                expect((root / "calc.py").read_text(encoding="utf-8") == BROKEN, "ask before the edit, not after")
                return answer

            expect_stopped("max_steps ran out", lambda: run(
                FakeServer(("tool_use", read, edit)), root, messages, approve, max_steps=1))
            expect(("edit_file", FIX) in asked, "call approve(name, input) before edit_file runs")
            expect(len(asked) == 1, "only tools in NEEDS_APPROVAL should ask, and only once each")
            results = {r["tool_use_id"]: r for r in results_in({"messages": messages})}
            expect(set(results) == {"toolu_1", "toolu_2"}, "every tool request needs a result, even a declined one")
            code = (root / "calc.py").read_text(encoding="utf-8")
            if answer:
                expect(code == FIXED, "the user said yes, so the edit should happen")
                expect(not results["toolu_2"].get("is_error"), "the edit worked, so don't mark it as an error")
            else:
                expect(code == BROKEN, "the user said no, so the file should not change")
                expect(results["toolu_2"].get("is_error") is True, "mark the declined edit with is_error")
                expect(results["toolu_2"].get("content"), "tell Claude that the user declined")


def check_finish():
    """Finished means the tests pass, not that Claude says so"""
    with project() as root:
        server = FakeServer(
            ("end_turn", text("All fixed!")),
            ("tool_use", call("toolu_1", "edit_file", **FIX)),
            ("end_turn", text("Fixed for real.")),
        )
        answer = run(server, root)
        expect(len(server.requests) == 3, "the tests still failed after 'All fixed!', so the loop should go on")
        second = server.requests[1]["messages"]
        expect([m["role"] for m in second] == ["user", "assistant", "user"],
               "add the test output to the conversation as a new user message")
        expect("AssertionError" in json.dumps(second[-1]), "show Claude the test output, so it knows what's wrong")
        expect(answer == "Fixed for real.", f"return Claude's closing text, got {answer!r}")
        expect(isinstance(agent.SYSTEM, str) and agent.SYSTEM.strip(), "SYSTEM is still empty")

        endless = FakeServer(("tool_use", call("toolu_1", "list_files")), repeat=True)
        expect_stopped("max_steps ran out", lambda: run(endless, root, max_steps=3))
        expect(len(endless.requests) == 3, f"max_steps=3 should mean 3 API calls, got {len(endless.requests)}")
        for reason in ("max_tokens", "refusal"):
            expect_stopped(f"stop_reason was {reason!r}", lambda: run(FakeServer((reason, text("I"))), root))


def check_resume():
    """A stopped run can carry on"""
    first = ("tool_use", THINKING, text("Let me look."), call("toolu_1", "read_file", path="calc.py"))
    finish = [("tool_use", call("toolu_2", "edit_file", **FIX)), ("end_turn", text("Done."))]

    with project() as root:  # the format
        save_session(session_path(root), [{"role": "user", "content": "h\u00e9llo"}])
        expect(load_session(session_path(root)) == [{"role": "user", "content": "h\u00e9llo"}],
               "load_session() should give back what save_session() saved")

    with project() as root:  # what an uninterrupted run sends
        whole = FakeServer(first, *finish)
        run(whole, root)

    def crash(root):
        try:
            run(FakeServer(first, "crash"), root)
        except anthropic.InternalServerError:
            pass

    stops = [
        ("the API failed on the second call", crash),
        ("max_steps ran out", lambda root: expect_stopped(
            "max_steps ran out", lambda: run(FakeServer(first), root, max_steps=1))),
        ("the second reply was cut off", lambda root: expect_stopped(
            "stop_reason was 'max_tokens'", lambda: run(FakeServer(first, ("max_tokens", text("I"))), root))),
    ]
    for why, stop in stops:
        with project() as root:
            stop(root)
            expect(session_path(root).is_file(), f"{why}, but no session was saved")
            messages = load_session(session_path(root))
            expect(messages and messages[-1]["role"] == "user",
                   f"{why}, and the saved conversation ends with Claude's message. Save when it's Claude's turn next")
            resumed = FakeServer(*finish)
            run(resumed, root, messages)
            expect(resumed.requests[0]["messages"] == whole.requests[1]["messages"],
                   f"{why}, and the resumed run didn't send the same conversation. Is anything missing or changed?")

    with project() as root:  # nothing has succeeded yet
        try:
            run(FakeServer("crash"), root)
        except anthropic.InternalServerError:
            pass
        expect(session_path(root).is_file(), "the very first API call failed, and no session was saved")


def check_report():
    """The report comes back in a fixed shape"""
    fields = agent.Report.model_fields
    expect(set(fields) == set(REPORT), f"Report should have the fields summary, changes and risk, got {sorted(fields)}")
    messages = [{"role": "user", "content": "Fix the tests."},
                {"role": "assistant", "content": [text("Done.")]}]
    server = FakeServer(("end_turn", text(json.dumps(REPORT))))
    report = agent.write_report(server.client, messages)
    expect(len(server.requests) == 1, f"write_report() should make one API call, got {len(server.requests)}")
    expect(len(messages) == 2, "don't change the caller's messages list")
    request = server.requests[0]
    expect(request["messages"][:2] == messages, "send the whole conversation, or Claude won't know what it did")
    expect(agent.REPORT_REQUEST in json.dumps(request["messages"][2:]), "end the conversation with REPORT_REQUEST")
    expect(request.get("system") == agent.SYSTEM and request.get("tools") == agent.TOOLS,
           "send the same system prompt and tools as the loop")
    expect((request.get("tool_choice") or {}).get("type") == "none", "use tool_choice to stop Claude calling a tool here")
    output = (request.get("output_config") or {}).get("format") or {}
    expect(output.get("type") == "json_schema", "the request has no output schema, so Claude could reply in any shape")
    expect(any(set(allowed) == {"low", "medium", "high"} for allowed in enums_in(output["schema"])),
           "the schema lets risk be any text: limit its type to the three allowed values")
    expect(isinstance(report, agent.Report), f"return a Report, not {type(report).__name__}")
    expect(report.changes and isinstance(report.changes[0], agent.Change), "changes should be a list of Change")


def enums_in(value):
    if isinstance(value, dict):
        if "enum" in value:
            yield value["enum"]
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from enums_in(item)


def check_unusable_report():
    """A schema doesn't guarantee a report"""
    cases = [
        ("the reply was refused", ("refusal",)),
        ("the reply didn't fit the schema", ("schema_enforcement_failed",)),
        ("the reply was cut off by max_tokens", ("max_tokens", text('{"summary": "Fixed add'))),
    ]
    for why, answer in cases:
        try:
            agent.write_report(FakeServer(answer).client, [{"role": "user", "content": "Fix the tests."}])
        except agent.AgentStopped:
            continue
        except Exception as error:
            raise CheckFailed(f"{why}, so write_report() should raise AgentStopped, "
                              f"but it raised {type(error).__name__}") from None
        raise CheckFailed(f"{why}, so write_report() should raise AgentStopped")


def check_question():
    """Claude can hand a decision back to the user"""
    question = "You declined the edit. Should add() stay as it is?"
    asking = ("tool_use", call("toolu_1", "ask_question", question=question))
    finish = [("tool_use", call("toolu_2", "edit_file", **FIX)), ("end_turn", text("Done."))]
    with project() as root:
        asked = []

        def ask(value):
            asked.append(value)
            return "No, go ahead."

        server = FakeServer(asking, *finish)
        run(server, root, ask=ask)
        expect(asked == [question], f"the user should see Claude's question once, got {asked}")
        result = results_in(server.requests[1])[0]
        expect(result["content"] == "No, go ahead." and not result.get("is_error"),
               "send the user's answer back as the tool's result")

    with project() as root:  # the user would rather stop
        def stop(value):
            raise agent.AgentStopped("no answer")

        server = FakeServer(asking)
        expect_stopped("the user stopped instead of answering", lambda: run(server, root, ask=stop))
        expect(len(server.requests) == 1, "the user stopped, so don't call the API again")
        messages = load_session(session_path(root))
        expect(messages[-1]["role"] == "user", "a run stopped at a question should still be resumable")
        run(FakeServer(asking, *finish), root, messages, ask=lambda value: "Go ahead.")


CHECKS = [check_edit, check_tests, check_approval, check_finish,
          check_resume, check_report, check_unusable_report, check_question]


def main():
    for number, check in enumerate(CHECKS, 1):
        label = f"{number}/{len(CHECKS)} {check.__doc__}"
        try:
            check()
        except NotImplementedError as error:
            sys.exit(f"TODO  {label}\n      {error}")
        except CheckFailed as error:
            sys.exit(f"FAIL  {label}\n      {error}")
        except Exception:
            traceback.print_exc()
            sys.exit(f"FAIL  {label}\n      your code raised the error above")
        print(f"ok    {label}")
    print("\nAll checks pass. Now try it for real: python agent.py")


if __name__ == "__main__":
    main()
