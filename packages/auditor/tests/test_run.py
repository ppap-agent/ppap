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


def test_batch_readers_share_one_warmup_group_and_layered_opening_triggers_selective_challenge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "files").mkdir()
    files = [{"name": "01.png", "path": "files/01.png"}, {"name": "02.png", "path": "files/02.png"}]
    for item in files:
        Image.new("RGB", (80, 80), "white").save(tmp_path / item["path"])
    rules = [
        {"id": "C:1", "rule_to_check": "核对客户零件号一致性"},
        {"id": "C:2", "rule_to_check": "核对日期"},
    ]
    (tmp_path / "batch.json").write_text(json.dumps({"files": files, "targets": [{"name": "01.png", "rules": {"rules": rules}}]}), encoding="utf-8")

    read_order: list[str] = []
    first_reader_gate = threading.Event()
    challenged_clauses: list[tuple[str, str]] = []
    prompts_seen: dict[str, str] = {}

    def sitting(_batch: Path, work: Path, phase: str, prompt: str, *, answers_for: tuple[str, ...] = (), on_answer: Callable[[], None] | None = None, **kwargs: object) -> dict:
        task = Task(work)
        task.dossier = _batch / "dossier.jsonl"
        task.snapshot = _batch / SNAPSHOT if (_batch / SNAPSHOT).is_file() else task.dossier
        task.phase = phase
        task.answers_for = set(answers_for or (phase,))
        if phase == "read":
            read_order.append(f"start:{work.name}")
            if work.name == "01":
                assert first_reader_gate.wait(2)
                task.saw("01.png", kind="render", page=1, clip=None, dpi=200)
                task.note("客户零件号", "表头写 P-100", {"file": "01.png", "where": "page:1", "quote": "P-100", "seen": True}, section="表头区")
                if on_answer:
                    on_answer()
            else:
                task.saw("02.png", kind="render", page=1, clip=None, dpi=200)
                task.note("文件标题", "过程流程图", {"file": "02.png", "where": "page:1", "quote": "过程流程图", "seen": True}, section="表头区")
                for idx in range(8):
                    task.note(f"工序细目{idx}", f"OP{idx}0", {"file": "02.png", "where": "page:1", "quote": f"OP{idx}0", "seen": True}, section="表体明细")
                if on_answer:
                    on_answer()
            return {"phase": phase, "tool_calls": 1, "requests": 1, "exit": 0, "timed_out": False, "input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}

        clause = task.clauses[0]
        if phase == "audit":
            prompts_seen[clause] = prompt
            if on_answer:
                on_answer()
            task.saw("01.png", kind="render", page=1, clip=None, dpi=200)
            if clause == "C:1":
                # Visual quote says P-100, which will conflict with transcribe() returning P-999 below!
                task.record(
                    {
                        "clause": "C:1",
                        "status": "PASS",
                        "reason": "一致",
                        "premises": [{"topic": "客户零件号", "value": "P-100"}],
                        "points": [{"need": "零件号", "result": "met", "evidence": [{"file": "01.png", "where": "page:1", "quote": "零件号P-100", "seen": True}]}],
                    }
                )
            else:
                # C:2 has no visual text conflict (pure graphic stamp) and no conflicting premise on C:2 itself?
                # Give C:2 a clean graphic quote so only C:1 triggers challenge!
                task.record(
                    {
                        "clause": "C:2",
                        "status": "PASS",
                        "reason": "日期齐全",
                        "points": [{"need": "日期签章", "result": "met", "evidence": [{"file": "01.png", "where": "page:1", "quote": "红色受控章", "seen": True}]}],
                    }
                )
        elif phase == "challenge":
            challenged_clauses.append((clause, prompt))
            task.uphold(clause, "已复看原图确认")
        return {"phase": phase, "tool_calls": 1, "requests": 1, "exit": 0, "timed_out": False, "input_tokens": 20, "cached_input_tokens": 15, "output_tokens": 5}

    monkeypatch.setattr(run, "pi", sitting)
    # Vision secondary transcription reads "受控 零件号P-999": agrees with "红色受控章" (contains "受控"), conflicts with "零件号P-100"!
    monkeypatch.setattr(run, "transcribe", lambda _path, *_a, **_kw: "受控 零件号P-999")

    options = argparse.Namespace(no_read=False, no_focus=True, no_transcribe=True, read_seconds=0, seconds=0, model="model", thinking="high", concurrency=4, challenge=False, challenge_mode="auto")
    # Release reader 01 shortly after batch starts; reader 02 must not have started before reader 01 warmed the group.
    threading.Timer(0.15, first_reader_gate.set).start()
    outcomes = run.audit_batches([tmp_path], options)
    # Temporary standing instructions file was cleaned up by audit_batches.
    assert not Path(options.instructions).exists()
    assert read_order == ["start:01", "start:02"]
    # Layered opening kept full 01.png notes, compressed 02.png's 8 detail notes behind `look notes 02.png`, and stayed identical across C:1 and C:2!
    opening_c1 = prompts_seen["C:1"].split("现在审核这份文件")[0]
    opening_c2 = prompts_seen["C:2"].split("现在审核这份文件")[0]
    assert opening_c1 == opening_c2
    assert "表头写 P-100" in opening_c1 and "另有 8 条细目" in opening_c1 and "OP70" not in opening_c1
    # Only C:1 triggered selective challenge (due to visual transcription conflict), while C:2 skipped challenge.
    assert [cid for cid, _ in challenged_clauses] == ["C:1"]
    assert "<触发质证的风险信号>" in challenged_clauses[0][1] and "独立视觉转写不一致" in challenged_clauses[0][1]
    rows = {row["clause"]: row for row in outcomes[0]["targets"][0]["rows"]}
    assert rows["C:1"]["challenged"] is True and "challenge_triggers" in rows["C:1"]
    assert "challenged" not in rows["C:2"]


def test_sibling_premise_contradiction_triggers_auto_challenge_on_both_clauses() -> None:
    notes = [{"file": "01.xlsx", "where": "A!B2", "topic": "客户零件号", "fact": "P-1", "quote": "P-1"}]
    states = {
        "A:1": {"first": {"status": "PASS", "premises": [{"topic": "适用阶段", "value": "量产"}], "points": []}, "visual_conflicts": []},
        "A:2": {"first": {"status": "NA", "premises": [{"topic": "适用阶段", "value": "试生产"}], "points": []}, "visual_conflicts": []},
        "A:3": {"first": {"status": "PASS", "points": []}, "visual_conflicts": []},
    }
    risks = run._detect_target_risks(notes, states)
    assert set(risks) == {"A:1", "A:2"}
    assert all("适用阶段" in " ".join(items) for items in risks.values())
