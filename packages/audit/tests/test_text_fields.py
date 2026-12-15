"""Model observations are scoped to a single full cell, including the last batch."""

import json
from types import SimpleNamespace

import documents.ai as ai
import pytest
from audit.checker_lib.uaes.msa import read_statements
from audit.checker_lib.uaes.score_descriptions import DETECT, EFFECT, PREVENT, _read_descriptions
from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
from audit.engine.runtime import bind_runtime


def _studies(texts):
    return read_statements(("conclusion", text) for text in texts)


@pytest.mark.parametrize("role,number", [("conclusion", 25), (EFFECT, 33)])
def test_each_independent_text_is_read_even_past_the_first_batch(monkeypatch, role, number):
    texts = [f"第{i}项的原文" for i in range(number)]
    sent = []

    def respond(task, *, prompt, **kwargs):
        fields = json.loads(prompt)
        sent.extend(fields.values())
        return SimpleNamespace(output={k: {"state": "accept" if role == "conclusion" else "other"} for k in fields})

    monkeypatch.setattr(ai, "run_json", respond)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        if role == EFFECT:
            result = dict.fromkeys((role, text) for text in texts)
            _read_descriptions(result)
        else:
            result = _studies(texts)
    assert sent == texts
    assert len(result) == number and all(result.values())


@pytest.mark.parametrize("bad", ["omitted", "wrong_role", "partial", "conclusion", "unknown"])
def test_only_the_state_of_the_requested_role_can_be_supplied(monkeypatch, bad):
    def respond(task, *, prompt, **kwargs):
        ((key, source),) = json.loads(prompt).items()
        cell = {"state": "safety"}
        if bad == "partial":
            cell["quote"] = source[2:]
        elif bad == "conclusion":
            cell["verdict"] = "PASS"
        elif bad == "wrong_role":
            cell["state"] = "physical"
        elif bad == "unknown":
            cell["state"] = "unknown"
        return SimpleNamespace(output={} if bad == "omitted" else {key: cell})

    monkeypatch.setattr(ai, "run_json", respond)
    texts = {(EFFECT, "并非安全风险"): None}
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        _read_descriptions(texts)
    assert list(texts.values()) == [None]


@pytest.mark.parametrize(
    ("role", "state", "insufficient", "supported"),
    [
        (PREVENT, "instruction_only", "操作员经培训上岗", "Operators follow WI for assembly"),
        (PREVENT, "instruction_only", "作业指导书及员工培训", "按作业指导书装配"),
        (PREVENT, "instruction_only", "不依靠作业指导书，装有物理防错", "人员依照操作指导书执行"),
        (EFFECT, "safety", "并非安全风险", "存在安全风险"),
        (PREVENT, "physical", "作业员自行检查", "机械防错"),
        (PREVENT, "auto_lock", "自动报警", "全自动锁死"),
        (EFFECT, "minor_only", "外观不良导致客户拒收", "仅轻微外观划痕"),
        (DETECT, "manual_spot", "人工目视全检", "操作员每班抽样检查"),
        (DETECT, "manual_spot", "已取消人工抽检，现为自动全检", "抽样后人工复核"),
        (DETECT, "automatic_poka", "作业员检查", "自动防错"),
        (DETECT, "absent", "见附件", "没有探测措施"),
        (DETECT, "absent", "无接触式传感器，自动检测", "未设探测控制"),
        (PREVENT, "absent", "没有探测措施", "没有预防措施"),
    ],
)
def test_scoring_requires_all_qualifiers_of_a_control_or_effect(monkeypatch, role, state, insufficient, supported):
    def respond(task, *, prompt, **kwargs):
        return SimpleNamespace(output={key: {"state": state} for key in json.loads(prompt)})

    monkeypatch.setattr(ai, "run_json", respond)
    fields = {(role, insufficient): None, (role, supported): None}
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        _read_descriptions(fields)
    assert fields == {(role, insufficient): None, (role, supported): state}


def test_missing_or_wrong_role_does_not_discard_an_independent_reading(monkeypatch):
    def respond(task, *, prompt, **kwargs):
        first, second, _ = json.loads(prompt)
        return SimpleNamespace(output={first: {"state": "present"}, second: {"state": "present"}})

    monkeypatch.setattr(ai, "run_json", respond)
    present, method, missing = (DETECT, "自动和人工复核"), (DETECT, "操作员抽检"), (EFFECT, "后果未说明")
    readings = dict.fromkeys((present, method, missing))
    run = ClauseExecution("PFMEA:2", None)
    token = active_clause.set(run)
    try:
        with bind_runtime(SimpleNamespace(allow_model_tools=True)):
            _read_descriptions(readings, {present})
        assert readings == {present: "present", method: None, missing: None}
        (receipt,) = run.text_readings
        assert [x["state"] for x in receipt.facts.values()] == ["present", "unknown", "unknown"]
        active_clause.set(ClauseExecution("PFMEA:2", None, supplied=FrozenObservations((receipt,), ())))
        verified = dict.fromkeys(readings)
        _read_descriptions(verified, {present})
        assert verified == readings
    finally:
        active_clause.reset(token)


def test_independent_observations_are_bound_to_the_full_originals_in_reading_order(monkeypatch):
    def respond(task, *, prompt, **kwargs):
        return SimpleNamespace(output={key: {"state": "accept"} for key in json.loads(prompt)})

    monkeypatch.setattr(ai, "run_json", respond)
    texts = [f"第{i}项 客户条件及结论" for i in range(40)]
    initial = ClauseExecution("MSA:2", None)
    token = active_clause.set(initial)
    try:
        with bind_runtime(SimpleNamespace(allow_model_tools=True)):
            observed = _studies(texts)
        assert len(observed) == len(texts)
        assert [source for event in initial.text_readings for source in event.spans.values()] == texts
        receipts = FrozenObservations(tuple(initial.text_readings), ())
        active_clause.set(ClauseExecution("MSA:2", None, supplied=receipts))
        assert _studies(texts) == observed
        active_clause.set(ClauseExecution("MSA:2", None, supplied=receipts))
        assert ("conclusion", "有条件") not in _studies(["有条件", *texts[1:]])
    finally:
        active_clause.reset(token)


def test_an_oversized_cell_does_not_hide_the_next_field(monkeypatch):
    def respond(task, *, prompt, **kwargs):
        assert len(prompt) <= 6000
        return SimpleNamespace(output={key: {"state": "accept"} for key in json.loads(prompt)})

    monkeypatch.setattr(ai, "run_json", respond)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        assert _studies(["长" * 6001, "已审核通过"]) == {("conclusion", "已审核通过"): "accept"}


def test_whitespace_equivalent_cells_deduplicate_and_partial_batch_timeout_isolates_unknowns(monkeypatch):
    from audit.engine.rule_engine import Decision, ReadAbort

    calls = []

    def respond(task, *, prompt, **kwargs):
        fields = json.loads(prompt)
        calls.append(fields)
        if any("第18项" in v for v in fields.values()):
            raise ai.AIError("timeout", "timed out")
        return SimpleNamespace(output={k: {"state": "accept"} for k in fields})

    monkeypatch.setattr(ai, "run_json", respond)
    # 2 whitespace variants of item 0 + 34 other distinct items -> 35 unique items across 3 batches of <=16; batch 2 times out!
    raw_texts = ["客户有条件\n已批准通过", "客户有条件  已批准通过", *[f"第{i}项 研究结论" for i in range(1, 35)]]
    initial = ClauseExecution("MSA:2", None)
    token = active_clause.set(initial)
    try:
        with bind_runtime(SimpleNamespace(allow_model_tools=True)):
            observed = _studies(raw_texts)
        # Whitespace variants sent only once, both mapped in result.
        sent_values = [v for batch in calls for v in batch.values()]
        assert sent_values.count("客户有条件\n已批准通过") == 1 and "客户有条件  已批准通过" not in sent_values
        assert observed[("conclusion", "客户有条件\n已批准通过")] == "accept"
        assert observed[("conclusion", "客户有条件  已批准通过")] == "accept"
        # Batch 1 and Batch 3 succeeded; Batch 2 (containing 第18项) timed out and stayed isolated as omitted/unknown!
        assert ("conclusion", "第1项 研究结论") in observed
        assert ("conclusion", "第34项 研究结论") in observed
        assert ("conclusion", "第18项 研究结论") not in observed
        # Deterministic host replay without model access produces the exact same partial map!
        receipts = FrozenObservations(tuple(initial.text_readings), ())
        active_clause.set(ClauseExecution("MSA:2", None, supplied=receipts))
        assert _studies(raw_texts) == observed
    finally:
        active_clause.reset(token)

    # By contrast, a non-timeout provider error when zero batches succeed still surfaces as ERR.
    def broken(task, *, prompt, **kwargs):
        raise ai.AIError("provider_status", "gateway 502")

    monkeypatch.setattr(ai, "run_json", broken)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)), pytest.raises(ReadAbort) as exc_info:
        _studies(["需要模型判读的复杂结论A", "需要模型判读的复杂结论B"])
    assert exc_info.value.decision == Decision.ERR


@pytest.mark.parametrize(("batches", "seconds"), [(1, 65), (4, 40), (5, 40), (20, 40), (21, 40)])
def test_slow_independent_reads_complete_all_waves(monkeypatch, batches, seconds):
    """Advance a deterministic clock by one provider latency per four concurrent reads."""
    import threading

    from audit.engine import runtime

    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock.now))
    calls = []
    lock = threading.Lock()

    def respond(task, *, prompt, timeout, **kwargs):
        with lock:
            calls.append(timeout)
            clock.now = ((len(calls) + 3) // 4) * seconds
        if seconds > timeout:
            raise ai.AIError("timeout", "timed out")
        return SimpleNamespace(output={key: {"state": "accept"} for key in json.loads(prompt)})

    monkeypatch.setattr(ai, "run_json", respond)
    texts = [f"第{i}项 研究结论" for i in range(16 * batches)]
    token = active_clause.set(ClauseExecution("MSA:2", None))
    try:
        with bind_runtime(SimpleNamespace(allow_model_tools=True)), runtime.bind_clause_deadline(120):
            assert _studies(texts) == {("conclusion", text): "accept" for text in texts}
            assert runtime.clause_seconds_left() > 0
        assert len(calls) == batches
    finally:
        active_clause.reset(token)
