"""How the host hands out the work: prompts that begin alike are sent so the shared beginning is computed once."""

from __future__ import annotations

import argparse
import json
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from auditor import run
from auditor.run import SNAPSHOT, Desk, _freeze
from auditor.verdicts import Task
from PIL import Image


def test_retry_keeps_failed_attempts_but_only_focus_can_use_the_current_sessions_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "files").mkdir()
    Image.new("RGB", (100, 100), "white").save(tmp_path / "files/01.png")
    files = [{"name": "01.png", "path": "files/01.png"}]
    rule = {"id": "T:1", "rule_to_check": "有签章"}
    target = {"name": "01.png", "rules": {"rules": [rule]}}
    searched = [{"file": "01.png", "where": "page:1", "kind": "visual"}]
    point = {"need": "签章", "result": "unmet", "searched": searched, "fix": "补签"}
    verdict = {"clause": "T:1", "status": "NG", "reason": "缺签章", "points": [point]}
    actions = iter(["read", "submit", "interrupt", "submit", "read", "submit"])

    def sitting(_batch: Path, work: Path, phase: str, _prompt: str, *, answers_for: tuple[str, ...], **kwargs: object) -> dict:
        action = next(actions)
        task = Task(work)
        task.phase = phase
        task.answers_for = set(answers_for)
        session = work / "logs/session-audit"
        session.mkdir(parents=True, exist_ok=True)
        (session / "session.jsonl").write_text(action)
        if action in ("read", "interrupt"):
            task.saw("01.png", kind="render", page=1, clip=None)
            if action == "interrupt":
                task.record(verdict)
                raise KeyboardInterrupt
        else:
            task.record(verdict)
        return {"phase": phase, "requests": 1, "timed_out": False}

    monkeypatch.setattr(run, "pi", sitting)

    def attempt(*, focus: bool = False) -> dict:
        options = argparse.Namespace(seconds=0, no_focus=not focus, challenge=False)
        return run.audit_clause(tmp_path, 1, target, rule, files, "", options)

    assert attempt()["row"]["unaudited"]
    assert attempt()["row"]["unaudited"]
    with pytest.raises(KeyboardInterrupt):
        attempt()
    assert attempt()["row"]["unaudited"]
    result = attempt(focus=True)
    assert result["row"]["status"] == "NG" and result["row"]["settled_by"] == "focus"
    assert result["looks"] == 2 and result["refused"] == 2
    assert sum(step["requests"] for step in result["steps"]) == 5
    assert attempt() == result
    assert any(path.read_text() == "interrupt" for path in tmp_path.rglob("session.jsonl"))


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


def test_resume_retries_a_reader_that_never_reached_the_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "files").mkdir()
    files = [{"name": name, "path": f"files/{name}"} for name in ("01.png", "02.png")]
    for item in files:
        Image.new("RGB", (80, 80), "white").save(tmp_path / item["path"])
    (tmp_path / "batch.json").write_text(json.dumps({"files": files, "targets": []}))
    visited: list[str] = []

    def sitting(_batch: Path, work: Path, phase: str, _prompt: str, **kwargs: object) -> dict:
        visited.append(work.name)
        if work.name == "01" and visited.count("01") == 1:
            return {"phase": phase, "tool_calls": 0, "exit": 0, "error": "Connection error", "input_tokens": 15}
        return {"phase": phase, "tool_calls": 1, "exit": 0, "input_tokens": 100}

    monkeypatch.setattr(run, "pi", sitting)
    options = argparse.Namespace(no_read=False, read_seconds=0, seconds=0, model="model", thinking="high", concurrency=1)
    desk = Desk(1)
    try:
        with ThreadPoolExecutor(1) as conversions:
            assert run.audit_batch(tmp_path, options, desk, conversions, None)["held"]
            assert not (tmp_path / SNAPSHOT).exists()
            resumed = run.audit_batch(tmp_path, options, desk, conversions, None)
            assert not resumed.get("held")
    finally:
        desk.close()
    assert visited.count("01") == 2 and visited.count("02") == 1
    assert (tmp_path / SNAPSHOT).exists()
    assert sum(step["input_tokens"] for step in resumed["other_steps"]) == 215
    assert [step["error"] for step in resumed["other_steps"] if step.get("error")] == ["Connection error"]


def test_the_desk_takes_fewer_auditors_when_the_service_strains(tmp_path: Path) -> None:
    now = [0.0]
    record = tmp_path / "concurrency.jsonl"
    desk = Desk(12, record=record, clock=lambda: now[0])
    desk.completed([0.0] * 3, ok=False)
    now[0] = 700.0
    # Late reports from long sessions and earlier errors are outside the same window.
    desk.completed([0.0] * 3 + [700.0] * 3, ok=False)
    assert desk.limit == 12
    desk.completed([700.0] * 3, ok=False)
    assert desk.limit == 8
    desk.completed([700.0] * 6, ok=False)
    assert desk.limit == 5
    desk.close()
    lines = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert [(line["why"], line["concurrency"]) for line in lines] == [("start", 12), ("strained", 8), ("strained", 5)]


def test_recovery_requires_successful_sessions_and_a_quiet_window_even_after_resume(tmp_path: Path) -> None:
    now = [0.0]
    record = tmp_path / "concurrency.jsonl"
    desk = Desk(4, record=record, clock=lambda: now[0])
    desk.completed([0.0] * 6, ok=False)
    desk.close()
    desk = Desk(4, record=record, clock=lambda: now[0])
    try:
        assert desk.limit == 2
        desk.completed([], ok=True)
        desk.completed([], ok=True)
        assert desk.limit == 2
        now[0] = 550
        desk.completed([550], ok=False)
        now[0] = 601
        desk.completed([], ok=True)
        desk.completed([], ok=True)
        assert desk.limit == 2
        now[0] = 1200
        desk.completed([], ok=True)
        assert desk.limit == 2
        desk.completed([], ok=True)
        assert desk.limit == 3
        for _ in range(10):
            now[0] += 610
            desk.completed([], ok=True)
        assert desk.limit == 4
    finally:
        desk.close()


def test_a_lowered_desk_starts_no_more_than_its_limit() -> None:
    running = 0
    most = 0
    lock = threading.Lock()
    release = threading.Event()

    def sitting(_answered: Callable[[], None]) -> None:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        release.wait(5)
        with lock:
            running -= 1

    desk = Desk(4, clock=lambda: 1.0)
    desk.completed([1.0] * 6, ok=False)
    assert desk.limit == 2
    # Each its own group, so none waits for another's first answer.
    futures = [future for _ in range(6) for future in desk.submit([sitting])]
    threading.Timer(0.3, release.set).start()
    for future in futures:
        future.result(5)
    desk.close()
    assert most == 2
