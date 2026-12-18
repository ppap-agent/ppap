"""Li Auto shard B (L02 DVP&R, L03 DV/PV report, L09 fixture approval, L10 tooling approval): every clause proves its verdict from the original."""

from __future__ import annotations

import importlib
from dataclasses import replace
from datetime import date
from io import BytesIO
from pathlib import Path
from typing import Any

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.contracts import AuditInput, AuditResultItem, GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.presets import preset_clause_text
from audit.proofs import BlockedGap, ClauseProof, Met, ScopeDefect, Violated, outcome_sources
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.compare import FollowingLine
from documents.original import Original
from openpyxl import Workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.drawing.image import Image as WorkbookImage
from PIL import Image

LEAVES = {"L02": 7, "L03": 6, "L09": 3, "L10": 6}


def clause_of(leaf: str, number: int):
    return getattr(importlib.import_module(f"audit.checkers.li.{leaf}.checker"), f"clause_{number}")


def run(clause, path: Path, *, rule_text: str | None = None) -> AuditResultItem:
    """Run one clause on one file and hold its proof to the host's checks."""
    text = rule_text or preset_clause_text("理想", clause.identifier)
    batch = GroupContextInput(
        by_audit_id={"target": AuditInput(audit_id="target", file_url=str(path))},
        rules_by_id={"target": RuleInput(rule_id="rules", type="li", rules=[{"id": clause.identifier, "rule_to_check": text}])},
    )
    item = clause(Original("target", path), batch)
    if item.proof is not None:
        checked = ProofChecker.verify_clause_proof(
            item.proof,
            target_version="target",
            allowed_versions={"target"},
            rule_text=text,
            text_reader=_proof_text_reader({"target": path}, group=batch),
            field_criteria=clause.criteria_at(batch.audit_at),
        )
        assert checked.ok, checked.errors
    return item


def check(tmp_path: Path, workbook: Workbook, leaf: str, number: int, *, name: str = "target.xlsx") -> AuditResultItem:
    path = tmp_path / name
    workbook.save(path)
    workbook.close()
    return run(clause_of(leaf, number), path)


def picture() -> WorkbookImage:
    encoded = BytesIO()
    Image.new("RGB", (40, 40), "gray").save(encoded, format="PNG")
    return WorkbookImage(encoded)


# ── Binding and import discipline ─────────────────────────────────────────────────────────────────


def test_every_clause_is_declared_with_the_mainline_id_and_standard_formats():
    for leaf, count in LEAVES.items():
        module = importlib.import_module(f"audit.checkers.li.{leaf}.checker")
        clauses = [getattr(module, f"clause_{number}") for number in range(1, count + 1)]
        expected = [f"{leaf}:{number}" for number in range(1, count + 1)]
        assert [item.identifier for item in clauses] == expected
        assert all(item.formats == STANDARD_TABLE_FORMATS for item in clauses)
        assert [row["id"] for row in leaf_rules("理想", leaf)["rules"]] == expected
        assert not (Path(module.__file__).parent / "resources.py").exists()


@pytest.mark.parametrize("leaf", sorted(LEAVES))
def test_an_unsupported_format_is_unable_with_a_proof(tmp_path, leaf):
    path = tmp_path / "note.txt"
    path.write_text("plain text", encoding="utf-8")

    item = clause_of(leaf, 1)(Original("note", path))

    assert item.status == "UNABLE" and item.proof is not None


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L02
# ══════════════════════════════════════════════════════════════════════════════════════════════════

DVP_HEADERS = [
    "序号",
    "试验项目",
    "试验要求",
    "试验标准/方法",
    "试验类型",
    "完成节点",
    "试验地点",
    "数量",
    "状态",
    "外观属性",
    "计划开始",
    "计划结束",
    "试验实际开始日期",
    "试验实际结束日期",
    "实际试验结果",
    "试验报告编号",
]


def dvp_row(serial: object = 1, **changes: object) -> list[object]:
    row: dict[str, object] = {
        "序号": serial,
        "试验项目": "拔脱力",
        "试验要求": "≥450N",
        "试验标准/方法": "SAE J2045",
        "试验类型": "DV",
        "完成节点": "EP2",
        "试验地点": "上海",
        "数量": 3,
        "状态": "硬模件",
        "外观属性": "/",
        "计划开始": date(2025, 1, 1),
        "计划结束": date(2025, 1, 5),
        "试验实际开始日期": date(2025, 1, 2),
        "试验实际结束日期": date(2025, 1, 4),
        "实际试验结果": "合格",
        "试验报告编号": "XM-1",
    }
    row.update(changes)
    return [row[name] for name in DVP_HEADERS]


def dvp(rows: list[list[object]] | None = None, *, header_values: dict[str, object] | None = None, drop: str | None = None) -> Workbook:
    """The DVP&R template: header fields on rows 3-5, a two-row table header on rows 7-8 and a section title row."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "子计划 - 试验项目"
    sheet["A3"], sheet["C3"], sheet["D3"] = "版本号", "修订日期", "修订部门/姓名"
    values = {"版本号": "V02", "修订日期": date(2025, 3, 13), "修订部门/姓名": "chen", "零件/总成名称": "靠背", "适用车型": "W04", "零件/总成编号": "LAD-1", "供应商名称": "继峰"}
    values.update(header_values or {})
    sheet["A4"], sheet["C4"], sheet["D4"] = values["版本号"], values["修订日期"], values["修订部门/姓名"]
    sheet["A5"], sheet["C5"], sheet["E5"], sheet["F5"] = "零件/总成名称", values["零件/总成名称"], "适用车型", values["适用车型"]
    sheet["G5"], sheet["H5"], sheet["M5"], sheet["N5"] = "零件/总成编号", values["零件/总成编号"], "供应商\n名称", values["供应商名称"]
    if drop == "供应商名称":
        sheet["M5"] = None
    sheet["A6"], sheet["M6"] = "试验计划栏", "试验报告栏"
    for column, title in enumerate(DVP_HEADERS, 1):
        if title in {"数量", "状态", "外观属性", "计划开始", "计划结束"}:
            sheet.cell(8, column, title)
        else:
            sheet.cell(7, column, title)
    sheet["H7"] = "试验样本描述"
    sheet.merge_cells("H7:L7")
    for column in (1, 2, 3, 4, 5, 6, 7, 13, 14, 15, 16):
        sheet.merge_cells(start_row=7, start_column=column, end_row=8, end_column=column)
    sheet["A9"] = "一、总成性能（功能类、强度类、耐久可靠性）"
    sheet.merge_cells("A9:P9")
    for index, row in enumerate(rows if rows is not None else [dvp_row()], 10):
        for column, value in enumerate(row, 1):
            sheet.cell(index, column, value)
    if drop and drop in DVP_HEADERS:
        column = DVP_HEADERS.index(drop) + 1
        for header_row in (7, 8):
            if not isinstance(sheet.cell(header_row, column), MergedCell):
                sheet.cell(header_row, column).value = None
    return workbook


@pytest.mark.parametrize("number", range(1, 8))
def test_a_complete_dvp_report_passes_every_clause(tmp_path, number):
    item = check(tmp_path, dvp(), "L02", number)

    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(
    ("values", "drop", "expected"),
    [
        ({"版本号": None}, None, "NG"),
        ({"修订日期": "/"}, None, "NG"),
        ({"适用车型": "NA"}, None, "NG"),
        ({}, "供应商名称", "NG"),
        ({"版本号": "V1"}, None, "PASS"),
    ],
)
def test_dvp_header_fields_must_exist_and_hold_a_value(tmp_path, values, drop, expected):
    item = check(tmp_path, dvp(header_values=values, drop=drop), "L02", 1)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(
    ("column", "value", "expected"),
    [("试验地点", None, "NG"), ("试验地点", "/", "PASS"), ("试验地点", "NA", "PASS"), ("数量", None, "NG"), ("外观属性", None, "NG")],
)
def test_dvp_plan_columns_are_empty_only_when_blank(tmp_path, column, value, expected):
    item = check(tmp_path, dvp([dvp_row(**{column: value})]), "L02", 2)

    assert item.status == expected, item.suggestions


def test_a_vertically_merged_plan_cell_counts_for_every_row_it_covers(tmp_path):
    workbook = dvp([dvp_row(1), dvp_row(2, 试验地点=None)])
    workbook.active.merge_cells("G10:G11")

    assert check(tmp_path, workbook, "L02", 2).status == "PASS"


@pytest.mark.parametrize(
    ("test_type", "state", "expected"),
    [
        ("PV", "手工件", "NG"),
        ("pv", "硬模件", "PASS"),
        (" PV ", " 硬 模件 ", "PASS"),
        ("PV试验", "手工件", "PASS"),
        ("DV", "手工件", "PASS"),
        ("PV", None, "NG"),
        ("PV", "硬模件：", "NG"),
        ("PV：", "手工件", "PASS"),
    ],
)
def test_dvp_pv_rows_must_be_hard_tooling(tmp_path, test_type, state, expected):
    item = check(tmp_path, dvp([dvp_row(试验类型=test_type, 状态=state)]), "L02", 3)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (date(2025, 1, 1), date(2025, 1, 5), "PASS"),
        (date(2025, 1, 5), date(2025, 1, 5), "PASS"),
        (date(2025, 1, 6), date(2025, 1, 5), "NG"),
        ("2025年1月1日", "2025.1.5", "PASS"),
        ("2025/1/1", "2024-12-31", "NG"),
        (None, date(2025, 1, 5), "NG"),
        ("/", date(2025, 1, 5), "NG"),
        ("NA", "NA", "NG"),
        ("下周", date(2025, 1, 5), "NG"),
    ],
)
def test_dvp_planned_dates_are_real_dates_in_order(tmp_path, start, end, expected):
    item = check(tmp_path, dvp([dvp_row(计划开始=start, 计划结束=end)]), "L02", 4)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("start", "end", "expected"), [(date(2025, 1, 2), date(2025, 1, 4), "PASS"), (None, None, "NG"), (date(2025, 1, 5), date(2025, 1, 4), "NG")])
def test_dvp_actual_dates_are_filled_and_in_order(tmp_path, start, end, expected):
    item = check(tmp_path, dvp([dvp_row(试验实际开始日期=start, 试验实际结束日期=end)]), "L02", 5)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(
    ("result", "expected"), [("合格", "PASS"), ("视同", "PASS"), ("偏差认可", "PASS"), (" 合 格 ", "PASS"), ("合格（见报告）", "NG"), ("合格：", "NG"), ("不合格", "NG"), (None, "NG")]
)
def test_dvp_actual_result_is_one_of_three_words(tmp_path, result, expected):
    item = check(tmp_path, dvp([dvp_row(实际试验结果=result)]), "L02", 6)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("number", "expected"), [("XM-1", "PASS"), (None, "NG"), ("/", "NG"), ("NA", "NG")])
def test_dvp_report_number_is_filled(tmp_path, number, expected):
    item = check(tmp_path, dvp([dvp_row(试验报告编号=number)]), "L02", 7)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize("number", range(2, 8))
def test_a_dvp_table_without_a_numbered_row_has_one_structure_defect(tmp_path, number):
    item = check(tmp_path, dvp([]), "L02", number)
    (point,) = item.proof.proof_points()
    if number == 2:
        assert item.status == "NG"
        assert isinstance(point, ScopeDefect) and "序号" in point.observation
    else:
        assert item.status == "UNABLE"
        assert isinstance(point, BlockedGap) and point.dependency_clause_id == "L02:2"


def test_a_missing_dvp_column_fails_its_clause(tmp_path):
    item = check(tmp_path, dvp(drop="试验报告编号"), "L02", 7)

    assert item.status == "NG"
    assert "试验报告编号" in item.suggestions


def test_dvp_defects_are_cited_at_the_cell_that_is_blank(tmp_path):
    item = check(tmp_path, dvp([dvp_row(试验报告编号=None)]), "L02", 7)

    assert item.status == "NG"
    assert item.proof is not None
    assert [point.kind for point in item.proof.proof_points()] == ["target_defect"]
    assert item.proof.proof_points()[0].source.locator.cell == "P10"


def pdf_with_text(path: Path, text: str) -> Path:
    document = fitz.open()
    document.new_page().insert_text((40, 60), text, fontname="china-s", fontsize=10)
    document.save(path)
    document.close()
    return path


def test_a_converted_pdf_is_read_like_a_workbook_and_cited_by_page(tmp_path, converted, native_table_pdf):
    converted["workbook"] = lambda: dvp([dvp_row(试验报告编号=None)])
    path = tmp_path / "dvp.pdf"
    converted["cell_regions"] = {0: native_table_pdf(path, converted["workbook"]().active.values)}

    item = run(clause_of("L02", 7), path)

    assert item.status == "NG"
    assert item.evidence is not None and item.evidence.source_format == "pdf" and item.evidence.conversion_strategies == ("mock_pdf",)


@pytest.mark.parametrize("leaf", sorted(LEAVES))
def test_an_unconfirmed_pdf_table_is_unable_not_ng(tmp_path, converted, leaf):
    converted["error"] = "native_table_unconfirmed"
    path = pdf_with_text(tmp_path / "scan.pdf", "目录")

    item = run(clause_of(leaf, 2), path)

    assert item.status == "UNABLE"


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L03
# ══════════════════════════════════════════════════════════════════════════════════════════════════


def dpvr(result_text: object = "合格", *, number: object = "R-001", test_type: object = "DV") -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet.append(["序号", "试验报告编号", "试验类型", "实际试验结果"])
    sheet.append([1, number, test_type, result_text])
    return workbook


@pytest.mark.parametrize(
    ("result_text", "expected"),
    [
        ("不符合", "NG"),
        ("基本符合", "NG"),
        ("pass:", "NG"),
        ("检验合格，详见附件", "NG"),
        ("F", "NG"),
        (None, "NG"),
        ("合格", "PASS"),
        ("符合", "PASS"),
        ("通过", "PASS"),
        ("P", "PASS"),
        ("pass", "PASS"),
        (" 合 格 ", "PASS"),
    ],
)
def test_dpvr_conclusion_must_be_exactly_an_accepted_word(tmp_path, result_text, expected):
    item = check(tmp_path, dpvr(result_text), "L03", 2)

    assert item.status == expected, item.suggestions


def test_dpvr_empty_labelled_conclusion_is_not_ignored(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet["A1"], sheet["B1"] = "判定结果", "合格"
    sheet["A3"] = "结论"

    assert check(tmp_path, workbook, "L03", 2).status == "NG"


def test_every_labelled_conclusion_keeps_its_own_value_and_cell(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "检测报告"
    sheet["A1"], sheet["B1"] = "判定结论", "pass"
    sheet["A3"], sheet["B3"] = "判定结论", "pass:"

    item = check(tmp_path, workbook, "L03", 2)

    assert item.status == "NG"
    assert item.proof is not None
    assert {check.locator.cell for check in item.proof.target_checks} == {"B1", "B3"}
    assert [point.source.locator.cell for point in item.proof.proof_points()] == ["B3"]


@pytest.mark.parametrize("alias", [None, "round:inspection"])
@pytest.mark.parametrize("unread", ["=1", "#VALUE!"])
def test_conclusion_keeps_each_unread_cell_alongside_an_independent_defect(tmp_path, alias, unread):
    book = Workbook()
    sheet = book.active
    sheet.title = "检测报告"
    sheet["A1"], sheet["B1"] = "判定结论", unread
    sheet["A4"], sheet["B4"] = "判定结论", "F"
    path = tmp_path / "conclusions.xlsx"
    book.save(path)
    declared = clause_of("L03", 2)
    active = replace(declared, identifier=alias) if alias else declared
    text = "本轮只接受条文列明的结论。"
    item = run(active, path, rule_text=text)

    assert item.status == "NG"
    gap, defect = item.proof.proof_points()
    assert gap.kind == "unread_gap" and [s.locator.cell for s in gap.sources] == ["B1"]
    assert defect.kind == "target_defect" and defect.source.locator.cell == "B4" and defect.actual == "F"
    assert defect.rule_quote == text
    assert [point.locator.cell for point in item.proof.target_checks] == ["B1", "B4"]


@pytest.mark.parametrize("alias", [None, "round:inspection"])
@pytest.mark.parametrize("last", ["pass", "F"])
def test_workbook_binds_every_numbered_row_in_each_conclusion_column(tmp_path, alias, last):
    book = Workbook()
    sheet = book.active
    sheet.title = "试验报告"
    sheet.append(["序号", "结论", "/", "Result judgment", None])
    for number in range(1, 22):
        result = None if number in {4, 5} and last == "F" else "pass"
        sheet.append([number, last if number == 21 else "pass", "F", result, "F"])
    path = tmp_path / "numbered.xlsx"
    book.save(path)
    declared = clause_of("L03", 2)
    active = replace(declared, identifier=alias) if alias else declared
    text = "本轮检验每个编号行的所有结论。"
    item = run(active, path, rule_text=text)
    proof = item.proof

    assert item.status == ("PASS" if last == "pass" else "NG")
    assert len(proof.target_checks) == 42
    assert {point.locator.cell for point in proof.target_checks} == {f"{col}{row}" for col in ("B", "D") for row in range(2, 23)}
    failures = {point.source.locator.cell for point in proof.proof_points()}
    assert failures == (set() if last == "pass" else {"D5", "D6", "B22"})

    removed = next(check for check in proof.target_checks if check.locator.cell == "B22")
    proposed = proof.model_copy(
        update={
            "target_checks": tuple(check for check in proof.target_checks if check != removed),
            "outcomes": tuple(outcome for outcome in proof.outcomes if not any(source.locator == removed.locator for source in outcome_sources(outcome))),
        }
    )
    reviewed = ProofChecker.check_evidence(
        proposed,
        target_version="target",
        allowed_versions={"target"},
        rule_text=text,
        text_reader=_proof_text_reader({"target": path}),
        field_criteria=active.field_criteria,
        review_of=proof,
    )
    assert proposed.status == proof.status
    assert not reviewed.ok and "checkpoint_mismatch" in reviewed.errors


def test_workbook_checks_an_independent_named_conclusion_beyond_the_header_search_area(tmp_path):
    book = Workbook()
    sheet = book.active
    sheet.title = "试验报告"
    sheet.append(["序号", "结论", None])
    sheet.append([1, "pass", "F"])
    sheet["CC181"], sheet["CD181"], sheet["CE181"] = "判定结论", "F", "pass"

    item = check(tmp_path, book, "L03", 2)

    assert item.status == "NG"
    assert {point.locator.cell for point in item.proof.target_checks} == {"B2", "CD181"}
    assert [point.source.locator.cell for point in item.proof.proof_points()] == ["CD181"]


def test_dpvr_labelled_conclusion_beside_its_label_passes(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "检测报告"
    sheet["A1"], sheet["B1"] = "判定结论", "符合"

    assert check(tmp_path, workbook, "L03", 2).status == "PASS"


@pytest.mark.parametrize(("number", "expected"), [("R-001", "PASS"), (None, "NG"), ("/", "NG"), ("报告编号", "NG")])
def test_dpvr_table_report_number_is_a_number(tmp_path, number, expected):
    item = check(tmp_path, dpvr(number=number), "L03", 1)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("value", "expected"), [("DV", "PASS"), ("pv", "PASS"), ("PV阶段", "PASS"), ("DV/PV", "NG"), ("DV试验", "NG"), (None, "NG"), ("Others", "NG")])
def test_dpvr_table_test_type_is_dv_or_pv(tmp_path, value, expected):
    item = check(tmp_path, dpvr(test_type=value), "L03", 3)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize("alias", [None, "round:phase"])
@pytest.mark.parametrize(("phase", "expected"), [("pV 阶段", "PASS"), ("DV/PV", "NG")])
def test_dpvr_binds_the_next_line_in_the_same_cell_and_every_numbered_phase(tmp_path, alias, phase, expected):
    book = Workbook()
    sheet = book.active
    sheet.title = "试验报告"
    sheet.append([f"试验类型：\n{phase}", "DV试验"])
    sheet.append(["序号", "试验阶段", "备注"])
    for n in range(1, 22):
        sheet.append([n, "DV试验" if expected == "NG" and n == 21 else "PV测试", "DV/PV"])
    path = tmp_path / "phases.xlsx"
    book.save(path)
    declared = clause_of("L03", 3)
    active = replace(declared, identifier=alias) if alias else declared
    text = "本轮核实每个试验阶段。"
    result = run(active, path, rule_text=text)

    assert result.status == expected
    checks = {c.locator.cell: c for c in result.proof.target_checks}
    assert set(checks) == {"A1", *(f"B{row}" for row in range(3, 24))}
    assert checks["A1"].inline_label == FollowingLine(after_label="试验类型")
    assert all(c.expect == active.field_criteria["试验类型"] and c.rule_quote == text for c in checks.values())
    assert {p.source.locator.cell for p in result.proof.proof_points()} == ({"A1", "B23"} if expected == "NG" else set())


@pytest.mark.parametrize("with_picture", [False, True])
def test_dpvr_phase_labels_need_pictures(tmp_path, with_picture):
    workbook = dpvr()
    sheet = workbook.active
    sheet["A5"], sheet["C5"], sheet["E5"] = "试验前", "试验中", "试验后"
    if with_picture:
        sheet.add_image(picture(), "A6")

    assert check(tmp_path, workbook, "L03", 5).status == ("PASS" if with_picture else "NG")


def test_dpvr_a_missing_phase_label_is_ng(tmp_path):
    workbook = dpvr()
    sheet = workbook.active
    sheet["A5"], sheet["C5"] = "试验前", "试验中"
    sheet.add_image(picture(), "A6")

    item = check(tmp_path, workbook, "L03", 5)

    assert item.status == "NG"
    assert "试验后" in item.suggestions


@pytest.mark.parametrize("with_picture", [False, True])
def test_dpvr_phase_picture_columns_need_anchored_pictures(tmp_path, with_picture):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet.append(["序号", "试验报告编号", "测试前照片", "测试中照片", "测试后照片"])
    sheet.append([1, "R-001", "见图", "见图", "见图"])
    if with_picture:
        for address in ("C2", "D2", "E2"):
            sheet.add_image(picture(), address)

    assert check(tmp_path, workbook, "L03", 5).status == ("PASS" if with_picture else "NG")


@pytest.mark.parametrize(("quantity", "expected"), [("5", "PASS"), ("样品数量", "NG"), ("详见附件", "NG"), ("3套（详见附件）", "PASS"), (None, "NG"), ("/", "NG"), ("NA", "NG")])
def test_dpvr_sample_quantity_is_a_quantity(tmp_path, quantity, expected):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet.append(["序号", "试验报告编号", "样品数量"])
    sheet.append([1, "R-001", quantity])

    item = check(tmp_path, workbook, "L03", 6)

    assert item.status == expected, item.suggestions


def test_dpvr_checks_a_blank_numbered_row_even_with_a_written_quantity(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet.append(["序号", "试验报告编号", "样品数量"])
    sheet.append([1, "R-001", "5"])
    sheet.append([2, "R-002", None])

    item = check(tmp_path, workbook, "L03", 6)

    assert item.status == "NG"
    assert item.proof.proof_points()[0].source.locator.cell == "C3"


def test_dpvr_sample_quantity_beside_its_label_passes(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet["A1"], sheet["B1"] = "样品数量", "5"

    assert check(tmp_path, workbook, "L03", 6).status == "PASS"


@pytest.mark.parametrize(("seal", "expected"), [(False, "NG"), (True, "PASS")])
def test_dpvr_workbook_seal_is_a_picture_the_detector_accepts(tmp_path, monkeypatch, seal, expected):
    monkeypatch.setattr("documents.images.detectors.detect_seal", lambda image: seal)
    workbook = dpvr()
    workbook.active.add_image(picture(), "G2")

    assert check(tmp_path, workbook, "L03", 4).status == expected


def test_dpvr_workbook_without_pictures_has_no_seal(tmp_path):
    item = check(tmp_path, dpvr(), "L03", 4)

    assert item.status == "NG"


def dpvr_pdf(tmp_path: Path, text: str, converted: dict[str, Any], workbook: Workbook | None = None) -> Path:
    converted["workbook"] = lambda: workbook if workbook is not None else dpvr()
    return pdf_with_text(tmp_path / "report.pdf", text)


def test_pdf_conclusions_keep_their_page_and_their_original_value(tmp_path, converted):
    converted["workbook"] = Workbook
    path = tmp_path / "conclusions.pdf"
    with fitz.open() as document:
        for value in ("pass", "pass:", "pass"):
            page = document.new_page()
            page.insert_text((40, 60), f"Conclusion: {value}")
        document.save(path)

    item = run(clause_of("L03", 2), path)

    assert item.status == "NG"
    assert [point.source.locator.page for point in item.proof.proof_points()] == [2]
    assert [point.locator.page for point in item.proof.target_checks] == [1, 2, 3]
    assert all(point.locator.region for point in item.proof.target_checks)


@pytest.mark.parametrize("value", ["not pass", "pass"])
@pytest.mark.parametrize("inline", [False, True])
def test_pdf_conclusion_proves_the_entire_located_value_in_first_and_reviewed_results(tmp_path, converted, value, inline):
    converted["workbook"] = Workbook
    path = tmp_path / "conclusion.pdf"
    with fitz.open() as document:
        page = document.new_page()
        if inline:
            page.insert_text((40, 60), f"Conclusion: {value}")
        else:
            page.insert_text((40, 60), "Conclusion")
            page.insert_text((180, 60), value)
        document.save(path)

    clause = clause_of("L03", 2)
    baseline = run(clause, path).proof
    assert baseline.status == ("PASS" if value == "pass" else "NG")
    (check,) = baseline.target_checks
    source = next(s for s in baseline.cited_sources() if s.locator == check.locator)
    witness = source.model_copy(update={"excerpt": "pass"})
    proposed = ClauseProof(target_checks=(check,), outcomes=(Met(witnesses=(witness,)),))
    args = dict(
        target_version="target", allowed_versions={"target"}, rule_text=preset_clause_text("理想", "L03:2"), text_reader=_proof_text_reader({"target": path}), field_criteria=clause.field_criteria
    )
    for prior in (None, baseline):
        checked = ProofChecker.check_evidence(proposed, review_of=prior, **args)
        assert checked.ok == (value == "pass"), checked.errors
    if value == "not pass":
        (defect,) = baseline.proof_points()
        shortened = defect.model_copy(update={"actual": "not", "source": source.model_copy(update={"excerpt": "not"})})
        wrong_reason = baseline.model_copy(update={"outcomes": (Violated(defect=shortened),)})
        assert not ProofChecker.check_evidence(wrong_reason, **args).ok


@pytest.mark.parametrize("alias", [None, "round:inspection"])
def test_conclusions_include_native_pages_and_count_the_original_table_cell_once(tmp_path, converted, native_table_pdf, alias):
    def table():
        book = Workbook()
        book.active.title = "检测报告"
        book.active.append(["Conclusion", "pass"])
        return book

    first_page = tmp_path / "table.pdf"
    converted["workbook"] = table
    converted["cell_regions"] = {0: native_table_pdf(first_page, table().active.values)}
    path = tmp_path / "conclusions.pdf"
    with fitz.open(first_page) as pdf:
        for value in ("F", "pass"):
            pdf.new_page().insert_text((40, 60), f"Conclusion: {value}")
        pdf.save(path)

    declared = clause_of("L03", 2)
    active = replace(declared, identifier=alias) if alias else declared
    text = "本轮逐一审核每处试验结论。"
    item = run(active, path, rule_text=text)

    assert item.status == "NG"
    (defect,) = item.proof.proof_points()
    assert defect.source.locator.page == 2 and defect.actual == "F" and defect.rule_quote == text
    assert [point.locator.page for point in item.proof.target_checks] == [1, 2, 3]
    first = item.proof.target_checks[0].locator
    assert (first.kind, first.row, first.column) == ("pdf_cell", 1, 2)


@pytest.mark.parametrize("alias", [None, "round:inspection"])
def test_pdf_conclusion_column_follows_numbered_rows_and_excludes_its_neighbor(tmp_path, converted, native_table_pdf, alias):
    rows = [["序号", "结果判定", "相邻字段"], [1, "pass", "F"], [2, "F", "pass"]]

    def table():
        book = Workbook()
        book.active.title = "检测报告"
        for row in rows:
            book.active.append(row)
        return book

    path = tmp_path / "report.pdf"
    converted["workbook"] = table
    with fitz.open() as report:
        for index, data in enumerate((rows, [[3, "pass", "F"]], [[1, "F", "F"]])):
            part = tmp_path / f"part-{index}.pdf"
            regions = native_table_pdf(part, data)
            if index == 0:
                converted["cell_regions"] = {0: regions}
            with fitz.open(part) as section:
                report.insert_pdf(section)
        report.save(path)

    declared = clause_of("L03", 2)
    active = replace(declared, identifier=alias) if alias else declared
    item = run(active, path, rule_text="本轮汇总表的每个结论须符合客户要求。")

    assert item.status == "NG"
    (defect,) = item.proof.proof_points()
    assert (defect.source.locator.page, defect.source.locator.row, defect.source.locator.column) == (1, 3, 2)
    assert [tuple(getattr(point.locator, key) for key in ("page", "row", "column")) for point in item.proof.target_checks] == [(1, 2, 2), (1, 3, 2), (2, 1, 2)]


@pytest.mark.parametrize("alias", [None, "round:inspection"])
def test_pdf_numbered_row_checks_each_declared_conclusion_column(tmp_path, converted, native_table_pdf, alias):
    converted["workbook"] = Workbook
    path = tmp_path / "two-conclusions.pdf"
    with fitz.open() as report:
        for index, rows in enumerate(
            (
                [["No", "Conclusion", "Remark", "Result judgment"], [1, "pass", "F", "F"]],
                [[2, "F", "F", "pass"]],
            )
        ):
            part = tmp_path / f"section-{index}.pdf"
            native_table_pdf(part, rows)
            with fitz.open(part) as section:
                report.insert_pdf(section)
        report.new_page().insert_text((40, 60), "Conclusion: pass")
        report.save(path)

    declared = clause_of("L03", 2)
    active = replace(declared, identifier=alias) if alias else declared
    item = run(active, path, rule_text="本轮逐格核实报告的判定与结论。")

    assert item.status == "NG"
    locations = [point.locator for point in item.proof.target_checks]
    assert [(loc.page, loc.row, loc.column) for loc in locations if loc.kind == "pdf_cell"] == [(1, 2, 2), (1, 2, 4), (2, 1, 2), (2, 1, 4)]
    assert [(point.source.locator.page, point.source.locator.column) for point in item.proof.proof_points()] == [(1, 4), (2, 2)]
    assert locations[-1].kind == "pdf_page" and locations[-1].page == 3


def test_pdf_conclusion_column_survives_a_merged_section_title_and_ends_at_new_headers(tmp_path, converted):
    converted["workbook"] = Workbook
    path = tmp_path / "sections.pdf"
    rows = [("No", "Conclusion"), ("1", "pass"), ("Section B",), ("2", "F"), ("No", "Reference"), ("1", "F")]
    with fitz.open() as pdf:
        page = pdf.new_page()
        for index in range(len(rows) + 1):
            y = 40 + 30 * index
            page.draw_line((40, y), (240, y))
        for x in (40, 240):
            page.draw_line((x, 40), (x, 220))
        page.draw_line((140, 40), (140, 100))
        page.draw_line((140, 130), (140, 220))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                page.insert_text((45 + 100 * c, 60 + 30 * r), value)
        pdf.save(path)

    item = run(clause_of("L03", 2), path)

    assert item.status == "NG"
    assert [(point.locator.row, point.locator.column) for point in item.proof.target_checks] == [(2, 2), (4, 2)]
    (defect,) = item.proof.proof_points()
    assert defect.source.locator.row == 4 and defect.actual == "F"


def test_pdf_field_read_failure_cannot_become_a_supplier_defect(tmp_path, converted, monkeypatch):
    converted["workbook"] = Workbook
    path = tmp_path / "unread.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((40, 60), "Conclusion: pass")
        document.save(path)

    def failed_search(*args, **kwargs):
        raise RuntimeError("PDF field search failed")

    monkeypatch.setattr(fitz.Page, "search_for", failed_search)
    item = run(clause_of("L03", 2), path)
    assert item.status == "ERR" and item.proof is None


def test_dpvr_pdf_part_or_order_number_is_not_a_report_number(tmp_path, converted, native_table_pdf):
    workbook = dpvr(number=None)
    path = tmp_path / "report.pdf"
    workbook.active.append(["订单编号 Purchase", "样品编号 NJ23C80003"])
    converted["workbook"] = lambda: workbook
    converted["cell_regions"] = {0: native_table_pdf(path, workbook.active.values)}

    assert run(clause_of("L03", 1), path).status == "NG"


@pytest.mark.parametrize("label", ["报告编号(Report No).:", "Report No.", "编号", "编号No.：", "编号No.", "文件编号 No："])
def test_dpvr_pdf_report_number_is_read_with_its_whole_label(tmp_path, converted, label):
    path = dpvr_pdf(tmp_path, f"{label} E-NJ24010196A0", converted, dpvr(number=None))

    item = run(clause_of("L03", 1), path)

    assert item.status == "PASS"
    assert item.proof is not None and any(source.locator.kind == "pdf_page" for source in item.proof.cited_sources())


@pytest.mark.parametrize(("masked", "expected"), [(False, "PASS"), (True, "UNABLE")])
def test_report_number_is_bound_to_its_own_visible_position(tmp_path, converted, masked, expected):
    converted["workbook"] = Workbook
    path = tmp_path / "fields.pdf"
    with fitz.open() as document:
        page = document.new_page()
        page.insert_text((40, 60), "检测报告编号：", fontname="china-s")
        page.insert_text((160, 110), "S-5231")
        page.insert_text((40, 110), "样品编号：", fontname="china-s")
        page.insert_text((160, 60), "R-1111")
        if masked:
            page.draw_rect((158, 45, 207, 65), fill=(0, 0, 0))
        document.save(path)

    item = run(clause_of("L03", 1), path)
    assert item.status == expected
    excerpts = [s.excerpt for s in item.proof.cited_sources()]
    assert ("R-1111" in excerpts) is not masked
    assert "S-5231" not in excerpts


@pytest.mark.parametrize(("value", "expected"), [("DV/PV", "NG"), ("DV试验", "NG"), ("PV 阶段", "PASS"), ("\n PV ", "PASS")])
def test_dpvr_pdf_test_type_reads_the_whole_value(tmp_path, converted, value, expected):
    path = dpvr_pdf(tmp_path, f"试验类型Test type：{value}\n客户名称：AB", converted, dpvr(test_type=None))

    assert run(clause_of("L03", 3), path).status == expected


@pytest.mark.parametrize("alias", [None, "round:phase"])
def test_pdf_phase_fields_and_numbered_rows_keep_distinct_original_positions(tmp_path, converted, native_table_pdf, alias):
    converted["workbook"] = Workbook
    path = tmp_path / "phases.pdf"
    table = tmp_path / "table.pdf"
    native_table_pdf(table, [["No", "Test type", "Remark"], [1, "DV", "DV/PV"], [2, "DV/PV", "DV"]])
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 60), "Test type: PV")
        page.insert_text((40, 150), "Test type:\nDV")
        page.insert_text((40, 220), "Remark: do not use Test type DV/PV here")
        with fitz.open(table) as grid:
            pdf.insert_pdf(grid)
        pdf.save(path)

    declared = clause_of("L03", 3)
    active = replace(declared, identifier=alias) if alias else declared
    result = run(active, path, rule_text="本轮每个具名试验类型与试验行的阶段均须有效。")

    assert result.status == "NG"
    checks = result.proof.target_checks
    assert {(c.locator.row, c.locator.column) for c in checks if c.locator.kind == "pdf_cell"} == {(2, 2), (3, 2)}
    named = [c for c in checks if c.locator.page == 1]
    assert len(named) == 2 and all(c.locator.region for c in named)
    assert [c.inline_label for c in named] == ["Test type", FollowingLine(after_label="Test type")]
    (defect,) = result.proof.proof_points()
    assert (defect.source.locator.page, defect.source.locator.row, defect.source.locator.column, defect.actual) == (2, 3, 2, "DV/PV")


@pytest.mark.parametrize("with_picture", [False, True])
def test_dpvr_pdf_phase_labels_need_pictures_on_the_original_page(tmp_path, converted, with_picture):
    source = tmp_path / "report.pdf"
    document = fitz.open()
    page = document.new_page()
    page.insert_text((40, 60), "试验前 试验中 试验后", fontname="china-s", fontsize=10)
    if with_picture:
        encoded = BytesIO()
        Image.new("RGB", (40, 40), "gray").save(encoded, format="PNG")
        page.insert_image(fitz.Rect(40, 80, 120, 160), stream=encoded.getvalue())
    document.save(source)
    document.close()
    workbook = dpvr()
    workbook.active["A5"], workbook.active["C5"], workbook.active["E5"] = "试验前", "试验中", "试验后"
    converted["workbook"] = lambda: workbook

    assert run(clause_of("L03", 5), source).status == ("PASS" if with_picture else "NG")


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L09
# ══════════════════════════════════════════════════════════════════════════════════════════════════


def fixture_report(*, conclusion: str | None = "OK", status: str = "合格", title: str = "W04项目检具清单") -> Workbook:
    """A complete 检具认可报告 and 检具清单: every header field filled, one attached file with a status, a written conclusion."""
    workbook = Workbook()
    report = workbook.active
    report.title = "检具认可报告"
    labels = ("零件号", "零件名", "G.D&T图号", "产品图纸更改级别", "总成号", "年型", "设计方", "制造方", "检具号", "三坐标检测机构", "日期 Date:")
    for row, label in enumerate(labels, 1):
        report.cell(row, 1, label)
        report.cell(row, 2, f"值{row}")
    report["A12"], report["B12"] = "检具认可负责人", "张三"
    report["A20"], report["B20"] = "1. 所附文件 Attachment", "状态"
    report["A21"], report["B21"] = "三坐标检测报告", status
    report["A30"] = "2. 结论 Conclusion"
    report["A31"] = f"（认可状态及后续是否有行动措施）{conclusion or ''}"
    listing = workbook.create_sheet("检具清单")
    listing["A1"] = title
    listing.append([])
    listing.append(["序号", "零件号", "零件名称", "检具号", "检具名称", "检具数量", "备注"])
    listing.append([1, "P-1", "零件", "G-1", "检具", 1])
    return workbook


@pytest.mark.parametrize("number", range(1, 4))
def test_a_complete_fixture_report_passes_every_clause(tmp_path, number):
    item = check(tmp_path, fixture_report(), "L09", number)

    assert item.status == "PASS", item.suggestions


def test_the_conclusion_below_its_label_is_a_business_value(tmp_path):
    assert check(tmp_path, fixture_report(conclusion="合格可量产"), "L09", 1).status == "PASS"


@pytest.mark.parametrize("conclusion", [None, "NA", "N/A"])
def test_a_conclusion_that_only_repeats_the_prompt_or_says_na_is_empty(tmp_path, conclusion):
    item = check(tmp_path, fixture_report(conclusion=conclusion), "L09", 1)

    assert item.status == "NG"
    assert "结论" in item.suggestions


@pytest.mark.parametrize(
    ("responsible", "expected"),
    [("named-narrative", "PASS"), ("label-only", "NG"), ("empty-dedicated-field", "NG"), ("dedicated-field", "PASS")],
)
def test_the_responsible_person_comes_from_the_field_or_the_narrative_when_there_is_no_field(tmp_path, responsible, expected):
    workbook = fixture_report()
    report = workbook.active
    narrative = "采购技术中心检具负责人 张三 于 2026年3月17日完成核查"
    if responsible == "dedicated-field":
        pass
    elif responsible == "empty-dedicated-field":
        report["B12"] = None
        report["A13"] = narrative
    else:
        report["A12"], report["B12"] = narrative if responsible == "named-narrative" else "采购技术中心检具负责人", None

    item = check(tmp_path, workbook, "L09", 1)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize("label", ["零件号", "三坐标检测机构", "日期 Date:"])
def test_a_blank_report_field_value_is_ng_and_a_slash_is_written(tmp_path, label):
    workbook = fixture_report()
    report = workbook.active
    row = next(cell.row for cell in report["A"] if cell.value == label)
    report.cell(row, 2).value = "/"
    assert check(tmp_path, workbook, "L09", 1).status == "PASS"
    report.cell(row, 2).value = None

    item = check(tmp_path, workbook, "L09", 1, name="blank.xlsx")

    assert item.status == "NG"


def test_a_value_is_never_another_fields_label(tmp_path):
    workbook = fixture_report()
    report = workbook.active
    report["B7"] = None  # 设计方 has no value; the next cell on its row is another label
    report["C7"] = "制造方"
    report["D7"] = "上海"

    assert check(tmp_path, workbook, "L09", 1).status == "NG"


def test_an_attached_file_without_a_status_is_ng(tmp_path):
    item = check(tmp_path, fixture_report(status=""), "L09", 1)

    assert item.status == "NG"
    assert "所附文件" in item.suggestions


def test_no_attached_file_is_ng_for_the_report_and_for_the_conclusion_link(tmp_path):
    workbook = fixture_report()
    workbook.active["A21"] = workbook.active["B21"] = None

    assert check(tmp_path, workbook, "L09", 1).status == "NG"
    assert check(tmp_path, workbook, "L09", 3, name="none.xlsx").status == "NG"


def test_a_fixture_list_row_with_a_blank_cell_is_ng_and_blank_rows_end_the_list(tmp_path):
    workbook = fixture_report()
    listing = workbook["检具清单"]
    listing.append([2, "P-2", "零件", None, "检具", 1])
    assert check(tmp_path, workbook, "L09", 1).status == "NG"
    listing["D5"] = "/"
    assert check(tmp_path, workbook, "L09", 1, name="slash.xlsx").status == "PASS"
    for row in range(6, 11):
        listing.cell(row, 1)
    listing["A11"], listing["B11"] = 9, None
    assert check(tmp_path, workbook, "L09", 1, name="ended.xlsx").status == "PASS"


def test_a_merged_fixture_serial_checks_every_row_it_covers(tmp_path):
    workbook = fixture_report()
    listing = workbook["检具清单"]
    listing.append([None, "P-2", "零件", None, "检具", 1])
    listing.merge_cells("A4:A5")

    assert check(tmp_path, workbook, "L09", 1).status == "NG"


def test_a_guide_sheet_is_not_the_fixture_list(tmp_path):
    workbook = fixture_report()
    workbook["检具清单"].title = "填写指南-检具清单"

    for number in (1, 2):
        item = check(tmp_path, workbook, "L09", number, name=f"guide{number}.xlsx")
        assert item.status == "NG" and "检具清单" in item.suggestions


def test_two_fixture_list_sheets_are_ng(tmp_path):
    workbook = fixture_report()
    workbook.copy_worksheet(workbook["检具清单"]).title = "检具清单 (2)"

    item = check(tmp_path, workbook, "L09", 1)

    assert item.status == "NG" and "2张" in item.suggestions


def test_sheets_are_found_by_their_header_when_no_name_fits(tmp_path):
    workbook = fixture_report()
    workbook["检具清单"].title = "Sheet2"
    workbook.active.title = "Sheet1"
    workbook.active["B2"] = "检具认可报告"

    assert check(tmp_path, workbook, "L09", 2).status == "PASS"


@pytest.mark.parametrize(
    ("title", "expected"),
    [("W04项目检具清单", "PASS"), ("W 04 项目检具清单", "PASS"), ("表单 AB123项目检具清单", "PASS"), ("项目检具清单", "NG"), ("W04检具清单", "NG"), ("04W项目检具清单", "NG")],
)
def test_fixture_list_title_starts_with_a_model_code(tmp_path, title, expected):
    item = check(tmp_path, fixture_report(title=title), "L09", 2)

    assert item.status == expected, item.suggestions


def test_fixture_pdf_uses_printed_headers_when_conversion_repeats_a_sheet_name(tmp_path):
    from audit.checker_lib.li.proof_shard_b import fixture_list_sheets
    from audit.tools.carrier_proofs import CarrierWorkbook

    book = fixture_report()
    listing = book["检具清单"]
    book["检具认可报告"].title = "检具清单_2"
    guide = book.copy_worksheet(listing)
    guide["A1"] = "项目检具清单填写指南"
    book.copy_worksheet(listing)["B1"] = "填写指南"
    carrier = CarrierWorkbook(Original("target", tmp_path / "forms.pdf"), book, "pdf")
    assert fixture_list_sheets(carrier) == [listing]
    duplicate = book.copy_worksheet(listing)
    assert fixture_list_sheets(carrier) == [listing, duplicate]


def test_fixture_pdf_recognizes_only_the_title_above_its_own_attachment_table(tmp_path):
    from audit.checker_lib.li.proof_shard_b import fixture_report_sheets
    from audit.tools.carrier_proofs import CarrierWorkbook
    from documents.contracts import ConversionArtifact

    path = tmp_path / "forms.pdf"
    book = fixture_report()
    report = book.active
    other = book.copy_worksheet(report)
    guide = book.copy_worksheet(report)
    guide.title = "填写指南-检具认可报告"
    with fitz.open() as pdf:
        for number, y in enumerate((35, 430, 35, 35), 1):
            title = "检 具 认 可 报 告" + ("填写指南" if number == 3 else "")
            pdf.new_page().insert_text((20, y), title, fontname="china-s")
        pdf.save(path)

    def table(page):
        return {"A1": (page, (10, 70, 180, 95)), "A20": (page, (10, 210, 180, 230))}

    mapping = {book.index(sheet): table(page) for sheet, page in ((report, 1), (other, 2), (guide, 3))}
    artifact = ConversionArtifact(success=True, cell_regions=mapping)
    carrier = CarrierWorkbook(Original("target", path), book, "pdf", conversion_artifact=artifact)
    assert fixture_report_sheets(carrier) == [report]
    artifact.cell_regions[book.index(other)] = table(4)
    assert fixture_report_sheets(carrier) == [report, other]


@pytest.mark.parametrize("company", ["li", "nio"])
def test_fixture_pdf_binds_each_form_to_its_own_printed_header(tmp_path, native_table_pdf, company):
    from audit.checker_lib.li.proof_shard_b import fixture_list_sheets, fixture_report_sheets
    from audit.checker_lib.nio.proof_shard_b import fixture_sheets
    from audit.tools.carrier_proofs import CarrierWorkbook
    from documents.contracts import ConversionArtifact
    from documents.table.address import ref

    book = Workbook()
    book.remove(book.active)
    path = tmp_path / "forms.pdf"
    regions = {}
    with fitz.open() as pdf:

        def form(title, *pages):
            sheet = book.create_sheet(title)
            cells = regions[book.index(sheet)] = {}
            offset = 0
            for rows in pages:
                page = tmp_path / "page.pdf"
                positions = native_table_pdf(page, rows)
                with fitz.open(page) as original:
                    pdf.insert_pdf(original)
                for r, row in enumerate(rows, 1):
                    sheet.append(row)
                    for c in range(1, len(row) + 1):
                        cells[ref(offset + r, c)] = (len(pdf), positions[ref(r, c)][1])
                offset += len(rows)
            return sheet

        columns = ["序号", "零件号", "零件名称", "检具号", "检具名称", "检具数量"]
        form("填写指南-检具清单", [["项目检具清单填写指南"], columns])
        listing = form("填写指南-检具清单_2", [["检具清单"], columns, [1, "P1", "轴", "F1", "卡具", 1]])
        # Two unrelated tables cannot supply each other's missing header fields.
        form("附录", [["设备记录"], ["序号", "检具号"]], [["零件记录"], ["零件号", "检具名称"]])
        form("填写说明", [["清单中应填写序号、零件号、检具号、检具名称"]])
        report = form("检具清单_2", [["检具认可报告"], ["所附文件", "状态"], ["A", "合格"]])
        duplicate = form("报告副本", [["检具认可报告"], ["所附文件", "状态"], ["B", "未完成√"]])
        pdf.save(path)

    carrier = CarrierWorkbook(Original("target", path), book, "pdf", conversion_artifact=ConversionArtifact(success=True, cell_regions=regions))
    if company == "li":
        lists, reports = fixture_list_sheets(carrier), fixture_report_sheets(carrier)
    else:
        selected = fixture_sheets(carrier)
        lists, reports = selected.lists, selected.reports
    assert tuple(lists) == (listing,)
    assert set(reports) == {report, duplicate}


def test_the_title_can_continue_in_the_cell_to_its_right(tmp_path):
    workbook = fixture_report(title="项目检具清单")
    workbook["检具清单"]["A1"], workbook["检具清单"]["C1"] = "W04", "项目检具清单"

    assert check(tmp_path, workbook, "L09", 2).status == "NG"


def scanned_fixture(tmp_path, readings, rotation=0, *, draw=None):
    from types import SimpleNamespace

    from audit.tools import scan_transcription as scans
    from documents.conversion import convert_pdf_to_excel_auto

    path, copy = tmp_path / "list.pdf", tmp_path / "copy.pdf"
    with fitz.open() as pdf, fitz.open() as scan:
        page = pdf.new_page(width=595, height=400)
        for x in range(10, 571, 80):
            page.draw_line((x, 20), (x, 370))
        for y in range(20, 371, 50):
            page.draw_line((10, y), (570, y))
        if draw is not None:
            draw(page)
        target = scan.new_page(width=595, height=400)
        target.insert_image(target.rect, stream=page.get_pixmap(dpi=150).tobytes("png"))
        target.set_rotation(rotation)
        scan.save(path)

    with fitz.open(path) as pdf:
        upright = (-rotation) % 360
        grids = scans.ruled_grids(pdf[0], upright, scans._render(pdf, 0, 150, upright))
        pair = scans.ScanPair(rotation=upright, dpis=(150, 200), readings=readings, grids=grids)
        manifest = scans._draw_scans(pdf, copy, {1: pair}, {}, {})
    return path, SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)


@pytest.mark.parametrize("second,expected", [("", "NG"), (None, "UNABLE"), ("F1", "UNABLE")])
def test_fixture_form_blank_is_bound_to_its_value_cell_even_when_the_page_says_complete(tmp_path, monkeypatch, second, expected):
    from audit.engine.runtime import bind_runtime

    def read(value):
        blank = [""] * 7
        row = ["检具号：Fixture #", value, "制造方", "某厂", "", "", ""]
        return {"title": None, "header": [], "tables": [{"title": None, "columns": blank, "rows": [row, *[blank] * 7]}]}

    def page_flags(item, fields, witness, **options):
        flags = {name: name != "fixture_conclusion_is_na" for name in fields}
        for name, value in flags.items():
            witness({"kind": "pdf_page", "page": 1, "fact": name, "coverage": "complete", "observed_value": value}, name, visual=True)
        return flags

    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", page_flags)
    path, runtime = scanned_fixture(tmp_path, (read(""), read(second)), rotation=90)
    with bind_runtime(runtime):
        item = run(clause_of("L09", 1), path)
    assert item.status == expected
    if expected == "NG":
        (issue,) = [p for p in item.proof.proof_points() if p.kind == "scope_defect"]
        assert "检具号" in issue.observation
        assert issue.sources[0].locator.region == pytest.approx((90, 20, 170, 70), abs=1.5)


@pytest.mark.parametrize(
    "first,second,expected",
    [("", "", "NG"), ("W04", "W04", "PASS"), ("W04", "", "UNABLE"), ("W04", "X05", "UNABLE")],
)
def test_scanned_fixture_title_keeps_its_own_code_when_the_form_reference_moves(tmp_path, first, second, expected):
    from audit.engine.runtime import bind_runtime

    def read(title):
        blank = [""] * 7
        headings = ["序号", "零件号", "零件名称", "检具号", "检具名称", "检具数量", "备注"]
        rows = [["Z09", "", title, "", "", "", ""], headings, ["1", "P1", "轴", "F1", "卡具", "1", ""], *[blank] * 5]
        return {"title": None, "header": [], "tables": [{"title": None, "columns": blank, "rows": rows}]}

    path, runtime = scanned_fixture(tmp_path, (read("表号 A1/1\n" + first + "项目检具清单"), read(second + "项目检具清单 表号 A1/1")))
    with bind_runtime(runtime):
        item = run(clause_of("L09", 2), path)
    assert item.status == expected


@pytest.mark.parametrize(
    ("status", "negative"),
    [
        ("无（√）/合格（ ）/不合格（ ）", False),
        ("无（ ）/合格（√）/不合格（ ）", False),
        ("无（ ）/合格（ ）/不合格（√）", True),
        ("无()/合格()/不合格( √ )", True),
        ("无（ ）/完成（ ）/未完成（√）", True),
        ("☑不合格", True),
        ("■不合格", False),
    ],
)
def test_a_tick_belongs_to_its_own_option(tmp_path, status, negative):
    item = check(tmp_path, fixture_report(conclusion=None, status=status), "L09", 3)

    assert item.status == ("NG" if negative else "PASS"), item.suggestions


@pytest.mark.parametrize(("conclusion", "expected"), [("NA", "PASS"), ("已整改", "PASS"), (None, "NG")])
def test_a_failed_attachment_needs_a_written_conclusion_and_na_is_written(tmp_path, conclusion, expected):
    item = check(tmp_path, fixture_report(conclusion=conclusion, status="无（ ）/合格（ ）/不合格（√）"), "L09", 3)

    assert item.status == expected, item.suggestions


def test_the_formal_conclusion_not_an_earlier_mention_is_required(tmp_path):
    workbook = Workbook()
    report = workbook.active
    report.title = "检具认可报告"
    report["B16"] = "核查情况及认可结论见下表："
    report["B17"] = "1. 所附文件 Attachment"
    report["B18"], report["C18"] = "(1).三坐标检测报告", "无（ ）/合格（ ）/不合格（√）"
    report["B27"] = "备注Remark"
    report["B34"], report["B35"] = "2. 结 论 Conclusion", "（认可状态及后续是否有行动措施）"

    item = check(tmp_path, workbook, "L09", 3)

    assert item.status == "NG" and "结论" in item.suggestions


@pytest.mark.parametrize("company,leaf", [("li", "L09"), ("nio", "N11")])
@pytest.mark.parametrize("number", [1, 3])
@pytest.mark.parametrize("ok,located,expected", [(True, True, "PASS"), (False, True, "NG"), (True, False, "UNABLE"), (False, False, "UNABLE")])
def test_fixture_pdf_requires_the_witness_for_the_decisive_field(tmp_path, converted, monkeypatch, company, leaf, number, ok, located, expected):
    from audit.presets import preset_rule
    from documents.diagnostic_actions import project_diagnostic_actions

    path = pdf_with_text(tmp_path / "fixture.pdf", "检具清单 检具认可报告 所附文件")
    converted["error"] = "native_table_unconfirmed"
    decisive = "fixture_numbered_cells_filled" if number == 1 else "fixture_conclusion_present"
    supplier_fix = "检具清单" if number == 1 else "结论"
    locations = {}

    def read(item, fields, witness, **options):
        facts = {field: field != "fixture_conclusion_is_na" for field in fields}
        facts[decisive] = ok
        for i, (field, value) in enumerate(facts.items()):
            if field == decisive and not located:
                continue
            bounds = (10, 10 + 10 * i, 60, 20 + 10 * i)
            locations[field] = bounds
            witness({"kind": "pdf_page", "page": 1, "region": bounds, "fact": field, "coverage": "complete", "observed_value": value}, field, visual=True)
        return facts

    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", read)
    clause = getattr(importlib.import_module(f"audit.checkers.{company}.{leaf}.checker"), f"clause_{number}")
    text = next(row.text for row in preset_rule("理想" if company == "li" else "蔚来", leaf).clauses if row.id == clause.identifier)
    item = run(clause, path, rule_text=text)
    assert item.status == expected
    points = item.proof.proof_points()
    defects = [p for p in points if p.kind == "scope_defect"]
    semantic = {"diagnostic_schema_version": "2", "proof_points": [p.model_dump(mode="json") for p in points], "clause_id": clause.identifier}
    check = {"finding": {"status": item.status, "locator": {"semantic": semantic}}, "evidence": [s.model_dump(mode="json") for s in item.evidence.sources]}
    actions = project_diagnostic_actions(check, visible_file_ids={"target"}, target_file_version_id="target")
    if expected == "NG":
        assert [action["kind"] for action in actions] == ["scope_defect"]
        (defect,) = defects
        assert supplier_fix in defect.observation
        assert locations[decisive] in {s.locator.region for s in defect.sources}
        assert all(s.kind == "visual" and s.file_version_id == "target" for s in defect.sources)
    else:
        assert not defects
        assert all(action["action_kind"] == "reread" for action in actions)
        if located:
            assert locations[decisive] in {s.locator.region for s in item.proof.cited_sources()}


@pytest.mark.parametrize("company,leaf", [("li", "L09"), ("nio", "N11")])
@pytest.mark.parametrize(
    "number,conclusion,attachment_page,expected",
    [(1, False, 2, "NG"), (3, False, 2, "NG"), (3, None, 2, "UNABLE"), (3, True, 2, "PASS"), (3, False, 3, "UNABLE")],
)
def test_fixture_report_joins_only_its_own_pages_facts(tmp_path, converted, monkeypatch, company, leaf, number, conclusion, attachment_page, expected):
    path = tmp_path / "report.pdf"
    with fitz.open() as pdf:
        for title in ("检具清单", "检具认可报告", "检查表"):
            pdf.new_page().insert_text((20, 30), title + (" 所附文件" if len(pdf) == attachment_page else ""), fontname="china-s")
        pdf.save(path)
    converted["error"] = "native_table_unconfirmed"

    def read(item, fields, witness, **options):
        for page in (1, 2, 3):
            flags = {
                "fixture_list_present": page == 1,
                "fixture_numbered_cells_filled": page == 1,
                "fixture_numbered_row_present": page == 1,
                "fixture_report_present": page == 2 or (page == 3 and attachment_page == 2),
                "fixture_attachments_present": page == attachment_page,
                "fixture_conclusion_present": conclusion if page == 2 else not conclusion,
                "fixture_conclusion_is_na": False if conclusion else None,
            }
            for index, name in enumerate(fields):
                value = flags.get(name, page == 2)
                if value is None:
                    continue
                location = {"kind": "pdf_page", "page": page, "region": (0, 10 * index, 50, 10 * index + 10)}
                witness({**location, "fact": name, "coverage": "complete", "observed_value": value}, name, visual=True)
        # A single document-wide value cannot represent these different pages.
        return dict.fromkeys(fields)

    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", read)
    clause = getattr(importlib.import_module(f"audit.checkers.{company}.{leaf}.checker"), f"clause_{number}")
    item = run(clause, path, rule_text=preset_clause_text("理想" if company == "li" else "蔚来", clause.identifier))
    assert item.status == expected
    if expected == "NG":
        (defect,) = [point for point in item.proof.proof_points() if point.kind == "scope_defect"]
        assert {s.locator.page for s in defect.sources} == {2}
        assert not any(getattr(point, "point_id", None) == "fixture_conclusion_is_na" for point in item.proof.proof_points())
        if number == 3:
            assert {s.excerpt for s in defect.sources} == {"fixture_negative_attachment_selected", "fixture_conclusion_present"}


def test_a_visual_technical_failure_is_an_execution_error(tmp_path, converted, monkeypatch):
    path = pdf_with_text(tmp_path / "fixture.pdf", "检具清单 检具认可报告 所附文件")
    converted["error"] = "native_table_unconfirmed"

    def fail(*args, **kwargs):
        raise RuntimeError("service failed")

    monkeypatch.setattr("audit.engine.checkers.visual_facts.read_original_pdf_visual_facts", fail)
    assert run(clause_of("L09", 1), path).status == "ERR"


# ══════════════════════════════════════════════════════════════════════════════════════════════════
# L10
# ══════════════════════════════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    ("number", "visible", "reported", "expected"),
    [(4, False, False, "UNABLE"), (4, False, True, "UNABLE"), (4, True, True, "PASS"), (5, False, True, "UNABLE"), (5, False, False, "NG")],
)
def test_scanned_tooling_keeps_obscured_fields_separate_from_visible_pictures_and_signatures(tmp_path, number, visible, reported, expected):
    from audit.engine.runtime import bind_runtime

    blank = [""] * 7
    header = ["工艺类型", "一级分总成零件名称", "模具制造供应商", "实物照片", "模具存放地点", "", ""]
    body = ["注塑", "壳体", "某厂", "■", "仓库", "", ""]
    signature = ["编制", "■", "审核", "", "批准", "", ""]
    table = {"title": None, "columns": blank, "rows": [header, body, blank, signature, *[blank] * 4]}
    reading = {"title": None, "header": [], "tables": [table]}

    def draw(page):
        page.draw_rect((250, 20, 330, 70), fill=(0.8,) * 3)
        page.draw_rect((256, 75, 324, 115), fill=(0, 0, 0))
        page.draw_rect((98, 179, 162, 190), fill=(0, 0, 0))
        if visible:
            photo = BytesIO()
            Image.linear_gradient("L").save(photo, format="PNG")
            page.insert_image((256, 126, 324, 165), stream=photo.getvalue())

    def observe(response_schema, **kwargs):
        return {"_Cells": {"cells": []}, "_PhotoColumn": {"photograph": reported}, "_SignatureMarks": {"editor": reported, "reviewer": reported}}[response_schema["schema"]["title"]]

    path, runtime = scanned_fixture(tmp_path, (reading, reading), rotation=90, draw=draw)
    runtime.read_ocr_visual_facts = observe
    with bind_runtime(runtime):
        item = run(clause_of("L10", number), path)
    assert item.status == expected
    if expected == "NG":
        assert any(isinstance(out, Violated) and "审核" in out.defect.observation for out in item.proof.outcomes)


TOOLING_HEADERS = [
    "工艺类型",
    "一级分总成零件名称",
    "分总成组件或分序模具名称",
    "模具制造供应商",
    "模具存放地点",
    "零件质量评估",
    "模具分供方及实物VS 数据&标准验收",
    "模具量产性能评估",
    "模具维保评估",
    "模具设计尺寸",
    "实物照片",
    "实物确认(有/无)",
]


def tooling_row(**changes: object) -> list[object]:
    row: dict[str, object] = {
        "工艺类型": "注塑",
        "一级分总成零件名称": "管",
        "分总成组件或分序模具名称": "盖",
        "模具制造供应商": "模具厂",
        "模具存放地点": "仓库",
        "零件质量评估": "OK",
        "模具分供方及实物VS 数据&标准验收": "OK",
        "模具量产性能评估": "OK",
        "模具维保评估": "OK",
        "模具设计尺寸": "100×30×5",
        "实物照片": None,
        "实物确认(有/无)": "有",
    }
    row.update(changes)
    return [row[name] for name in TOOLING_HEADERS]


def tooling(rows: list[list[object]] | None = None, *, photo: bool = True, supplier: object = "继峰", signed: bool = True) -> Workbook:
    """A 模具验收报告 sheet: supplier and date on row 1, the table header on row 4, rows from row 5, 编制/审核 below."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "模具验收报告"
    sheet["A1"], sheet["D1"], sheet["H1"], sheet["L1"] = "零件供应商名称\n (Supplier name)", supplier, "提交日期\n (Submit date)", date(2025, 8, 27)
    sheet.merge_cells("A1:C1")
    sheet.merge_cells("H1:K1")
    for column, title in enumerate(TOOLING_HEADERS, 1):
        sheet.cell(4, column, title)
    data = rows if rows is not None else [tooling_row()]
    for index, row in enumerate(data, 5):
        for column, value in enumerate(row, 1):
            sheet.cell(index, column, value)
    last = 5 + len(data) + 1
    sheet.cell(last, 1, "编制Edit：")
    sheet.cell(last, 4, "审核Check：")
    if signed:
        sheet.cell(last, 2, "张三")
        sheet.cell(last, 5, "李四")
    if photo:
        sheet.add_image(picture(), "K5")
    return workbook


@pytest.mark.parametrize("number", range(1, 7))
def test_a_complete_tooling_report_passes_every_clause(tmp_path, number):
    item = check(tmp_path, tooling(), "L10", number)

    assert item.status == "PASS", item.suggestions


@pytest.mark.parametrize(("supplier", "expected"), [("继峰", "PASS"), ("/", "PASS"), ("NA", "PASS"), (None, "NG")])
def test_tooling_header_fields_are_filled(tmp_path, supplier, expected):
    item = check(tmp_path, tooling(supplier=supplier), "L10", 1)

    assert item.status == expected, item.suggestions


def test_a_missing_tooling_header_label_is_ng(tmp_path):
    workbook = tooling()
    workbook.active["H1"] = None

    item = check(tmp_path, workbook, "L10", 1)

    assert item.status == "NG" and "提交日期" in item.suggestions


@pytest.mark.parametrize(("value", "expected"), [("OK", "PASS"), ("/", "PASS"), ("NA", "PASS"), (None, "NG")])
def test_tooling_process_rows_need_every_assessment_column(tmp_path, value, expected):
    item = check(tmp_path, tooling([tooling_row(模具维保评估=value)]), "L10", 2)

    assert item.status == expected, item.suggestions


def test_a_template_prompt_row_is_not_checked_and_a_blank_process_ends_the_table(tmp_path):
    rows = [tooling_row(), tooling_row(工艺类型="请填写", 模具维保评估=None), [None] * 12, tooling_row(模具维保评估=None)]

    assert check(tmp_path, tooling(rows), "L10", 2).status == "PASS"


def test_a_tooling_sheet_with_no_process_row_is_ng(tmp_path):
    item = check(tmp_path, tooling([]), "L10", 2)

    assert item.status == "NG" and "工艺类型" in item.suggestions


def test_a_missing_tooling_column_is_ng(tmp_path):
    workbook = tooling()
    workbook.active["J4"] = None

    item = check(tmp_path, workbook, "L10", 3)

    assert item.status == "NG" and "模具设计尺寸" in item.suggestions


@pytest.mark.parametrize(
    ("second_size", "expected"),
    [("1000*300*5", "NG"), ("1000×300×5", "PASS"), ("1000 × 300.5 × 5", "PASS"), ("1000×300×5mm", "NG"), ("1000x300x5", "NG"), (None, "NG")],
)
def test_a_merged_tooling_process_checks_every_filled_row(tmp_path, second_size, expected):
    rows = [tooling_row(), tooling_row(工艺类型=None, 模具设计尺寸=second_size), [None] * 12]
    workbook = tooling(rows)
    workbook.active.merge_cells("A5:A7")

    item = check(tmp_path, workbook, "L10", 3)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize(("anchor", "expected"), [("K5", "PASS"), ("K9", "PASS"), ("A5", "NG"), (None, "NG")])
def test_tooling_photos_must_sit_under_the_photo_column(tmp_path, anchor, expected):
    workbook = tooling(photo=False)
    if anchor:
        workbook.active.add_image(picture(), anchor)

    item = check(tmp_path, workbook, "L10", 4)

    assert item.status == expected, item.suggestions


@pytest.mark.parametrize("with_pictures", [False, True])
def test_tooling_signature_pictures_count(tmp_path, with_pictures):
    workbook = tooling(signed=False, photo=False)
    last = 7
    if with_pictures:
        workbook.active.add_image(picture(), f"B{last}")
        workbook.active.add_image(picture(), f"E{last}")

    assert check(tmp_path, workbook, "L10", 5).status == ("PASS" if with_pictures else "NG")


def test_a_template_prompt_is_not_a_signature(tmp_path):
    workbook = tooling(signed=False, photo=False)
    workbook.active["B7"], workbook.active["E7"] = "合作伙伴模具管理部门-签名", "合作伙伴模具管理部门负责人-签名"

    assert check(tmp_path, workbook, "L10", 5).status == "NG"


def test_a_missing_signature_label_is_ng(tmp_path):
    workbook = tooling()
    workbook.active["D7"] = None

    item = check(tmp_path, workbook, "L10", 5)

    assert item.status == "NG" and "审核" in item.suggestions


@pytest.mark.parametrize(("value", "expected"), [("有", "PASS"), ("无", "PASS"), (" 有 ", "PASS"), ("有：", "NG"), ("是", "NG"), ("有（见图）", "NG"), (None, "NG")])
def test_tooling_object_confirmation_is_yes_or_no(tmp_path, value, expected):
    item = check(tmp_path, tooling([tooling_row(**{"实物确认(有/无)": value})]), "L10", 6)

    assert item.status == expected, item.suggestions


def test_an_unlabelled_row_with_content_is_checked_and_the_signature_row_ends_the_table(tmp_path):
    rows = [tooling_row(), tooling_row(工艺类型=None, **{"实物确认(有/无)": None})]

    assert check(tmp_path, tooling(rows), "L10", 6).status == "NG"
    assert check(tmp_path, tooling([tooling_row()]), "L10", 6, name="ok.xlsx").status == "PASS"


def test_dvp_ambiguous_result_column_is_not_missing(tmp_path):
    workbook = dvp()
    workbook.active["Q7"] = "试验结果"
    workbook.active.merge_cells("Q7:Q8")
    assert check(tmp_path, workbook, "L02", 6).status == "UNABLE"


@pytest.mark.parametrize(("picture_row", "expected"), [(2, "PASS"), (3, "NG"), (5, "NG")])
def test_phase_picture_columns_override_the_sheet_wide_picture_test(tmp_path, picture_row, expected):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "试验报告"
    sheet.append(["序号", "试验报告编号", "试验前图片", "试验中图片", "试验后图片"])
    sheet.append([1, "R-001", "见图", "见图", "见图"])
    sheet.append([None, "说明"])
    sheet.append([2, "R-002", "见图", "见图", "见图"])
    for column in "CDE":
        sheet.add_image(picture(), f"{column}{picture_row}")
    assert check(tmp_path, workbook, "L03", 5).status == expected


@pytest.mark.parametrize(("label", "expected"), [("After the tes", "NG"), ("After the test", "PASS")])
def test_phase_label_requires_complete_words_and_has_no_row_cutoff(tmp_path, label, expected):
    workbook = dpvr()
    sheet = workbook.active
    sheet["A5"], sheet["C5"] = "试验前", "试验中"
    sheet["E221"] = label
    sheet.add_image(picture(), "A6")
    assert check(tmp_path, workbook, "L03", 5).status == expected


def test_tooling_reviewer_cannot_supply_the_missing_compiler(tmp_path):
    book = tooling()
    book.active["B7"] = None
    result = check(tmp_path, book, "L10", 5)
    assert result.status == "NG" and "编制" in result.suggestions


def test_tooling_needs_a_photo_under_each_sheets_own_header(tmp_path):
    book = tooling()
    book.copy_worksheet(book.active).title = "模具验收文件"
    assert check(tmp_path, book, "L10", 4).status == "NG"
