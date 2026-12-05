"""How the host hands out the work: prompts that begin alike are sent so the shared beginning is computed once."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path

from auditor.run import SNAPSHOT, Desk, _freeze, _reading


def test_a_group_waits_for_its_first_answer_while_the_next_group_starts() -> None:
    started: list[str] = []
    answer = threading.Event()
    lock = threading.Lock()

    def sitting(name: str, answered: Callable[[], None]) -> str:
        with lock:
            started.append(name)
        if name == "a1":
            answer.wait(5)
            answered()
        return name

    def call(name: str) -> Callable[[Callable[[], None]], str]:
        return lambda answered: sitting(name, answered)

    desk = Desk(2)
    first = desk.submit([call("a1"), call("a2"), call("a3")])
    second = desk.submit([call("b1")])
    assert second[0].result(5) == "b1"
    assert started == ["a1", "b1"]
    answer.set()
    assert [future.result(5) for future in first] == ["a1", "a2", "a3"]
    desk.close()
    assert started[:2] == ["a1", "b1"]


def test_the_snapshot_holds_what_the_readers_noted(tmp_path: Path) -> None:
    notes = [{"topic": "零件号", "by": "01/read"}, {"topic": "表头", "by": "MSA-1/audit"}, {"topic": "签署", "by": "/read"}]
    (tmp_path / "dossier.jsonl").write_text("".join(json.dumps(note, ensure_ascii=False) + "\n" for note in notes), encoding="utf-8")
    _freeze(tmp_path)
    kept = [json.loads(line)["topic"] for line in (tmp_path / SNAPSHOT).read_text(encoding="utf-8").splitlines()]
    assert kept == ["零件号", "签署"]


def test_the_file_layer_is_what_the_reader_saw_without_its_thinking_or_notes(tmp_path: Path) -> None:
    def said(*content: dict[str, object]) -> dict[str, object]:
        return {"type": "message", "message": {"role": "assistant", "content": list(content)}}

    def back(call: str, text: str, error: bool = False) -> dict[str, object]:
        return {"type": "message", "message": {"role": "toolResult", "toolCallId": call, "isError": error, "content": [{"type": "text", "text": text}]}}

    events = [
        said(
            {"type": "thinking", "thinking": "先看表头"},
            {"type": "text", "text": "我先看表头"},
            {"type": "toolCall", "id": "1", "name": "bash", "arguments": {"command": "look cells 01.xls --range A1:C3"}},
        ),
        back("1", "A1=零件号 | B1=F01R10DP4Z\n〔剩余 300 秒〕"),
        said({"type": "toolCall", "id": "2", "name": "bash", "arguments": {"command": "look note --topic 零件号 --fact x"}}),
        back("2", "已记入案卷：零件号 — x"),
        said({"type": "toolCall", "id": "3", "name": "read", "arguments": {"path": "/work/run/cache/page-1.png"}}),
        back("3", "Read image file [image/png]"),
        said({"type": "toolCall", "id": "4", "name": "bash", "arguments": {"command": "look find 01.xls nothing"}}),
        back("4", "boom", error=True),
    ]
    session = tmp_path / "read/01/logs/session-read"
    session.mkdir(parents=True)
    (session / "s.jsonl").write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events), encoding="utf-8")
    seen = _reading(tmp_path, 1)
    assert "$ look cells 01.xls --range A1:C3" in seen and "B1=F01R10DP4Z" in seen
    assert "（看了图：/work/run/cache/page-1.png）" in seen
    assert not any(text in seen for text in ("先看表头", "我先看表头", "已记入案卷", "剩余", "look note", "boom"))
    assert _reading(tmp_path, 2) == ""
