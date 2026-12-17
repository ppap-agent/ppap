"""NIO shard B (N06 DVP&R, N07 DV/PV report, N11 checking fixture, N12 tooling): every clause returns a proof the host accepts."""

from __future__ import annotations

from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.checker_lib.nio import proof_shard_b as shard
from audit.checkers.nio.N06 import checker as n06
from audit.checkers.nio.N07 import checker as n07
from audit.checkers.nio.N11 import checker as n11
from audit.checkers.nio.N12 import checker as n12
from audit.clauses import Clause
from audit.contracts import AuditResultItem, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.presets import preset_clause_text
from audit.proofs import BlockedGap, ScopeDefect
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook
from openpyxl.drawing.image import Image
from openpyxl.drawing.spreadsheet_drawing import AbsoluteAnchor
from openpyxl.drawing.xdr import XDRPoint2D, XDRPositiveSize2D
from PIL import Image as PilImage


def picture() -> Image:
    data = BytesIO()
    PilImage.new("RGB", (4, 4), "red").save(data, format="PNG")
    data.seek(0)
    return Image(data)


def unplaced_picture() -> Image:
    """A picture with an absolute position: it has no cell it sits in."""
    image = picture()
    image.anchor = AbsoluteAnchor(pos=XDRPoint2D(0, 0), ext=XDRPositiveSize2D(100, 100))
    return image


def run(check: Clause, workbook: Workbook | Path, tmp_path: Path, name: str = "target.xlsx") -> AuditResultItem:
    """Run one clause over a saved original and make the host verify the proof it returns."""
    if isinstance(workbook, Workbook):
        path = tmp_path / name
        workbook.save(path)
        workbook.close()
    else:
        path = workbook
    batch = GroupContextInput()
    item = check(Original("target", path), batch)
    if item.proof is not None:
        checked = ProofChecker.verify_clause_proof(
            item.proof,
            target_version="target",
            allowed_versions={"target"},
            rule_text=preset_clause_text("蔚来", check.identifier),
            text_reader=_proof_text_reader({"target": path}, group=batch),
            field_criteria=check.criteria_at(batch.audit_at),
        )
        assert checked.ok, (check.identifier, checked.errors)
    return item


# ── frozen text guards ────────────────────────────────────────────────────────────────────────────


def test_quotes_are_verbatim_passages_of_the_frozen_rules() -> None:
    frozen = {row["id"]: row["rule_to_check"] for leaf in ("N06", "N07", "N11", "N12") for row in leaf_rules("蔚来", leaf)["rules"]}
    assert len(frozen) == 22
    for clause_id, quotes in shard.QUOTES.items():
        text = frozen[clause_id]
        assert quotes.rule and all(quote in text for group in (quotes.rule, quotes.column, quotes.rows, quotes.sheet) for quote in group), clause_id


def test_every_leaf_declares_each_of_its_clauses_over_the_standard_formats() -> None:
    expected = {n06: 7, n07: 6, n11: 3, n12: 6}
    for module, count in expected.items():
        declared = [value for value in vars(module).values() if isinstance(value, Clause)]
        assert len(declared) == count
        assert all(item.formats == {".xlsx", ".xls", ".xlsm", ".pdf"} for item in declared)


# ── N06 DVP&R ─────────────────────────────────────────────────────────────────────────────────────

DVPR_HEADER = [
    "序号", "试验项目", "试验要求", "试验标准/方法", "试验类型", "完成节点", "试验地点", "数量", "状态", "外观属性",
    "计划开始", "计划结束", "试验实际开始日期", "试验实际结束日期", "实际试验结果", "试验报告编号",
]  # fmt: skip


def dvpr_row(serial: Any = 1, **changes: Any) -> list[Any]:
    base = {
        "序号": serial, "试验项目": "盐雾", "试验要求": "96h", "试验标准/方法": "GB/T 1", "试验类型": "PV", "完成节点": "OTS", "试验地点": "实验室", "数量": 3, "状态": "硬模件",
        "外观属性": "A", "计划开始": date(2024, 1, 5), "计划结束": date(2024, 2, 5), "试验实际开始日期": date(2024, 2, 6), "试验实际结束日期": date(2024, 3, 1),
        "实际试验结果": "合格", "试验报告编号": "R-001",
    }  # fmt: skip
    return [{**base, **changes}[name] for name in DVPR_HEADER]


def dvpr_workbook(*rows: list[Any], title: str = "DVP&R", head: bool = True) -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    if head:
        sheet["A2"], sheet["C2"], sheet["E2"] = "版本号", "修订日期", "修订部门/姓名"
        sheet["A3"], sheet["C3"], sheet["E3"] = "V1.0", "2024-01-05", "质量部/张三"
        sheet["A4"], sheet["B4"], sheet["C4"], sheet["D4"] = "零件/总成名称", "扰流板", "适用车型", "ES6"
        sheet["E4"], sheet["F4"], sheet["G4"], sheet["H4"] = "零件/总成编号", "P-001", "供应商名称", "供应商A"
    for index, value in enumerate(DVPR_HEADER, 1):
        sheet.cell(6, index, value)
    sheet.cell(7, 1, "一、可靠性试验")
    for offset, row in enumerate(rows):
        for index, value in enumerate(row, 1):
            sheet.cell(8 + offset, index, value)
    sheet.cell(8 + len(rows), 1, "职责说明")
    return workbook


@pytest.mark.parametrize("clause_fn", [n06.clause_2, n06.clause_3, n06.clause_4, n06.clause_5, n06.clause_6, n06.clause_7])
def test_n06_table_clauses_pass_on_a_complete_report(tmp_path, clause_fn):
    item = run(clause_fn, dvpr_workbook(dvpr_row(1), dvpr_row("1.1"), dvpr_row(2, 试验类型="DV", 状态="软模件")), tmp_path)

    assert item.status == "PASS", item.suggestions
    assert item.proof is not None and item.proof.status == "PASS"


def test_n06_1_header_fields_below_and_right_of_their_labels(tmp_path):
    assert run(n06.clause_1, dvpr_workbook(dvpr_row()), tmp_path).status == "PASS"

    workbook = dvpr_workbook(dvpr_row())
    workbook.active["A3"] = None
    workbook.active["H4"] = "/"
    item = run(n06.clause_1, workbook, tmp_path)
    assert item.status == "NG"
    assert "版本号" in item.suggestions and "供应商名称" in item.suggestions


def test_n06_1_a_field_that_is_absent_is_a_defect_and_first_sheet_with_the_field_wins(tmp_path):
    workbook = dvpr_workbook(dvpr_row())
    workbook.active["G4"] = None
    workbook.active["H4"] = None
    assert run(n06.clause_1, workbook, tmp_path).status == "NG"

    second = dvpr_workbook(dvpr_row(), title="试验项目2")
    workbook = dvpr_workbook(dvpr_row())
    workbook.active["G4"], workbook.active["H4"] = None, None
    extra = workbook.create_sheet("DVP&R-补充")
    extra["A1"], extra["B1"] = "供应商名称", "供应商B"
    second.close()
    assert run(n06.clause_1, workbook, tmp_path).status == "PASS"


def test_n06_without_a_dvpr_sheet_or_rows_is_ng(tmp_path):
    other = Workbook()
    other.active.title = "封面"
    other.active["A1"] = "无关内容"
    assert run(n06.clause_1, other, tmp_path, "no-sheet-1.xlsx").status == "NG"
    dependent = run(n06.clause_2, other, tmp_path)
    (gap,) = dependent.proof.proof_points()
    assert dependent.status == "UNABLE" and isinstance(gap, BlockedGap) and gap.dependency_clause_id == "N06:1"
    assert run(n06.clause_2, dvpr_workbook(), tmp_path, "empty.xlsx").status == "NG"


def test_n06_sheet_without_a_name_is_found_by_two_header_words(tmp_path):
    item = run(n06.clause_7, dvpr_workbook(dvpr_row(), title="Sheet1"), tmp_path)

    assert item.status == "PASS"


def test_n06_2_blank_is_empty_but_slash_and_na_are_written(tmp_path):
    workbook = dvpr_workbook(dvpr_row(1, 试验要求="/", 试验地点="NA"), dvpr_row(2, 试验项目=None), dvpr_row(3, 外观属性="  "))

    item = run(n06.clause_2, workbook, tmp_path)

    assert item.status == "NG"
    assert "试验项目" in item.suggestions and "外观属性" in item.suggestions
    assert "试验要求" not in item.suggestions and "试验地点" not in item.suggestions


def test_n06_2_missing_column_and_group_rows_and_responsibility_stop(tmp_path):
    workbook = dvpr_workbook(dvpr_row(1))
    workbook.active["J6"] = None
    assert run(n06.clause_2, workbook, tmp_path).status == "NG"

    workbook = dvpr_workbook(dvpr_row(1))
    # Rows after “职责说明” and group titles are not test items.
    workbook.active.cell(10, 1).value = 9
    assert run(n06.clause_2, workbook, tmp_path, "tail.xlsx").status == "PASS"


def test_n06_serial_merged_vertically_makes_every_row_a_test_item(tmp_path):
    workbook = dvpr_workbook(dvpr_row(1), dvpr_row(None, 试验项目=None))
    workbook.active.merge_cells("A8:A9")

    item = run(n06.clause_2, workbook, tmp_path)

    assert item.status == "NG"
    assert "试验项目" in item.suggestions


@pytest.mark.parametrize(("state", "expected"), [("硬模件", "PASS"), (" 硬 模件 ", "PASS"), ("软模件", "NG"), (None, "NG")])
def test_n06_3_pv_rows_need_hard_tooling_and_other_rows_are_not_checked(tmp_path, state, expected):
    workbook = dvpr_workbook(dvpr_row(1, 试验类型="pv", 状态=state), dvpr_row(2, 试验类型="DV", 状态="软模件"), dvpr_row(3, 试验类型="PV试验", 状态="样件"))

    assert run(n06.clause_3, workbook, tmp_path).status == expected


def test_n06_3_rows_without_any_pv_pass_and_a_missing_column_fails(tmp_path):
    assert run(n06.clause_3, dvpr_workbook(dvpr_row(1, 试验类型="DV", 状态="软模件")), tmp_path).status == "PASS"
    workbook = dvpr_workbook(dvpr_row(1))
    workbook.active["I6"] = None
    owner = run(n06.clause_2, workbook, tmp_path, "nostate-owner.xlsx")
    dependent = run(n06.clause_3, workbook, tmp_path, "nostate.xlsx")
    assert owner.status == "NG" and isinstance(owner.proof.proof_points()[0], ScopeDefect)
    (gap,) = dependent.proof.proof_points()
    assert dependent.status == "UNABLE" and isinstance(gap, BlockedGap) and gap.dependency_clause_id == "N06:2"


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (date(2024, 1, 5), date(2024, 1, 6), "PASS"),
        ("2024/1/5", "2024年1月6日", "PASS"),
        ("2024.1.5", "2024-01-06", "PASS"),
        (date(2024, 1, 5), date(2024, 1, 5), "NG"),
        (date(2024, 2, 5), date(2024, 1, 6), "NG"),
        (None, date(2024, 1, 6), "NG"),
        ("NA", date(2024, 1, 6), "NG"),
        ("下月", date(2024, 1, 6), "NG"),
        (date(2024, 1, 5), "/", "NG"),
    ],
)
def test_n06_4_plan_start_must_be_a_recognised_date_strictly_before_the_end(tmp_path, start, end, expected):
    item = run(n06.clause_4, dvpr_workbook(dvpr_row(1, 计划开始=start, 计划结束=end)), tmp_path)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [(date(2024, 2, 6), date(2024, 3, 1), "PASS"), (date(2024, 2, 6), date(2024, 2, 6), "NG"), (None, None, "NG"), (date(2024, 2, 6), None, "NG")],
)
def test_n06_5_actual_dates_must_exist_and_be_ordered(tmp_path, start, end, expected):
    workbook = dvpr_workbook(dvpr_row(1, 试验实际开始日期=start, 试验实际结束日期=end))

    assert run(n06.clause_5, workbook, tmp_path).status == expected


@pytest.mark.parametrize(("result", "expected"), [("合格", "PASS"), ("视同", "PASS"), ("偏差认可", "PASS"), (" 合 格 ", "PASS"), ("不合格", "NG"), ("合格（见报告）", "NG"), (None, "NG")])
def test_n06_6_result_must_be_one_of_the_three_values(tmp_path, result, expected):
    assert run(n06.clause_6, dvpr_workbook(dvpr_row(1, 实际试验结果=result)), tmp_path).status == expected


def test_n06_6_and_7_accept_the_alternative_column_names(tmp_path):
    workbook = dvpr_workbook(dvpr_row(1))
    workbook.active["O6"], workbook.active["P6"] = "试验结果", "报告编号"
    assert run(n06.clause_6, workbook, tmp_path).status == "PASS"
    assert run(n06.clause_7, workbook, tmp_path, "alt.xlsx").status == "PASS"


@pytest.mark.parametrize(("number", "expected"), [("R-001", "PASS"), (0, "PASS"), ("/", "NG"), ("NA", "NG"), (None, "NG")])
def test_n06_7_report_number_must_be_written(tmp_path, number, expected):
    assert run(n06.clause_7, dvpr_workbook(dvpr_row(1, 试验报告编号=number)), tmp_path).status == expected


def test_n06_an_error_cell_is_unable_not_a_defect(tmp_path):
    workbook = dvpr_workbook(dvpr_row(1))
    workbook.active["P8"] = "#REF!"
    workbook.active["P8"].data_type = "e"

    item = run(n06.clause_7, workbook, tmp_path)

    assert item.status == "UNABLE"


# ── N07 DV/PV 试验报告 ────────────────────────────────────────────────────────────────────────────

DPVR_HEADER = ["序号", "试验报告编号", "试验类型", "实际试验结果", "试验前图片", "试验中图片", "试验后图片", "试验样本描述"]


def dpvr_workbook(*rows: list[Any], title: str = "DPVR试验报告", top: list[tuple[str, Any]] | None = None, header_row: int = 4) -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for offset, (label, value) in enumerate(top or ()):
        sheet.cell(1 + offset, 1, label)
        sheet.cell(1 + offset, 2, value)
    for index, value in enumerate(DPVR_HEADER, 1):
        sheet.cell(header_row, index, value)
    for offset, row in enumerate(rows):
        for index, value in enumerate(row, 1):
            sheet.cell(header_row + 1 + offset, index, value)
    return workbook


def dpvr_row(serial: Any = 1, **changes: Any) -> list[Any]:
    base = {"序号": serial, "试验报告编号": "R-001", "试验类型": "DV", "实际试验结果": "合格", "试验前图片": "见图", "试验中图片": "见图", "试验后图片": "见图", "试验样本描述": "3件"}
    return [{**base, **changes}[name] for name in DPVR_HEADER]


@pytest.mark.parametrize("clause_fn", [n07.clause_1, n07.clause_2, n07.clause_3, n07.clause_6])
def test_n07_table_clauses_pass_on_a_complete_report(tmp_path, clause_fn):
    item = run(clause_fn, dpvr_workbook(dpvr_row(1), dpvr_row(2, 试验类型="PV阶段", 实际试验结果="pass")), tmp_path)

    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(
    ("number", "expected"),
    [("R-001", "PASS"), (None, "NG"), ("/", "NG"), ("NA", "NG"), ("报告编号", "NG"), ("编号", "NG")],
)
def test_n07_1_item_table_number_must_be_a_number_not_a_label(tmp_path, number, expected):
    assert run(n07.clause_1, dpvr_workbook(dpvr_row(1, 试验报告编号=number)), tmp_path).status == expected


@pytest.mark.parametrize(("value", "expected"), [("RPT-77", "PASS"), (None, "NG"), ("/", "NG"), ("编号", "NG")])
def test_n07_1_a_number_field_above_the_table_decides_without_the_item_table(tmp_path, value, expected):
    workbook = dpvr_workbook(top=[("报告编号", value)])

    assert run(n07.clause_1, workbook, tmp_path).status == expected


def test_n07_1_inline_number_label(tmp_path):
    workbook = dpvr_workbook(dpvr_row(1, 试验报告编号=None))
    workbook.active["A1"] = "Report No: X-12"

    assert run(n07.clause_1, workbook, tmp_path).status == "PASS"


def test_n07_1_without_a_field_or_test_rows_is_ng(tmp_path):
    assert run(n07.clause_1, dpvr_workbook(), tmp_path).status == "NG"


@pytest.mark.parametrize(
    ("conclusion", "expected"),
    [("合格", "PASS"), ("符合", "PASS"), ("通过", "PASS"), (" P ", "PASS"), ("Pass", "PASS"), ("F", "NG"), ("不符合", "NG"), ("基本符合", "NG"), ("合格，详见附件", "NG"), (None, "NG")],
)
def test_n07_2_conclusion_must_be_exactly_one_of_the_words(tmp_path, conclusion, expected):
    assert run(n07.clause_2, dpvr_workbook(dpvr_row(1, 实际试验结果=conclusion)), tmp_path).status == expected


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("DV", "PASS"), ("pv", "PASS"), ("DV测试", "PASS"), (" PV 阶段", "PASS"), ("DV试验", "NG"), ("PR", "NG"), (None, "NG")],
)
def test_n07_3_test_type_is_dv_or_pv(tmp_path, kind, expected):
    assert run(n07.clause_3, dpvr_workbook(dpvr_row(1, 试验类型=kind)), tmp_path).status == expected


def test_n07_3_a_stage_column_counts_as_the_test_type(tmp_path):
    workbook = dpvr_workbook(dpvr_row(1))
    workbook.active["C4"] = "试验阶段"

    assert run(n07.clause_3, workbook, tmp_path).status == "PASS"


@pytest.mark.parametrize(("seal", "expected"), [(True, "PASS"), (False, "NG")])
def test_n07_4_any_sheet_with_a_seal_passes(tmp_path, monkeypatch, seal, expected):
    monkeypatch.setattr("documents.images.detectors.detect_seal", lambda image: seal)
    workbook = dpvr_workbook(dpvr_row(1))
    workbook.active.add_image(picture(), "J2")

    assert run(n07.clause_4, workbook, tmp_path).status == expected


def test_n07_4_no_pictures_is_ng_and_a_detector_failure_is_unable(tmp_path, monkeypatch):
    assert run(n07.clause_4, dpvr_workbook(dpvr_row(1)), tmp_path).status == "NG"

    def broken(image):
        raise RuntimeError("cv")

    monkeypatch.setattr("documents.images.detectors.detect_seal", broken)
    workbook = dpvr_workbook(dpvr_row(1))
    workbook.active.add_image(picture(), "J2")
    assert run(n07.clause_4, workbook, tmp_path, "broken.xlsx").status == "UNABLE"


@pytest.mark.parametrize(
    ("anchors", "expected"),
    [(("E5", "F5", "G5"), "PASS"), (("E5", "F5"), "NG"), ((), "NG"), (("Z30",), "NG")],
    ids=["all-phases", "phase-missing", "text-only", "elsewhere"],
)
def test_n07_5_each_phase_needs_a_picture_in_its_own_column(tmp_path, anchors, expected):
    workbook = dpvr_workbook(dpvr_row(1))
    for anchor in anchors:
        workbook.active.add_image(picture(), anchor)

    item = run(n07.clause_5, workbook, tmp_path)

    assert item.status == expected, item.suggestions


def test_n07_5_each_sheet_must_satisfy_and_unplaced_pictures_are_unable(tmp_path):
    workbook = dpvr_workbook(dpvr_row(1))
    for anchor in ("E5", "F5", "G5"):
        workbook.active.add_image(picture(), anchor)
    second = workbook.create_sheet("检测报告2")
    for index, value in enumerate(DPVR_HEADER, 1):
        second.cell(1, index, value)
    for index, value in enumerate(dpvr_row(1), 1):
        second.cell(2, index, value)
    assert run(n07.clause_5, workbook, tmp_path).status == "NG"

    loose = dpvr_workbook(dpvr_row(1))
    loose.active.add_image(unplaced_picture())
    assert run(n07.clause_5, loose, tmp_path, "loose.xlsx").status == "UNABLE"


@pytest.mark.parametrize(
    ("value", "expected"),
    [("3件", "PASS"), (3, "PASS"), (None, "NG"), ("/", "NG"), ("NA", "NG"), ("详见附件", "NG"), ("见附页第3页", "PASS"), ("样品数量", "NG"), ("试验样本描述", "NG")],
)
def test_n07_6_sample_quantity_must_be_written(tmp_path, value, expected):
    assert run(n07.clause_6, dpvr_workbook(dpvr_row(1, 试验样本描述=value)), tmp_path).status == expected


def test_n07_6_quantity_column_is_the_fallback_and_without_any_is_ng(tmp_path):
    workbook = dpvr_workbook(dpvr_row(1))
    workbook.active["H4"] = "数量"
    assert run(n07.clause_6, workbook, tmp_path).status == "PASS"
    workbook.active["H4"] = "备注"
    assert run(n07.clause_6, workbook, tmp_path, "nocolumn.xlsx").status == "NG"


def test_n07_sheet_found_by_header_words_when_no_name_matches(tmp_path):
    assert run(n07.clause_2, dpvr_workbook(dpvr_row(1), title="Sheet1"), tmp_path).status == "PASS"
    other = Workbook()
    other.active.title = "封面"
    assert run(n07.clause_2, other, tmp_path, "cover.xlsx").status == "NG"


# ── N11 检具验收报告 ──────────────────────────────────────────────────────────────────────────────


def fixture_workbook() -> Workbook:
    workbook = Workbook()
    report = workbook.active
    report.title = "检具认可报告"
    labels = ("零件号", "零件名", "G.D&T图号", "产品图纸更改级别", "总成号", "年型", "设计方", "制造方", "检具号", "三坐标检测机构", "日期 Date:")
    for row, label in enumerate(labels, 1):
        report.cell(row, 1, label)
        report.cell(row, 2, f"值{row}")
    report["A12"], report["B12"] = "检具认可负责人", "张三"
    report["A20"], report["B20"] = "1. 所附文件 Attachment", "状态"
    report["A21"], report["B21"] = "三坐标检测报告", "合格"
    report["A30"] = "2. 结论 Conclusion"
    report["A31"] = "（认可状态及后续是否有行动措施）OK"
    fixture_list = workbook.create_sheet("W04项目检具清单")
    fixture_list["A1"] = "W04项目检具清单"
    fixture_list.append(["序号", "零件号", "零件名称", "检具号", "检具名称", "检具数量", "备注"])
    fixture_list.append([1, "P-1", "零件", "G-1", "检具", 1])
    return workbook


def test_n11_1_complete_report_and_list_pass(tmp_path):
    item = run(n11.clause_1, fixture_workbook(), tmp_path)

    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(
    ("edit", "needle"),
    [
        (lambda wb: wb["检具认可报告"].__setitem__("B3", None), "G.D&T图号"),
        (lambda wb: wb["检具认可报告"].__setitem__("A9", None), "检具号"),
        (lambda wb: wb["检具认可报告"].__setitem__("B11", None), "日期"),
        (lambda wb: wb["检具认可报告"].__setitem__("B21", None), "的状态"),
        (lambda wb: wb["检具认可报告"].__setitem__("A31", "（认可状态及后续是否有行动措施）"), "结论"),
        (lambda wb: wb["检具认可报告"].__setitem__("A31", "NA"), "结论"),
        (lambda wb: wb["W04项目检具清单"].__setitem__("C3", None), "零件名称"),
        (lambda wb: wb["W04项目检具清单"].__setitem__("F2", None), ""),
    ],
    ids=["empty-field", "absent-label", "empty-date", "empty-status", "template-conclusion", "na-conclusion", "list-cell", "list-header"],
)
def test_n11_1_a_defect_in_the_report_or_the_list_is_ng(tmp_path, edit, needle):
    workbook = fixture_workbook()
    edit(workbook)

    item = run(n11.clause_1, workbook, tmp_path)

    assert item.status == "NG"
    assert needle in item.suggestions


def test_n11_1_slash_and_na_count_as_content_and_unnumbered_rows_are_skipped(tmp_path):
    workbook = fixture_workbook()
    workbook["检具认可报告"]["B2"] = "/"
    workbook["检具认可报告"]["B3"] = "NA"
    workbook["W04项目检具清单"].append([None, None, None, None, None, None, None])
    workbook["W04项目检具清单"].append([None, "孤立零件号", None, None, None, None, None])

    assert run(n11.clause_1, workbook, tmp_path).status == "PASS"


@pytest.mark.parametrize(
    ("responsible", "expected"),
    [("named-narrative", "PASS"), ("label-only", "NG"), ("empty-dedicated-field", "NG")],
)
def test_n11_1_responsible_person_narrative_cannot_replace_an_explicit_empty_field(tmp_path, responsible, expected):
    workbook = fixture_workbook()
    report = workbook["检具认可报告"]
    report["B12"] = None
    narrative = "采购技术中心检具负责人 张三 于 2026年3月17日完成核查"
    if responsible == "empty-dedicated-field":
        report["A13"] = narrative
    else:
        report["A12"] = narrative if responsible == "named-narrative" else "采购技术中心检具负责人"

    assert run(n11.clause_1, workbook, tmp_path).status == expected


def test_n11_1_missing_duplicate_and_guide_sheets(tmp_path):
    workbook = fixture_workbook()
    del workbook["W04项目检具清单"]
    assert run(n11.clause_1, workbook, tmp_path).status == "NG"

    workbook = fixture_workbook()
    workbook.create_sheet("检具清单副本")
    assert run(n11.clause_1, workbook, tmp_path, "dup.xlsx").status == "NG"

    workbook = fixture_workbook()
    workbook.create_sheet("检具清单填写指南")
    assert run(n11.clause_1, workbook, tmp_path, "guide.xlsx").status == "PASS"


def test_n11_sheets_are_found_by_table_header_when_no_name_matches(tmp_path):
    workbook = fixture_workbook()
    workbook["检具认可报告"].title = "报告"
    workbook["W04项目检具清单"].title = "清单"
    assert run(n11.clause_1, workbook, tmp_path).status == "PASS"

    partial = fixture_workbook()
    del partial["W04项目检具清单"]
    report = partial["检具认可报告"]
    report.title = "Sheet2"
    report["A14"], report["B14"] = "零件号", "零件名称"
    assert run(n11.clause_1, partial, tmp_path, "partial.xlsx").status == "NG"


@pytest.mark.parametrize(
    ("title", "expected"),
    [("W04项目检具清单", "PASS"), ("蔚来ES6 AB12项目检具清单", "PASS"), ("项目检具清单", "NG"), ("W04检具清单", "NG"), ("WXYZ项目检具清单", "NG")],
)
def test_n11_2_title_prefix_is_a_model_code(tmp_path, title, expected):
    workbook = fixture_workbook()
    workbook["W04项目检具清单"]["A1"] = title

    item = run(n11.clause_2, workbook, tmp_path)

    assert item.status == expected, item.suggestions


def test_n11_2_model_code_in_a_neighbouring_cell_and_no_list_sheet(tmp_path):
    workbook = fixture_workbook()
    sheet = workbook["W04项目检具清单"]
    sheet["A1"], sheet["B1"] = "W04", "项目检具清单"
    assert run(n11.clause_2, workbook, tmp_path).status == "PASS"
    del workbook["W04项目检具清单"]
    assert run(n11.clause_2, workbook, tmp_path, "nolist.xlsx").status == "NG"


def test_n11_3_no_failed_attachment_passes_without_a_conclusion(tmp_path):
    workbook = fixture_workbook()
    workbook["检具认可报告"]["A31"] = None

    assert run(n11.clause_3, workbook, tmp_path).status == "PASS"


@pytest.mark.parametrize(
    ("status", "conclusion", "expected"), [("不合格（√）", "NA", "PASS"), ("不合格（√）", None, "NG"), ("未完成✔", "（认可状态及后续是否有行动措施）", "NG"), ("不合格（ ）", None, "PASS")]
)
def test_n11_3_a_failed_attachment_needs_a_conclusion(tmp_path, status, conclusion, expected):
    workbook = fixture_workbook()
    workbook["检具认可报告"]["B21"] = status
    workbook["检具认可报告"]["A31"] = conclusion

    item = run(n11.clause_3, workbook, tmp_path)

    assert item.status == expected, item.suggestions


def test_n11_3_the_formal_conclusion_not_an_earlier_mention_and_a_missing_attachment_area(tmp_path):
    workbook = Workbook()
    report = workbook.active
    report.title = "检具认可报告"
    report["B16"] = "核查情况及认可结论见下表："
    report["B17"] = "1. 所附文件 Attachment"
    report["B18"], report["C18"] = "(1).三坐标检测报告", "无（ ）/合格（ ）/不合格（√）"
    report["B27"] = "备注Remark"
    report["B34"], report["B35"] = "2. 结 论 Conclusion", "（认可状态及后续是否有行动措施）"
    assert run(n11.clause_3, workbook, tmp_path).status == "NG"

    bare = Workbook()
    bare.active.title = "检具认可报告"
    bare.active["A1"] = "无附件"
    assert run(n11.clause_3, bare, tmp_path, "bare.xlsx").status == "NG"


def write_pdf(path: Path, text: str) -> Path:
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 60), text, fontname="china-s", fontsize=14)
        document.save(path)
    return path


@pytest.fixture
def conversion_failed(monkeypatch):
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=False))


@pytest.mark.parametrize("text", ["待填写表格", "项目检具清单", "检具认可报告"])
def test_n11_1_pdf_without_a_conversion_reads_complete_text_for_missing_sections(tmp_path, conversion_failed, text):
    item = run(n11.clause_1, write_pdf(tmp_path / "fixture.pdf", text), tmp_path)

    assert item.status == "NG"
    assert "缺少必要部分" in item.suggestions


@pytest.mark.parametrize(("text", "missing"), [("项目检具清单", "检具认可报告"), ("检具认可报告", "所附文件")])
def test_n11_3_pdf_missing_logic_sections_is_a_business_failure(tmp_path, conversion_failed, text, missing):
    item = run(n11.clause_3, write_pdf(tmp_path / "fixture.pdf", text), tmp_path)

    assert item.status == "NG"
    assert missing in item.suggestions


def test_n11_pdf_with_every_section_but_no_graphic_facts_is_unable(tmp_path, conversion_failed, monkeypatch):
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.can_observe_images", lambda: False)
    monkeypatch.setattr("documents.ai.run_json", lambda *args, **kwargs: pytest.fail("the model must not give a verdict"))
    path = write_pdf(tmp_path / "fixture.pdf", "检具认可报告\n所附文件\n不合格\n结论")

    item = run(n11.clause_3, path, tmp_path)

    assert item.status == "UNABLE"


@pytest.mark.parametrize("content", [None, b"", b"not a PDF"], ids=["missing", "empty", "corrupt"])
def test_n11_unreadable_pdf_is_an_execution_error(tmp_path, conversion_failed, content):
    path = tmp_path / "fixture.pdf"
    if content is not None:
        path.write_bytes(content)

    for check in (n11.clause_1, n11.clause_3):
        assert check(Original("target", path)).status == "ERR"


def test_n11_2_pdf_whose_table_is_not_confirmed_is_unable(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=False, diagnostics={"error_code": "ocr_table_unconfirmed"}),
    )
    path = write_pdf(tmp_path / "fixture.pdf", "项目检具清单")

    item = run(n11.clause_2, path, tmp_path)

    assert item.status == "UNABLE"


@pytest.mark.parametrize(("title", "expected"), [("W04项目检具清单", "PASS"), ("项目检具清单 W04", "UNABLE")])
def test_n11_pdf_title_must_match_the_original(tmp_path, converted, native_table_pdf, title, expected):
    path = tmp_path / "fixture.pdf"
    converted["workbook"] = fixture_workbook
    converted["cell_regions"] = {1: native_table_pdf(path, [[title], ["序号", "零件号"]])}
    item = run(n11.clause_2, path, tmp_path)
    assert item.status == expected
    assert item.proof is not None


# ── N12 模具验收报告 ──────────────────────────────────────────────────────────────────────────────

TOOLING_LABELS = list(shard.TOOLING_COLUMNS)
TOOLING_FIRST = TOOLING_LABELS.index("工艺类型")


def tooling_row(process: Any = "注塑", **changes: Any) -> list[Any]:
    values: dict[str, Any] = {label: "是" for label in shard.TOOLING_FILLED}
    values.update(
        {"工艺类型": process, "一级分总成零件名称": "扰流板", "分总成组件或分序模具名称": "上盖", "模具制造供应商": "供应商A", "模具存放地点": "合肥", "模具设计尺寸": "100×200×300", "实物确认": "有"}
    )
    values.update(changes)
    return [values.get(label) for label in TOOLING_LABELS]


def tooling_workbook(*rows: list[Any], signature: str = "张三", title: str = "模具验收报告") -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    sheet["A1"], sheet["D1"] = "零件供应商名称(Supplier name)", "供应商A"
    sheet["A2"], sheet["D2"] = "提交日期(Submit date)", "2024-05-01"
    for index, label in enumerate(TOOLING_LABELS, 1):
        sheet.cell(5, index, label if label not in {"模具分供方及实物VS 数据&标准验收"} else "模具分供方及实物VS 数据&标准验收")
    for offset, row in enumerate(rows):
        for index, value in enumerate(row, 1):
            sheet.cell(6 + offset, index, value)
    end = 6 + len(rows) + 1
    sheet.cell(end, 1, "编制Edit：")
    sheet.cell(end, 2, signature)
    sheet.cell(end, 5, "审核Check：")
    sheet.cell(end, 6, signature)
    return workbook


@pytest.mark.parametrize("clause_fn", [n12.clause_1, n12.clause_2, n12.clause_3, n12.clause_5, n12.clause_6])
def test_n12_text_clauses_pass_on_a_complete_report(tmp_path, clause_fn):
    item = run(clause_fn, tooling_workbook(tooling_row("注塑"), tooling_row("冲压")), tmp_path)

    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [("供应商A", "2024-05-01", "PASS"), (None, "2024-05-01", "NG"), ("供应商A", None, "NG"), ("/", "/", "PASS")],
)
def test_n12_1_supplier_and_submit_date_must_have_content(tmp_path, a, b, expected):
    workbook = tooling_workbook(tooling_row())
    workbook.active["D1"], workbook.active["D2"] = a, b

    assert run(n12.clause_1, workbook, tmp_path).status == expected


def test_n12_1_reach_is_four_and_three_cells(tmp_path):
    # The labels sit in column A: the supplier name may be 4 cells to the right (E), the submit date 3 (D).
    workbook = tooling_workbook(tooling_row())
    workbook.active["D1"].value, workbook.active["E1"] = None, "第四格"
    workbook.active["D2"] = "第三格"
    assert run(n12.clause_1, workbook, tmp_path).status == "PASS"
    workbook.active["E1"].value, workbook.active["F1"] = None, "第五格"
    assert run(n12.clause_1, workbook, tmp_path, "far-name.xlsx").status == "NG"
    workbook.active["E1"] = "第四格"
    workbook.active["F1"].value = None
    workbook.active["D2"].value, workbook.active["E2"] = None, "第四格"
    assert run(n12.clause_1, workbook, tmp_path, "far-date.xlsx").status == "NG"


def test_n12_hidden_and_change_sheets_do_not_count_and_missing_sheet_is_ng(tmp_path):
    workbook = tooling_workbook(tooling_row())
    workbook.create_sheet("其他")
    workbook.active.sheet_state = "hidden"
    assert run(n12.clause_2, workbook, tmp_path).status == "NG"

    workbook = tooling_workbook(tooling_row(), title="模具验收报告变更")
    assert run(n12.clause_2, workbook, tmp_path, "change.xlsx").status == "NG"

    workbook = tooling_workbook(tooling_row(), title="模具验收文件")
    assert run(n12.clause_2, workbook, tmp_path, "file.xlsx").status == "PASS"

    workbook = tooling_workbook(tooling_row(), title="Sheet1")
    assert run(n12.clause_2, workbook, tmp_path, "anchor.xlsx").status == "PASS"


def test_n12_2_blank_key_cells_are_ng_and_placeholders_are_content(tmp_path):
    workbook = tooling_workbook(tooling_row("注塑", 模具存放地点="/", 零件外观符合要求="NA"), tooling_row("冲压", 模具存放地点=None, 模具备件准备充分=" "))

    item = run(n12.clause_2, workbook, tmp_path)

    assert item.status == "NG"
    assert "模具存放地点" in item.suggestions and "模具备件准备充分" in item.suggestions
    assert "零件外观符合要求" not in item.suggestions


def test_n12_2_a_missing_column_template_rows_and_stop_rows(tmp_path):
    workbook = tooling_workbook(tooling_row())
    workbook.active.cell(5, TOOLING_LABELS.index("模具维保评估") + 1).value = None
    assert run(n12.clause_2, workbook, tmp_path).status == "NG"

    only_template = tooling_workbook(tooling_row("请填写工艺类型"))
    assert run(n12.clause_2, only_template, tmp_path, "tmpl.xlsx").status == "NG"

    after_stop = tooling_workbook(tooling_row("注塑"), tooling_row("冲压", 模具存放地点=None))
    after_stop.active.cell(7, 1).value = None
    assert run(n12.clause_2, after_stop, tmp_path, "stop.xlsx").status == "PASS"


def test_n12_2_vertically_merged_process_type_covers_every_row(tmp_path):
    workbook = tooling_workbook(tooling_row("注塑"), tooling_row(None, 模具存放地点=None))
    workbook.active.merge_cells("A6:A7")

    item = run(n12.clause_2, workbook, tmp_path)

    assert item.status == "NG"
    assert "模具存放地点" in item.suggestions


@pytest.mark.parametrize(
    ("size", "expected"),
    [("100×200×300", "PASS"), ("10.5 × 20 × 30.25", "PASS"), ("100x200x300", "NG"), ("100*200*300", "NG"), ("100×200", "NG"), ("100×200×300mm", "NG"), (None, "NG")],
)
def test_n12_3_design_size_is_length_by_width_by_height(tmp_path, size, expected):
    assert run(n12.clause_3, tooling_workbook(tooling_row(模具设计尺寸=size)), tmp_path).status == expected


@pytest.mark.parametrize(("anchors", "expected"), [(("AA6",), "PASS"), (("Z30",), "NG"), ((), "NG")], ids=["in-photo-column", "elsewhere", "none"])
def test_n12_4_photo_must_sit_in_the_photo_column(tmp_path, anchors, expected):
    workbook = tooling_workbook(tooling_row())
    column = shard.TOOLING_COLUMNS and TOOLING_LABELS.index("实物照片") + 1
    for anchor in anchors:
        workbook.active.add_image(picture(), anchor if anchor != "AA6" else f"{workbook.active.cell(6, column).column_letter}6")

    assert run(n12.clause_4, workbook, tmp_path).status == expected


def test_n12_4_unplaced_pictures_are_unable_and_a_missing_column_is_ng(tmp_path):
    workbook = tooling_workbook(tooling_row())
    workbook.active.add_image(unplaced_picture())
    assert run(n12.clause_4, workbook, tmp_path).status == "UNABLE"

    workbook = tooling_workbook(tooling_row())
    workbook.active.cell(5, TOOLING_LABELS.index("实物照片") + 1).value = None
    assert run(n12.clause_4, workbook, tmp_path, "nocol.xlsx").status == "NG"


@pytest.mark.parametrize(
    ("signature", "anchors", "expected"),
    [("张三", (), "PASS"), ("管理部门负责人签名", ("B8", "F8"), "PASS"), ("管理部门负责人签名", ("Z30",), "NG"), (None, ("B8", "F8"), "NG")],
    ids=["written", "placeholder-signed", "placeholder-unrelated", "picture-only"],
)
def test_n12_5_edit_and_check_need_text_or_a_nearby_signature(tmp_path, signature, anchors, expected):
    workbook = tooling_workbook(tooling_row(), signature=signature)
    for anchor in anchors:
        workbook.active.add_image(picture(), anchor)

    assert run(n12.clause_5, workbook, tmp_path).status == expected


def test_n12_5_unplaced_pictures_are_unable_and_a_missing_field_is_ng(tmp_path):
    workbook = tooling_workbook(tooling_row(), signature="管理部门负责人签名")
    workbook.active.add_image(unplaced_picture())
    assert run(n12.clause_5, workbook, tmp_path).status == "UNABLE"

    workbook = tooling_workbook(tooling_row())
    workbook.active["A8"] = None
    assert run(n12.clause_5, workbook, tmp_path, "nofield.xlsx").status == "NG"


@pytest.mark.parametrize(("value", "expected"), [("有", "PASS"), (" 无 ", "PASS"), ("是", "NG"), ("有/无", "NG"), (None, "NG")])
def test_n12_6_physical_confirmation_is_yes_or_no(tmp_path, value, expected):
    assert run(n12.clause_6, tooling_workbook(tooling_row(实物确认=value)), tmp_path).status == expected


def test_n12_6_skips_blank_rows_and_template_rows_and_checks_rows_without_a_process_type(tmp_path):
    workbook = tooling_workbook(tooling_row("请填写", 实物确认=None), tooling_row("注塑"))
    workbook.active.append([])
    assert run(n12.clause_6, workbook, tmp_path).status == "PASS"

    workbook = tooling_workbook(tooling_row(None, 实物确认=None, 模具存放地点="合肥"))
    assert run(n12.clause_6, workbook, tmp_path, "noprocess.xlsx").status == "NG"


def test_n12_6_merged_confirmation_applies_to_every_row_of_the_block(tmp_path):
    column = TOOLING_LABELS.index("实物确认") + 1
    workbook = tooling_workbook(tooling_row("注塑", 实物确认="有"), tooling_row("冲压", 实物确认=None))
    letter = workbook.active.cell(6, column).column_letter
    workbook.active.merge_cells(f"{letter}6:{letter}7")

    assert run(n12.clause_6, workbook, tmp_path).status == "PASS"


def test_n12_pdf_converted_workbook_is_read_like_an_excel(tmp_path, converted):
    converted["workbook"] = lambda: tooling_workbook(tooling_row())
    path = write_pdf(tmp_path / "tooling.pdf", "模具验收报告 工艺类型 注塑 有")

    item = run(n12.clause_6, path, tmp_path)

    assert item.proof is not None
    assert item.status in {"PASS", "NG", "UNABLE"}


def test_n06_pdf_unconfirmed_table_is_unable_and_hard_conversion_failure_is_err(tmp_path, monkeypatch):
    path = write_pdf(tmp_path / "dvpr.pdf", "DVP&R")
    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=False, diagnostics={"error_code": "native_table_unconfirmed"}),
    )
    assert run(n06.clause_2, path, tmp_path).status == "UNABLE"
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=False))
    assert n06.clause_2(Original("target", path)).status == "ERR"
    assert n07.clause_2(Original("target", path)).status == "ERR"
    assert n12.clause_2(Original("target", path)).status == "ERR"


def test_unreadable_excel_original_is_an_execution_error(tmp_path):
    path = tmp_path / "broken.xlsx"
    path.write_bytes(b"not a workbook")

    for check in (n06.clause_1, n07.clause_1, n11.clause_2, n12.clause_1):
        assert check(Original("target", path)).status == "ERR"


# ── two-row headers, head-area scope and PDF originals ────────────────────────────────────────────


def dvpr_two_row_workbook(*rows: list[Any]) -> Workbook:
    """Group labels on row 6 (merged across their columns), the column labels on row 7, test items from row 8."""
    workbook = dvpr_workbook(*rows)
    sheet = workbook.active
    sheet["A7"].value = None
    for column in range(1, 17):
        sheet.cell(6, column).value = None
    for column, label in enumerate(DVPR_HEADER, 1):
        sheet.cell(7 if column > 2 else 6, column).value = label
    for span, label in {"C6:H6": "试验计划", "I6:J6": "试验样本描述", "K6:L6": "计划", "M6:N6": "试验实际", "O6:P6": "试验报告栏"}.items():
        sheet[span.split(":")[0]] = label
        sheet.merge_cells(span)
    sheet.merge_cells("A6:A7")
    sheet.merge_cells("B6:B7")
    return workbook


@pytest.mark.parametrize("clause_fn", [n06.clause_2, n06.clause_4, n06.clause_6, n06.clause_7])
def test_n06_reads_a_header_whose_group_labels_are_on_a_row_above_the_column_labels(tmp_path, clause_fn):
    item = run(clause_fn, dvpr_two_row_workbook(dvpr_row(1), dvpr_row(2)), tmp_path)

    assert item.status == "PASS", item.suggestions


def test_n06_1_a_revision_history_table_below_the_detail_header_is_not_the_head_area(tmp_path):
    workbook = dvpr_workbook(dvpr_row(1))
    sheet = workbook.active
    sheet["A20"], sheet["C20"] = "版本号", "修订日期"
    sheet["A21"], sheet["C21"] = "V0.9", "2023-12-01"

    assert run(n06.clause_1, workbook, tmp_path).status == "PASS"


def tooling_two_row_workbook(*rows: list[Any]) -> Workbook:
    """Group labels on row 5, their sub-item columns on row 6, tooling rows from row 7."""
    workbook = tooling_workbook()
    sheet = workbook.active
    for row in sheet.iter_rows(min_row=5, max_row=8):
        for cell in row:
            cell.value = None
    groups = {"零件质量评估": "零件外观符合要求", "模具分供方及实物VS 数据&标准验收": "模具分供方是否符合IR报告要求", "模具量产性能评估": "模具生产节拍符合IR要求", "模具维保评估": "模具维保手册齐全"}
    for index, label in enumerate(TOOLING_LABELS, 1):
        if label in groups:
            sheet.cell(5, index, label)
        elif label in shard.TOOLING_FILLED[4:] or label in {"模具设计尺寸"}:
            sheet.cell(6, index, label)
        else:
            sheet.cell(5, index, label)
            sheet.merge_cells(start_row=5, start_column=index, end_row=6, end_column=index)
    for offset, row in enumerate(rows):
        for index, value in enumerate(row, 1):
            sheet.cell(7 + offset, index, value)
    end = 7 + len(rows) + 1
    sheet.cell(end, 1, "编制Edit：")
    sheet.cell(end, 2, "张三")
    sheet.cell(end, 5, "审核Check：")
    sheet.cell(end, 6, "张三")
    return workbook


@pytest.mark.parametrize("clause_fn", [n12.clause_2, n12.clause_3, n12.clause_6])
def test_n12_reads_group_labels_with_their_sub_item_columns_on_the_next_row(tmp_path, clause_fn):
    item = run(clause_fn, tooling_two_row_workbook(tooling_row("注塑"), tooling_row("冲压")), tmp_path)

    assert item.status == "PASS", item.suggestions


def test_n12_2_two_row_header_still_finds_a_blank_sub_item(tmp_path):
    item = run(n12.clause_2, tooling_two_row_workbook(tooling_row("注塑", 模具数据保存完整=None)), tmp_path)

    assert item.status == "NG"
    assert "模具数据保存完整" in item.suggestions


def pdf_with_text(path: Path, lines: list[str]) -> Path:
    with fitz.open() as document:
        page = document.new_page()
        for index, line in enumerate(lines):
            page.insert_text((40, 60 + 18 * index), line, fontname="china-s", fontsize=11)
        document.save(path)
    return path


@pytest.mark.parametrize(("report_number", "expected"), [("R-001", "PASS"), (None, "NG")])
def test_n06_pdf_converted_table_cites_pdf_pages_the_host_can_verify(tmp_path, converted, report_number, expected, native_table_pdf):
    converted["workbook"] = lambda: dvpr_workbook(dvpr_row(1, 试验报告编号=report_number))
    path = tmp_path / "dvpr.pdf"
    converted["cell_regions"] = {0: native_table_pdf(path, converted["workbook"]().active.values)}
    item = run(n06.clause_7, path, tmp_path)

    assert item.status == expected, item.suggestions
    assert item.evidence is not None and item.evidence.source_format == "pdf" and item.evidence.conversion_strategies == ("mock_pdf",)


def test_fixture_title_cannot_borrow_a_code_from_outside_the_header(tmp_path):
    workbook = fixture_workbook()
    sheet = workbook["W04项目检具清单"]
    sheet["A1"] = "项目检具清单"
    sheet["M1"] = "W04项目检具清单"
    assert run(n11.clause_2, workbook, tmp_path).status == "NG"


@pytest.mark.parametrize("compiler", [None, "管理部门负责人签名"])
def test_tooling_reviewer_cannot_supply_a_compiler_signature(tmp_path, compiler):
    book = tooling_workbook(tooling_row(), signature="管理部门负责人签名")
    book.active["B8"] = compiler
    book.active.add_image(picture(), "F8")
    result = run(n12.clause_5, book, tmp_path)
    assert result.status == "NG" and "编制" in result.suggestions


def test_tooling_photo_on_another_report_sheet_satisfies_the_existential(tmp_path):
    book = tooling_workbook(tooling_row())
    other = book.copy_worksheet(book.active)
    other.title = "模具验收文件"
    column = TOOLING_LABELS.index("实物照片") + 1
    other.add_image(picture(), other.cell(6, column).coordinate)
    assert run(n12.clause_4, book, tmp_path).status == "PASS"
