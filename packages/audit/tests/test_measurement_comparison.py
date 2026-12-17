"""MCMP:1 follows a piece and a dimension through a report, independent of header breaks."""

from dataclasses import replace

import pytest
from audit.checker_lib.uaes.measurement_comparison import comparison_tables
from audit.checkers.uaes.U02.checker import clause_1
from audit.kernel.measurement_comparison import prove_comparison
from audit.presets import preset_clause_text
from audit.proofs import ScopeDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook, load_workbook


def report(tmp_path, blocks, *, sides=("UAES", "供应商")):
    book = Workbook()
    sheet = book.active
    sheet.append(["测量比较报告", "F-PU-166 V02"])
    for block in blocks:
        if block is None:
            sheet.append(["结论"])
            continue
        serial, feature, left, right, *width = block
        sheet.append(["序号", "特性", "公差带", *([sides[0]] * len(left)), *([sides[1]] * len(right))])
        sheet.append([None, None, None, *left, *right])
        sheet.append([serial, feature, width[0] if width else 1, *left.values(), *right.values()])
    sheet.append(["供应商", "UAES技术中心", "UAES测量部门", "UAES供应商质量开发工程师"])
    sheet.append(["签字"])
    path = tmp_path / "comparison.xlsx"
    book.save(path)
    book.close()
    return path


def compare(path):
    return prove_comparison(comparison_tables(Original("report", path)), clause_1.obligations.criterion)


def block(*pieces, serial=1, feature="直径"):
    readings = dict.fromkeys(pieces, 10)
    return serial, feature, readings, readings


@pytest.mark.parametrize("by_side", [False, True])
def test_split_dimension_retains_original_locations_and_counts_distinct_pairs(tmp_path, by_side):
    left = {1: 10, 2: 10, 3: 10, 4: 10, 5: 10.21}
    right = dict.fromkeys(reversed(left), 10)
    if by_side:
        blocks = [(1, "直径", left, {}), (1, "直径", {}, right)]
        addresses = ("H4", "D7")
    else:
        blocks = [block(1, 2), (1, "直径", {3: 10, 4: 10, 5: 10.21}, {5: 10, 4: 10, 3: 10})]
        addresses = ("F7", "G7")
    proof = compare(report(tmp_path, blocks))
    assert proof.status == "PASS"
    assert "有效 5 对" in proof.notes[0]
    assert len(proof.notes) == 2 and "第5件" in proof.notes[1] and "共同查因" in proof.notes[1]
    assert all(address in proof.notes[1] for address in addresses)
    assert set(addresses) <= {getattr(source.locator, "cell", None) for source in proof.cited_sources()}


def test_shortage_across_blocks_is_one_confirmed_shortfall(tmp_path):
    proof = compare(report(tmp_path, [block(1, 2), block(3, 4)]))
    assert proof.status == "NG"
    (point,) = proof.proof_points()
    assert isinstance(point, ScopeDefect) and "4 件" in point.observation
    assert {"D3", "D6"} <= {source.locator.cell for source in point.sources}


@pytest.mark.parametrize("second", [[block(3, 4, 5, serial=2)], [block(3, 4, 5, feature="长度")], [None, block(3, 4, 5)]])
def test_different_dimensions_and_closed_reports_do_not_fill_each_others_samples(tmp_path, second):
    proof = compare(report(tmp_path, [block(1, 2), *second]))
    assert proof.status in {"NG", "UNABLE"}
    assert any(isinstance(point, (ScopeDefect, UnreadGap)) for point in proof.proof_points())


def test_repeated_piece_with_conflicting_readings_cannot_be_counted_twice(tmp_path):
    proof = compare(report(tmp_path, [block(1, 2, 3), (1, "直径", {3: 11, 4: 10, 5: 10}, {3: 10, 4: 10, 5: 10})]))
    assert proof.status == "UNABLE"
    assert "有效 4 对" in proof.notes[0]
    assert any(isinstance(point, UnreadGap) and "F4=10" in point.reason and "D7=11" in point.reason for point in proof.proof_points())


def test_confirmed_blank_and_unread_measurement_survive_together(tmp_path):
    proof = compare(report(tmp_path, [block(1, 2), (1, "直径", {3: 10, 4: 10, 5: 10}, {3: None, 4: "=1+2", 5: 10})]))
    assert proof.status == "NG"
    points = proof.proof_points()
    assert len(points) == 2
    assert any(isinstance(point, ScopeDefect) and "G7=空白" in point.observation for point in points)
    assert any(isinstance(point, UnreadGap) and "H7" in point.reason for point in points)


def test_inconsistent_width_does_not_hide_independent_blank_or_create_false_shortage(tmp_path):
    proof = compare(report(tmp_path, [(1, "直径", {1: 10, 2: 10}, {1: None, 2: 10.21}), (*block(3, 4, 5), 2)]))
    assert proof.status == "NG"
    points = proof.proof_points()
    (defect,) = [point for point in points if isinstance(point, ScopeDefect)]
    assert "F4=空白" in defect.observation
    assert any(isinstance(point, UnreadGap) and "公差" in point.reason for point in points)
    assert any("G4=10.21" in note and "共同查因" in note for note in proof.notes)


def test_distinct_piece_sets_cannot_establish_coverage_of_all_agreed_dimensions(tmp_path):
    proof = compare(report(tmp_path, [block(1, 2, 3, 4, 5), block(1, 2, 3, 4, 6, serial=2)]))
    assert proof.status == "UNABLE"
    assert "有效 10 对" in proof.notes[0]
    assert any(isinstance(point, UnreadGap) and "5" in point.reason and "6" in point.reason for point in proof.proof_points())


def test_missing_row_identity_cannot_establish_a_shortfall_in_other_blocks(tmp_path):
    proof = compare(report(tmp_path, [block(1, 2), block(3, 4, 5, serial=None)]))
    assert proof.status == "UNABLE"
    assert all(isinstance(point, UnreadGap) for point in proof.proof_points())


def test_unread_form_on_second_sheet_is_not_hidden_by_completed_first_sheet(tmp_path):
    path = report(tmp_path, [block(1, 2, 3, 4, 5)])
    book = load_workbook(path)
    sheet = book.create_sheet("另表")
    sheet.append(["测量比较报告 F-PU-166 V02"])
    book.save(path)
    book.close()
    proof = compare(path)
    assert proof.status == "UNABLE"
    assert "有效 5 对" in proof.notes[0]
    assert any(isinstance(point, UnreadGap) and any(source.locator.sheet == "另表" for source in point.sources) for point in proof.proof_points())


def test_reference_to_a_different_form_is_not_an_additional_measurement_sheet(tmp_path):
    path = report(tmp_path, [block(1, 2, 3, 4, 5)])
    book = load_workbook(path)
    book.create_sheet("说明").append(["填写方法请参见 F-PU-166 V02"])
    book.save(path)
    book.close()
    assert compare(path).status == "PASS"


@pytest.mark.parametrize("blocks", [[], [block(1, 2, 3, 4, 5)]])
def test_signed_explicit_template_without_recognizable_comparison_cannot_pass(tmp_path, monkeypatch, blocks):
    path = report(tmp_path, blocks, sides=("测量方甲", "测量方乙"))

    def signed(_item, fields, witness, **kwargs):
        for field in fields:
            locator = {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "A3" if not blocks else "A6", "fact": field, "observed_value": True, "coverage": "complete"}
            witness(locator, "签字", visual=True)
        return dict.fromkeys(fields, True)

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", signed)
    result = clause_1(path)
    assert result.status == "UNABLE", result.suggestions
    assert any(isinstance(point, UnreadGap) for point in result.proof.proof_points())
    assert "缺测" not in result.suggestions


def test_only_the_frozen_form_version_and_limits_govern_the_same_pairs(tmp_path):
    plan = clause_1.obligations.criterion
    text = preset_clause_text("UAES", "MCMP:1")
    assert plan.matches_rule(text)
    assert not plan.matches_rule(text + "\n零件重测时可免查因。")
    assert not plan.matches_rule(text.replace("双方各至少测量 5 件", "双方合计至少测量 5 件"))
    assert not plan.matches_rule(text.split("使用联电")[0])
    assert not plan.matches_rule(text.replace("大于 20%", "大于 25%"))
    path = report(tmp_path, [(1, "直径", {1: 10, 2: 10, 3: 10, 4: 10, 5: 10.21}, dict.fromkeys(range(1, 6), 10))])
    tables = comparison_tables(Original("report", path))
    assert "共同查因" in prove_comparison(tables, plan).notes[1]
    for old, new, revised in [
        ("20%", "25%", replace(plan, maximum_percent=25)),
        ("5 件", "6 件", replace(plan, minimum=6)),
        ("V02", "V03", replace(plan, revision=3)),
    ]:
        updated = text.replace(old, new)
        assert not plan.matches_rule(updated)
        assert revised.matches_rule(updated)
        assert not revised.matches_rule(text)
    assert "共同查因" not in prove_comparison(tables, replace(plan, maximum_percent=25)).notes[1]
    assert prove_comparison(tables, replace(plan, minimum=6)).status == "NG"
    assert prove_comparison(tables, replace(plan, revision=3)).status == "UNABLE"


def test_four_printed_roles_require_four_distinct_signature_fields():
    plan = clause_1.obligations.criterion
    with pytest.raises(ValueError):
        replace(plan, roles=("供应商", "UAES 技术中心", "UAES技术中心", "UAES 供应商质量开发工程师"))
