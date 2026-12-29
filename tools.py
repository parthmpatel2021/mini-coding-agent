"""The five tools Claude can use.

A tool has two halves: a definition in TOOLS, which is sent to Claude, and a
Python function that this program runs. Claude never runs anything itself.
"""

import os
import subprocess
import sys
from pathlib import Path

MAX_CHARS = 50_000
TEST_TIMEOUT = 20  # seconds

# -B stops Python caching compiled files, so each run sees the latest edit.
TEST_COMMAND = [sys.executable, "-B", "-m", "unittest", "discover"]

# Tools that run only after the user says yes.
NEEDS_APPROVAL = {"edit_file"}

PATH_PROPERTY = {"type": "string", "description": "Relative path, for example shop/cart.py"}

TOOLS = [
    {
        "name": "list_files",
        "description": (
            "List every file in the project, including subfolders, one relative "
            "path per line. Use this first to find out which files exist."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "read_file",
        "description": (
            "Read one text file and return its contents. "
            "The path must be one that list_files returned."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"path": PATH_PROPERTY},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "edit_file",
        "description": (
            "Replace one piece of text in an existing file. Read the file first. "
            "old_text must match the file exactly, including indentation, and must "
            "appear only once, so include enough surrounding lines to make it unique. "
            "Test files can't be edited. The user may decline an edit."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": PATH_PROPERTY,
                "old_text": {"type": "string", "description": "The exact text to replace"},
                "new_text": {"type": "string", "description": "The text to put in its place"},
            },
            "required": ["path", "old_text", "new_text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "run_tests",
        "description": "Run the project's whole test suite and return its output.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "ask_question",
        "description": (
            "Ask the user a question and get their answer. Use it when you can't go on "
            "without a decision from them, for example when they declined an edit and you "
            "see no good alternative. Don't use it for anything the files or tests can tell you."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question, with the context the user needs to decide",
                },
            },
            "required": ["question"],
            "additionalProperties": False,
        },
    },
]


class ToolError(Exception):
    """A tool failed. The message is written for Claude to read, so it can recover."""


def edit_file(root: Path, path: str, old_text: str, new_text: str) -> str:
    """Replace old_text with new_text in one file, and return a short confirmation.

    Raise ToolError, and leave the file alone, if:
      - the path is outside the project or doesn't exist (find_file does this)
      - it's a test file, meaning its name starts with "test_"
      - old_text isn't in the file, or is in there more than once

    Claude reads the error and tries again, so say what to do differently.
    """
    target = find_file(root, path)
    if target.name.startswith("test_"):
        raise ToolError(f"{path} is a test file, which can't be edited. Fix the code it tests.")
    text = target.read_text(encoding="utf-8")
    if old_text not in text:
        raise ToolError(
            f"old_text isn't in {path}, so nothing changed. Read the file again and copy the "
            "text exactly, including spaces and indentation."
        )
    count = text.count(old_text)
    if count > 1:
        raise ToolError(
            f"old_text appears {count} times in {path}, so nothing changed. Include more of the "
            "surrounding lines, so that it matches only the place you mean."
        )
    text = text.replace(old_text, new_text)
    target.write_text(text, encoding="utf-8")
    return "Edited file."


def run_tests(root: Path) -> tuple[bool, str]:
    """Run TEST_COMMAND in the project, and return (passed, output).

    Failing tests are a normal result, not a ToolError: Claude needs the output
    to know what to fix. An edit could also cause an endless loop, so stop after
    TEST_TIMEOUT seconds and return (False, a message that says so).

    Pass env=test_env() so the tests can't see your API key.
    """
    try:
        result = subprocess.run(
            TEST_COMMAND,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=TEST_TIMEOUT,
            env=test_env(),
        )
    except subprocess.TimeoutExpired:
        return False, f"The tests timed out after {TEST_TIMEOUT} seconds. Look for an endless loop."
    return result.returncode == 0, result.stdout + result.stderr


def find_file(root: Path, path: str) -> Path:
    """Turn a path from Claude into a real one, refusing any outside the project."""
    root = root.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ToolError(f"{path} is outside the project. Use a path from list_files.")
    if not target.is_file():
        raise ToolError(f"{path} does not exist. Call list_files to see valid paths.")
    return target


def test_env() -> dict[str, str]:
    """This program's environment variables, without any Anthropic credentials."""
    return {name: value for name, value in os.environ.items() if not name.startswith("ANTHROPIC_")}


def list_files(root: Path) -> str:
    paths = sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and not any(part.startswith((".", "__")) for part in p.relative_to(root).parts)
    )
    return "\n".join(paths) or "(the project is empty)"


def read_file(root: Path, path: str) -> str:
    target = find_file(root, path)
    try:
        text = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise ToolError(f"{path} is not a text file.") from None
    except OSError as error:
        raise ToolError(f"Could not read {path}: {error.strerror}") from None
    if len(text) > MAX_CHARS:
        return text[:MAX_CHARS] + f"\n[Cut off: showing {MAX_CHARS} of {len(text)} characters]"
    return text


def execute_tool(root: Path, name: str, tool_input: dict, ask) -> str:
    """Run the tool Claude asked for. Returns its text, or raises ToolError.

    ask is a function that puts a question to the user and returns their answer.
    """
    definition = next((tool for tool in TOOLS if tool["name"] == name), None)
    if definition is None:
        raise ToolError(f"There is no tool called {name}.")
    for field in definition["input_schema"].get("required", []):
        if not isinstance(tool_input.get(field), str):
            raise ToolError(f"{name} needs a '{field}' string.")

    if name == "list_files":
        return list_files(root)
    if name == "read_file":
        return read_file(root, tool_input["path"])
    if name == "edit_file":
        return edit_file(root, tool_input["path"], tool_input["old_text"], tool_input["new_text"])
    if name == "ask_question":
        return ask(tool_input["question"])
    passed, output = run_tests(root)
    return f"{'All tests passed' if passed else 'The tests failed'}\n\n{output}"
