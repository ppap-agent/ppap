"""Model-facing image deliveries from Pi, independent of the look render command."""

import json
from collections.abc import Callable
from pathlib import Path

import pytest


@pytest.fixture
def view() -> Callable:
    def deliver(work: Path, phase: str = "audit", *, error: bool = False) -> None:
        output = json.loads((work / ".audit/seen.jsonl").read_text().splitlines()[-1])["path"]
        log = work / "logs" / f"{phase}.jsonl"
        log.parent.mkdir(exist_ok=True)
        event = {"toolCallId": "r", "toolName": "read"}
        with log.open("a") as out:
            print(json.dumps({**event, "type": "tool_execution_start", "args": {"path": output}}), file=out)
            result = {"content": [{"type": "text" if error else "image"}]}
            print(json.dumps({**event, "type": "tool_execution_end", "isError": error, "result": result}), file=out)

    return deliver
