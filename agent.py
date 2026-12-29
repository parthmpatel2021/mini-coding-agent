"""Mini coding agent: Claude edits code and runs the tests until they pass.

    python check_agent.py       test the agent offline, for free
    python agent.py             fix a fresh copy of sample_project, with the real API
    python agent.py --resume    carry on from where the last run stopped

The agent only touches workspace/, a copy that is remade on each new run.
"""

import shutil
import sys
from pathlib import Path
from typing import Literal

import anthropic
from pydantic import BaseModel, ValidationError

from session import load_session, save_session
from tools import NEEDS_APPROVAL, TOOLS, ToolError, execute_tool, run_tests

MODEL = "claude-haiku-5-5"
MAX_TOKENS = 16_000
MAX_STEPS = 20

HERE = Path(__file__).resolve().parent
SAMPLE = HERE / "sample_project"
WORKSPACE = HERE / "workspace"
SESSION_FILE = HERE / "session.json"

TASK = "Some of this project's tests are failing. Find the bugs and fix them."
REPORT_REQUEST = "The tests pass now. Write a short report on what you changed, for the person who will review it."

SYSTEM = """\
You are a coding agent fixing bugs in a small Python project. Some of its tests \
are failing, and your job is to make them pass by fixing the code they test.

Look at the files, read the relevant code and tests, and run the tests to see \
what fails before changing anything. Fix the cause of each failure with a small, \
focused edit. The fix should be correct for any reasonable input, not only the \
values the tests use, because a person will review it and rely on the code. \
Run the tests again after your edits, and finish only when they all pass.

The user approves each edit. If one is declined, the file is unchanged. Don't \
send the same edit again or try to get the same change in another way. Consider \
why it might have been declined, then propose a different fix. If you see no good \
alternative, or you need a decision from the user, call ask_question. Ending your \
turn doesn't reach the user while tests are failing.
"""


class AgentStopped(Exception):
    """The agent ended without a usable result."""


class Change(BaseModel):
    """One fix in the report."""

    file: str
    problem: str
    fix: str


class Report(BaseModel):
    """What Claude returns when it reports on its work."""

    summary: str
    changes: list[Change]
    risk: Literal["low", "medium", "high"]  # how closely a person should review this


def ask_question(question: str) -> str:
    """Put Claude's question to the user. An empty answer stops the run."""
    print(f"\nClaude asks: {question}")
    answer = input("Your answer (or just Enter to stop): ").strip()
    if not answer:
        raise AgentStopped("You left Claude's question unanswered")
    return answer


def run_agent(client, messages: list, root: Path, approve, session_file: Path,
              max_steps: int = MAX_STEPS, ask=ask_question) -> str:
    """Let Claude work until the tests pass, then return its closing text.

    messages      The conversation so far. Append to this same list.
    approve       A function: approve(tool_name, tool_input) is True if the user
                  allows that call.
    session_file  Where to save the conversation as you go.
    ask           A function: ask(question) returns the user's answer.

    Raise AgentStopped if max_steps runs out, or if Claude stops for any reason
    other than finishing or asking for a tool.
    """
    # Save only when it's Claude's turn next. The API rejects a conversation where
    # a tool request has no result, so a save at any other time couldn't be resumed.
    save_session(session_file, messages)
    for _ in range(max_steps):
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
        )
        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "end_turn":
            # Claude says it's finished, but that isn't proof, so run the tests.
            passed, output = run_tests(root)
            if passed:
                return "".join(block.text for block in response.content if block.type == "text")
            messages.append({"role": "user", "content": (
                "You ended your turn, but the tests still fail. Keep working, or call "
                f"ask_question if you need the user to decide something.\n\n{output}"
            )})
            save_session(session_file, messages)
            continue

        if response.stop_reason != "tool_use":
            raise AgentStopped(f"Claude stopped unexpectedly ({response.stop_reason})")

        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            print(f"  {block.name} {block.input.get('path', '')}")
            result = {"type": "tool_result", "tool_use_id": block.id}
            if block.name in NEEDS_APPROVAL:
                # A declined tool doesn't run, but Claude still needs a result.
                approved = approve(block.name, block.input)
                if not approved:
                    result["content"] = "The user declined this edit, so the file was not changed."
                    result["is_error"] = True
                    results.append(result)
                    continue
            try:
                result["content"] = execute_tool(root, block.name, block.input, ask)
            except ToolError as error:
                result["content"] = str(error)
                result["is_error"] = True
            results.append(result)
        messages.append({"role": "user", "content": results})
        save_session(session_file, messages)

    raise AgentStopped(f"No finished fix after {max_steps} steps")


def write_report(client, messages: list) -> Report:
    """Ask Claude to sum up its work as a Report.

    This is one more API call, after the loop. Send the conversation followed by
    REPORT_REQUEST, without changing the caller's list. Use the same system
    prompt and tools as the loop, but don't let Claude call any.

    Raise AgentStopped if the reply can't be used.
    """
    try:
        response = client.messages.parse(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=SYSTEM,
            tools=TOOLS,
            tool_choice={"type": "none"},
            messages=messages + [{"role": "user", "content": REPORT_REQUEST}],
            output_format=Report,
        )
    except ValidationError:
        raise AgentStopped("the reply didn't fit the report format") from None
    if response.stop_reason != "end_turn" or response.parsed_output is None:
        raise AgentStopped(f"no report (stop_reason: {response.stop_reason})")
    return response.parsed_output


def ask_user(name: str, tool_input: dict) -> bool:
    """Show what Claude wants to do, and ask."""
    print(f"\nClaude wants to use {name} on {tool_input.get('path')}")
    for field, mark in (("old_text", "-"), ("new_text", "+")):
        for line in str(tool_input.get(field, "")).splitlines():
            print(f"  {mark} {line}")
    return input("Allow it? [y/N] ").strip().lower() in ("y", "yes")


def main() -> None:
    if sys.argv[1:] not in ([], ["--resume"]):
        sys.exit("Usage: python agent.py [--resume]")
    if sys.argv[1:]:
        if not SESSION_FILE.exists() or not WORKSPACE.exists():
            sys.exit("There's nothing to resume. Start with: python agent.py")
        messages = load_session(SESSION_FILE)
    else:
        SESSION_FILE.unlink(missing_ok=True)
        shutil.rmtree(WORKSPACE, ignore_errors=True)
        shutil.copytree(SAMPLE, WORKSPACE)
        messages = [{"role": "user", "content": TASK}]

    client = anthropic.Anthropic()  # finds your credentials by itself
    try:
        answer = run_agent(client, messages, WORKSPACE, ask_user, SESSION_FILE)
    except (AgentStopped, KeyboardInterrupt) as stopped:
        sys.exit(f"\nStopped: {stopped or 'by you'}. Carry on with: python agent.py --resume")
    SESSION_FILE.unlink(missing_ok=True)
    print(f"\nThe tests pass.\n\nClaude: {answer}")

    try:
        report = write_report(client, messages)
    except AgentStopped as stopped:
        sys.exit(f"\nThe fix is in {WORKSPACE}, but there's no report: {stopped}")
    print(f"\nReport (review risk: {report.risk})\n{report.summary}")
    for change in report.changes:
        print(f"  {change.file}: {change.problem} Fix: {change.fix}")


if __name__ == "__main__":
    main()
