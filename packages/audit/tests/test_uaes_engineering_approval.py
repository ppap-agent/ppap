"""The actual rejection column, approval route and the selected part's deviation list."""

from datetime import date, datetime

import pytest
from audit.checker_core import ProofChecker
from audit.checker_lib.uaes.engineering_approval import ApprovalReport, RemarkFact, promises
from audit.checker_lib.uaes.resources.engineering_approval import ROLES
from audit.checkers.uaes.U19.checker import clause_1
from audit.contracts import AuditInput, GroupContextInput
from audit.evidence import resolve
from audit.presets import preset_rule
from audit.proofs import ClauseProof, ConflictDefect, NotApplicable, ScopeDefect, SupplyDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook
from openpyxl.styles import PatternFill


def verified(result, target, **peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    rule_text = next(clause.text for clause in preset_rule("UAES", "U19").clauses if clause.id == result.clause_id)

    originals = {version: Original(version, path).snapshot for version, path in {target.name: target, **peers}.items()}

    def original_text(version, locator):
        observed = resolve(originals[version], locator)
        return "\n".join(observed.values) if observed.known else None

    checked = ProofChecker.check_evidence(proof, target_version=target.name, allowed_versions={target.name, *peers}, rule_text=rule_text, text_reader=original_text)
    assert checked.ok, checked.errors
    return proof


def cover(book, remark):
    sheet = book.active
    sheet.title = "封面"
    sheet.append(["零件号\nPart No.", "P1"])
    sheet.append(["零件名称\nPart name", "壳体"])
    sheet.append(["报告内容", "批准", "带条件批准", "否决"])
    for category in ("尺寸", "材料", "性能", "试装"):
        sheet.append([category])
    sheet.append(["审核："])
    sheet.append(["UAES 批准的前提/备注：" + remark])
    return sheet


def deviation(book, title, part, deadline):
    sheet = book.create_sheet(title)
    sheet.append(["零件号\nPart No.", part])
    sheet.append(["零件名称\nPart name", "壳体"])
    sheet.append(["偏差项", "UAES评估确认", "是否需要偏差", "备注"])
    sheet.append(["尺寸X", "认可", "需要", "临时偏差至" + deadline])


def save(book, path):
    book.save(path)
    book.close()
    return path


def test_confirmed_rejection_survives_another_missing_category(tmp_path):
    book = Workbook()
    sheet = cover(book, "完全认可")
    sheet["D5"] = "×"
    sheet.delete_rows(7)
    item = clause_1(save(book, tmp_path / "认可.xlsx"))
    assert item.status == "NG" and "材料有否决标记" in item.suggestions
    assert any(getattr(s.locator, "cell", None) == "D5" for s in item.evidence.sources)
    (veto,) = verified(item, tmp_path / "认可.xlsx").proof_points()
    assert isinstance(veto, ScopeDefect)
    assert [s.locator.cell for s in veto.sources] == ["D5"]


@pytest.mark.parametrize(("answer", "unreadable", "expected"), [(True, False, "NG"), (None, False, "UNABLE"), (None, True, "NG")])
def test_coloured_reject_cell_requires_located_visual_fact(tmp_path, monkeypatch, answer, unreadable, expected):
    from audit.engine.checkers.ocr_visual_facts import note_unreadable

    book = Workbook()
    sheet = cover(book, "完全认可")
    sheet["D5"].fill = PatternFill("solid", fgColor="FF8080")
    book.create_sheet("附件")

    def marks(item, fields, witness, *, region, **kwargs):
        if unreadable:
            note_unreadable(fields)
            return dict.fromkeys(fields)
        observed_fields_map = {key: answer if key == "材料" else False for key in fields}
        for key, value in observed_fields_map.items():
            if value is not None and region is not None:
                witness({**region.model_dump(), "fact": key, "observed_value": value, "coverage": "complete"}, f"{key}否决栏", visual=True)
        return observed_fields_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", marks)
    result = clause_1(save(book, tmp_path / "认可.xlsx"))
    assert result.status == expected
    assert any(s.kind == "visual" and s.locator.sheet == "封面" for s in result.evidence.sources)
    if answer:
        assert "材料有否决标记" in result.suggestions
    if unreadable:
        assert "人工复核" in result.suggestions and "材料有否决标记" not in result.suggestions
        assert len(verified(result, tmp_path / "认可.xlsx").proof_points()) == 4


@pytest.mark.parametrize("other", [False, None])
def test_veto_stops_before_reading_the_approval_route(tmp_path, monkeypatch, other):
    book = Workbook()
    sheet = cover(book, "完全认可")
    sheet["D5"].fill = PatternFill("solid", fgColor="FF8080")

    def marks(item, fields, witness, *, region, **kwargs):
        witness({**region.model_dump(), "fact": "材料", "coverage": "complete", "observed_value": True}, "材料否决栏", visual=True)
        return {key: True if key == "材料" else other for key in fields}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", marks)
    result = clause_1(save(book, tmp_path / "认可.xlsx"))
    assert result.status == "NG" and "材料有否决标记" in result.suggestions
    (point,) = verified(result, tmp_path / "认可.xlsx").proof_points()
    assert point.point_id == "veto:材料"
    assert all(getattr(source.locator, "cell", None) != "A9" for source in result.evidence.sources)


def test_excel_text_containing_letter_x_is_not_a_reject_mark(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "完全认可")["D4"] = "example"

    def uncertain(item, fields, witness, **kwargs):
        witness({"kind": "xlsx_cell", "sheet": "封面", "cell": "D4"}, "待核对", visual=True)
        return dict.fromkeys(fields)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", uncertain)
    assert clause_1(save(book, tmp_path / "认可.xlsx")).status == "UNABLE"


@pytest.mark.parametrize(("second", "expected"), [("P1", "PASS"), ("other", "NG")])
def test_deadlines_come_from_the_matching_sheet_of_the_reference(tmp_path, monkeypatch, second, expected):
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31")
    path = save(book, tmp_path / "工程认可.xlsx")
    reference = Workbook()
    deviation(reference, "偏差清单1", "P0", "2001-01-01")
    deviation(reference, "偏差清单2", second, "2099-12-31")
    counter = save(reference, tmp_path / "偏差清单.xlsx")
    batch = GroupContextInput(by_doc_type={"E11A": [AuditInput(audit_id="list", file_url=str(counter))]})

    def facts(text):
        return [RemarkFact(kind="conditional_approval", assertion="affirmed", scope="current_approval", quote=text)]

    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", facts)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "current_commitment")
    item = clause_1(path, batch)
    assert item.status == expected, item.suggestions
    proof = verified(item, path, list=counter)
    if expected == "PASS":
        assert any(s.file_version_id == "list" and getattr(s.locator, "sheet", None) == "偏差清单2" and "2099" in s.excerpt for s in item.evidence.sources)
        assert "2001-01-01" not in item.suggestions
    else:
        (point,) = proof.proof_points()
        assert isinstance(point, SupplyDefect) and point.document == "偏差认可汇总清单"
        assert set(point.checked_versions) == {path.name, "list"}
        assert all("2001-01-01" not in source.excerpt for source in item.evidence.sources)


def test_two_matching_lists_leave_the_choice_open(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31")
    for i in (1, 2):
        deviation(book, f"偏差清单{i}", "P1", "2099-12-31")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", lambda text: [RemarkFact(kind="conditional_approval", assertion="affirmed", scope="current_approval", quote=text)])
    item = clause_1(save(book, tmp_path / "工程认可.xlsx"))
    assert item.status == "UNABLE" and "2份同零件" in item.suggestions


def conditional_remark(text):
    return [RemarkFact(kind="conditional_approval", assertion="affirmed", scope="current_approval", quote=text)]


@pytest.mark.parametrize("bad_row_first", [True, False])
@pytest.mark.parametrize("unreadable", ["2099-13-31", "待确认"])
def test_one_unknown_deviation_date_cannot_hide_another_expired_row(tmp_path, monkeypatch, bad_row_first, unreadable):
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31")
    first, second = (unreadable, "2001-01-01") if bad_row_first else ("2001-01-01", unreadable)
    deviation(book, "偏差清单", "P1", first)
    book["偏差清单"].append(["尺寸Y", "认可", "需要", "临时偏差至" + second])
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    item = clause_1(save(book, tmp_path / "工程认可.xlsx"))
    assert item.status == "NG", item.suggestions
    assert "2001-01-01" in item.suggestions and "未能读取" in item.suggestions
    assert "两处期限不一致" not in item.suggestions
    sources = {(getattr(source.locator, "cell", None), source.excerpt) for source in item.evidence.sources}
    assert ("D5" if bad_row_first else "D4", "临时偏差至2001-01-01") in sources


def test_unknown_cover_deadline_cannot_hide_missing_required_deviation_list(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "偏差认可，截止2099-13-31")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    item = clause_1(save(book, tmp_path / "工程认可.xlsx"))
    assert item.status == "NG", item.suggestions
    assert "未能读为日期" in item.suggestions and "未见可识别的零件号“P1”" in item.suggestions
    points = verified(item, tmp_path / "工程认可.xlsx").proof_points()
    supply = next(point for point in points if isinstance(point, SupplyDefect))
    assert supply.document == "偏差认可汇总清单"
    assert any(isinstance(point, UnreadGap) and point.point_id == "cover-date-format" for point in points)


ONE_SENTENCE = "该零件试装合格，尺寸超差以及外观不合格问题供应商将在PPAP日{deadline}前完成整改并提交相应报告，预计整改时间在9/17，由于时间紧急复测赶不上，现进行偏差认可。"


def test_promised_dates_are_found_by_pattern_and_an_expected_time_is_not_one():
    found = promises("尺寸问题供应商将在2026/9/28前完成整改，预计2026/9/17前完成，截止2026-10-01\n前完成；临时偏差至26.10.15")
    assert [(p.text, str(p.day)) for p in found] == [("2026/9/28前完成", "2026-09-28"), ("截止2026-10-01", "2026-10-01"), ("临时偏差至26.10.15", "2026-10-15")]
    assert found[0].clause == "尺寸问题供应商将在2026/9/28前完成整改"


@pytest.mark.parametrize(
    "extra",
    [
        # Before: an expected time read as a mere mention shared the one sentence with the promise.
        RemarkFact(kind="rectification_commitment", assertion="mentioned", scope="current_approval", quote="x"),
        # Before: the commitment marked unclear stopped the whole clause.
        RemarkFact(kind="rectification_commitment", assertion="unclear", scope="current_approval", quote="x"),
    ],
)
def test_one_sentence_remark_asks_only_about_the_promised_date(tmp_path, monkeypatch, extra):
    book = Workbook()
    remark = ONE_SENTENCE.format(deadline="2001/9/28")
    cover(book, remark)
    deviation(book, "偏差清单", "P1", "2099-12-31")
    asked = []

    def facts(text):
        current = [RemarkFact(kind=kind, assertion="affirmed", scope="current_approval", quote=text) for kind in ("conditional_approval", "out_of_tolerance", "rectification_commitment")]
        return [*current, extra.model_copy(update={"quote": text})]

    def reading(remarks, promise):
        asked.append(promise.text)
        return "current_commitment"

    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", facts)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", reading)
    item = clause_1(save(book, tmp_path / "工程认可.xlsx"))
    assert asked == ["2001/9/28前完成"]
    assert item.status == "NG", item.suggestions
    assert "封面整改承诺的最晚期限2001-09-28不晚于当前日期" in item.suggestions


def test_unclear_promise_leaves_only_the_deadline_open(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, ONE_SENTENCE.format(deadline="2099/9/28"))
    deviation(book, "偏差清单", "P1", "2001-01-01")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "unclear")
    item = clause_1(save(book, tmp_path / "工程认可.xlsx"))
    assert item.status == "NG", item.suggestions
    assert "2001-01-01" in item.suggestions
    assert "“2099/9/28前完成”是否本次认可的整改承诺期限未能读清" in item.suggestions
    assert "不一致" not in item.suggestions


def test_a_promise_read_as_another_statement_does_not_prove_a_missing_deadline(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "原定2099/9/28前完成整改，已取消，现进行偏差认可。")
    deviation(book, "偏差清单", "P1", "2099-12-31")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "other")
    item = clause_1(save(book, tmp_path / "工程认可.xlsx"))
    assert item.status == "UNABLE", item.suggestions
    assert "读作历史、其他对象、否定或假设的说法" in item.suggestions and "缺期限" not in item.suggestions


@pytest.mark.parametrize(("has_deadline", "has_list"), [(False, False), (True, False), (False, True), (True, True)])
def test_independent_deadline_and_list_obligations(tmp_path, monkeypatch, has_deadline, has_list):
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31" if has_deadline else "偏差认可")
    if has_list:
        deviation(book, "偏差清单", "P1", "2099-12-31")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "current_commitment")
    result = clause_1(save(book, tmp_path / "工程认可.xlsx"))

    assert result.status == ("PASS" if has_deadline and has_list else "NG")
    points = verified(result, tmp_path / "工程认可.xlsx").proof_points()
    assert any(isinstance(point, SupplyDefect) for point in points) is (not has_list)
    fields = [point for point in points if point.point_id == "deadline"]
    assert len(fields) == (0 if has_deadline else 1)
    if not has_deadline:
        (point,) = fields
        assert isinstance(point, ScopeDefect) and point.scope.is_complete
        assert "整改承诺的完成期限" in point.requirement
        assert "偏差认可" in point.sources[0].excerpt
        assert point.sources[0] in result.evidence.sources
        assert point.sources[0].locator.cell == "A9"


def test_missing_deadline_does_not_hide_expired_list_entries(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "偏差认可")
    deviation(book, "偏差清单", "P1", "2001-01-01")
    book["偏差清单"].append(["尺寸Y", "认可", "需要", "临时偏差至2001-01-01"])
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    result = clause_1(save(book, tmp_path / "工程认可.xlsx"))

    assert result.status == "NG"
    points = verified(result, tmp_path / "工程认可.xlsx").proof_points()
    assert {point.sources[0].locator.cell for point in points if isinstance(point, ScopeDefect)} == {"A9", "D4", "D5"}


@pytest.mark.parametrize(("today", "expired"), [(date(2024, 1, 1), 0), (date(2024, 1, 5), 1), (date(2024, 1, 22), 2)])
def test_joint_list_shared_validity_and_commitment_are_checked_independently(tmp_path, monkeypatch, today, expired):
    book = Workbook()
    cover(book, "部分项目超差，本次予以条件认可，须在2024/1/5前完成整改，预计整改时间2024/1/2。")
    deviation(book, "偏差清单", "P2/P1", "24.1.22")
    sheet = book["偏差清单"]
    sheet["B2"] = "外壳 / 壳体"
    sheet.append(["尺寸Y", "认可", "需要"])
    sheet.merge_cells("D4:D5")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "current_commitment")
    path = save(book, tmp_path / "认可.xlsx")
    result = clause_1(path, GroupContextInput(audit_at=datetime.combine(today, datetime.min.time())))
    points = verified(result, path).proof_points()
    assert result.status == "NG"
    assert len(points) == 1 + expired
    by_id = {point.point_id: point for point in points}
    conflict = by_id["deadline-agreement"]
    assert isinstance(conflict, ScopeDefect)
    assert [s.locator.cell for s in conflict.sources] == ["A9", "D4"]
    assert ("cover-validity" in by_id) is (expired >= 1)
    assert any(key.startswith("list-validity") for key in by_id) is (expired == 2)


@pytest.mark.parametrize(("labels", "shared", "extra"), [("壳体/外壳", True, ""), ("外壳/壳体", False, ""), ("外壳/壳体", True, "；临时偏差至2099-12-31")])
def test_joint_list_cannot_pair_different_parts_or_borrow_another_rows_date(tmp_path, monkeypatch, labels, shared, extra):
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31")
    deviation(book, "偏差清单", "P2/P1", "2001-01-01" + extra)
    sheet = book["偏差清单"]
    sheet["B2"] = labels
    sheet.append(["尺寸Y", "认可", "需要", "临时偏差至2099-12-31"])
    if shared:
        sheet.merge_cells("D4:D5")
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "current_commitment")
    path = save(book, tmp_path / "认可.xlsx")
    result = clause_1(path)
    assert result.status == "UNABLE"
    (gap,) = verified(result, path).proof_points()
    assert isinstance(gap, UnreadGap)


def test_unresolved_scope_of_a_deviation_cannot_trigger_a_demand_for_a_new_list(tmp_path, monkeypatch):
    book = Workbook()
    cover(book, "本次完全认可。附件另述尺寸超差，所属批次待核。")
    facts = [
        RemarkFact(kind="full_approval", assertion="affirmed", scope="current_approval", quote="本次完全认可"),
        RemarkFact(kind="out_of_tolerance", assertion="affirmed", scope="unclear", quote="附件另述尺寸超差，所属批次待核"),
    ]
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", lambda _: facts)
    path = save(book, tmp_path / "认可.xlsx")
    result = clause_1(path)
    assert result.status == "UNABLE"
    (gap,) = verified(result, path).proof_points()
    assert isinstance(gap, UnreadGap)


@pytest.mark.parametrize(
    ("leader", "approved", "order_issue"),
    [
        (("张三", None), date(2024, 6, 20), UnreadGap),
        (("张三", None), date(2024, 6, 1), ScopeDefect),
        (("", date(2024, 6, 1)), date(2024, 6, 1), ScopeDefect),
        (("", date(2024, 6, 1)), date(2024, 6, 20), type(None)),
    ],
)
def test_sign_off_gap_keeps_independent_date_order_evidence(tmp_path, monkeypatch, leader, approved, order_issue):
    book = Workbook()
    cover(book, "完全认可")

    def signed_dates(self, sheet):
        self.signature_sources = {role: (self.tables.cite(sheet, 1, 1),) for role in ROLES}
        return {"组长": leader, "审核": ("李四", date(2024, 6, 10)), "批准": ("王五", approved)}

    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", lambda text: [RemarkFact(kind="full_approval", assertion="affirmed", scope="current_approval", quote=text)])
    monkeypatch.setattr(ApprovalReport, "signed_dates", signed_dates)
    result = clause_1(save(book, tmp_path / "认可.xlsx"))
    assert result.status == "NG"
    proof = verified(result, tmp_path / "认可.xlsx")
    points = {point.point_id: point for point in proof.proof_points()}
    assert isinstance(points["sign-off:组长"], ScopeDefect)
    assert isinstance(points.get("sign-off-order"), order_issue)
    assert any(isinstance(outcome, NotApplicable) for outcome in proof.outcomes)


@pytest.mark.parametrize(
    ("cover_date", "list_date", "point_type"),
    [
        ("2099-12-30", "2099-12-31", ConflictDefect),
        ("2099年12月30日", "2099-12-31", ScopeDefect),
        ("2099-12-30", "2099年12月31日", ScopeDefect),
    ],
)
def test_deadline_disagreement_uses_the_written_date_format(tmp_path, monkeypatch, cover_date, list_date, point_type):
    book = Workbook()
    cover(book, f"偏差认可，截止{cover_date}")
    deviation(book, "偏差清单", "P1", list_date)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval._read", conditional_remark)
    monkeypatch.setattr("audit.checker_lib.uaes.engineering_approval.promise_reading", lambda remarks, promise: "current_commitment")
    path = save(book, tmp_path / "工程认可.xlsx")

    result = clause_1(path)
    assert (result.status, result.priority) == ("NG", "P1")
    (point,) = verified(result, path).proof_points()
    assert isinstance(point, point_type)
    assert point.point_id == "deadline-agreement"
    sources = (point.left_source, point.right_source) if isinstance(point, ConflictDefect) else point.sources
    assert cover_date in sources[0].excerpt and list_date in sources[1].excerpt


@pytest.mark.parametrize("change", ["quote", "omit", "extra", "type", "uncertain", "empty", "valid"])
def test_text_reading_cannot_override_the_source_or_return_a_verdict(monkeypatch, change):
    from types import SimpleNamespace

    from audit.checker_lib.uaes.engineering_approval import _read
    from audit.engine.rule_engine import Decision, ReadAbort
    from audit.engine.runtime import bind_runtime

    first = {"kind": "full_approval", "scope": "current_approval", "assertion": "negated"}
    second = {"kind": "conditional_approval", "scope": "current_approval", "assertion": "affirmed"}
    reply = {"s1": {"coverage": "complete", "facts": [first]}, "s2": {"coverage": "complete", "facts": [second]}}
    if change == "quote":
        first["quote"] = "完全认可"
    elif change == "omit":
        del reply["s2"]
    elif change == "extra":
        reply["verdict"] = "PASS"
    elif change == "type":
        first["assertion"] = True
    elif change == "empty":
        for sentence in reply.values():
            sentence["facts"] = []
    elif change == "uncertain":
        reply["s1"]["coverage"] = "uncertain"
    monkeypatch.setattr("documents.ai.run_json", lambda *args, **kwargs: SimpleNamespace(output=reply))
    text = "未完全认可。本次条件认可。"
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        if change == "valid":
            assert [fact.quote for fact in _read(text)] == ["未完全认可", "本次条件认可"]
        else:
            with pytest.raises(ReadAbort) as failure:
                _read(text)
            assert failure.value.decision == Decision.UNABLE


def test_all_promises_are_read_in_order_even_after_the_sixth(monkeypatch):
    from audit.checker_lib.uaes import engineering_approval as approval

    remarks = "；".join(f"第{i}项截止2027-01-{i:02}" for i in range(1, 9))
    seen = []

    def read(text, promise):
        seen.append(promise.text)
        return "current_commitment" if promise.day.day == 8 else "other"

    monkeypatch.setattr(approval, "promise_reading", read)
    answers = approval.read_promises(remarks)
    assert seen == [promise.text for promise in promises(remarks)]
    assert answers[-1][1] == "current_commitment"


@pytest.mark.parametrize(
    ("date_text", "quote", "expected"),
    [
        ("截止2027-01-01", "本次截止2027-01-01", "current_commitment"),
        ("截止2027-02-01", "本次截止2027-01-01", "unread"),
        ("截止2027-01-01", "历史截止2027-01-01", "unread"),
        ("截止2027-01-01", "截止2027-01-01", "unread"),
    ],
)
def test_promise_observation_cannot_borrow_a_date_or_drop_its_context(monkeypatch, date_text, quote, expected):
    from audit.checker_lib.uaes import engineering_approval as approval

    remarks = "历史截止2027-01-01；本次截止2027-01-01；其他项目截止2027-02-01"

    def read(task, *, result, **kwargs):
        return result.model_validate({"reading": "current_commitment", "date_text": date_text, "quote": quote})

    monkeypatch.setattr(approval, "read_facts", read)
    assert approval.promise_reading(remarks, promises(remarks)[1]) == expected


def test_pdf_cover_transcription_binds_each_field_to_its_own_observation(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import Mock

    import fitz
    from audit.checker_lib.uaes.evidence import OriginalReads
    from audit.engine.runtime import bind_runtime

    original = Original("target", tmp_path / "cover.pdf")
    with fitz.open() as doc:
        page = doc.new_page(width=250, height=250)
        page.insert_text((120, 35), "否决", fontname="china-s")
        page.insert_text((110, 49), "Reject")
        page.insert_text((30, 177), "Tryout")
        for x in (90, 180):
            page.draw_line((x, 15), (x, 188))
        for y in (57, 90, 118, 148, 188):
            page.draw_line((15, y), (188, y))
        page.draw_polyline([(115, 100), (123, 108), (141, 98)])
        doc.save(original.path)
    marks = {"尺寸": False, "材料": True, "性能": None, "试装": False}
    roles = {role: {"signed": True, "date": f"2025-03-0{i}"} for i, role in enumerate(ROLES, 1)}
    model = Mock(side_effect=[marks, roles])
    with ExitStack() as opened, bind_runtime(SimpleNamespace(read_ocr_visual_facts=model)):
        report = ApprovalReport(original, GroupContextInput(), SimpleNamespace(reads=OriginalReads(original)), opened, ())
        monkeypatch.setattr(report, "rejected", lambda *_: report.drawn_reject())
        monkeypatch.setattr(report, "cover_signatures", lambda *_: None)
        results, failure = report.read_marks(None, None)
        assert not failure
        assert {k: v.state for k, v in results.items()} == {"尺寸": "absent", "材料": "present", "性能": "unreadable", "试装": "absent"}
        for k, v in results.items():
            (source,) = v.sources
            assert k in source.excerpt and source.locator.page == 1
            assert not any(other in source.excerpt for other in marks if other != k)
        signatures = report.signed_dates(None)
        for i, role in enumerate(ROLES, 1):
            (source,) = report.signature_sources[role]
            assert role in source.excerpt and source.locator.page == 1
            assert signatures[role][1] == date(2025, 3, i)


@pytest.mark.parametrize("omit", [True, False])
def test_each_repeated_remark_and_its_qualifications_stay_in_scope(monkeypatch, omit):
    import json
    from types import SimpleNamespace

    from audit.checker_lib.uaes.engineering_approval import _read
    from audit.engine.rule_engine import ReadAbort
    from audit.engine.runtime import bind_runtime

    sentence = "本次未完全认可，\n须整改"

    def observe(*args, prompt, **kwargs):
        assert json.loads(prompt) == {"s1": sentence, "s2": "12.5 mm", "s3": sentence}
        fact = {"kind": "full_approval", "scope": "current_approval", "assertion": "negated"}
        reply = {key: {"coverage": "complete", "facts": [fact] if key != "s2" else []} for key in ("s1", "s2", "s3")}
        if omit:
            del reply["s3"]
        return SimpleNamespace(output=reply)

    monkeypatch.setattr("documents.ai.run_json", observe)
    with bind_runtime(SimpleNamespace(allow_model_tools=True)):
        text = f"{sentence}。12.5 mm；{sentence}。"
        if omit:
            with pytest.raises(ReadAbort):
                _read(text)
        else:
            assert [fact.quote for fact in _read(text)] == [sentence, sentence]


@pytest.mark.parametrize("operation", ["cea_remark_facts", "cea_promised_date"])
def test_approval_unread_route_cannot_establish_a_missing_list_but_a_confirmed_route_can(tmp_path, monkeypatch, operation):
    from types import SimpleNamespace

    from audit.proofs import ReadFailure
    from documents.ai import AIError

    def observe(task, **kwargs):
        if task == operation:
            raise AIError("receipt_unknown")
        assert task == "cea_remark_facts"
        return SimpleNamespace(output={"s1": {"coverage": "complete", "facts": [{"kind": "conditional_approval", "assertion": "affirmed", "scope": "current_approval"}]}})

    monkeypatch.setattr("audit.tools.text.get_runtime", lambda: SimpleNamespace(allow_model_tools=True))
    monkeypatch.setattr("documents.ai.run_json", observe)
    book = Workbook()
    cover(book, "偏差认可，截止2099-12-31")
    path = save(book, tmp_path / "认可.xlsx")
    proof = verified(clause_1(path), path)
    points = proof.proof_points()
    (gap,) = [p for p in points if isinstance(p, UnreadGap)]
    assert gap.failure is ReadFailure.RECEIPT_UNKNOWN and [s.locator.cell for s in gap.sources] == ["A9"]
    assert proof.status == ("UNABLE" if operation == "cea_remark_facts" else "NG")
    assert [p.document for p in points if isinstance(p, SupplyDefect)] == ([] if operation == "cea_remark_facts" else ["偏差认可汇总清单"])


def test_approval_review_binds_the_original_sentence_and_forbids_an_extra_verdict(tmp_path, text_model):
    from types import SimpleNamespace
    from unittest.mock import patch

    from audit.checker_core import proof_text_reader

    book = Workbook()
    cover(book, "本次评定尚未作出认可决定")
    path = save(book, tmp_path / "approval.xlsx")
    calls = []

    def observe(*, operation, **kwargs):
        calls.append(operation)
        return {"s1": {"coverage": "complete", "facts": [{"kind": "no_decision", "assertion": "affirmed", "scope": "current_approval"}]}}

    text_model(observe)
    batch = GroupContextInput(by_audit_id={path.name: AuditInput(audit_id=path.name, file_url=str(path))})
    with patch("audit.tools.text.get_runtime", return_value=SimpleNamespace(allow_model_tools=True)):
        result = clause_1(path, batch)
        original = result.proof
        assert original.status == "NG"
        (reading,) = original.text_readings

        def verify(proof, review_of=None):
            return ProofChecker.verify_clause_proof(
                proof,
                target_version=path.name,
                allowed_versions={path.name},
                rule_text=next(rule.text for rule in preset_rule("UAES", "U19").clauses if rule.id == "CEA:1"),
                text_reader=proof_text_reader({path.name: path}, group=batch),
                field_criteria=clause_1.criteria_at(batch.audit_at),
                review_of=review_of,
            )

        assert verify(original).ok
        for changes in ({"operation": "another_read"}, {"spans": {"s1": "其他批次未决定"}}, {"facts": {}}, {"facts": {**reading.facts, "verdict": "NG"}}):
            altered = original.model_copy(update={"text_readings": (reading.model_copy(update=changes),)})
            assert not verify(altered).ok
        replaced = reading.model_copy(update={"facts": {"s1": {"coverage": "complete", "facts": [{"kind": "refusal", "assertion": "affirmed", "scope": "current_approval"}]}}})
        assert not verify(original.model_copy(update={"text_readings": (replaced,)}), review_of=original).ok
        assert calls == ["cea_remark_facts"]
