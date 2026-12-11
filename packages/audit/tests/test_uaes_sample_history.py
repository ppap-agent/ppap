"""The change table and the delivery records have separate UAES requirements."""

from datetime import date

import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U11.checker import required_columns, required_values_and_dates
from audit.evidence import resolve
from audit.presets import preset_rule
from audit.proofs import ClauseProof, Met, NonEmptyExpect, RuleGap, ScopeDefect, TargetDefect, UnreadGap
from documents.original import Original
from docx import Document
from openpyxl import Workbook


def verified(result, target, **peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    rule_text = next(clause.text for clause in preset_rule("UAES", "U11").clauses if clause.id == result.clause_id)

    originals = {version: Original(version, path).snapshot for version, path in {target.name: target, **peers}.items()}

    def original_text(version, locator):
        observed = resolve(originals[version], locator)
        return "\n".join(observed.values) if observed.known else None

    checked = ProofChecker.verify_clause_proof(proof, target_version=target.name, allowed_versions={target.name, *peers}, rule_text=rule_text, text_reader=original_text)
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
        assert point.expect.blank_tokens == ((purpose,) if purpose else ())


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


def test_excel_error_that_stops_the_reader_is_an_unread_gap(tmp_path):
    path = history(tmp_path, "送样履历", [["批次", "数量", "日期", "目的", "更改状态"], ["B1", 3, "2020-01-01", "#N/A", "未设变"]])
    result = required_values_and_dates(path)
    (point,) = verified(result, path).proof_points()
    assert result.status == "UNABLE"
    assert isinstance(point, UnreadGap)
    assert point.point_id.endswith(":delivery-read")
