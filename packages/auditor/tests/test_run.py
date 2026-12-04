"""How the host hands out the work: prompts that begin alike are sent so the shared beginning is computed once."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path

from auditor.run import SNAPSHOT, Desk, _freeze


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
