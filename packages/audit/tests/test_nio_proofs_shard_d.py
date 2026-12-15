"""NIO N14-N17 clauses return ProofChecker-verified proofs over located cells, marks and converted PDF tables."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.checkers.nio.N14 import checker as n14
from audit.checkers.nio.N15 import checker as n15
from audit.checkers.nio.N16 import checker as n16
from audit.checkers.nio.N17 import checker as n17
from audit.clauses import Clause
from audit.contracts import AuditResultItem, GroupContextInput
from audit.presets import preset_clause_text
from audit.proofs import BlockedGap, ScopeDefect, UnreadGap
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook, load_workbook

VERSION = "target"


def run(clause: Clause, path: Path, *, verify: bool = True, audit_at: datetime | None = None) -> AuditResultItem:
    batch = GroupContextInput(audit_at=audit_at) if audit_at is not None else GroupContextInput()
    item = clause(Original(VERSION, path), batch)
    assert item.proof is not None, item.suggestions
    if verify:
        checked = ProofChecker.verify_clause_proof(
            item.proof,
            target_version=VERSION,
            allowed_versions={VERSION},
            rule_text=preset_clause_text("蔚来", clause.identifier),
            text_reader=_proof_text_reader({VERSION: path}, group=batch),
            field_criteria=clause.criteria_at(batch.audit_at),
        )
        assert checked.ok, (clause.identifier, checked.errors)
    return item


def save(tmp_path: Path, workbook: Workbook, name: str = "original.xlsx") -> Path:
    path = tmp_path / name
    workbook.save(path)
    workbook.close()
    return path


# ── N14 生产系统产能评估报告 ───────────────────────────────────────────────────────────────────────

CAPACITY_ROW: dict[str, Any] = {
    "线体/工序类别": "注塑",
    "参与测试线体数量": 1,
    "测试总时间（h）": 10,
    "净利用时间（h）": 8,
    "产出数量": 800,
    "合格品数": 760,
    "良率": 0.95,
    "单线体/工序总产出JPH": 100,
    "现有线体数": 1,
    "班次/天": 2,
    "小时/班（h）": 10,
    "每班净利用时间（h）": 8,
    "每月标准工作天数": 20,
    "累积良率": 0.95,
    "线体/工序预估月度产能": 30400,
    "SOP+1量纲": 20000,
    "SOP+1达成风险": "低风险",
    "SOP+2预估产能": 30000,
    "SOP+2量纲": 20000,
    "SOP+2达成风险": "低风险",
    "SOP+3预估产能": 30000,
    "SOP+3量纲": 20000,
    "SOP+3达成风险": "低风险",
}
CAPACITY_HEADER = {"零件名称": "扰流板", "零件号": "P-1", "供应商名称": "供应商A", "供应商编码": "/", "产能评估总体结论": "条件通过", "后续措施": "整改"}


def capacity(tmp_path: Path, *, title: str = "产能测试及评估", header: dict[str, Any] | None = None, **changes: Any) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row, (label, value) in enumerate({**CAPACITY_HEADER, **(header or {})}.items(), 1):
        sheet.cell(row, 1, label)
        sheet.cell(row, 2, value)
    row = {**CAPACITY_ROW, **changes}
    sheet.append(list(row))
    sheet.append(list(row.values()))
    return save(tmp_path, workbook)


CAPACITY = (n14.header_fields_filled, n14.capacity_rows_filled, n14.risk_matches_conclusion, n14.yield_is_qualified_over_output, n14.jph_is_output_over_time_and_lines, n14.monthly_capacity_is_product)


@pytest.mark.parametrize("clause", CAPACITY, ids=lambda clause: clause.identifier)
def test_n14_complete_capacity_sheet_passes_with_located_witnesses(tmp_path, clause):
    item = run(clause, capacity(tmp_path))

    assert item.status == "PASS"
    assert item.evidence is not None and item.evidence.sources


@pytest.mark.parametrize(
    ("clause", "path_changes", "expected"),
    [
        (n14.header_fields_filled, {"header": {"零件号": None}}, "NG"),
        (n14.capacity_rows_filled, {"合格品数": None}, "NG"),
        (n14.risk_matches_conclusion, {"SOP+1达成风险": "高风险", "header": {"产能评估总体结论": "通过"}}, "NG"),
        (n14.risk_matches_conclusion, {"header": {"后续措施": None}}, "NG"),
        (n14.yield_is_qualified_over_output, {"良率": 0.9}, "NG"),
        (n14.yield_is_qualified_over_output, {"产出数量": 0}, "NG"),
        (n14.yield_is_qualified_over_output, {"良率": "nan"}, "NG"),
        (n14.jph_is_output_over_time_and_lines, {"单线体/工序总产出JPH": 99}, "NG"),
        (n14.jph_is_output_over_time_and_lines, {"净利用时间（h）": 0}, "NG"),
        (n14.monthly_capacity_is_product, {"线体/工序预估月度产能": 1}, "NG"),
        (n14.yield_is_qualified_over_output, {"合格品数": "#DIV/0!"}, "UNABLE"),
        (n14.monthly_capacity_is_product, {"现有线体数": "#DIV/0!"}, "UNABLE"),
    ],
)
def test_n14_defects_are_proved_and_unreadable_cells_stay_open(tmp_path, clause, path_changes, expected):
    item = run(clause, capacity(tmp_path, **path_changes))

    assert item.status == expected


@pytest.mark.parametrize("clause", [CAPACITY[i - 1] for i in (2, 3, 4, 5, 6)], ids=lambda clause: clause.identifier)
def test_capacity_proof_must_cover_the_next_line_even_when_its_values_are_identical(tmp_path, clause):
    path = capacity(tmp_path)
    proof = run(clause, path).proof
    workbook = load_workbook(path)
    workbook.active.append(list(CAPACITY_ROW.values()))
    workbook.save(path)
    workbook.close()
    assert run(clause, path).status == "PASS"
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=VERSION,
        allowed_versions={VERSION},
        rule_text=preset_clause_text("蔚来", clause.identifier),
        text_reader=_proof_text_reader({VERSION: path}),
        field_criteria=clause.criteria_at(None),
    )
    assert "selected_field_mismatch" in checked.errors


@pytest.mark.parametrize(("actual", "status"), [("0.001350", "PASS"), ("0.001350001", "NG"), ("0.125%", "NG")])
def test_nio_yield_uses_exact_tolerance_and_numeric_cells(tmp_path, actual, status):
    assert run(n14.yield_is_qualified_over_output, capacity(tmp_path, 良率=actual, 合格品数=1)).status == status


def test_n14_high_risk_with_a_conditional_conclusion_passes(tmp_path):
    assert run(n14.risk_matches_conclusion, capacity(tmp_path, **{"SOP+2达成风险": "高风险"})).status == "PASS"


def test_n14_fractional_monthly_capacity_may_be_floor_or_ceiling(tmp_path):
    changes = {"累积良率": 0.955, "线体/工序预估月度产能": 30560}
    assert run(n14.monthly_capacity_is_product, capacity(tmp_path, **changes)).status == "PASS"
    assert run(n14.monthly_capacity_is_product, capacity(tmp_path, **{**changes, "线体/工序预估月度产能": 30562})).status == "NG"


def test_n14_missing_column_and_missing_rows_are_not_pass(tmp_path):
    workbook = Workbook()
    workbook.active.title = "产能测试及评估"
    workbook.active.append(["线体/工序类别", "合格品数"])
    workbook.active.append(["注塑", 1])
    missing = save(tmp_path, workbook)
    empty = Workbook()
    empty.active.title = "产能测试及评估"
    empty.active.append(list(CAPACITY_ROW))
    no_rows = save(tmp_path, empty, "empty.xlsx")

    for path, suffix in ((missing, "columns"), (no_rows, "rows")):
        owner = run(n14.capacity_rows_filled, path)
        dependent = run(n14.yield_is_qualified_over_output, path)
        assert owner.status == "NG" and isinstance(owner.proof.proof_points()[0], ScopeDefect)
        (gap,) = dependent.proof.proof_points()
        assert dependent.status == "UNABLE" and isinstance(gap, BlockedGap)
        assert (gap.dependency_clause_id, gap.dependency_point_id) == ("N14:2", f"产能测试及评估/{suffix}")


@pytest.mark.parametrize("clause", [n14.yield_is_qualified_over_output, n14.jph_is_output_over_time_and_lines, n14.monthly_capacity_is_product], ids=lambda clause: clause.identifier)
def test_n14_non_numeric_input_uses_the_original_format_not_the_sheet_name(tmp_path, clause, monkeypatch, native_table_pdf):
    path = capacity(tmp_path, title="table_1", **{"合格品数": "76O", "产出数量": "8OO", "现有线体数": "l"})
    assert run(clause, path).status == "NG"

    pdf = tmp_path / "source.pdf"
    with closing(load_workbook(path)) as book:
        regions = native_table_pdf(pdf, book.active.values)
    artifact = ConversionArtifact(success=True, xlsx_path=str(path), cell_regions={0: regions})
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *args, **kwargs: artifact)
    assert run(clause, pdf).status == "UNABLE"


@pytest.mark.parametrize(("line", "expected"), [("注塑", "NG"), (None, "UNABLE")])
def test_n14_pdf_is_read_through_its_converted_table_and_cites_the_pdf(tmp_path, monkeypatch, native_table_pdf, line, expected):
    import fitz

    pdf = tmp_path / "original.pdf"
    with closing(load_workbook(capacity(tmp_path, title="table_1", **{"良率": 0.5, "线体/工序类别": line}))) as book:
        regions = native_table_pdf(pdf, book.active.values)

    def convert(file_ref, *, enable_cache=True, doc_type=None):
        fresh = capacity(tmp_path, title="table_1", **{"良率": 0.5, "线体/工序类别": line})
        return ConversionArtifact(success=True, xlsx_path=str(fresh), strategy_used="mock_pdf", cell_regions={0: regions}, temp_files=[])

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    item = n14.yield_is_qualified_over_output(Original(VERSION, pdf))

    assert item.status == expected
    assert item.evidence is not None and item.evidence.source_format == "pdf" and item.evidence.conversion_strategies == ("mock_pdf",)

    unmapped_pdf = tmp_path / "unmapped.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), "产能评估 良率 注塑", fontname="china-s")
        document.save(unmapped_pdf)
    unmapped_item = n14.yield_is_qualified_over_output(Original("unmapped", unmapped_pdf))
    assert unmapped_item.status == "UNABLE"


# ── N15 项目问题清单 ───────────────────────────────────────────────────────────────────────────────

ISSUE_STATUS = ("过程审核问题是否完全关闭？", "检验体系审核问题是否完全关闭？", "供应商追溯体系评审问题是否完全关闭？", "其他专项问题")


def issues(tmp_path: Path, *, header: dict[str, Any] | None = None, status: str = "Yes", rows: list[list[Any]] | None = None, headline: list[str] | None = None) -> Path:
    future = (datetime.now() + timedelta(days=60)).strftime("%Y-%m-%d")
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "项目问题清单汇总"
    for index, (label, value) in enumerate({"车型": "ES6", "供应商名称": "供应商A", "零件编号": "P-1", "零件名称": "扰流板", **(header or {})}.items()):
        sheet.cell(1, index * 2 + 1, label)
        sheet.cell(1, index * 2 + 2, value)
    for index, label in enumerate(ISSUE_STATUS):
        sheet.cell(3, index * 2 + 1, label)
        sheet.cell(4, index * 2 + 1, status)
    sheet.append(headline or ["问题描述", "对应措施", "时间节点", "负责人", "整车/总成功/性能性、SOP+3产能风险、安全性、法律法规风险"])
    for row in rows if rows is not None else [["外观缺陷", "整改", future, "张三", "Yes"]]:
        sheet.append(row)
    return save(tmp_path, workbook)


@pytest.mark.parametrize(("value", "expected"), [("No：", "NG"), ("ＮＯ", "NG"), ("n O", "PASS")])
def test_risk_evaluates_the_whole_cell_with_its_frozen_case_policy(tmp_path, value, expected):
    result = run(n15.risk_classification_is_yes_or_no, issues(tmp_path, rows=[["异响", "更换", "2099/12/31", "张三", value]]))
    assert result.status == expected
    (check,) = result.proof.target_checks
    assert check.accepts(value) == (expected == "PASS")


ISSUES = (n15.header_fields_filled, n15.open_status_has_issue_description, n15.corrective_actions_complete_and_current, n15.risk_classification_is_yes_or_no)


@pytest.mark.parametrize("clause", ISSUES, ids=lambda clause: clause.identifier)
def test_n15_complete_issue_list_passes(tmp_path, clause):
    assert run(clause, issues(tmp_path)).status == "PASS"


@pytest.mark.parametrize(
    ("clause", "build", "expected"),
    [
        (n15.header_fields_filled, {"header": {"车型": "NA"}}, "NG"),
        (n15.header_fields_filled, {"header": {"零件名称": "/"}}, "PASS"),
        (n15.open_status_has_issue_description, {"status": "No", "rows": []}, "NG"),
        (n15.open_status_has_issue_description, {"status": "No"}, "PASS"),
        (n15.open_status_has_issue_description, {"status": "no", "rows": [["NA", None, None, None, None]]}, "NG"),
        (n15.corrective_actions_complete_and_current, {"rows": [["问题", None, "2999-01-01", "张三", "Yes"]]}, "NG"),
        (n15.corrective_actions_complete_and_current, {"rows": [["问题", "整改", "待定", "张三", "Yes"]]}, "NG"),
        (n15.corrective_actions_complete_and_current, {"rows": [["问题", "整改", "2001-01-01", "张三", "Yes"]]}, "NG"),
        (n15.corrective_actions_complete_and_current, {"rows": [["问题", "整改", "2999/1/5", None, "Yes"]]}, "NG"),
        (n15.corrective_actions_complete_and_current, {"rows": []}, "PASS"),
        (n15.corrective_actions_complete_and_current, {"headline": ["问题描述", "对应措施", "负责人"]}, "NG"),
        (n15.risk_classification_is_yes_or_no, {"rows": [["问题", "整改", "2999-01-01", "张三", "是"]]}, "NG"),
        (n15.risk_classification_is_yes_or_no, {"rows": [["问题", "整改", "2999-01-01", "张三", " yes "]]}, "PASS"),
        (n15.risk_classification_is_yes_or_no, {"rows": []}, "PASS"),
    ],
)
def test_n15_clauses_decide_from_cells(tmp_path, clause, build, expected):
    assert run(clause, issues(tmp_path, **build)).status == expected


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("整改 2031.6.16\n验证 2031/6/17", "PASS"),
        ("2031-6-16\n2031/2/30", "NG"),
        ("12031/6/16", "NG"),
        ("2031/6/160", "NG"),
        ("2031年6月16日", "NG"),
        ("2031/6/15", "NG"),
        (datetime(2031, 6, 15, 14, 30), "NG"),
        (datetime(2031, 6, 15, 14, 30, 1), "PASS"),
        ("=1+1", "UNABLE"),
    ],
)
def test_issue_deadline_uses_every_date_in_the_cell_and_the_frozen_audit_instant(tmp_path, written, expected):
    audit_at = datetime(2031, 6, 15, 14, 30)
    item = run(n15.corrective_actions_complete_and_current, issues(tmp_path, rows=[["异响", "更换", written, "张三", "Yes"]]), audit_at=audit_at)
    assert item.status == expected
    (check,) = (checkpoint for checkpoint in item.proof.target_checks if checkpoint.field == "时间节点")
    assert check.locator.cell == "C6"
    assert check.expect.as_of == audit_at and check.expect.policy.precision == "instant"


def test_an_earlier_audit_time_cannot_turn_the_same_deadline_into_a_pass(tmp_path):
    audit_at = datetime(2031, 6, 15, 14, 30)
    path = issues(tmp_path, rows=[["异响", "更换", audit_at, "张三", "Yes"]])
    clause = n15.corrective_actions_complete_and_current
    assert run(clause, path, audit_at=audit_at).status == "NG"
    earlier = run(clause, path, audit_at=audit_at - timedelta(seconds=1))
    assert earlier.status == "PASS"
    checked = ProofChecker.verify_clause_proof(
        earlier.proof,
        target_version=VERSION,
        allowed_versions={VERSION},
        rule_text=preset_clause_text("蔚来", clause.identifier),
        text_reader=_proof_text_reader({VERSION: path}),
        field_criteria=clause.criteria_at(audit_at),
    )
    assert "field_criterion_mismatch" in checked.errors


def test_n15_a_workbook_without_the_summary_sheet_blocks_its_details(tmp_path):
    workbook = Workbook()
    workbook.active.title = "其他"
    path = save(tmp_path, workbook)

    owner, *dependents = [run(clause, path) for clause in ISSUES]
    (point,) = owner.proof.proof_points()
    assert owner.status == "NG" and isinstance(point, ScopeDefect) and point.point_id == "sheet"
    for item in dependents:
        (gap,) = item.proof.proof_points()
        assert item.status == "UNABLE" and isinstance(gap, BlockedGap)
        assert (gap.dependency_clause_id, gap.dependency_point_id) == ("N15:1", "sheet")


# ── N16 零部件年度试验要求 ─────────────────────────────────────────────────────────────────────────


def annual(
    tmp_path: Path, *, level: Any = "关键件", supplier: Any = "3DA-宁波均胜汽车安全系统有限公司", vehicle: Any = "ES6", frequency: list[list[Any]] | None = None, samples: list[Any] | None = None
) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "表格"
    sheet["A1"], sheet["A2"] = "质量等级", level
    sheet["C1"], sheet["C2"] = "供应商代码-全称", supplier
    sheet["E1"], sheet["E2"] = "车型", vehicle
    sheet.append([])
    sheet.append(["试验项目", "测试频率", "样本数量"])
    for item, freq in frequency if frequency is not None else [["ELV试验", "每两年"], ["盐雾", "每年"]]:
        sheet.append([item, freq])
    start = 5
    for offset, value in enumerate(samples if samples is not None else ["3pcs", "NA", "3件/次"]):
        sheet.cell(start + 1 + offset, 3, value)
    sheet.cell(14, 1, "签署栏")
    sheet.cell(15, 1, "试验要求栏")
    sheet.append([])
    sheet.append(["试验项目", "试验要求", "试验标准/方法"])
    sheet.append(["盐雾", "48h", "GB/T 2423"])
    sheet.append(["ELV试验", "/", "IEC"])
    return save(tmp_path, workbook)


def test_annual_frequency_and_quality_checkpoints_preserve_punctuation(tmp_path):
    result = run(n16.test_frequency_matches_item, annual(tmp_path, frequency=[["ELV试验：", "每年"], ["禁限用", "每两年："]]))
    assert result.status == "NG"
    first, second = result.proof.target_checks
    assert first.locator.cell == "B5" and first.accepts("每年")
    assert second.locator.cell == "B6" and not second.accepts("每两年：")
    unread = run(n16.test_frequency_matches_item, annual(tmp_path, frequency=[["ELV试验", "=1+1"]]))
    assert unread.status == "UNABLE"
    assert any(check.locator.cell == "B5" and check.accepts("每两年") for check in unread.proof.target_checks)
    result = run(n16.quality_level_is_a_listed_level, annual(tmp_path, level="关键件："))
    assert result.status == "NG"
    assert result.proof.target_checks[0].locator.cell == "A2"


ANNUAL = (
    n16.quality_level_is_a_listed_level,
    n16.test_frequency_matches_item,
    n16.supplier_name_is_code_dash_full_name,
    n16.sample_quantity_has_a_digit,
    n16.test_requirement_columns_filled,
    n16.vehicle_model_is_filled,
)


@pytest.mark.parametrize("clause", ANNUAL, ids=lambda clause: clause.identifier)
def test_n16_complete_annual_table_passes(tmp_path, clause):
    assert run(clause, annual(tmp_path)).status == "PASS"


@pytest.mark.parametrize(
    ("clause", "build", "expected"),
    [
        (n16.quality_level_is_a_listed_level, {"level": "关键件（A类）"}, "NG"),
        (n16.quality_level_is_a_listed_level, {"level": "一 般 件"}, "PASS"),
        (n16.quality_level_is_a_listed_level, {"level": "NA"}, "NG"),
        (n16.test_frequency_matches_item, {"frequency": [["ELV试验", "每年"]]}, "NG"),
        (n16.test_frequency_matches_item, {"frequency": [["盐雾", "每两年"]]}, "NG"),
        (n16.test_frequency_matches_item, {"frequency": [["盐雾", "每半年"], ["EMC试验", "每两年"]]}, "PASS"),
        (n16.test_frequency_matches_item, {"frequency": [["盐雾", None]]}, "NG"),
        (n16.test_frequency_matches_item, {"frequency": []}, "NG"),
        (n16.supplier_name_is_code_dash_full_name, {"supplier": "宁波均胜汽车安全系统有限公司"}, "NG"),
        (n16.supplier_name_is_code_dash_full_name, {"supplier": "3DA－宁波均胜"}, "NG"),
        (n16.supplier_name_is_code_dash_full_name, {"supplier": None}, "NG"),
        (n16.sample_quantity_has_a_digit, {"samples": ["若干"]}, "NG"),
        (n16.sample_quantity_has_a_digit, {"samples": ["NA", None]}, "NG"),
        (n16.test_requirement_columns_filled, {}, "PASS"),
        (n16.vehicle_model_is_filled, {"vehicle": None}, "NG"),
        (n16.vehicle_model_is_filled, {"vehicle": "NA"}, "NG"),
    ],
)
def test_n16_clauses_decide_from_cells(tmp_path, clause, build, expected):
    assert run(clause, annual(tmp_path, **build)).status == expected


def test_n16_every_annual_sheet_is_checked_and_a_file_without_one_fails(tmp_path):
    workbook = Workbook()
    for title, level in (("表格", "关键件"), ("表格2", "关键件")):
        sheet = workbook.create_sheet(title)
        sheet["A1"], sheet["A2"] = "质量等级", level
    workbook.remove(workbook["Sheet"])
    workbook["表格2"]["A2"] = "重要件（A类）"
    # Only the sheet named 表格 is an annual test sheet; the other one is not read.
    assert run(n16.quality_level_is_a_listed_level, save(tmp_path, workbook)).status == "PASS"
    anchored = Workbook()
    anchored.active.title = "第一页"
    anchored.active["A1"], anchored.active["A2"] = "质量等级", "待定"
    assert run(n16.quality_level_is_a_listed_level, save(tmp_path, anchored, "anchored.xlsx")).status == "NG"
    other = Workbook()
    other.active.title = "封面"
    assert run(n16.quality_level_is_a_listed_level, save(tmp_path, other, "other.xlsx")).status == "NG"


def test_n16_a_missing_column_is_ng_and_unreadable_cells_are_unable(tmp_path):
    workbook = Workbook()
    workbook.active.title = "表格"
    workbook.active.append(["试验项目", "样本数量"])
    workbook.active.append(["盐雾", "3"])
    assert run(n16.test_frequency_matches_item, save(tmp_path, workbook)).status == "NG"
    errored = Workbook()
    errored.active.title = "表格"
    errored.active.append(["试验项目", "测试频率"])
    errored.active.append(["盐雾", "#DIV/0!"])
    assert run(n16.test_frequency_matches_item, save(tmp_path, errored, "errored.xlsx")).status == "UNABLE"


# ── N17 零件提交保证书 ─────────────────────────────────────────────────────────────────────────────

PSW_FIELDS = (
    ("重量(kg)", 0.12),
    ("零件名称", "扰流板"),
    ("理想汽车零件号", "L123"),
    ("供方料号", "S123"),
    ("图纸号", "D123"),
    ("模具穴号", "1"),
    ("工程更改版本", "A"),
    ("版本日期", "2026-08-01"),
    ("街道地址", "示例路1号"),
    ("城市", "上海"),
    ("省", "上海"),
    ("国家", "中国"),
    ("顾客名称", "理想汽车"),
    ("设计开发", "张三"),
    ("采购工程", "李四"),
    ("PTC", "王五"),
)


def psw(
    tmp_path: Path,
    *,
    drop: tuple[str, ...] = (),
    values: dict[str, Any] | None = None,
    supplier: Any = "示例总公司/S001",
    reason: str | None = "☒ 首次提交",
    disposition: tuple[str, str, str] = ("☒ 批准", "☐ 条件批准", "☐ 拒绝"),
    results: tuple[str, ...] = ("☒ 尺寸测量", "☒ 外观标准", "☒ 材料和功能试验", "☒ 统计过程数据"),
    satisfied: str = "☒ 是",
    approval_date: Any = None,
    comments: Any = None,
    weight_format: str = "0.0000",
    delivery: list[list[Any]] | None = None,
    signature: Any = "赵六",
) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "零件提交保证书"
    sheet["A1"] = "零件提交保证书 PSW"
    sheet["A2"], sheet["D2"] = "供应商名称/供应商代码", "顾客名称"
    sheet["A3"], sheet["D3"] = supplier, "理想汽车"
    for row, (label, value) in enumerate(PSW_FIELDS, 4):
        if label in drop:
            continue
        sheet.cell(row, 1, label)
        sheet.cell(row, 2, (values or {}).get(label, value))
    sheet["B4"].number_format = weight_format
    sheet["A21"], sheet["A22"] = "提交原因", reason
    sheet["A25"] = "认可情况"
    sheet["B25"], sheet["C25"], sheet["D25"] = disposition
    for row, text in enumerate(results, 30):
        sheet.cell(row, 1, text)
    sheet["A35"], sheet["B35"] = "这些结果均满足所有图纸和规范要求", satisfied
    sheet["A37"], sheet["B37"] = "经授权的供方代表签字", signature
    sheet["A38"], sheet["B38"] = "补充评论", comments
    sheet["P26"], sheet["Q26"] = "日期", approval_date
    sheet["F37"] = "日期"
    lists = workbook.create_sheet("生产件批准交付物文件清单")
    lists.append(["生产件批准交付物文件清单"])
    lists.append(["项目", "附件"])
    for row in delivery if delivery is not None else [["零件认证相关", None], ["尺寸报告", "尺寸报告.xlsx"], ["材料报告", "/"], ["备注", None]]:
        lists.append(row)
    return save(tmp_path, workbook, "psw.xlsx")


PSW_CLAUSES = (
    n17.deliverables_have_attachments,
    n17.weight_has_four_decimals,
    n17.company_seal_or_authorization,
    n17.supplier_name_slash_code,
    n17.signature_and_seal_present,
    n17.key_fields_filled,
    n17.submission_reason_selected,
    n17.disposition_and_results_marked,
    n17.conditional_approval_date_current,
    n17.conditional_approval_comments_filled,
)
STRUCTURE = (0, 1, 3, 5, 6, 7, 8, 9)


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    for name in ("PPAP_MODEL_VISION_MODEL", "PPAP_MODEL_VISION_API_KEY", "PPAP_MODEL_VISION_BASE_URL"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr("documents.ai.run_json", lambda *args, **kwargs: pytest.fail("PSW must not call the text model"))


@pytest.mark.parametrize("index", STRUCTURE, ids=lambda index: PSW_CLAUSES[index].identifier)
def test_n17_complete_warrant_passes_structure_clauses(tmp_path, index):
    item = run(PSW_CLAUSES[index], psw(tmp_path))

    assert item.status == "PASS"
    assert item.evidence is not None and item.evidence.sources


@pytest.mark.parametrize("clause", [n17.supplier_name_slash_code, n17.key_fields_filled], ids=lambda c: c.identifier)
@pytest.mark.parametrize(("value", "expected"), [(None, "NG"), ("=1+1", "UNABLE")])
def test_warrant_supplier_missing_or_unread_uses_the_value_cell(tmp_path, clause, value, expected):
    # A2 is the supplier caption. A3 is its only slot before the weight caption in A4.
    result = run(clause, psw(tmp_path, supplier=value))
    assert result.status == expected
    (point,) = result.proof.proof_points()
    if expected == "NG":
        assert point.kind == "target_defect" and point.actual == ""
        assert point.source.locator.cell == "A3"
    else:
        assert point.kind == "unread_gap" and [s.locator.cell for s in point.sources] == ["A3"]


def test_warrant_supplier_zero_is_a_written_value_with_invalid_format(tmp_path):
    path = psw(tmp_path, supplier=0)
    assert run(n17.supplier_name_slash_code, path).status == "NG"
    assert run(n17.key_fields_filled, path).status == "PASS"


@pytest.mark.parametrize("clause", [n17.supplier_name_slash_code, n17.key_fields_filled], ids=lambda c: c.identifier)
def test_warrant_supplier_skips_a_bilingual_caption_and_inspects_all_slots(tmp_path, clause):
    path = psw(tmp_path, supplier="Organization Name / Vendor Code")
    workbook = load_workbook(path)
    workbook.active.insert_rows(4, amount=2)
    workbook.save(path)
    missing = run(clause, path)
    assert missing.status == "NG"
    (defect,) = missing.proof.proof_points()
    assert defect.kind == "scope_defect"
    assert [source.locator.cell for source in defect.scope.searched_sources] == ["A4", "A5"]

    workbook.active["A5"] = "示例总公司/S001"
    workbook.save(path)
    workbook.close()
    assert run(clause, path).status == "PASS"


def test_n17_seal_and_signature_are_not_invented_for_a_workbook_without_pictures(tmp_path):
    path = psw(tmp_path)

    assert run(n17.company_seal_or_authorization, path).status == "NG"
    assert run(n17.signature_and_seal_present, path).status == "NG"


@pytest.mark.parametrize(
    ("index", "build", "expected"),
    [
        (0, {"delivery": [["尺寸报告", None], ["备注", None]]}, "NG"),
        (0, {"delivery": [["零件认证相关", None], ["备注", None]]}, "NG"),
        (0, {"delivery": [["项目", "附件"], ["备注", None]]}, "NG"),
        (0, {"delivery": [["尺寸报告", "/"], ["=A1", "备注"]]}, "UNABLE"),
        (0, {"delivery": [["尺寸报告", "/"], ["项目", "=B3"]]}, "UNABLE"),
        (0, {"delivery": [["尺寸报告", "NA"], ["备注", None]]}, "PASS"),
        (1, {"weight_format": "General"}, "NG"),
        (1, {"values": {"重量(kg)": "0.12345kg"}}, "NG"),
        (1, {"values": {"重量(kg)": "0.1234 kg"}}, "PASS"),
        (1, {"values": {"重量(kg)": "约重"}}, "NG"),
        (1, {"drop": ("重量(kg)",)}, "NG"),
        (3, {"supplier": "示例总公司"}, "NG"),
        (3, {"supplier": "甲/乙/丙"}, "NG"),
        (3, {"supplier": "示例总公司/"}, "NG"),
        (5, {"drop": ("PTC",)}, "NG"),
        (5, {"values": {"设计开发": None}}, "NG"),
        (5, {"values": {"图纸号": "模具穴号"}}, "NG"),
        (5, {"values": {"供方料号": "NA"}}, "PASS"),
        (6, {"reason": "☐ 首次提交"}, "NG"),
        (6, {"reason": None}, "NG"),
        (7, {"disposition": ("☐ 批准", "☐ 条件批准", "☐ 拒绝")}, "NG"),
        (7, {"disposition": ("☒ 批准", "☒ 条件批准", "☐ 拒绝")}, "NG"),
        (7, {"results": ("☒ 尺寸测量", "☐ 外观标准", "☒ 材料和功能试验", "☒ 统计过程数据")}, "NG"),
        (7, {"satisfied": "☐ 是"}, "NG"),
        (7, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝"), "results": ("尺寸测量", "外观标准", "材料和功能试验", "统计过程数据")}, "PASS"),
        (8, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝"), "approval_date": (date.today() - timedelta(days=10)).isoformat()}, "PASS"),
        (8, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝"), "approval_date": (date.today() - timedelta(days=93)).isoformat()}, "NG"),
        (8, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝"), "approval_date": (date.today() + timedelta(days=1)).isoformat()}, "NG"),
        (8, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝"), "approval_date": "2026-02-30"}, "NG"),
        (8, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝")}, "NG"),
        (9, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝")}, "NG"),
        (9, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝"), "comments": "/"}, "PASS"),
        (9, {"disposition": ("☐ 批准", "☐ 条件批准", "☒ 拒绝")}, "PASS"),
    ],
)
def test_n17_clauses_decide_from_cells_and_marks(tmp_path, index, build, expected):
    item = run(PSW_CLAUSES[index], psw(tmp_path, **build))

    assert item.status == expected, item.suggestions


def test_n17_a_workbook_picture_in_the_stamp_field_without_a_model_stays_unable(tmp_path):
    from io import BytesIO

    from openpyxl.drawing.image import Image as XlImage
    from PIL import Image

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "零件提交保证书"
    sheet["A1"], sheet["A5"], sheet["B5"], sheet["A6"] = "零件提交保证书", "经授权的供方代表签字", None, "公司名称（公司章）"
    sheet["D6"] = None
    data = BytesIO()
    Image.new("RGB", (8, 8), "red").save(data, format="PNG")
    data.seek(0)
    sheet.add_image(XlImage(data), "B5")
    sheet["A8"] = "认可情况"
    path = save(tmp_path, workbook, "drawn.xlsx")

    for clause in (n17.company_seal_or_authorization, n17.signature_and_seal_present):
        item = run(clause, path)
        assert item.status in {"UNABLE", "NG"}


def test_n17_pdf_uses_the_converted_table_for_field_clauses_and_pages_for_marks(tmp_path, monkeypatch, native_table_pdf):
    pdf = tmp_path / "psw.pdf"
    converted = psw(tmp_path)
    with closing(load_workbook(converted)) as book:
        regions = native_table_pdf(pdf, book.active.values)
    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=True, xlsx_path=str(converted), strategy_used="mock_pdf", cell_regions={0: regions}, temp_files=[]),
    )

    item = n17.weight_has_four_decimals(Original(VERSION, pdf))

    assert item.status in {"PASS", "NG"}
    assert item.evidence is not None and item.evidence.source_format == "pdf" and item.evidence.conversion_strategies == ("mock_pdf",)


def test_n17_unreadable_pdf_conversion_is_an_execution_error_for_field_clauses(tmp_path, monkeypatch):
    import fitz

    pdf = tmp_path / "psw.pdf"
    with fitz.open() as document:
        document.new_page().insert_text((72, 72), "零件提交保证书 重量(kg) 0.12", fontname="china-s")
        document.save(pdf)
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=False))

    assert n17.weight_has_four_decimals(Original(VERSION, pdf)).status == "ERR"


def word_psw(path: Path) -> None:
    import docx

    document = docx.Document()
    document.add_paragraph("DOCX PSW 测试表单")
    delivery = document.add_table(rows=3, cols=2)
    delivery.cell(0, 0).merge(delivery.cell(0, 1)).text = "生产件批准交付物文件清单"
    delivery.cell(1, 0).text, delivery.cell(1, 1).text = "项目", "附件"
    delivery.cell(2, 0).text, delivery.cell(2, 1).text = "尺寸报告", "尺寸报告.xlsx"
    main = document.add_table(rows=60, cols=6)
    main.cell(0, 0).merge(main.cell(0, 5)).text = "零件提交保证书 PSW"
    main.cell(1, 0).text, main.cell(1, 3).text = "供应商名称/供应商代码", "顾客名称"
    main.cell(2, 0).text, main.cell(2, 3).text = "示例总公司/S001", "理想汽车"
    for row, (label, value) in enumerate((("重量(kg)", "1.2345"), *PSW_FIELDS[1:]), 3):
        main.cell(row, 0).text, main.cell(row, 1).text = label, str(value)
    main.cell(19, 0).text, main.cell(19, 1).text = "经授权的供方代表签字", "赵六"
    main.cell(31, 0).text, main.cell(32, 0).text = "提交原因", "☒ 首次提交"
    main.cell(44, 0).text = "认可情况"
    for column, label in enumerate(("批准", "条件批准", "拒绝"), 1):
        main.cell(44, column).text = f"{'☒' if column == 1 else '☐'} {label}"
    for row, label in enumerate(("尺寸测量", "外观标准", "材料和功能试验", "统计过程数据"), 49):
        main.cell(row, 0).text = f"☒ {label}"
    main.cell(54, 0).text, main.cell(54, 1).text = "这些结果均满足所有图纸和规范要求", "☒ 是"
    document.save(path)


def test_n17_word_clauses_verify_against_original_cells_and_keep_visuals_open(tmp_path):
    path = tmp_path / "psw.docx"
    word_psw(path)

    items = [run(clause, path) for clause in PSW_CLAUSES]

    assert [item.status for item in items] == ["PASS", "PASS", "NG", "PASS", "NG", "PASS", "PASS", "PASS", "PASS", "PASS"]
    assert items[0].evidence is not None and items[0].evidence.source_format == "docx"
    assert all(source.locator.kind == "docx_cell" for item in items[:2] for source in item.evidence.sources)


def test_n17_approval_uses_each_option_and_only_its_own_conditional_fields(tmp_path):
    conditional = ("☐批准", "☑条件批准", "☐拒绝")
    path = psw(tmp_path)
    with closing(load_workbook(path)) as workbook:
        workbook.active["A30"], workbook.active["A33"] = "☐ 尺寸测量", None
        workbook.save(path)
    item = run(PSW_CLAUSES[7], path)
    assert item.status == "NG"
    assert {point.kind for point in item.proof.outcomes} >= {"violated", "undetermined"}

    path = psw(tmp_path, disposition=conditional, approval_date="2026-02-30")
    with closing(load_workbook(path)) as workbook:
        workbook.active["P30"], workbook.active["Q30"] = "计划评审日期", date.today()
        workbook.active["H38"] = "供方联系人"
        workbook.save(path)
    assert run(PSW_CLAUSES[8], path).status == "NG"
    with closing(load_workbook(path)) as workbook:
        workbook.active["Q26"] = "待定"
        workbook.save(path)
    assert run(PSW_CLAUSES[8], path).status == "NG"
    assert run(PSW_CLAUSES[9], path).status == "NG"
    with closing(load_workbook(path)) as workbook:
        workbook.active["A39"] = "/"
        workbook.save(path)
    assert run(PSW_CLAUSES[9], path).status == "PASS"


@pytest.mark.parametrize(("signature_read", "expected"), [(False, "NG"), (True, "UNABLE")])
def test_n17_word_typed_name_cannot_replace_absent_signature_image(tmp_path, monkeypatch, signature_read, expected):
    from io import BytesIO

    import docx
    from PIL import Image

    path = tmp_path / "stamp-only.docx"
    word_psw(path)
    document = docx.Document(path)
    warrant = document.tables[1]
    warrant.cell(19, 1).text = "王某"
    warrant.cell(21, 0).text = "公司名称（公司章）"
    stamp = BytesIO()
    Image.new("RGB", (60, 60), "red").save(stamp, format="PNG")
    stamp.seek(0)
    warrant.cell(21, 1).paragraphs[0].add_run().add_picture(stamp)
    document.save(path)

    def read(images, fields, witness, **kwargs):
        assert len(images) == 1
        facts = {"authorized_signature_present": False, "psw_stamp_present": True}
        for field, value in facts.items():
            witness({**images[0].locator, "fact": field, "observed_value": value}, str(value), visual=True)
        return {**facts, "authorized_signature_present": signature_read}

    monkeypatch.setattr("audit.engine.checkers.psw_docx_evidence.observe_ocr_images", read)
    item = run(n17.signature_and_seal_present, path)
    assert item.status == expected
    if expected == "NG":
        assert "缺少经授权的供方代表签字" in item.suggestions

    from audit.checkers.li.L17.checker import clause_5 as li_signature

    assert li_signature(Original(VERSION, path)).status == "PASS"


@pytest.mark.parametrize(("drawn", "ruled"), [(False, False), (True, False), (False, True)])
def test_n17_pdf_requires_a_signature_image_in_the_authorized_field(tmp_path, monkeypatch, drawn, ruled):
    import fitz
    from audit.checkers.li.L17.checker import clause_5 as li_signature
    from audit.engine.checkers.psw_visual_evidence import SIGNATURE_IMAGE_DESCRIPTION

    path = tmp_path / "warrant.pdf"
    with fitz.open() as document:
        page = document.new_page(width=600, height=850)
        if ruled:
            # The printed underline belongs to the ruled field. A graphic elsewhere on the page does not.
            columns, rows = (35, 145, 349, 407), (610, 627, 647, 663)
            for x1, x2 in zip(columns, columns[1:]):
                for y1, y2 in zip(rows, rows[1:]):
                    page.draw_rect(fitz.Rect(x1, y1, x2, y2), color=None, fill=(1, 1, 1))
            page.draw_rect(fitz.Rect(145, 646.3, 349, 647), color=None, fill=(0, 0, 0))
            page.draw_rect(fitz.Rect(40, 70, 55, 85), color=None, fill=(0, 0, 1))
        for x, y, label in [(30, 50, "零件提交保证书"), (400, 600, "公司名称（公司章）"), (40, 640, "经授权的供方代表签字"), (350, 640, "日期"), (40, 740, "认可情况")]:
            page.insert_text((x, y), label, fontname="china-s", fontsize=8)
        page.draw_rect(fitz.Rect(450, 625, 500, 665), color=(1, 0, 0), fill=(1, 0, 0))
        page.insert_text((200, 640), "Ming Wang")
        if drawn:
            page.draw_polyline([(185, 644), (195, 631), (185, 643), (217, 637)])
        document.save(path)
    descriptions = []

    def observe(images, fields, witness, **kwargs):
        raw = images[0].locator
        facts = {}
        for field, description in fields.items():
            if field == "authorized_signature_present":
                descriptions.append(description)
            value = True  # Either the visible name or the signature image, as requested.
            witness({**raw, "fact": field, "observed_value": value}, str(value), visual=True)
            facts[field] = value
        return {"pdf:1": facts}

    monkeypatch.setattr("audit.engine.checkers.psw_scope.observe_ocr_scopes", observe)
    doc = Original(VERSION, path)
    assert li_signature(doc).status == "PASS"
    result = n17.signature_and_seal_present(doc)
    assert result.status == ("PASS" if drawn else "NG")
    assert (SIGNATURE_IMAGE_DESCRIPTION in descriptions) == drawn
    if not drawn:
        (defect,) = [point.defect for point in result.proof.outcomes if point.kind == "violated"]
        assert defect.sources[0].locator.page == 1
        assert defect.sources[0].locator.region[2] <= 350


@pytest.mark.parametrize(("anchor", "expected"), [("注塑", "NG"), ("#DIV/0!", "UNABLE")])
def test_n14_yield_needs_a_known_row_but_not_an_unrelated_row(tmp_path, anchor, expected):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "产能测试及评估"
    sheet.append(["线体/工序类别", "合格品数", "产出数量", "良率"])
    sheet.append([anchor, 9, 10, 1])
    sheet.append(["涂装", "#DIV/0!", 10, 1])
    item = run(n14.yield_is_qualified_over_output, save(tmp_path, workbook))
    assert item.status == expected
    assert item.proof.scope.unread
    if expected == "NG":
        defect = next(outcome.defect for outcome in item.proof.outcomes if outcome.kind == "violated")
        assert {s.locator.cell for s in defect.sources} == {"A2", "B2", "C2", "D2"}


@pytest.mark.parametrize(("attachment", "status"), [("报告.xlsx", "PASS"), (None, "NG")])
def test_n17_checks_a_project_beyond_the_first_5000_rows(tmp_path, attachment, status):
    path = psw(tmp_path, delivery=[])
    workbook = load_workbook(path)
    sheet = workbook["生产件批准交付物文件清单"]
    sheet["A5001"] = "尺寸报告"
    sheet["B5001"] = attachment
    item = run(n17.deliverables_have_attachments, save(tmp_path, workbook))
    assert item.status == status
    assert any(check.locator.cell == "B5001" for check in item.proof.target_checks)


def test_n15_an_open_issue_requires_one_read_description(tmp_path):
    clause = n15.open_status_has_issue_description
    only_unread = run(clause, issues(tmp_path, status="No", rows=[["#DIV/0!"]]))
    assert only_unread.status == "UNABLE"
    described = run(clause, issues(tmp_path, status="No", rows=[["#DIV/0!"], ["划痕"]]))
    assert described.status == "PASS"


def test_n16_a_known_invalid_quantity_is_independent_of_an_unread_quantity(tmp_path):
    item = run(n16.sample_quantity_has_a_digit, annual(tmp_path, samples=["若干", "#DIV/0!"]))
    assert item.status == "NG"
    assert item.proof.scope.unread
    assert [s.locator.cell for s in next(outcome.defect for outcome in item.proof.outcomes if outcome.kind == "violated").sources] == ["C6"]


@pytest.mark.parametrize(("heading", "gap_type"), [("数量备注", BlockedGap), ("#DIV/0!", UnreadGap), ("=1+1", UnreadGap), ("产出数量", BlockedGap)])
def test_n14_missing_yield_is_a_defect_even_when_output_is_duplicated(tmp_path, heading, gap_type):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "产能测试及评估"
    sheet.append(["线体/工序类别", "合格品数", "产出数量", heading])
    sheet.append(["注塑", 9, 10, 1])
    path = save(tmp_path, workbook)
    dependent = run(n14.yield_is_qualified_over_output, path)
    gaps = dependent.proof.proof_points()
    assert dependent.status == "UNABLE" and gaps and all(isinstance(gap, gap_type) for gap in gaps)
    if gap_type is BlockedGap:
        (gap,) = gaps
        owner = run(n14.capacity_rows_filled, path)
        assert owner.status == "NG" and isinstance(owner.proof.proof_points()[0], ScopeDefect)
        assert gap.dependency_clause_id == "N14:2"


def test_n14_duplicate_output_with_yield_present_needs_review(tmp_path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "产能测试及评估"
    sheet.append(["线体/工序类别", "合格品数", "产出数量", "产出数量", "良率"])
    sheet.append(["注塑", 9, 10, 12, 0.9])
    assert run(n14.yield_is_qualified_over_output, save(tmp_path, workbook)).status == "UNABLE"


def test_independent_blanks_in_a_known_row_survive_another_unread_field(tmp_path):
    capacity_result = run(n14.capacity_rows_filled, capacity(tmp_path, **{"合格品数": "#DIV/0!", "良率": None}))
    issue_result = run(n15.corrective_actions_complete_and_current, issues(tmp_path, rows=[["划痕", None, "#DIV/0!", "张三", "Yes"]]))
    for result in (capacity_result, issue_result):
        assert result.status == "NG"
        assert result.proof.scope.unread
        assert any(outcome.kind == "violated" and outcome.defect.kind == "target_defect" for outcome in result.proof.outcomes)


@pytest.mark.parametrize("label", ['="零件编号"', "#DIV/0!"])
def test_n15_unreadable_label_is_not_a_missing_part_number(tmp_path, label):
    from openpyxl import load_workbook

    path = issues(tmp_path)
    book = load_workbook(path)
    book.active["E1"] = label
    book.save(path)
    book.close()
    item = run(n15.header_fields_filled, path)
    assert item.status == "UNABLE", item.suggestions
    assert any(source.locator.cell == "E1" for gap in item.proof.scope.unread for source in gap.sources)


def test_sample_count_stops_at_signature_not_six_blank_rows(tmp_path):
    path = annual(tmp_path, samples=["3", *([None] * 6), "若干"])
    assert run(n16.sample_quantity_has_a_digit, path).status == "NG"
    book = load_workbook(path)
    book.active["A12"] = "签署栏"
    assert run(n16.sample_quantity_has_a_digit, save(tmp_path, book)).status == "PASS"


@pytest.mark.parametrize(("skip", "value", "expected"), [(5, "NA", "NG"), (6, "NA", "PASS"), (6, "=1+1", "PASS"), (5, "=1+1", "UNABLE")])
def test_requirement_region_stops_only_after_six_known_empty_rows(tmp_path, skip, value, expected):
    book = load_workbook(annual(tmp_path))
    book.active.cell(20 + skip, 1, "盐雾")
    book.active.cell(20 + skip, 2, value)
    book.active.cell(20 + skip, 3, "/")
    assert run(n16.test_requirement_columns_filled, save(tmp_path, book)).status == expected


@pytest.mark.parametrize(
    ("value", "fmt", "expected"),
    [
        (0.12, "0.0###", "NG"),
        (0.1234, "0.0###", "PASS"),
        (-0.12, "0.00;[Red](0.0000)", "PASS"),
        (0, "0.0000;-0.0000;0.0", "NG"),
        (0.12, '0.00".0000 kg"', "NG"),
        ("0.12", "0.0000", "NG"),
        (0.1234, "0.00", "NG"),
        (0.12, "0.0000%", "NG"),
    ],
)
def test_warrant_weight_uses_the_displayed_number(tmp_path, value, fmt, expected):
    path = psw(tmp_path, values={"重量(kg)": value}, weight_format=fmt)
    assert run(n17.weight_has_four_decimals, path).status == expected


def test_warrant_weight_proof_does_not_survive_a_format_change(tmp_path):
    path = psw(tmp_path)
    clause = n17.weight_has_four_decimals
    passing = run(clause, path)
    assert passing.status == "PASS" and passing.proof
    other = psw(tmp_path, weight_format="0.00")
    assert run(clause, other).status == "NG"
    checked = ProofChecker.verify_clause_proof(
        passing.proof,
        target_version=VERSION,
        allowed_versions={VERSION},
        rule_text=preset_clause_text("蔚来", clause.identifier),
        text_reader=_proof_text_reader({VERSION: other}),
        field_criteria=clause.criteria_at(None),
    )
    assert not checked.ok


@pytest.mark.parametrize(
    ("clause", "change"),
    [
        (n17.submission_reason_selected, {"reason": "☐ 首次提交"}),
        (n17.disposition_and_results_marked, {"satisfied": "☐ 是"}),
        (n17.conditional_approval_date_current, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝")}),
        (n17.conditional_approval_comments_filled, {"disposition": ("☐ 批准", "☒ 条件批准", "☐ 拒绝")}),
    ],
)
def test_host_reselects_native_marks_before_accepting_a_warrant_proof(tmp_path, clause, change):
    batch = GroupContextInput()
    original = psw(tmp_path)
    proof = run(clause, original, audit_at=batch.audit_at).proof
    assert proof and proof.status in ("PASS", "NA")
    changed = psw(tmp_path, **change)
    assert run(clause, changed, audit_at=batch.audit_at).status == "NG"
    check = ProofChecker.verify_clause_proof(
        proof,
        target_version=VERSION,
        allowed_versions={VERSION},
        rule_text=preset_clause_text("蔚来", clause.identifier),
        text_reader=_proof_text_reader({VERSION: changed}, group=batch),
        field_criteria=clause.criteria_at(batch.audit_at),
    )
    assert not check.ok
