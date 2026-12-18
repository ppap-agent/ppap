"""Model observations are scoped to a single full cell, including the last batch."""

import json
from types import SimpleNamespace

import documents.ai as ai
import pytest
from audit.checker_lib.uaes.msa import read_statements
from audit.checker_lib.uaes.score_descriptions import DETECT, EFFECT, PREVENT, _read_descriptions
from audit.clause_execution import ClauseExecution, FrozenObservations, active_clause
from audit.engine.runtime import bind_clause_deadline, bind_runtime
from audit.proofs import ReadFailure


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
    assert list(texts.values()) == [None if bad == "unknown" else ReadFailure.INVALID_OUTPUT]


@pytest.mark.parametrize(
    ("role", "state", "insufficient", "supported"),
    [
        (PREVENT, "instruction_only", "操作员经培训上岗", "Operators follow WI for assembly"),
        (PREVENT, "instruction_only", "作业指导书及员工培训", "按作业指导书装配"),
        (PREVENT, "instruction_only", "作业指导书和设备联锁", "员工按操作指导书调节"),
        (PREVENT, "instruction_only", "检验作业指导书及管理规定", "按装配作业指导书调节间隙"),
        (PREVENT, "instruction_only", "assembly WI\n按工艺卡设定参数", "assembly WI"),
        (PREVENT, "instruction_only", "依据保养指导书做定期维护", "装配操作指导书"),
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
    present, method, missing = ("有无探测", "自动和人工复核"), (DETECT, "自动和人工复核"), (EFFECT, "后果未说明")
    readings = dict.fromkeys((present, method, missing))
    run = ClauseExecution("PFMEA:2", None)
    token = active_clause.set(run)
    try:
        with bind_runtime(SimpleNamespace(allow_model_tools=True)):
            _read_descriptions(readings)
        assert readings == {present: "present", method: ReadFailure.INVALID_OUTPUT, missing: ReadFailure.INVALID_OUTPUT}
        (receipt,) = run.text_readings
        assert receipt.failure is ReadFailure.INVALID_OUTPUT
        assert tuple(receipt.spans)[1:] == receipt.invalid_fields
        assert [x["state"] for x in receipt.facts.values()] == ["present", "unknown", "unknown"]
        active_clause.set(ClauseExecution("PFMEA:2", None, supplied=FrozenObservations((receipt,), ())))
        verified = dict.fromkeys(readings)
        _read_descriptions(verified)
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


@pytest.mark.parametrize(("text", "presence", "method"), [("在线自动防错装置检测", "present", "automatic_poka"), ("未设探测控制", "absent", "absent")])
def test_deep_checks_the_method_without_contradicting_a_literal_absence(monkeypatch, text, presence, method):
    from audit.checker_lib.uaes.fmea import Item, Rows, ScoreLayout
    from audit.checker_lib.uaes.score_descriptions import read_categories
    from audit.models import EvidenceSource, ExcelCell
    from audit.tools.audit_ir import Unread
    from openpyxl import Workbook

    sheet = SimpleNamespace(ctx=SimpleNamespace(ops=None), ws=Workbook().active)
    for row in (2, 3, 4):
        sheet.ws.cell(row, 1, text)
    layout = ScoreLayout(1, {DETECT: 1}, {})
    first, second, third = (Item(sheet, row, columns=layout.current, scan_layout=layout) for row in (2, 3, 4))

    def cite(sheet, row, col):
        return EvidenceSource(file_version_id="study", kind="structure", locator=ExcelCell(sheet="PFMEA", cell=f"A{row}"), excerpt=sheet.ws.cell(row, col).value)

    calls = []

    def respond(task, *, prompt, **kwargs):
        fields = json.loads(prompt)
        calls.append(list(fields.values()))
        return SimpleNamespace(output={key: {"state": "present" if key.startswith("有无探测") else method} for key in fields})

    def inspect(run, *, supplement):
        reader = Rows(SimpleNamespace(file_version_id="study"), SimpleNamespace(by_audit_id={"study": None}), SimpleNamespace(scope=None, cite=cite))
        token = active_clause.set(run)
        try:
            with bind_runtime(SimpleNamespace(allow_model_tools=True)):
                prior = read_categories(reader, [(second, [DETECT], False)])
                assert prior(second, DETECT).raw == presence
                if supplement:
                    return read_categories(reader, [(first, [DETECT], True), (second, [DETECT], False), (third, [DETECT], False)])
        finally:
            active_clause.reset(token)

    monkeypatch.setattr(ai, "run_json", respond)
    initial = ClauseExecution("PFMEA:2", None)
    inspect(initial, supplement=False)
    baseline = FrozenObservations(tuple(initial.text_readings), ())
    deep = ClauseExecution("PFMEA:2", None, supplied=baseline, inspect_gaps=True)
    lookup = inspect(deep, supplement=True)
    assert lookup(first, DETECT).raw == method
    assert lookup(third, DETECT).raw == presence and lookup(third, DETECT).source.locator.cell == "A4"
    assert deep.text_readings[:1] == initial.text_readings
    checked = inspect(ClauseExecution("PFMEA:2", None, supplied=FrozenObservations(tuple(deep.text_readings), ())), supplement=True)
    assert checked(first, DETECT) == lookup(first, DETECT)
    unverified = inspect(ClauseExecution("PFMEA:2", None, supplied=baseline), supplement=True)
    if presence == "absent":
        assert unverified(first, DETECT).raw == "absent" and not calls
    else:
        assert isinstance(unverified(first, DETECT), Unread)
        assert calls == [[text], [text]]


def test_an_oversized_cell_does_not_hide_the_next_field(monkeypatch):
    def respond(task, *, prompt, **kwargs):
        assert len(prompt) <= 6000
        return SimpleNamespace(output={key: {"state": "accept"} for key in json.loads(prompt)})

    monkeypatch.setattr(ai, "run_json", respond)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        assert _studies(["长" * 6001, "已审核通过"]) == {("conclusion", "长" * 6001): ReadFailure.OVERSIZE, ("conclusion", "已审核通过"): "accept"}


def test_whitespace_equivalent_cells_deduplicate_and_partial_batch_timeout_isolates_unknowns(monkeypatch):
    calls = []

    def respond(task, *, prompt, **kwargs):
        fields = json.loads(prompt)
        calls.append(fields)
        if any("第18项" in v for v in fields.values()):
            raise ai.AIError("timeout", "timed out")
        return SimpleNamespace(output={k: {"state": "accept"} for k in fields})

    monkeypatch.setattr(ai, "run_json", respond)
    # Three batches. The middle one times out.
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
        assert len(observed) == len(raw_texts)
        assert observed[("conclusion", "第1项 研究结论")] == observed[("conclusion", "第34项 研究结论")] == "accept"
        assert observed[("conclusion", "第18项 研究结论")] is ReadFailure.TIMEOUT
        assert [receipt.failure for receipt in initial.text_readings] == [None, ReadFailure.TIMEOUT, None]
        receipts = FrozenObservations(tuple(initial.text_readings), ())
        verified = ClauseExecution("MSA:2", None, supplied=receipts)
        active_clause.set(verified)
        assert _studies(raw_texts) == observed
        assert verified.text_readings == initial.text_readings
    finally:
        active_clause.reset(token)


@pytest.mark.parametrize(
    ("deadline", "code", "failure"),
    [
        (20, "timeout", ReadFailure.NOT_STARTED),
        (100, "provider_status", ReadFailure.FAILED),
        (100, "queue_timeout", ReadFailure.QUEUE_TIMEOUT),
        (100, "not_sent", ReadFailure.NOT_SENT),
        (100, "receipt_unknown", ReadFailure.RECEIPT_UNKNOWN),
    ],
)
def test_absolute_deadline_prevents_sending_but_retains_each_request(monkeypatch, deadline, code, failure):
    calls = []

    def broken(task, *, prompt, **kwargs):
        calls.append(task)
        raise ai.AIError(code)

    monkeypatch.setattr(ai, "run_json", broken)
    run = ClauseExecution("MSA:2", None)
    token = active_clause.set(run)
    try:
        texts = [f"需要模型判读的复杂结论{i}" for i in range(35)]
        with bind_runtime(SimpleNamespace(allow_model_tools=True)), bind_clause_deadline(deadline):
            assert _studies(texts) == {("conclusion", text): failure for text in texts}
        assert len(calls) == (0 if failure is ReadFailure.NOT_STARTED else 3)
        assert [receipt.failure for receipt in run.text_readings] == [failure] * 3
        assert [source for event in run.text_readings for source in event.spans.values()] == texts
    finally:
        active_clause.reset(token)


@pytest.mark.parametrize(("batches", "seconds"), [(1, 65), (4, 40), (5, 100), (20, 40), (21, 40)])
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
        with bind_runtime(SimpleNamespace(allow_model_tools=True)), runtime.bind_clause_deadline(120, local_work=True):
            assert _studies(texts) == {("conclusion", text): "accept" for text in texts}
            assert runtime.clause_seconds_left() > 0
        assert len(calls) == batches
    finally:
        active_clause.reset(token)


def test_batch_projection_updates_with_observed_pace_and_partial_last_wave(monkeypatch):
    from audit.engine import runtime

    clock = SimpleNamespace(now=0)
    estimates = []
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: clock.now))
    with bind_runtime(SimpleNamespace(on_read_estimate=estimates.append)):
        pace = runtime.ReadPace(17, 4)
        clock.now = 40
        pace.completed(4)
        clock.now = 100
        pace.completed(8)
        clock.now = 180
        pace.completed(16)
        pace.completed(17)
    assert estimates == [160, 150, 45]


def test_round_runtime_reuses_identical_text_observations_across_clauses_while_preserving_clause_receipts(monkeypatch):
    calls = []

    def respond(task, *, prompt, **kwargs):
        calls.append((task, prompt))
        return SimpleNamespace(output={key: {"state": "accept"} for key in json.loads(prompt)})

    monkeypatch.setattr(ai, "run_json", respond)
    store = {}

    def cache_text_observation(key, operation):
        if key not in store:
            store[key] = operation()
        return store[key]

    shared_runtime = SimpleNamespace(allow_model_tools=True, cache_text_observation=cache_text_observation)
    clause_a = ClauseExecution("CP:7", None)
    clause_b = ClauseExecution("CP:8", None)
    with bind_runtime(shared_runtime):
        for clause in (clause_a, clause_b):
            token = active_clause.set(clause)
            try:
                assert _studies(["客户特批通过"]) == {("conclusion", "客户特批通过"): "accept"}
            finally:
                active_clause.reset(token)

    assert len(calls) == 1
    assert len(clause_a.text_readings) == len(clause_b.text_readings) == 1
    assert clause_a.text_readings == clause_b.text_readings
    # Host ProofChecker replay of clause_b without any live model call must still verify cleanly.
    replay_b = ClauseExecution("CP:8", None, supplied=FrozenObservations(tuple(clause_b.text_readings), ()))
    token = active_clause.set(replay_b)
    try:
        with bind_runtime(SimpleNamespace(allow_model_tools=False)):
            assert _studies(["客户特批通过"]) == {("conclusion", "客户特批通过"): "accept"}
    finally:
        active_clause.reset(token)
