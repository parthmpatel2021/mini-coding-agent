"""Saves the conversation to disk, so that a stopped run can be resumed.

The API remembers nothing between calls. Everything the agent knows is in its
`messages` list, so saving that list is enough to carry on later.
"""

import json
from pathlib import Path


def save_session(path: Path, messages: list) -> None:
    """Write messages to the file as JSON.

    The list mixes plain dicts (yours) with content blocks (objects from the
    SDK). Keep every block and every field, including thinking blocks that look
    empty, because the API expects them back unchanged.
    """
    # default= is called for anything json can't serialize: the SDK's blocks.
    text = json.dumps(messages, default=lambda block: block.model_dump(mode="json", exclude_unset=True))
    path.write_text(text, encoding="utf-8")


def load_session(path: Path) -> list:
    """Read messages back, ready to send to the API again."""
    return json.loads(path.read_text(encoding="utf-8"))
