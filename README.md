# Mini coding agent

A small command-line agent that fixes failing tests. Claude reads the code, asks before each edit, runs the tests and tries again until they pass. It runs on a hand-written agent loop and the plain [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python), with no agent framework.

I built it to learn how coding agents work underneath, as a follow-up to my file Q&A agent. The project began as a starter made with Claude. I wrote these parts:

- the agent loop, `run_agent()`, with its approvals, test check and saved progress
- the system prompt
- the `edit_file()` and `run_tests()` tools
- the structured report
- saving and loading a session

The rest of the code, the sample project and the offline checks came from the starter. After reviewing my code, Claude added the `ask_question` tool and clearer `edit_file()` error messages.

## How it works

1. Copy `sample_project/`, a bill splitter with bugs, to `workspace/`. The agent only works on the copy.
2. Send Claude the task and five tools: `list_files`, `read_file`, `edit_file`, `run_tests` and `ask_question`.
3. Run the tools Claude asks for and send back the results. Every edit is shown to the user first and needs a yes.
4. When Claude says it's finished, run the tests. If they fail, send Claude the output and go back to step 3.
5. When they pass, ask Claude for a short report with a summary, the changes and a review risk.

The conversation is saved after every step, so a stopped run can be resumed. The agent gives up after 20 API calls.

## Run it

Needs Python 3.10 or later.

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Sign in to the Claude API, which is billed by usage, and start a run:

```sh
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
python agent.py
python agent.py --resume   # carry on after a stopped run
```

## Safety

- File tools can't reach anything outside `workspace/`.
- `edit_file` can't create files or change tests, so Claude can't pass by rewriting a test.
- Test runs have a 20-second limit and don't see environment variables that start with `ANTHROPIC_`.

**This is not a sandbox.** Running the tests runs the code Claude wrote, with your user account's access. Read each edit before you allow it.

## Test it

```sh
python check_agent.py
```

Eight checks run the agent against a fake Claude, so they need no account and cost nothing. They cover edits, test runs, approvals, finishing, resuming, the report, unusable replies and questions to the user.

## What I learned

- Claude saying it's finished isn't proof. The code should check.
- Rules that must hold, such as never editing tests, belong in code and not only in the prompt.
- A tool's error message is a small prompt: it should say what to do next.
- A conversation can only be resumed from a point where every tool request has its result.
- Even with an output schema, a reply can be cut off or refused, so check it before using it.
