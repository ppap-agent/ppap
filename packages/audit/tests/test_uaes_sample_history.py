"""The change table and the delivery records have separate UAES requirements."""

from datetime import date
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U11.checker import required_columns, required_values_and_dates
from audit.contracts import GroupContextInput
from audit.presets import preset_rule
from audit.proofs import ClauseProof, Met, NonEmptyExpect, RuleGap, ScopeDefect, TargetCheckpoint, TargetDefect, UnreadGap, Violated, proof_any
from docx import Document
from openpyxl import Workbook


def verify_original(proof, target, clause, group=None):
    group = group or GroupContextInput()
    rule_text = next(item.text for item in preset_rule("UAES", "U11").clauses if item.id == clause.identifier)
    originals = {target.name: target}
    return ProofChecker.verify_clause_proof(
        proof, target_version=target.name, allowed_versions=originals, rule_text=rule_text, text_reader=proof_text_reader(originals, group=group), field_criteria=clause.criteria_at(group.audit_at)
    )


def verified(result, target, group=None):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    checked = verify_original(proof, target, required_values_and_dates if result.clause_id == "SSH:2" else required_columns, group)
    assert checked.ok, checked.errors
    return proof


def history(tmp_path, title, rows):
    path = tmp_path / "history.xlsx"
    book = Workbook()
    book.active.title = title
    for row in rows:
        book.active.append(row)
    book.save(path)
    book.close()
    return path


@pytest.mark.parametrize(("last", "status"), [("更改日期", "PASS"), ("变更版本图纸时间", "PASS"), ("备注", "UNABLE"), ("联系人", "NG")])
def test_change_fields_use_written_headers_below_the_title(tmp_path, last, status):
    path = history(tmp_path, "记录", [["项目", "零件号", "修订记录", "更改原因", "时间"], ["工程更改一览表"], ["项目", "零件号", "变更说明", "变更原因", last]])
    result = required_columns(path)
    assert (result.clause_id, result.status, result.checks_performed) == ("SSH:1", status, 5)
    assert [s.locator.cell for s in result.evidence.sources] == ["A3", "B3", "C3", "D3", "E3"]
    proof = verified(result, path)
    if status == "PASS":
        assert isinstance(proof.outcomes[0], Met)
    else:
        (point,) = proof.proof_points()
        assert isinstance(point, RuleGap if last == "备注" else ScopeDefect)
        assert [source.locator.cell for source in point.sources] == ["A3", "B3", "C3", "D3", "E3"]
        if isinstance(point, RuleGap):
            assert point.mode == "review" and "备注" in point.question and not result.clarifications


@pytest.mark.parametrize(("purpose", "status"), [("验证", "PASS"), ("TBD", "NG"), (None, "NG")])
def test_deliveries_accept_past_dates_in_either_order_and_check_each_row(tmp_path, purpose, status):
    path = history(
        tmp_path,
        "样品提交履历",
        [["试制批号", "送样件数", "送样日", "目的", "更改状态"], ["B2", 1, "2021-02-01", "工装验证", "已设变"], ["B1", 3, "2020-01-01", purpose, "未设变"], ["编制人", "张", "审核人", "刘"]],
    )
    result = required_values_and_dates(path)
    assert (result.clause_id, result.status, result.priority) == ("SSH:2", status, "P1")
    proof = verified(result, path)
    if status == "PASS":
        assert "2个有效行" in result.suggestions
    else:
        assert ("占位词" if purpose is not None else "单元格空白") in result.suggestions
        assert "D3" in [s.locator.cell for s in result.evidence.sources]
        (point,) = proof.proof_points()
        assert isinstance(point, TargetDefect) and isinstance(point.expect, NonEmptyExpect)
        assert point.source.locator.cell == "D3"
        assert point.actual == (purpose or "")
        assert point.expect == required_values_and_dates.field_criteria["交付目的"].criterion
        assert not point.expect.is_violated_by("验证")


def test_word_input_has_no_table_check_count(tmp_path):
    path = tmp_path / "history.docx"
    Document().save(path)
    for check in (required_columns, required_values_and_dates):
        result = check(path)
        assert (result.status, result.checks_performed) == ("UNABLE", None)
        assert "DOCX" in result.suggestions
        (gap,) = verified(result, path).proof_points()
        assert isinstance(gap, UnreadGap) and gap.point_id == "docx-unsupported"
        assert gap.sources == ()


@pytest.mark.parametrize("unknown_first", [True, False])
def test_invalid_date_does_not_hide_a_missing_quantity(tmp_path, unknown_first):
    defect = ["A7", None, "2020-08-11", "试制", "不变"]
    unclear = ["A8", 1, "时间待核", "试制", "不变"]
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], *([unclear, defect] if unknown_first else [defect, unclear])])
    result = required_values_and_dates(path)
    assert result.status == "NG"
    assert "数量" in result.suggestions and "时间待核" in result.suggestions
    sources = {getattr(s.locator, "cell", None) for s in result.evidence.sources}
    assert {"C2", "B3"} <= sources if unknown_first else {"C3", "B2"} <= sources
    assert {type(point) for point in verified(result, path).proof_points()} == {TargetDefect, UnreadGap}


def test_future_excel_date_has_a_verifiable_source(tmp_path):
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], ["B1", 3, date(2099, 1, 1), "验证", "未设变"]])
    result = required_values_and_dates(path)
    (point,) = verified(result, path).proof_points()
    assert result.status == "NG" and "未来日期" in result.suggestions
    assert isinstance(point, ScopeDefect)
    assert [(source.locator.cell, source.excerpt) for source in point.sources] == [("C2", "2099-01-01T00:00:00")]


@pytest.mark.parametrize("corrected", [0, 1, 2])
def test_each_unparsed_delivery_date_has_its_own_original_cell(tmp_path, corrected):
    dates = ["２０２４年２月３０日", "日期另见交付函"]
    dates[:corrected] = [date(2024, 2, 29)] * corrected
    path = history(
        tmp_path,
        "送样履历",
        [
            ["文件日期", date(2024, 2, 1)],
            ["批次", "数量", "日期", "目的", "更改状态"],
            ["A1", 3, dates[0], "验证", "未设变"],
            ["A2", 4, dates[1], "验证", "未设变"],
            ["A3", 5, date(2024, 3, 1), "验证", "未设变"],
        ],
    )
    group = GroupContextInput(audit_date=date(2024, 3, 1))
    proof = verified(required_values_and_dates(path, group), path, group)
    assert proof.status == ("PASS" if corrected == 2 else "UNABLE")
    points = proof.proof_points()
    assert len(points) == 2 - corrected
    for row, gap in enumerate(points, start=3 + corrected):
        assert isinstance(gap, UnreadGap)
        (source,) = gap.sources
        assert (source.file_version_id, source.locator.sheet, source.locator.cell, source.excerpt) == (path.name, "送样履历", f"C{row}", dates[row - 3])
        assert source.excerpt in gap.reason and source in proof.scope.searched_sources
    assert len(proof.notes) == 1 and "第5行" in proof.notes[0] and "第1行" in proof.notes[0]


@pytest.mark.parametrize(("audit_day", "expected"), [(date(2020, 12, 31), "NG"), (date(2021, 1, 1), "PASS")])
def test_delivery_day_cannot_follow_this_audits_date(tmp_path, audit_day, expected):
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], ["B1", 3, date(2021, 1, 1), "验证", "未设变"]])
    group = GroupContextInput(audit_date=audit_day)
    assert verified(required_values_and_dates(path, group), path, group).status == expected


def test_displayed_excel_error_is_a_placeholder_only_when_the_clause_requires_it(tmp_path):
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], ["B1", 3, "2020-01-01", "#N/A", "未设变"]])
    result = required_values_and_dates(path)
    proof = verified(result, path)
    (point,) = proof.proof_points()
    assert result.status == "NG"
    assert isinstance(point, TargetDefect) and point.actual == "#N/A" and point.source.locator.cell == "D2"
    only_defect = ClauseProof(outcomes=(Violated(defect=point),), target_checks=(TargetCheckpoint.from_defect(point),))
    assert "search_evidence_mismatch" in verify_original(only_defect, path, required_values_and_dates).errors
    forged = point.model_copy(update={"actual": "#REF!", "source": point.source.model_copy(update={"excerpt": "#REF!"})})
    mutated = proof.model_copy(update={"outcomes": tuple(Violated(defect=forged) if isinstance(o, Violated) else o for o in proof.outcomes)})
    assert not verify_original(mutated, path, required_values_and_dates).ok
    met = Met(witnesses=(point.source,), summary="另一个字段已填写")
    mixed = only_defect.model_copy(update={"outcomes": (*only_defect.outcomes, met)})
    assert not verify_original(mixed, path, required_values_and_dates).ok
    either = proof_any(only_defect, ClauseProof(outcomes=(met,)), point_id="either", requirement="其一", rule_quote=point.rule_quote)
    assert not verify_original(either, path, required_values_and_dates).ok


def test_valid_value_cannot_be_declared_a_placeholder_in_the_proof(tmp_path):
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], ["B1", 3, "2020-01-01", "验证", "未设变"]])
    proof = verified(required_values_and_dates(path), path)
    assert proof.status == "PASS" and len(proof.target_checks) == 5
    check = next(c for c in proof.target_checks if c.field == "交付目的")
    source = next(s for s in proof.cited_sources() if s.locator == check.locator)
    fake = TargetDefect(point_id=check.point_id, field=check.field, source=source, actual="验证", expect=NonEmptyExpect(blank_tokens=("验证",)), rule_quote=check.rule_quote)
    verdict = ClauseProof(outcomes=(Violated(defect=fake),), target_checks=(TargetCheckpoint.from_defect(fake),))
    assert "field_criterion_mismatch" in verify_original(verdict, path, required_values_and_dates).errors


@pytest.mark.parametrize("quantity", [0, None])
def test_excel_dates_without_verifiable_values_are_independent_of_missing_fields(tmp_path, quantity):
    path = history(
        tmp_path,
        "送样履历",
        [["批次", "数量", "日期", "目的", "更改状态"], ["A1", 1, "#N/A", "验证", "已设变"], ["A2", quantity, "=TODAY()", "验证", "未设变"]],
    )
    proof = verified(required_values_and_dates(path), path)
    assert proof.status == "NG"
    gaps = [point for point in proof.proof_points() if isinstance(point, UnreadGap)]
    assert [(s.locator.cell, s.excerpt) for gap in gaps for s in gap.sources] == [("C3", "")]
    assert proof.unread_locations() == {gap.sources[0] for gap in gaps}
    defects = [point for point in proof.proof_points() if isinstance(point, TargetDefect)]
    assert {point.source.locator.cell for point in defects} == ({"C2"} if quantity == 0 else {"B3", "C2"})
    error = next(point for point in defects if point.actual == "#N/A")
    forged = error.model_copy(update={"source": error.source.model_copy(update={"locator": gaps[0].sources[0].locator})})
    verdict = ClauseProof(outcomes=(Violated(defect=forged),), target_checks=(TargetCheckpoint.from_defect(forged),))
    assert not verify_original(verdict, path, required_values_and_dates).ok


def test_formula_cached_as_excel_error_never_becomes_an_ordinary_reading(tmp_path):
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], ["B1", 3, "=1/0", "验证", "未设变"]])
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    sheet = ElementTree.fromstring(parts["xl/worksheets/sheet1.xml"])
    cell = sheet.find(".//{*}c[@r='C2']")
    cell.set("t", "e")
    cell.find("{*}v").text = "#DIV/0!"
    parts["xl/worksheets/sheet1.xml"] = ElementTree.tostring(sheet)
    with ZipFile(path, "w") as archive:
        for name, body in parts.items():
            archive.writestr(name, body)
    (error,) = verified(required_values_and_dates(path), path).proof_points()
    assert isinstance(error, TargetDefect) and error.actual == "#DIV/0!"
    reader = proof_text_reader({path.name: path})
    assert reader(path.name, error.source.locator) is None
    assert reader.excel_error(path.name, error.source.locator) == "#DIV/0!"
