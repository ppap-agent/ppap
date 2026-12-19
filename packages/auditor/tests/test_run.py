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


def test_retry_keeps_failed_attempts_but_only_focus_can_use_the_current_sessions_reading(view: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "files").mkdir()
    Image.new("RGB", (100, 100), "white").save(tmp_path / "files/01.png")
    files = [{"name": "01.png", "path": "files/01.png"}]
    rule = {"id": "T:1", "rule_to_check": "有签章"}
    target = {"name": "01.png", "rules": {"rules": [rule]}}
    searched = [{"file": "01.png", "where": "page:1", "kind": "visual"}]
    point = {"need": "签章", "result": "unmet", "searched": searched, "fix": "补签"}
    verdict = {"clause": "T:1", "status": "NG", "reason": "缺签章", "single": "只要求有签章", "points": [point]}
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
            task.saw("01.png", kind="render", page=1, clip=None, path=str(work / "image.png"))
            view(work, phase)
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
    # The interrupted attempt delivered an image too. It cannot prove a
    # later judgment, but must not disappear from the count of actual reads.
    assert result["looks"] == 3 and result["refused"] == 2
    assert sum(step["requests"] for step in result["steps"]) == 5
    assert attempt() == result
    assert any(path.read_text() == "interrupt" for path in tmp_path.rglob("session.jsonl"))


@pytest.mark.parametrize("interrupted", ["audit", "challenge", "arbitrate", "before_challenge", "before_arbitrate", "HTTP 408", "HTTP 500", "kill_audit", "kill_challenge", "kill_arbitrate"])
def test_review_resume_preserves_completed_roles_and_continues_only_pending_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: str) -> None:
    from openpyxl import Workbook

    http_error = interrupted if interrupted.startswith("HTTP") else ""
    killed = interrupted.startswith("kill_")
    interrupted = interrupted.removeprefix("kill_")
    if http_error:
        interrupted = "audit"
    hold = tmp_path / "hold"
    tmp_path = tmp_path / "batch"
    book = Workbook()
    book.active.append([0])
    (tmp_path / "files").mkdir(parents=True)
    book.save(tmp_path / "files/01.xlsx")
    files = [{"name": "01.xlsx", "path": "files/01.xlsx"}]
    rule = {"id": "T:1", "rule_to_check": "每项须为正数"}
    target = {"name": "01.xlsx", "rules": {"rules": [rule]}}
    phases: list[str] = []
    waits: list[float] = []

    def sitting(_batch: Path, work: Path, phase: str, _prompt: str, **options: object) -> dict:
        phases.append(phase)
        task = Task(work)
        task.phase = phase
        task.answers_for = {phase}
        task.saw("01.xlsx", kind="cells", sheet="Sheet", area=[1, 1, 1, 1])
        task.add_scope({"file": "01.xlsx", "where": "Sheet!A1", "section": "记录", "checks": ["正数"], "objects": ["A1"], "rows": [["A1", ["unmet", "0"]]]})
        step = {"phase": phase, "requests": 1, "exit": 0, "timed_out": False}
        log = work / "logs" / f"{phase}.jsonl"
        if killed and interrupted not in phases[:-1]:
            log.parent.mkdir(exist_ok=True)
            log.write_text('{"type":"message_end","message":{"role":"assistant","usage":{"input":23}}}\n')
        if phase == interrupted or phase == "focus":
            attempt = phases.count(interrupted) + phases.count("focus")
            if attempt == 1:
                session = work / f"logs/session-{phase}"
                session.mkdir(parents=True)
                (session / "current.jsonl").write_text("active")
                if killed:
                    with log.open("a") as stream:
                        stream.write('{"type":"message_start","message":{"role":"assistant"}}\n{"type":"message_up')
                    raise KeyboardInterrupt
            else:
                assert options["carry_on"] and options["session"] == interrupted
            if http_error and attempt == 1:
                return {**step, "error": http_error}
            if not killed and not http_error and attempt <= 2:
                return {**step, "error": "Connection error"}
        point = {"need": "正数", "each": "正数", "result": "unmet", "fix": "核实记录", "evidence": [{"file": "01.xlsx", "where": "Sheet!A1", "quote": "0"}]}
        answer = {"clause": "T:1", "status": "NG", "reason": "零不是正数", "points": [point]}
        if phase == "challenge" and interrupted.endswith("arbitrate"):
            answer["change"] = "应先核实原始记录，再决定是否复测"
        assert task.record(answer) == [("T:1", [])]
        if (phase, interrupted) in (("audit", "before_challenge"), ("challenge", "before_arbitrate")):
            hold.touch()
        return step

    monkeypatch.setattr(run, "pi", sitting)
    monkeypatch.setattr(run.time, "sleep", waits.append)
    options = argparse.Namespace(seconds=0, no_focus=False, challenge=True)
    if killed:
        with pytest.raises(KeyboardInterrupt):
            run.audit_clause(tmp_path, 1, target, rule, files, "", options)
        assert not list(tmp_path.rglob("result.json"))
        finished = len(phases)
        if interrupted == "audit":
            session = next(tmp_path.rglob("current.jsonl"))
            missing = session.rename(session.with_suffix(".missing"))
            pending = run.audit_clause(tmp_path, 1, target, rule, files, "", options)
            assert pending["row"]["unaudited"] and pending["row"]["pending_review"] == "audit"
            assert len(phases) == finished
            missing.rename(session)
    else:
        first = run.audit_clause(tmp_path, 1, target, rule, files, "", options)
        assert first["row"]["unaudited"]
        if interrupted != "audit":
            assert first["row"]["pending_review"] == interrupted.removeprefix("before_") and first["row"]["first"]["status"] == "NG"
    if hold.exists():
        assert phases == (["audit"] if interrupted == "before_challenge" else ["audit", "challenge"])
        hold.unlink()
    result = run.audit_clause(tmp_path, 1, target, rule, files, "", options)
    if killed:
        assert phases[finished:] == (["focus", "challenge"] if interrupted == "audit" else [interrupted])
        assert sum(step.get("input_tokens", 0) for step in result["steps"]) == 23 * finished
        assert sum(step.get("unconfirmed_requests", 0) for step in result["steps"]) == 1
        assert not waits
    elif http_error:
        assert phases == ["audit", "focus", "challenge"] and not waits
    elif interrupted.startswith("before_"):
        assert phases == (["audit", "challenge"] if interrupted == "before_challenge" else ["audit", "challenge", "arbitrate"])
        assert not waits
    elif interrupted == "audit":
        assert phases == ["audit", "focus", "focus", "challenge"]
    else:
        assert phases == (["audit"] if interrupted == "challenge" else ["audit", "challenge"]) + [interrupted] * 3
    if not killed and not http_error and not interrupted.startswith("before_"):
        assert len(waits) == 1 and waits[0] > 0
    assert result["row"]["status"] == "NG" and not result["row"].get("unaudited")
    assert result["looks"] == len(result["steps"]) == len(phases)
    assert run.audit_clause(tmp_path, 1, target, rule, files, "", options) == result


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


@pytest.mark.parametrize("session", [False, True])
def test_resume_retries_a_reader_that_never_reached_the_original(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: bool) -> None:
    (tmp_path / "files").mkdir()
    files = [{"name": name, "path": f"files/{name}"} for name in ("01.png", "02.png")]
    for item in files:
        Image.new("RGB", (80, 80), "white").save(tmp_path / item["path"])
    (tmp_path / "batch.json").write_text(json.dumps({"files": files, "targets": []}))
    visited: list[str] = []
    prefetched: list[str] = []
    waits: list[float] = []
    prompts: list[str] = []

    def sitting(_batch: Path, work: Path, phase: str, _prompt: str, **kwargs: object) -> dict:
        visited.append(work.name)
        if work.name == "01":
            if session and not prompts:
                directory = work / "logs/session-read"
                directory.mkdir(parents=True)
                (directory / "read.jsonl").write_text("interrupted")
            if session and prompts:
                assert kwargs.get("carry_on") and _prompt != prompts[0]
            prompts.append(_prompt)
            if len(prompts) <= (2 if session else 1):
                return {"phase": phase, "tool_calls": 0, "exit": 0, "error": "Connection error" if session else "ECONNREFUSED", "input_tokens": 15}
        return {"phase": phase, "tool_calls": 1, "exit": 0, "input_tokens": 100}

    monkeypatch.setattr(run, "pi", sitting)
    monkeypatch.setattr(run.time, "sleep", waits.append)
    monkeypatch.setattr(run.Original, "warm", lambda source, vision: prefetched.append(source.path.name) or {"pictures": 1})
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
    assert visited.count("01") == (3 if session else 2) and visited.count("02") == 1
    assert len(waits) == (1 if session else 0)
    assert sorted(prefetched) == ["01.png", "02.png"] and resumed["prepare"]["pictures"] == 2
    assert (tmp_path / SNAPSHOT).exists()
    assert sum(step["input_tokens"] for step in resumed["other_steps"]) == (230 if session else 215)
    assert sum("error" in step for step in resumed["other_steps"]) == (2 if session else 1)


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


def test_batch_readers_share_one_warmup_group_and_layered_opening_triggers_selective_challenge(view: Callable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
                task.saw("01.png", kind="render", page=1, clip=None, dpi=200, path=str(work / "image.png"))
                view(work, phase)
                task.note("客户零件号", "表头写 P-100", {"file": "01.png", "where": "page:1", "quote": "P-100", "seen": True}, section="表头区")
                if on_answer:
                    on_answer()
            else:
                task.saw("02.png", kind="render", page=1, clip=None, dpi=200, path=str(work / "image.png"))
                view(work, phase)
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
            task.saw("01.png", kind="render", page=1, clip=None, dpi=200, path=str(work / "image.png"))
            view(work, phase)
            if clause == "C:1":
                # Visual quote says P-100, which will conflict with transcribe() returning P-999 below!
                task.record(
                    {
                        "clause": "C:1",
                        "status": "PASS",
                        "single": "核实表头的一个编号",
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
                        "single": "核实日期章",
                        "reason": "日期齐全",
                        "points": [{"need": "日期签章", "result": "met", "evidence": [{"file": "01.png", "where": "page:1", "quote": "红色受控章", "seen": True}]}],
                    }
                )
        elif phase == "challenge":
            challenged_clauses.append((clause, prompt))
            assert task.uphold(clause, "未检查") is not None
            task.saw("01.png", kind="render", page=1, clip=None, path=str(work / "image.png"))
            view(work, phase)
            assert task.uphold(clause, "已复看原图确认") is None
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
    rows = {row["clause"]: row for row in outcomes[0]["targets"][0]["rows"]}
    assert rows["C:1"]["challenged"] and rows["C:1"]["points"][0]["evidence"][0]["transcription_conflict"]
    assert any("page:1" in trigger and "P-100" in trigger and trigger in challenged_clauses[0][1] for trigger in rows["C:1"]["challenge_triggers"])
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


def test_shared_object_label_only_compares_the_same_requirement_across_clauses() -> None:
    label = [{"file": "01.xlsx", "where": "表!B2", "quote": "甲"}]
    counted = {"need": "数量足够", "result": "met", "evidence": label}
    out_of_range = {"need": "读数合格", "result": "unmet", "evidence": label}
    states = {
        "A:1": {"first": {"status": "NG", "points": [counted, out_of_range]}},
        "A:2": {"first": {"status": "PASS", "points": [counted]}},
    }
    assert not run._detect_target_risks([], states)
    states["A:3"] = {"first": {"status": "PASS", "points": [{**out_of_range, "result": "met"}]}}
    assert set(run._detect_target_risks([], states)) == {"A:1", "A:3"}


def test_selective_exclusions_trigger_review_of_the_same_check_across_sections() -> None:
    first = {"checks": ["选择", "签章"], "rows": [["甲", ["met", "是"], ["na", "不适用"]]]}
    second = {"checks": ["选择", "签章"], "rows": [["乙", ["na", "另有附件"], ["na", "不适用"]]]}
    same = {"status": "PASS", "scope": [first]}
    mixed = {"status": "PASS", "scope": [first, second]}
    risks = run._detect_target_risks([], {"A:1": {"first": same}, "A:2": {"first": mixed}})
    assert set(risks) == {"A:2"}
    assert "选择" in " ".join(risks["A:2"]) and "签章" not in " ".join(risks["A:2"])


def test_visual_conflict_after_forty_locations_and_missing_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    import fitz

    with fitz.open() as pdf:
        for i in range(42):
            pdf.new_page(width=40, height=40).insert_text((5, 20), "8")
        pdf.save(tmp_path / "01.pdf")
    (tmp_path / "files.json").write_text(json.dumps([{"name": "01.pdf", "path": "01.pdf"}]))

    requested = []

    def independent(path: Path) -> str:
        requested.append(path)
        if path.name.startswith("page-42-"):
            raise run.Unreadable("no reply")
        return "9" if path.name.startswith("page-41-") else "8"

    monkeypatch.setattr(run, "transcribe", independent)
    evidence = [{"file": "01.pdf", "where": f"page:{n}", "verified": "seen", "quote": "8"} for n in range(1, 43)]
    verdict = {"status": "PASS", "points": [{"evidence": evidence[n : n + 15]} for n in range(0, 42, 15)]}
    verdict["points"][-1]["evidence"].append({**evidence[40], "quote": "9"})
    with ThreadPoolExecutor(2) as vision:
        risks = run._confirm_seen(Task(tmp_path), verdict, vision)
    assert len(requested) == 42
    assert verdict["points"][-1]["evidence"][-1]["transcription_agrees"] is True
    assert len(risks) == 2 and "page:41" in risks[0] and "page:42" in risks[1]
    assert evidence[39]["transcription_agrees"] is True
    assert evidence[40]["transcription_conflict"] is True
    assert evidence[41]["transcription_agrees"] is None


def test_ocr_cannot_combine_nearby_values_or_attest_to_a_specific_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fitz

    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(tmp_path / "01.pdf")
    (tmp_path / "files.json").write_text(json.dumps([{"name": "01.pdf", "path": "01.pdf"}]))
    monkeypatch.setattr(run, "transcribe", lambda _: "1 5\n2 4")
    evidence = [{"file": "01.pdf", "where": "page:1", "verified": "seen", "quote": value} for value in ("5 2", "5 1", "5 5", "5")]
    run._confirm_seen(Task(tmp_path), {"points": [{"evidence": evidence}]})
    assert [item["transcription_agrees"] for item in evidence] == [False, False, False, None]


@pytest.mark.parametrize("resolution", ["unreadable", "confirmed", "conflict", "excluded"])
def test_visual_number_review_reads_the_original_before_comparing_values(tmp_path: Path, view: Callable, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], resolution: str) -> None:
    import fitz
    from auditor import originals, tools

    (tmp_path / "files").mkdir()
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(tmp_path / "files/01.pdf")
    transcript = tmp_path / "line.txt"
    transcript.write_text("913")
    monkeypatch.setattr(originals, "_cached", lambda *_: transcript)
    monkeypatch.setattr(run, "transcribe", lambda _: "913")
    monkeypatch.setattr(tools, "transcribe", lambda *_: pytest.fail("the independent reader requested a transcription"))
    files = [{"name": "01.pdf", "path": "files/01.pdf"}]
    rule = {"id": "T:1", "rule_to_check": "每行数量达到 1000 须有记录" if resolution == "excluded" else "每行数量应为正数"}
    target = {"name": "01.pdf", "rules": {"rules": [rule]}}
    phases = []

    def sitting(_batch: Path, work: Path, phase: str, prompt: str, **kwargs: object) -> dict:
        phases.append(phase)
        with monkeypatch.context() as env:
            env.setenv("AUDIT_WORK", str(work))
            env.setenv("AUDIT_PHASE", phase)
            env.setenv("AUDIT_REREAD", "1" if kwargs.get("reread") else "0")
            task = Task()
            if phase == "challenge":
                assert "913" not in prompt and "PASS" not in prompt and rule["rule_to_check"] in prompt
                assert not task.regions() and not task.scopes()
                assert task.uphold("T:1", "同意")
                capsys.readouterr()
                for command in [["page", "01.pdf", "1"], ["ocr", "01.pdf"], ["notes"], ["status"], ["scope", "--from", "first", "--json"]]:
                    tools.main(command)
                out = capsys.readouterr().out
                assert "913" not in out and "PASS" not in out
            else:
                assert task.original("01.pdf").transcription(1) == "913"
            if phase == "arbitrate":
                assert "甲" in prompt and "数量" in prompt
                capsys.readouterr()
                for source in ("first", "challenge"):
                    assert tools.main(["scope", "--from", source, "--json", "1"]) == 0
                    prior = json.loads(capsys.readouterr().out)
                    assert prior == task.recorded("audit" if source == "first" else source)["T:1"]["scope"]
                assert not task.scopes() and task.looked("01.pdf", "page:1", visual=True)

            def open_image(clip: str | None) -> None:
                task.saw("01.pdf", kind="render", page=1, clip=originals.parse_clip(clip), path=str(work / f"{clip}.png"))
                view(work, phase)

            open_image(None)
            open_image("A2:J4")
            place = {"file": "01.pdf", "where": "page:1"}
            name = "上方清单" if phase == "challenge" and resolution == "conflict" else "清单"
            span = "A2:J3" if phase == "challenge" and resolution == "unreadable" else "A2:J4"
            group = {**place, "clip": span, "section": name, "objects": ["甲"], "checks": ["数量"]}
            if phase != "arbitrate":
                task.add_scope({**place, "regions": {name: span}})
            point = {"need": rule["rule_to_check"], "each": "数量"}
            unknown = phase != "audit" and resolution == "unreadable"
            number = "993" if phase != "audit" and resolution in ("conflict", "excluded") else "913"
            if unknown:
                point.update(result="unknown", why="看不清", verify="复核原表数量格")
            elif resolution == "excluded":
                point.update(result="na", why="数量未达到阈值")
            else:
                point.update(result="met", evidence=[{**place, "seen": True, "quote": number, "clip": "A2:J4"}])
            row = {"clause": "T:1", "status": "UNABLE" if unknown else "NA" if resolution == "excluded" else "PASS", "reason": "核实数量", "points": [point]}
            if phase == "challenge":
                assert task.check({**row, "scope_from": "first"})[0] is None
            evidence = {**group, "rows": [["甲", [point["result"], "看不清" if unknown else number]]]}
            if phase == "arbitrate" and unknown:
                # The second reader stopped earlier than the first, under the same name.
                assert task.check({**row, "scope": [{**evidence, "clip": "A2:J3"}]})[0] is None
            task.add_scope(evidence)
            if phase == "arbitrate" and resolution in ("conflict", "excluded"):
                assert task.check(row)[0] is None
                open_image("A2:E4")
                open_image("F5:J7")
                assert task.check(row)[0] is None
                open_image("F2:J4")
            assert task.record(row) == [("T:1", [])]
        return {"phase": phase, "requests": 1, "timed_out": False}

    monkeypatch.setattr(run, "pi", sitting)
    options = argparse.Namespace(seconds=0, no_focus=False, challenge_mode="auto")
    row = run.audit_clause(tmp_path, 1, target, rule, files, "案卷中的数字 913", options)["row"]
    assert row["reread"] and row["status"] == {"unreadable": "UNABLE", "excluded": "NA"}.get(resolution, "PASS")
    assert phases == ["audit", "challenge"] + ([] if resolution == "confirmed" else ["arbitrate"])


@pytest.mark.parametrize("mode", ["alias_confirmed", "row_swap"])
def test_blind_reread_confirms_matching_numbers_under_alias_labels_and_catches_row_swap(tmp_path: Path, view: Callable, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    import fitz
    from auditor import originals

    (tmp_path / "files").mkdir()
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(tmp_path / "files/01.pdf")
    transcript = tmp_path / "line.txt"
    transcript.write_text("267-5# 1.44\n267-6# 1.98")
    monkeypatch.setattr(originals, "_cached", lambda *_: transcript)
    monkeypatch.setattr(run, "transcribe", lambda _: "267-5# 1.44\n267-6# 1.98")
    files = [{"name": "01.pdf", "path": "files/01.pdf"}]
    rule = {"id": "T:1", "rule_to_check": "每个特性能力值均须不小于 1.67"}
    target = {"name": "01.pdf", "rules": {"rules": [rule]}}
    phases: list[str] = []

    def sitting(_batch: Path, work: Path, phase: str, _prompt: str, **kwargs: object) -> dict:
        phases.append(phase)
        with monkeypatch.context() as env:
            env.setenv("AUDIT_WORK", str(work))
            env.setenv("AUDIT_PHASE", phase)
            env.setenv("AUDIT_REREAD", "1" if kwargs.get("reread") else "0")
            task = Task()

            def open_image(clip: str | None) -> None:
                task.saw("01.pdf", kind="render", page=1, clip=originals.parse_clip(clip), path=str(work / f"{phase}-{clip}.png"))
                view(work, phase)

            open_image(None)
            if phase == "audit":
                open_image("A1:J5")
                task.add_scope({"file": "01.pdf", "where": "page:1", "regions": {"能力报告及读数表": "A1:J5"}})
                task.add_scope(
                    {
                        "file": "01.pdf",
                        "where": "page:1",
                        "clip": "A1:J5",
                        "section": "能力报告及读数表",
                        "checks": ["Cpk达标"],
                        "objects": ["Drawing item:267-5# 报告", "Drawing item:267-6# 报告"],
                        "rows": [
                            ["Drawing item:267-5# 报告", ["unmet", "267-5#: 1.44"]],
                            ["Drawing item:267-6# 报告", ["met", "267-6#: 1.98"]],
                        ],
                    }
                )
                pt = {
                    "need": "能力值达标",
                    "each": "Cpk达标",
                    "result": "unmet",
                    "fix": "核实超限原因",
                    "evidence": [{"file": "01.pdf", "where": "page:1", "seen": True, "clip": "A1:J5", "quote": "1.44"}],
                }
            elif phase == "challenge":
                open_image("A1:J4")
                task.add_scope({"file": "01.pdf", "where": "page:1", "regions": {"能力报告": "A1:J4"}})
                rows = (
                    [["第1行 267-5#", ["unmet", "1.44"]], ["第2行 267-6#", ["met", "1.98"]]] if mode == "alias_confirmed" else [["第1行 267-5#", ["met", "1.98"]], ["第2行 267-6#", ["unmet", "1.44"]]]
                )
                task.add_scope({"file": "01.pdf", "where": "page:1", "clip": "A1:J4", "section": "能力报告", "checks": ["Cpk"], "objects": ["第1行 267-5#", "第2行 267-6#"], "rows": rows})
                pt = {
                    "need": "能力值不低于1.67",
                    "each": "Cpk",
                    "result": "unmet",
                    "fix": "核实并提升过程能力",
                    "evidence": [{"file": "01.pdf", "where": "page:1", "seen": True, "clip": "A1:J4", "quote": "1.44"}],
                }
            else:
                open_image("A1:J5")
                task.add_scope(
                    {
                        "file": "01.pdf",
                        "where": "page:1",
                        "clip": "A1:J5",
                        "section": "能力报告及读数表",
                        "checks": ["Cpk"],
                        "objects": ["第1行 267-5#", "第2行 267-6#"],
                        "rows": [["第1行 267-5#", ["unmet", "1.44"]], ["第2行 267-6#", ["met", "1.98"]]],
                    }
                )
                pt = {
                    "need": "能力值达标",
                    "each": "Cpk",
                    "result": "unmet",
                    "fix": "核实超限原因",
                    "evidence": [{"file": "01.pdf", "where": "page:1", "seen": True, "clip": "A1:J5", "quote": "1.44"}],
                }
                verdict_obj = {"clause": "T:1", "status": "NG", "reason": "267-5# 低于 1.67", "points": [pt]}
                # Row-swapped visual disagreement must still require sub-crop magnification covering the region.
                assert task.check(verdict_obj)[0] is None
                open_image("A1:E5")
                open_image("F1:J5")
            assert task.record({"clause": "T:1", "status": "NG", "reason": "267-5# 低于 1.67", "points": [pt]}) == [("T:1", [])]
        return {"phase": phase, "requests": 1, "timed_out": False}

    monkeypatch.setattr(run, "pi", sitting)
    options = argparse.Namespace(seconds=0, no_focus=False, challenge_mode="auto")
    row = run.audit_clause(tmp_path, 1, target, rule, files, "", options)["row"]
    assert row["reread"] and row["status"] == "NG" and not row.get("unaudited")
    assert phases == (["audit", "challenge"] if mode == "alias_confirmed" else ["audit", "challenge", "arbitrate"])


def test_follow_up_keeps_earlier_images_and_counts_each_turn_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import fitz

    with fitz.open() as pdf:
        pdf.new_page()
        pdf.new_page()
        pdf.save(tmp_path / "01.pdf")
    (tmp_path / "files.json").write_text(json.dumps([{"name": "01.pdf", "path": "01.pdf"}]))
    stub = tmp_path / "pi"
    stub.write_text("""#!/bin/sh
printf '%s\\n' "$RECEIPTS"
printf '%s\\n' '{"phase":"focus","seconds":1}' >>.audit/looks.jsonl
""")
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    task = Task(tmp_path)
    task.phase = "focus"
    task.answers_for = {"focus"}
    options = argparse.Namespace(instructions=tmp_path / "prompt", model="test", thinking="high", pi_home=str(tmp_path))
    for page in (1, 2):
        path = str(tmp_path / f"{page}.png")
        task.saw("01.pdf", kind="render", page=page, clip=None, path=path)
        tool = {"toolCallId": str(page), "toolName": "read"}
        outage = {"type": "message_end", "message": {"role": "assistant", "errorMessage": "no response"}}
        receipts = [
            {**tool, "type": "tool_execution_start", "args": {"path": path}},
            {**tool, "type": "tool_execution_end", "result": {"content": [{"type": "image"}]}},
            {"type": "message_end", "message": {"role": "assistant", "usage": {"output": page}}},
        ]
        receipts.insert(0 if page == 1 else len(receipts), outage)
        receipts.append({"type": "compaction_end", "result": {"usage": {"input": 153662, "output": 3008}}})
        monkeypatch.setenv("RECEIPTS", "\n".join(map(json.dumps, receipts)))
        cost = run.pi(tmp_path, tmp_path, "focus", "查阅下一页", options=options, seconds=0, carry_on=True)
        assert (cost["requests"], cost["input_tokens"], cost["output_tokens"], cost["looks"]) == (3, 153662, 3008 + page, 1)
        if page == 1:
            assert cost["recovered_error"] == "no response" and "error" not in cost
        else:
            assert cost["error"] == "no response"
    assert task.looked("01.pdf", "page:1-2", visual=True) is None


@pytest.mark.parametrize("progress", ["finish", "new_page", "new_table", "draft_only", "resolved", "interrupted", "reworded", "exit", "timed"])
def test_unvisited_pages_require_follow_up_even_after_a_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, view: Callable, progress: str) -> None:
    import fitz

    (tmp_path / "files").mkdir()
    with fitz.open() as pdf:
        pdf.new_page().insert_text((24, 36), "17 33")
        pdf.new_page().insert_text((24, 36), "Index")
        pdf.new_page()
        pdf.save(tmp_path / "files/01.pdf")
    files = [{"name": "01.pdf", "path": "files/01.pdf"}]
    rule = {"id": "T:1", "rule_to_check": "各记录须大于二十"}
    target = {"name": "01.pdf", "rules": {"rules": [rule]}}
    phases = []

    def sitting(_batch: Path, work: Path, phase: str, _prompt: str, *, answers_for: tuple[str, ...], **kwargs: object) -> dict:
        task = Task(work)
        task.phase = phase
        task.answers_for = set(answers_for)
        phases.append(phase)

        def image(page: int, clip: list[float] | None = None) -> None:
            path = str(work / f"{page}-{bool(clip)}.png")
            task.saw("01.pdf", kind="render", page=page, clip=clip, path=path)
            view(work, phase)

        row = {
            "clause": "T:1",
            "status": "NG",
            "reason": "17 未超过二十",
            "points": [
                {"need": "记录大于二十", "each": "记录", "result": "unmet", "fix": "复核读数", "evidence": [{"file": "01.pdf", "where": "page:1", "quote": "17"}]},
                {"need": "末页", "result": "unknown", "why": "记录未核实", "verify": "核实末页"},
            ],
        }
        block = {"file": "01.pdf", "where": "page:1", "section": "记录", "checks": ["记录"], "objects": ["甲", "乙"], "rows": [["甲", ["unmet", "17"]], ["乙", ["unknown", "待检查"]]]}
        if phase == "audit":
            session = work / "logs/session-audit"
            session.mkdir(parents=True)
            (session / "one.jsonl").write_text("active")
            image(1)
            image(2)
            task.add_scope(block)
            row["remaining"] = "末两页未完成"
            if progress != "draft_only":
                assert task.record(row) == [("T:1", [])]
        elif len(phases) == 2 and progress != "finish":
            if progress == "interrupted":
                return {"phase": phase, "error": "Connection error", "exit": 0}
            if progress == "new_table":
                task.add_scope({"file": "01.pdf", "where": "page:1", "regions": {"附表": "B2"}})
                image(1, [0.1, 0.1, 0.2, 0.2])
                task.add_scope({"file": "01.pdf", "where": "page:1", "section": "附表", "clip": "B2", "checks": ["记录"], "objects": ["丙"], "rows": [["丙", ["met", "33"]]]})
            elif progress in ("reworded", "resolved"):
                updated = ["met", "33"] if progress == "resolved" else ["unknown", "仍待复查"]
                task.add_scope({**block, "rows": [["甲", ["unmet", "17"]], ["乙", updated]]})
            else:
                task.add_scope({"file": "01.pdf", "where": "page:2", "section": "目录", "empty": "目录无正文"})
            # An agent can exit after recording a table without submitting a fresh verdict.
            return {"phase": phase, "exit": 1 if progress == "exit" else 0, "timed_out": False}
        else:
            image(3)
            task.add_scope({"file": "01.pdf", "where": "page:3", "regions": {"扫描区": "A1"}})
            image(3, [0.0, 0.0, 0.1, 0.1])
            task.add_scope(
                [
                    {"file": "01.pdf", "where": "page:2", "section": "目录", "empty": "目录无正文"},
                    {"file": "01.pdf", "where": "page:3", "section": "扫描区", "clip": "A1", "unreadable": "裁片只余墨迹，无法识别记录"},
                ]
            )
            assert task.record(row) == [("T:1", [])]
        return {"phase": phase, "timed_out": False}

    monkeypatch.setattr(run, "pi", sitting)
    waits: list[float] = []
    monkeypatch.setattr(run.time, "sleep", waits.append)
    options = argparse.Namespace(seconds=60 if progress == "timed" else 0, no_focus=False, challenge=False)
    row = run.audit_clause(tmp_path, 1, target, rule, files, "", options)["row"]
    continued = progress in ("new_page", "new_table", "draft_only", "resolved", "interrupted")
    assert len(waits) == int(progress == "interrupted")
    assert phases == ["audit", "focus"] + (["focus"] if continued else [])
    assert row["status"] == "NG" and row["points"][0]["evidence"][0]["quote"] == "17"
    if continued or progress == "finish":
        assert not row.get("unaudited") and row["scope"][-1]["unreadable"]
    else:
        assert row["unaudited"] and row["pending_review"] == "scope"
        assert row["unseen_pages"] == [3] and row["unassessed_pages"] == [2]


@pytest.mark.parametrize("change", ["checked", "renamed", "other_field", "other_object", "other_crop", "outside"])
def test_partial_image_advances_only_existing_unfinished_checks(tmp_path: Path, view: Callable, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    import fitz
    from auditor.originals import Unreadable, parse_clip

    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(tmp_path / "01.pdf")
    (tmp_path / "files.json").write_text(json.dumps([{"name": "01.pdf", "path": "01.pdf"}]))
    (tmp_path / "clauses.json").write_text(json.dumps({"file": "01.pdf"}))
    (tmp_path / "clause.txt").write_text("T:1")
    session = tmp_path / "logs/session-audit"
    session.mkdir(parents=True)
    (session / "one.jsonl").write_text("active")
    task = Task(tmp_path)
    source = {"file": "01.pdf", "where": "page:1"}
    clip = "A8:J9" if change == "outside" else "A2:J4"
    area = {**source, "section": "清单", "clip": clip, "checks": ["数量"], "objects": ["甲"], "rows": [["甲", ["pending", "待查"]]]}
    for location in (None, clip, "A2:J3"):
        task.saw("01.pdf", kind="render", page=1, clip=parse_clip(location), path=str(tmp_path / f"{location}.png"))
        if location == clip:
            with pytest.raises(Unreadable):
                task.add_scope(area)
        view(tmp_path)
    task.add_scope([{**source, "regions": {"清单": "A2:J6"}}, area])
    steps = []

    def sitting(*args: object, **kwargs: object) -> dict:
        item = "乙" if change == "other_object" else "甲"
        row = {**area, "objects": [item], "rows": [[item, ["met", "原值二" if steps else "2"]]]}
        if change == "renamed":
            task.add_scope({**source, "regions": {"另名": clip}})
            row["section"] = "另名"
        if change == "other_field":
            row["checks"] = ["重量"]
        if change == "other_crop":
            row["clip"] = "A2:J3"
        task.add_scope(row)
        return {"phase": "focus"}

    monkeypatch.setattr(run, "pi", sitting)
    options = argparse.Namespace(seconds=0, no_focus=False)
    run._continue_scope(tmp_path, tmp_path, "T:1", "audit", steps, options, None)
    assert len(steps) == (2 if change == "checked" else 1)
    assert task.region_gaps(task.scopes(), task.regions())


def test_further_checks_in_an_already_read_table_can_finish_after_inventory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openpyxl import Workbook

    book = Workbook()
    cells = ["A1", "A2", "A3"]
    for cell in cells:
        book.active[cell] = 4
    (tmp_path / "files").mkdir()
    book.save(tmp_path / "files/01.xlsx")
    files = [{"name": "01.xlsx", "path": "files/01.xlsx"}]
    rule = {"id": "T:1", "rule_to_check": "逐项核实数量为正且不超过 5。"}
    target = {"name": "01.xlsx", "rules": {"rules": [rule]}}
    done = 0

    def sitting(_batch: Path, work: Path, phase: str, prompt: str, *, answers_for: tuple[str, ...], **kwargs: object) -> dict:
        nonlocal done
        task = Task(work)
        task.phase, task.answers_for = phase, set(answers_for)
        if phase == "audit":
            session = work / "logs/session-audit"
            session.mkdir(parents=True)
            (session / "one.jsonl").write_text("active")
            task.saw("01.xlsx", kind="cells", sheet="Sheet", area=[1, 1, len(cells), 1])
        else:
            done += 1
        rows = [[c, ["met", "4"], ["met", "4"] if i < done else ["pending", "待核上限"]] for i, c in enumerate(cells)]
        task.add_scope({"file": "01.xlsx", "where": "Sheet!A1:A3", "section": "数量", "objects": cells, "checks": ["正数", "上限"], "rows": rows})
        point = {"need": "正数", "each": "正数", "result": "met", "evidence": [{"file": "01.xlsx", "where": "Sheet!A1", "quote": "4"}]}
        pending = {"result": "unknown", "why": "尚未查完", "verify": "逐项核实"}
        complete = done == len(cells)
        limit = {**(point if complete else pending), "need": "不超过 5", "each": "上限"}
        verdict = {"clause": "T:1", "status": "PASS" if complete else "UNABLE", "reason": "核实各项", "points": [point, limit]}
        assert task.record({**verdict, "remaining": "" if complete else "尚需比较数量和上限"}) == [("T:1", [])]
        return {"phase": phase, "timed_out": False}

    monkeypatch.setattr(run, "pi", sitting)
    options = argparse.Namespace(seconds=0, no_focus=False, challenge=False)
    result = run.audit_clause(tmp_path, 1, target, rule, files, "", options)["row"]
    assert result["status"] == "PASS" and done == len(cells) and not result.get("unaudited")


@pytest.mark.parametrize(
    "change", ["add", "withdraw", "row_only", "wording", "action", "interrupted", "unreviewed", "continued", "partial", "targeted", "pause_audit", "pause_challenge", "drop_challenge", "stalled"]
)
def test_challenge_arbitrates_material_changes_even_for_same_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from openpyxl import Workbook

    hold = tmp_path / "hold"
    tmp_path = tmp_path / "batch"
    tmp_path.mkdir()
    (tmp_path / "files").mkdir()
    book = Workbook()
    book.active.append([-1, -2])
    book.save(tmp_path / "files/01.xlsx")
    files = [{"name": "01.xlsx", "path": "files/01.xlsx", "role": "secret"}]
    rule = {"id": "T:1", "rule_to_check": "各值须为正。", "reference": "secret"}
    target = {"name": "01.xlsx", "rules": {"rules": [rule]}}
    phases = []

    def sitting(_batch: Path, work: Path, phase: str, prompt: str, **kwargs: object) -> dict:
        assert all("secret" not in text for text in [prompt, (work / "files.json").read_text(), (work / "clauses.json").read_text()])
        phases.append(phase)
        task = Task(work)
        task.phase = phase
        task.answers_for = {phase}
        if (phase == "arbitrate" and change == "interrupted") or (phase == "challenge" and change == "unreviewed"):
            return {"phase": phase, "timed_out": True}
        targeted = change == "targeted" and phase == "challenge"
        task.saw("01.xlsx", kind="cells", sheet="Sheet", area=[1, 1, 1, 1 if targeted else 2])
        points = [{"need": "逐项检查", "result": "unmet", "fix": "核实原件", "evidence": [{"file": "01.xlsx", "where": "Sheet!A1", "quote": "-1"}]}]
        if (change == "withdraw" and phase == "audit") or (phase != "audit" and change in ("add", "interrupted")):
            points.append({"need": "第二项", "result": "unmet", "fix": "核实第二项", "evidence": [{"file": "01.xlsx", "where": "Sheet!B1", "quote": "-2"}]})
        note = {}
        if phase == "challenge":
            points[0]["need"] = "核对对应项"
            points[0]["fix"] = "请核实原始记录"
            if change == "action":
                points[0]["fix"] = "复测并更正记录"
                note["change"] = "依据复测要求更正整改动作"
        points[0]["each"] = "正数"
        second_unmet = len(points) > 1 or (change in ("row_only", "continued", "partial") and phase != "audit")
        row = {
            "file": "01.xlsx",
            "where": "Sheet!A1:B1",
            "section": "正文",
            "checks": ["正数"],
            "objects": ["A1", "B1"],
            "rows": [["A1", ["unmet", "-1"]], ["B1", ["unmet", "-2"] if second_unmet else ["na", "初读视为表外批次编号"]]],
        }
        stopped = change in ("pause_" + phase, "drop_" + phase)
        if (change in ("continued", "partial", "stalled") and phase != "audit") or stopped:
            if phases.count(phase) == 1:
                session = work / f"logs/session-{phase}"
                session.mkdir(parents=True)
                (session / "one.jsonl").write_text("active")
            else:
                assert kwargs["carry_on"] and kwargs["session"] == phase and kwargs["answers_for"] == (phase,)
            if phases.count(phase) == 1 or (change == "partial" and phase == "arbitrate") or change == "stalled":
                row["rows"][1][1] = ["unknown", "尚未检查"]
                points.append({"need": "第二项", "result": "unknown", "why": "未查", "verify": "核实第二项"})
                note["remaining"] = "还需查第二项"
        scope = {"scope_from": "first"} if targeted else {"scope": [row]}
        stored = task.record({"clause": "T:1", "status": "NG", "reason": "不符合" + phase, "points": points, **scope, **note})
        assert stored == [("T:1", [])]
        if stopped and phases.count(phase) == 1:
            if change == "drop_challenge":
                return {"phase": phase, "exit": 1, "timed_out": False}
            hold.touch()
        if phase == "focus":
            assert kwargs["carry_on"] and kwargs["session"] == "audit"
        return {"phase": phase, "timed_out": False}

    monkeypatch.setattr(run, "pi", sitting)
    options = argparse.Namespace(seconds=0, no_focus=False, challenge=True)
    row = run.audit_clause(tmp_path, 1, target, rule, files, "", options)["row"]
    if change == "stalled":
        assert row["unaudited"] and row["pending_review"] == "challenge"
        assert phases == ["audit", "challenge", "challenge"] and not row.get("disputed")
    elif change.startswith(("pause_", "drop_")):
        pending = change.split("_")[1]
        assert row["unaudited"] and row["pending_review"] == pending
        assert phases == (["audit"] if pending == "audit" else ["audit", "challenge"])
        hold.unlink(missing_ok=True)
        row = run.audit_clause(tmp_path, 1, target, rule, files, "", options)["row"]
        assert phases == (["audit", "focus", "challenge"] if pending == "audit" else ["audit", "challenge", "challenge"])
        assert row["status"] == "NG" and not row.get("unaudited")
    elif change in ("unreviewed", "interrupted"):
        assert row["unaudited"] and row["pending_review"] == phases[-1] and row["first"]["status"] == "NG"
        assert not row["points"]
    elif change == "targeted":
        assert phases == ["audit", "challenge"] and row["settled_by"] == "audit" and not row.get("upheld")
        assert row["unreviewed_scope"] == {"challenge": [{"file": "01.xlsx", "where": "Sheet!A1:B1", "section": "正文"}]}
        assert len(row["scope"][0]["rows"]) == 2 and not row.get("unaudited")
    elif change == "wording":
        assert phases == ["audit", "challenge"] and row["settled_by"] == "audit"
    elif change in ("continued", "partial"):
        assert phases == ["audit", "challenge", "challenge", "arbitrate", "arbitrate"]
        assert row["settled_by"] == "arbitrate"
        if change == "partial":
            assert row["unaudited"] and row["pending_review"] == "scope"
            assert row["first"]["scope"][0]["rows"][1][1][0] == "na"
            assert row["scope"][0]["rows"][1][1][0] == "unknown"
        else:
            assert not row.get("unaudited") and row["scope"][0]["rows"][1][1][0] == "unmet"
    else:
        assert phases == ["audit", "challenge", "arbitrate"] and row["settled_by"] == "arbitrate"
        assert len(row["points"]) == (2 if change == "add" else 1)
