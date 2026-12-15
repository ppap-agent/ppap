"""Li Auto shard A proofs use frozen rule text and verifiable original locations."""

import importlib

import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.clauses import PreparedProof
from audit.contracts import GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.models import PdfCell
from audit.proofs import ClauseProof, ScopeDefect
from audit.standard_suites import predefined_directory_suites
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook

_LEAVES = {"L01": 8, "L04": 4, "L05": 4, "L06": 3, "L13": 2}
_CLAUSES = [f"{leaf}:{number}" for leaf, count in _LEAVES.items() for number in range(1, count + 1)]


def _dimension(book, failure):
    sheet = book.active
    sheet.title = "尺寸检验报告"
    sheet.append(["错误标题" if failure == 1 else "全功能检验报告"])
    sheet.append(["重要度区分", "√√" if failure == 2 else "√"])
    sheet.append(["序号", "检查项目", "判定标准", "供方检查方法/检查工具", "检查数据", None, "判定结果"])
    sheet.append(["尺寸"])
    sheet.append([1, "长度", "10±1", "千分尺或卡尺" if failure == 4 else "卡尺", 12 if failure == 3 else 10, 10 if failure == 5 else 10.1, "OK"])
    sheet.append([2, "孔径", "Φ10", "卡尺" if failure == 7 else "通止规", "OK", "合格", "OK"])
    sheet.append(["非尺寸"])
    sheet.append([3, "外观", "无裂痕", "目视", "PASS" if failure == 6 else "OK", "合格", "OK"])
    sheet.append(["车型", "车型A", "零件名称", "零件A", "零件号", "A001"])
    sheet.append(["供应商", "供应商A", "责任人", "张三", "日期", None if failure == 8 else "2026-09-01"])


def _supplier(book, failure):
    sheet = book.active
    sheet.title = "分供清单"
    sheet.append(["零件号", "单件重量", "材料标准", "材料分类", "材料牌号", "材料规格尺寸", "材料供应商", "通过何种质量体系认证", "自制", "国产", "进口", "领用件", "完成PPAP"])
    sheet.append(
        [
            "A001",
            0.123 if failure == 1 else 0.1234,
            "/",
            "金属",
            "NA",
            "N/A",
            "供应商A",
            None if failure == 2 else "ISO9001",
            "√" if failure == 3 else "N",
            "×",
            "-",
            None,
            "N" if failure == 4 else " y ",
        ]
    )


def _msa(book, failure):
    summary = book.active
    summary.title = "汇总任务页"
    summary.append(["任务项一 测量系统分析计划&监控", "是否完成"])
    summary.append([None, "ok" if failure == 1 else "O K"])
    summary.append(["任务项二 测量系统分析报告", "OK"])
    plan = book.create_sheet("测量系统分析计划")
    plan.append(["NO.", "零件名称", "零件号", "被测参数", "基准值", "公差", "量具名称", "量具编号", "测量周期", "测量人数", "产品数量", "测量次数每人", "计划日期", "实际测量日期"])
    plan.append([1, "零件A", "A001", "尺寸", 0, 1, "卡尺", "1", "/", 3, 10, 3, "2026-07-01", None if failure == 2 else "2026-07-02"])
    rr = book.create_sheet("量具重复性和再现性数据")
    for starting_row in (8, 13, 18):
        for row in range(starting_row, starting_row + 3):
            for col in range(3, 13):
                rr.cell(row, col, row + col)
    if failure == 3:
        rr["C8"] = None
    rr["B22"] = "■" if failure == 4 else "☑"
    rr["C22"] = "R&R<10%:该量具可接受。"


def _capacity(book, failure):
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序/流程编号", "P阶段\nCPK结果", "P阶段\n结果判定"])
    sheet.append(["OP10", " N A ", "达 标"])
    sheet.append(["NA", 0, "无效"])
    sheet.append([])
    sheet.append(["OP20", 1.33 if failure == 1 else 1.34, "未达标" if failure == 2 else "达标"])
    for name in ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图"):
        chart = book.create_sheet(name)
        chart.append(["短期过程能力"])
        chart.append(["Cpk", 1.33 if failure == 3 else 1.34])


def _equipment(book, failure):
    sheet = book.active
    sheet.title = "设备开发计划"
    sheet.append(["产线/工序", "设备开发", "设备", "供应商", "设备型号", "利旧设备数量", "新采购设备数量", "设备通用情况", "计划到位时间", "设备验收", "验收结果", "整改措施", "整改计划"])
    sheet.append(["OP10", None, "卡尺", "NA" if failure == 1 else "供应商A", "A", 0, 1, "专用", "/", None, "条件 通过", "更换", None if failure == 2 else "明天"])
    # A template can have unused rows before the footer. NA and blanks are both empty here.
    sheet.append([None, None, "NA"])
    sheet.append(["编制/日期"])


def _proof(doc, clause_id, rule_text):
    leaf = clause_id.split(":")[0]
    suite = next(suite for suite in predefined_directory_suites() if suite.source_path == f"li/{leaf}")
    module_name, function = suite.entrypoints[clause_id].split(":")
    entry = getattr(importlib.import_module(f"audit.checkers.li.{leaf}.{module_name}"), function)
    assert entry.identifier == clause_id
    rules = RuleInput(rule_id="test", type=suite.document_type, rules=[{"id": clause_id, "rule_to_check": rule_text}])
    batch = GroupContextInput(rules_by_id={doc.file_version_id: rules})
    proof = entry(doc, batch).proof
    assert isinstance(proof, ClauseProof)

    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version=doc.file_version_id,
        allowed_versions={doc.file_version_id},
        rule_text=rule_text,
        text_reader=proof_text_reader({doc.file_version_id: doc.path}, group=batch),
        field_criteria=entry.criteria_at(batch.audit_at),
    )
    assert checked.ok, checked.errors
    assert proof.cited_sources()
    return proof


@pytest.mark.parametrize("clause_id", _CLAUSES)
@pytest.mark.parametrize("failure", [False, True], ids=["satisfied", "violated"])
def test_each_clause_returns_a_verified_proof(tmp_path, clause_id, failure):
    leaf, number = clause_id.split(":")
    source = tmp_path / "original.xlsx"
    with_book = {"L01": _dimension, "L04": _supplier, "L05": _msa, "L06": _capacity, "L13": _equipment}[leaf]
    book = Workbook()
    with_book(book, int(number) if failure else 0)
    book.save(source)
    book.close()

    proof = _proof(Original("frozen-original", source), clause_id, "规则 1")
    assert proof.status == ("NG" if failure else "PASS"), proof.derive_reason()
    if failure:
        assert all(point.rule_quote == "规则 1" for point in proof.proof_points())


@pytest.mark.parametrize(("first_value", "status"), [("NULL", "PASS"), ("/", "PASS"), (None, "NG"), ('="车系"', "UNABLE")])
def test_dimension_footer_binds_all_six_first_values_and_stops_at_the_next_label(tmp_path, first_value, status):
    from audit.proofs import NonEmptyExpect

    book = Workbook()
    _dimension(book, 0)
    sheet = book.active
    sheet["B9"] = first_value
    sheet["E10"] = sheet["F10"] = None
    sheet["A401"], sheet["Q401"] = "日期", "2026-12-11"
    sheet["A402"], sheet["B402"] = "车型", "后填车型"
    path = tmp_path / "footer.xlsx"
    book.save(path)
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:8")
    proof = _proof(Original("target", path), "L01:8", rule["rule_to_check"])
    assert proof.status == status
    assert {c.field: c.locator.cell for c in proof.target_checks} == {"车型": "B9", "零件名称": "D9", "零件号": "F9", "供应商": "B10", "责任人": "D10", "日期": "Q401"}
    assert all(c.expect == NonEmptyExpect() for c in proof.target_checks)
    without_date = proof.model_copy(update={"target_checks": tuple(c for c in proof.target_checks if c.field != "日期")})
    checked = ProofChecker.check_evidence(
        without_date, target_version="target", allowed_versions={"target"}, rule_text=rule["rule_to_check"], text_reader=proof_text_reader({"target": path}), review_of=proof
    )
    assert not checked.ok


def test_dimension_footer_adjacent_label_is_a_missing_value_slot(tmp_path):
    book = Workbook()
    _dimension(book, 0)
    book.active["A11"], book.active["B11"] = "车型", "后来所填"
    book.active["B9"] = "零件名称"
    path = tmp_path / "adjacent.xlsx"
    book.save(path)
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:8")
    proof = _proof(Original("target", path), "L01:8", rule["rule_to_check"])
    defect = next(p for p in proof.proof_points() if p.point_id == "车型")
    assert isinstance(defect, ScopeDefect)
    assert {s.locator.cell for s in defect.sources} == {"A9", "B9"}


@pytest.mark.parametrize(("owner", "ink", "status"), [(None, False, "NG"), (None, True, "UNABLE"), ("已填", False, "PASS")])
def test_dimension_footer_uses_the_original_pdf_row_when_the_conversion_merges_two_fields(tmp_path, monkeypatch, native_table_pdf, owner, ink, status):
    import fitz

    path = tmp_path / "footer.pdf"
    rows = [("车型", "A"), ("零件名称", "B"), ("零件号", "C"), ("供应商", "已填写供方"), ("责任人", owner), ("日期", "/")]
    regions = native_table_pdf(path, rows)
    if ink:
        with fitz.open(path) as pdf:
            box = fitz.Rect(regions["B5"][1])
            pdf[0].draw_circle((box.tl + box.br) / 2, 4, fill=(0, 0, 0))
            pdf.saveIncr()
    book = Workbook()
    book.active.title = "尺寸检验报告"
    for row in rows:
        book.active.append(row)
    book.active.merge_cells("B4:B5")
    del regions["B5"]
    converted = tmp_path / "converted.xlsx"
    book.save(converted)
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *args, **kwargs: ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: regions}))
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:8")
    proof = _proof(Original("target", path), "L01:8", rule["rule_to_check"])
    assert proof.status == status
    owner_check = next(c for c in proof.target_checks if c.field == "责任人")
    assert owner_check.locator.region == (140, 170, 230, 200)


@pytest.mark.parametrize(
    ("samples", "tool", "status", "sources"),
    [
        ((10, 10.1), '="卡尺"', "PASS", {}),
        (("OK", 10), '="卡尺"', "NG", {"scope_defect": {"E5", "F5"}, "unread_gap": {"D5"}}),
        (("合格", "NULL"), "使用通止规 GZ-01", "NG", {"scope_defect": {"E5", "F5"}}),
        (("OK", '="合格"'), "卡尺", "NG", {"scope_defect": {"D5", "E5"}, "unread_gap": {"F5"}}),
        (("OK", "合格"), "使用通止规 GZ-01", "PASS", {}),
    ],
)
def test_dimension_qualitative_rule_keeps_each_applicable_obligation(tmp_path, samples, tool, status, sources):
    book = Workbook()
    _dimension(book, 0)
    sheet = book.active
    sheet["D5"], sheet["E5"], sheet["F5"] = tool, *samples
    path = tmp_path / "dimension.xlsx"
    book.save(path)
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:7")
    proof = _proof(Original("target", path), "L01:7", rule["rule_to_check"])
    assert proof.status == status
    assert {p.kind: {s.locator.cell for s in p.sources} for p in proof.proof_points()} == sources
    if status == "PASS":
        witnessed = {s.locator.cell for s in proof.cited_sources()}
        assert {"E5", "F5"} <= witnessed
        assert ("D5" in witnessed) == (samples[0] == "OK")


@pytest.mark.parametrize(("clause_id", "builder", "number", "cells"), [("L04:4", _supplier, 4, {"M2"}), ("L05:1", _msa, 1, {"B2", "B3"})])
@pytest.mark.parametrize("fails", [False, True])
def test_allowed_status_keeps_the_frozen_requirement_and_each_original_cell(tmp_path, clause_id, builder, number, cells, fails):
    book = Workbook()
    builder(book, number if fails else 0)
    path = tmp_path / "original.xlsx"
    book.save(path)
    book.close()
    proof = _proof(Original("original", path), clause_id, "审核完成状态")
    assert proof.status == ("NG" if fails else "PASS")
    assert {check.locator.cell for check in proof.target_checks} == cells
    assert all(c.rule_quote == "审核完成状态" and c.expect.case_insensitive == (clause_id == "L04:4") for c in proof.target_checks)


@pytest.mark.parametrize(("next_row", "expected_kind"), [(False, "target_defect"), (True, "scope_defect")])
def test_status_belongs_to_its_task_not_its_header_or_the_next_task(tmp_path, next_row, expected_kind):
    book = Workbook()
    _msa(book, 0)
    sheet = book.active
    sheet["B2"] = None
    if next_row:
        sheet.delete_rows(2)
    path = tmp_path / "original.xlsx"
    book.save(path)
    book.close()
    proof = _proof(Original("original", path), "L05:1", "两项任务状态为OK")
    assert proof.status == "NG"
    defects = proof.proof_points()
    assert len(defects) == 1 and defects[0].kind == expected_kind
    if not next_row:
        assert defects[0].source.locator.cell == "B2"


@pytest.mark.parametrize(("material", "component", "expected"), [("ISO9001", None, "PASS"), (None, "ISO9001", "NG")])
def test_certification_belongs_to_the_material_supplier(tmp_path, material, component, expected):
    book = Workbook()
    _supplier(book, 0)
    sheet = book.active
    sheet["N1"], sheet["O1"] = "部件供应商名称", sheet["H1"].value
    sheet["H2"], sheet["N2"], sheet["O2"] = material, "供应商B", component
    path = tmp_path / "supplier.xlsx"
    book.save(path)
    book.close()
    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == "L04:2")
    proof = _proof(Original("original", path), "L04:2", rule["rule_to_check"])
    assert proof.status == expected


@pytest.mark.parametrize(("clause_id", "cell"), [("L04:2", "H2"), ("L04:4", "M2")])
def test_supplier_unread_value_keeps_its_own_cell(tmp_path, clause_id, cell):
    book = Workbook()
    _supplier(book, 0)
    book.active[cell] = "=Z100"
    path = tmp_path / "supplier.xlsx"
    book.save(path)
    book.close()

    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == clause_id)
    proof = _proof(Original("original", path), clause_id, rule["rule_to_check"])
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    assert gap.kind == "unread_gap"
    (source,) = gap.sources
    assert source.locator.cell == cell and source.excerpt == ""


@pytest.mark.parametrize("layout", ["plain", "part_number_contains_header", "supplier_note", "two_main_sheets"])
def test_approval_checks_the_full_supplier_list(tmp_path, layout):
    book = Workbook()
    _supplier(book, 0)
    sheet = book.active
    if layout == "two_main_sheets":
        other = book.copy_worksheet(sheet)
        other.title = "右支架"
        other["A2"] = "A002"
        other["M2"] = "N"
        expected = ("右支架", "M2")
    else:
        sheet.append([cell.value for cell in sheet[2]])
        sheet["A3"] = "AB-PARTNO-02" if layout == "part_number_contains_header" else "A002"
        sheet["M3"] = "N"
        if layout == "supplier_note":
            sheet["G3"] = "供应商甲（备注：另有供应地址）"
        expected = (sheet.title, "M3")
    path = tmp_path / "supplier.xlsx"
    book.save(path)
    book.close()

    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == "L04:4")
    proof = _proof(Original("original", path), "L04:4", rule["rule_to_check"])
    assert proof.status == "NG"
    assert {(check.locator.sheet, check.locator.cell) for check in proof.target_checks} == {("分供清单", "M2"), expected}
    (defect,) = proof.proof_points()
    assert (defect.source.locator.sheet, defect.source.locator.cell, defect.actual) == (*expected, "N")


@pytest.mark.parametrize("continuation", ["moved", "new_sheet", "template", "valid", "after_signature"])
def test_supplier_headers_bind_each_continuation_to_its_own_columns(tmp_path, continuation):
    book = Workbook()
    sheet = book.active
    sheet.title = "主表"
    sheet.append(["零件号", "单件重量"])
    sheet.append(["A", 1.2345])
    if continuation == "after_signature":
        sheet.append(["供应商负责工程师签字："])
    current = book.create_sheet("主表-版本B" if continuation == "new_sheet" else "主表模板") if continuation in {"new_sheet", "template"} else sheet
    header = 4 if continuation == "after_signature" else 3
    current[f"C{header}"], current[f"D{header}"] = "零件号", "单件重量"
    current[f"C{header + 1}"], current[f"D{header + 1}"] = "B", 1.2345 if continuation == "valid" else 1
    path = tmp_path / "parts.xlsx"
    book.save(path)
    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == "L04:1")
    proof = _proof(Original("target", path), "L04:1", rule["rule_to_check"])
    assert proof.status == ("PASS" if continuation in {"template", "valid"} else "NG")
    cited = {(source.locator.sheet, source.locator.cell) for source in proof.cited_sources() if source.locator.kind == "xlsx_cell"}
    assert ("主表", "B2") in cited
    assert ((current.title, f"D{header + 1}") in cited) == (continuation != "template")


@pytest.mark.parametrize(("caption", "expected"), [(None, "NG"), ("=Z100", "UNABLE"), ("单件重量", "PASS")])
def test_supplier_each_main_section_must_bind_its_own_weight(tmp_path, caption, expected):
    from openpyxl.worksheet.cell_range import CellRange

    book = Workbook()
    sheet = book.active
    sheet.title = "主表"
    sheet.append(["零件号", "单件重量"])
    sheet.append(["零件号", 1.2345])  # A valid part name alone does not start a new section.
    sheet.append([None, None, "零件号", caption, "材料标准" if caption is None else None])
    sheet.append([None, None, "B", 1.2345, "X"])
    path = tmp_path / "parts.xlsx"
    book.save(path)
    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == "L04:1")
    proof = _proof(Original("target", path), "L04:1", rule["rule_to_check"])
    assert proof.status == expected
    assert any(getattr(source.locator, "cell", None) == "B2" for source in proof.cited_sources())
    if expected != "PASS":
        (point,) = proof.proof_points()
        assert any(loc.kind == "xlsx_range" and "D3" in CellRange(f"{loc.start}:{loc.end}") for loc in (s.locator for s in point.sources))


@pytest.mark.parametrize(("clause", "row", "expected"), [("L04:1", ["零件号ABC", "单件重量说明"], "NG"), ("L04:3", ["零件号", None, "自制"], "PASS")])
def test_caption_like_part_data_in_an_open_section_stays_in_scope(tmp_path, clause, row, expected):
    book = Workbook()
    sheet = book.active
    sheet.title = "主表"
    sheet.append(["零件号", "单件重量", "自制", "国产", "进口", "领用件"])
    sheet.append(["A", 1.2345, "√"])
    sheet.append(row)
    path = tmp_path / "parts.xlsx"
    book.save(path)
    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == clause)
    proof = _proof(Original("target", path), clause, rule["rule_to_check"])
    assert proof.status == expected
    assert any(getattr(source.locator, "cell", None) == "A3" for source in proof.cited_sources())


@pytest.mark.parametrize("shift,second_mark", [(0, None), (0, "√"), (6, "√")])
def test_repeated_group_header_does_not_hide_a_part_named_like_the_key(tmp_path, shift, second_mark):
    book = Workbook()
    sheet = book.active
    sheet.title = "主表"
    for row in (1, 5):
        sheet.append(["零件/分部件零件号\nPart/Component Number", "部件状态"])
        sheet.append([None, "自制", "外协", None, "领用件"])
        sheet.append([None, None, "国产", "进口"])
        sheet.merge_cells(f"A{row}:A{row + 2}")
        sheet.merge_cells(f"B{row}:E{row}")
        sheet.merge_cells(f"C{row + 1}:D{row + 1}")
        sheet.append(["P1", "√"] if row == 1 else ["零件号", "√", second_mark])
    if shift:
        for area in ("A5:A7", "B5:E5", "C6:D6"):
            sheet.unmerge_cells(area)
        sheet.move_range("A5:E8", cols=shift)
        for area in ("G5:G7", "H5:K5", "I6:J6"):
            sheet.merge_cells(area)
    path = tmp_path / "parts.xlsx"
    book.save(path)
    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == "L04:3")
    proof = _proof(Original("target", path), "L04:3", rule["rule_to_check"])
    assert proof.status == ("NG" if second_mark else "PASS")
    assert any(getattr(source.locator, "cell", None) == ("H8" if shift else "B8") for source in proof.cited_sources())


@pytest.mark.parametrize(("divider", "status", "cells"), [("注：以下是说明", "NG", ["M2", "M5"]), ("供应商负责工程师签字：", "PASS", ["M2"])])
def test_approval_skips_a_repeated_header_and_distinguishes_notes_from_signature(tmp_path, divider, status, cells):
    book = Workbook()
    _supplier(book, 0)
    sheet = book.active
    sheet.append([cell.value for cell in sheet[1]])
    sheet.append([None, divider])
    sheet.append([cell.value for cell in sheet[2]])
    sheet["M5"] = "N"
    history = book.copy_worksheet(sheet)
    history.title = "更新履历"
    history["M2"] = "N"
    weights = book.create_sheet("重量数据")
    weights.append(["零件号", "单件重量", "材料牌号"])
    weights.append(["A001", 0.1234, "SPCC"])
    path = tmp_path / "supplier.xlsx"
    book.save(path)
    book.close()

    rule = next(r for r in leaf_rules("理想", "L04")["rules"] if r["id"] == "L04:4")
    proof = _proof(Original("original", path), "L04:4", rule["rule_to_check"])
    assert proof.status == status
    assert [(check.locator.sheet, check.locator.cell) for check in proof.target_checks] == [("分供清单", cell) for cell in cells]


def test_capacity_proof_keeps_a_known_failure_with_an_unread_formula(tmp_path):
    source = tmp_path / "original.xlsx"
    book = Workbook()
    _capacity(book, 1)
    book.active["B2"] = "=1+1"
    book.save(source)
    book.close()

    proof = _proof(Original("frozen-original", source), "L06:1", "Cpk 必须大于 1.33")
    assert proof.status == "NG"
    assert {point.kind for point in proof.proof_points()} == {"target_defect", "unread_gap"}


@pytest.mark.parametrize(
    ("value", "status"), [(" N a ", "PASS"), ("N/A", "NG"), ("待定", "NG"), ("+Infinity", "NG"), ("1_5", "NG"), ("1.50无量纲", "NG"), ("1.50e0", "PASS"), (1.33, "NG"), (1.50, "PASS")]
)
def test_l06_checks_every_applicable_process_with_the_published_cpk_predicate(tmp_path, value, status):
    source = tmp_path / "process.xlsx"
    book = Workbook()
    _capacity(book, 0)
    book.active["B2"] = value
    book.save(source)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][0]
    proof = _proof(Original("frozen-original", source), rule["id"], rule["rule_to_check"])
    assert proof.status == status
    checks = {check.point_id: check for check in proof.target_checks}
    assert {key: check.locator.cell for key, check in checks.items()} == {"OP10 P阶段Cpk结果": "B2", "OP20 P阶段Cpk结果": "B5"}
    assert all(check.rule_quote == rule["rule_to_check"] for check in checks.values())
    assert checks["OP10 P阶段Cpk结果"].accepts(str(value)) == (status == "PASS")
    if status == "NG":
        (defect,) = proof.proof_points()
        assert defect.point_id == "OP10 P阶段Cpk结果"
        assert defect.source.locator.cell == "B2"


def _characteristics():
    book = Workbook()
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序流程编号", "特性名称", "P阶段Cpk结果", "P阶段结果判定"])
    sheet.append(["OP10", "孔径", 1.50, "达标"])
    sheet.append(["OP10", "宽度", 1.20, "未达标"])
    sheet.append(["OP20", "长度", 1.50, "达标"])
    return book


@pytest.mark.parametrize(("index", "role", "other", "bad", "good"), [(0, "P阶段Cpk结果", "P阶段结果判定", 1.20, 1.60), (1, "P阶段结果判定", "P阶段Cpk结果", "未达标", "达标")])
@pytest.mark.parametrize("reordered", [False, True])
def test_l06_each_printed_header_binds_its_own_rows(tmp_path, index, role, other, bad, good, reordered):
    book = Workbook()
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序流程编号", role, "备注"])
    sheet.append(["OP10", bad, "孔径"])
    sheet.append(['="OP30"', good])
    sheet.append(["OP10", good, f"本列不是{other}"])
    sheet.append([other, "工序流程编号", role] if reordered else ["工序流程编号", role, other])
    sheet.append(["说明", "OP10", good] if reordered else ["OP10", good, "说明"])
    sheet.append(["说明", "OP20", good] if reordered else ["OP20", good, "说明"])
    path = tmp_path / "continued.xlsx"
    book.save(path)
    rule = leaf_rules("理想", "L06")["rules"][index]
    proof = _proof(Original("target", path), rule["id"], rule["rule_to_check"])
    assert proof.status == "NG"
    last = "C" if reordered else "B"
    assert [c.locator.cell for c in proof.target_checks] == ["B2", "B4", f"{last}6", f"{last}7"]
    assert len({c.point_id for c in proof.target_checks}) == 4
    defect, gap = proof.proof_points()
    assert defect.source.locator.cell == "B2"
    assert gap.sources[0].locator.cell == "A3"
    omitted = proof.model_copy(update={"target_checks": proof.target_checks[2:]})
    assert not ProofChecker.check_evidence(
        omitted, target_version="target", allowed_versions={"target"}, rule_text=rule["rule_to_check"], text_reader=proof_text_reader({"target": path}), review_of=proof
    ).ok


@pytest.mark.parametrize("extra_table", [False, True])
def test_l06_excludes_prose_and_finds_a_physical_header_beyond_the_preface(tmp_path, extra_table):
    book = Workbook()
    sheet = book.active
    sheet.title = "过程能力"
    sheet.append(["说明：请填写工序流程编号", "说明：请填写P阶段Cpk结果"])
    sheet.append(["OP-示例", 1.60])
    sheet["E81"], sheet["F81"] = "工序流程编号", "P阶段Cpk结果"
    sheet["E82"], sheet["F82"] = "OP10", 1.20
    other = book.create_sheet("填写说明")
    other.append(["P阶段Cpk结果应填写实测值"])
    if extra_table:
        other.append(["工序流程编号", "P阶段Cpk结果"])
    path = tmp_path / "preface.xlsx"
    book.save(path)
    rule = leaf_rules("理想", "L06")["rules"][0]
    proof = _proof(Original("target", path), rule["id"], rule["rule_to_check"])
    assert proof.status == "NG"
    assert [c.locator.cell for c in proof.target_checks] == ([] if extra_table else ["F82"])
    assert proof.proof_points()[0].kind == ("scope_defect" if extra_table else "target_defect")


@pytest.mark.parametrize("key_layout", ["repeated", "merged", "empty", "NA"])
@pytest.mark.parametrize(("clause_index", "column"), [(0, "C"), (1, "D")])
def test_l06_checks_each_characteristic_row_with_its_written_process(tmp_path, key_layout, clause_index, column):
    book = _characteristics()
    if key_layout == "merged":
        book.active.merge_cells("A2:A3")
    elif key_layout != "repeated":
        book.active["A3"] = None if key_layout == "empty" else "NA"
    path = tmp_path / "two-characteristics.xlsx"
    book.save(path)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][clause_index]
    proof = _proof(Original("original", path), rule["id"], rule["rule_to_check"])
    applies = key_layout in {"repeated", "merged"}
    assert proof.status == ("NG" if applies else "PASS")
    rows = [2, 3, 4] if applies else [2, 4]
    assert [check.locator.cell for check in proof.target_checks] == [f"{column}{row}" for row in rows]
    if applies:
        (defect,) = proof.proof_points()
        assert defect.point_id == proof.target_checks[1].point_id != proof.target_checks[0].point_id
        assert defect.source.locator.cell == f"{column}3"


@pytest.mark.parametrize(("cpk", "status"), [(1.50, "PASS"), (1.33, "NG")])
def test_l06_shared_result_has_one_check_for_each_process(tmp_path, cpk, status):
    book = _characteristics()
    book.active.delete_rows(4)
    book.active["A3"] = "OP20"
    book.active["C2"] = cpk
    book.active.merge_cells("C2:C3")
    path = tmp_path / "shared-cpk.xlsx"
    book.save(path)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][0]
    proof = _proof(Original("original", path), rule["id"], rule["rule_to_check"])
    assert proof.status == status
    assert [(c.point_id, c.locator.cell) for c in proof.target_checks] == [("OP10 P阶段Cpk结果", "C2"), ("OP20 P阶段Cpk结果", "C2")]
    if status == "NG":
        assert [(p.point_id, p.source.locator.cell) for p in proof.proof_points()] == [(c.point_id, c.locator.cell) for c in proof.target_checks]


@pytest.mark.parametrize("address", ["A3", "C3"])
@pytest.mark.parametrize("unreadable", ["=Z99", "#DIV/0!"])
def test_l06_unread_process_or_result_retains_its_own_location(tmp_path, address, unreadable):
    book = _characteristics()
    book.active[address] = unreadable
    path = tmp_path / "unread.xlsx"
    book.save(path)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][0]
    proof = _proof(Original("original", path), rule["id"], rule["rule_to_check"])
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    assert gap.kind == "unread_gap"
    assert [s.locator.cell for s in gap.sources] == [address]
    assert gap.sources[0].excerpt == ""


def test_l06_blank_result_retains_the_allowed_value_for_the_same_operation(tmp_path):
    source = tmp_path / "result.xlsx"
    book = Workbook()
    _capacity(book, 0)
    book.active["C2"] = None
    book.save(source)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][1]
    proof = _proof(Original("frozen-original", source), rule["id"], rule["rule_to_check"])
    assert proof.status == "NG"
    checks = {check.point_id: check for check in proof.target_checks}
    assert {key: check.locator.cell for key, check in checks.items()} == {"OP10 P阶段结果判定": "C2", "OP20 P阶段结果判定": "C5"}
    op10 = checks["OP10 P阶段结果判定"]
    assert op10.accepts("达 标")
    assert not op10.accepts("未达标")


@pytest.mark.parametrize("layout", ["other_sheet", "other_block", "missing_value"])
def test_l06_chart_value_must_come_from_the_same_short_term_block(tmp_path, layout):
    source = tmp_path / "charts.xlsx"
    book = Workbook()
    _capacity(book, 0)
    chart = book["I-MR单值移动控制图"]
    if layout == "other_sheet":
        chart["A1"] = "长期过程能力"
        book.create_sheet("I-MR单值移动控制图附页")["A1"] = "短期过程能力"
    elif layout == "other_block":
        chart.insert_rows(1, 2)
        chart["A1"] = "长期过程能力"
        chart["A2"] = "Cpk"
        chart["B2"] = 1.50
        chart["B4"] = 0.50
    else:
        chart.delete_cols(2)
    book.save(source)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][2]
    proof = _proof(Original("frozen-original", source), rule["id"], rule["rule_to_check"])
    assert proof.status == "NG"
    if layout == "other_block":
        (defect,) = proof.proof_points()
        assert defect.source.locator.cell == "B4"


def test_l06_one_proved_failure_cannot_hide_another_row(tmp_path):
    source = tmp_path / "two-failing-rows.xlsx"
    book = Workbook()
    _capacity(book, 1)
    book.active["B2"] = 1.20
    book.save(source)
    book.close()

    rule = leaf_rules("理想", "L06")["rules"][0]
    doc = Original("original", source)
    proof = _proof(doc, rule["id"], rule["rule_to_check"])
    assert [p.source.locator.cell for p in proof.proof_points()] == ["B2", "B5"]
    incomplete = proof.model_copy(update={"outcomes": proof.outcomes[:1]})
    assert incomplete.status == "NG"

    checked = ProofChecker.check_evidence(incomplete, target_version="original", allowed_versions={"original"}, rule_text=rule["rule_to_check"], text_reader=proof_text_reader({"original": source}))
    assert "checkpoint_not_satisfied" in checked.errors


@pytest.mark.parametrize(("op20_reading", "original_column", "expected"), [(1.34, "P阶段CPK结果", "PASS"), (1.50, "P阶段CPK结果", "UNABLE"), (1.34, "别的测量值", "UNABLE")])
def test_l06_pdf_cpk_witness_refers_to_original_cell(tmp_path, monkeypatch, native_table_pdf, op20_reading, original_column, expected):
    source = tmp_path / "process.pdf"
    headings = ("工序/流程编号", "P阶段CPK结果", "P阶段结果判定")
    regions = native_table_pdf(source, [(headings[0], original_column, headings[2]), ("OP10", "1.50", "Y"), ("NA", "0", "N"), ("", "", ""), ("OP20", "1.34", "Y")])
    converted = tmp_path / "converted.xlsx"
    book = Workbook()
    _capacity(book, 0)
    book.active["A1"], book.active["B1"], book.active["C1"] = headings
    book.active["B2"] = 1.50
    book.active["B5"] = op20_reading

    def convert(*args, **kwargs):
        book.save(converted)
        return ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: regions})

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)

    rule = leaf_rules("理想", "L06")["rules"][0]
    proof = _proof(Original("frozen-original", source), rule["id"], rule["rule_to_check"])
    assert proof.status == expected
    checks = {check.point_id: check.locator for check in proof.target_checks}
    if original_column != headings[1]:
        assert not checks
        return
    assert checks["OP10 P阶段Cpk结果"] == PdfCell(page=1, row=2, column=2)
    if expected == "PASS":
        assert checks["OP20 P阶段Cpk结果"] == PdfCell(page=1, row=5, column=2)
        assert {w.excerpt for w in proof.cited_sources()} >= {"1.50", "1.34"}
    else:
        assert any(outcome.kind == "undetermined" and outcome.gap.point_id == "OP20 P阶段Cpk结果" for outcome in proof.outcomes)


def test_merged_rr_reading_counts_as_one_sample_cell(tmp_path):
    source = tmp_path / "original.xlsx"
    book = Workbook()
    _msa(book, 0)
    book["量具重复性和再现性数据"].merge_cells("C8:D8")
    book.save(source)
    book.close()

    proof = _proof(Original("frozen-original", source), "L05:3", "三名测量人各填 30 个读数")
    assert proof.status == "NG"
    assert "评价人A缺少 1 个独立读数" in proof.derive_reason()


@pytest.mark.parametrize(("signed_approval", "converted_approval", "marked", "expected"), [("y", " y ", True, "PASS"), ("", "y", True, "UNABLE"), ("", None, True, "NG"), ("", None, False, "UNABLE")])
def test_pdf_supplier_proof_uses_carrier_and_closes_temporary_files(tmp_path, monkeypatch, native_table_pdf, signed_approval, converted_approval, marked, expected):
    source = tmp_path / "supplier.pdf"
    regions = native_table_pdf(source, [("零件号", "单件重量", "国产", "进口", "完成PPAP"), ("A001", "0.123", "×" if marked else None, None, signed_approval)])
    for row in (1, 2):
        for src, dst in zip("CDE", "JKM", strict=True):
            regions[f"{dst}{row}"] = regions.pop(f"{src}{row}")
    converted = tmp_path / "converted.xlsx"
    book = Workbook()
    _supplier(book, 1)
    book.active["K2"] = None
    book.active["M2"] = converted_approval
    auxiliary = tmp_path / "converter.html"

    def convert(file_ref, *, enable_cache, doc_type):
        book.save(converted)
        auxiliary.touch()
        assert file_ref.location == str(source)
        assert enable_cache
        assert doc_type.get_type_name() == "材料产品及分供清单"
        return ConversionArtifact(success=True, xlsx_path=str(converted), temp_files=[str(converted), str(auxiliary)], cell_regions={0: regions})

    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", convert)
    doc = Original("frozen-original", source)
    proof = _proof(doc, "L04:1", "规则 1")
    assert proof.status == "NG"
    assert "单件重量必须是四位小数格式" in proof.derive_reason()
    assert any(item.locator == PdfCell(page=1, row=2, column=2) and item.excerpt == "0.123" for item in proof.cited_sources())
    assert not converted.exists()
    assert not auxiliary.exists()
    assert _proof(doc, "L04:4", "规则 4").status == expected
    assert not converted.exists() and not auxiliary.exists()


def test_l04_approval_cannot_redefine_the_allowed_status_or_omit_a_checked_row(tmp_path, monkeypatch):
    from audit.checkers.li.L04.checker import clause_4
    from audit.proofs import InSetExpect, Met, TargetDefect, Violated

    rule = "外协件的完成PPAP字段必须为Y。"
    path = tmp_path / "supplier.xlsx"
    book = Workbook()
    _supplier(book, 0)
    sheet = book.active
    sheet.append([c.value for c in sheet[2]])
    sheet["M2"], sheet["A3"], sheet["M3"] = "Y", "A002", "N"
    book.save(path)
    book.close()
    original = Original("target", path)
    batch = GroupContextInput(rules_by_id={"target": RuleInput(rule_id="test", type="分供清单", rules=[{"id": "L04:4", "rule_to_check": rule}])})
    baseline = _proof(original, "L04:4", rule)
    assert baseline.status == "NG"
    assert {c.locator.cell for c in baseline.target_checks} == {"M2", "M3"}
    options = dict(target_version="target", allowed_versions={"target"}, rule_text=rule, text_reader=proof_text_reader({"target": path}))
    wrong = InSetExpect(allowed=("N",), case_insensitive=True)
    first = next(c for c in baseline.target_checks if c.locator.cell == "M2")
    source = next(w for o in baseline.outcomes if isinstance(o, Met) for w in o.witnesses if w.locator == first.locator)
    changed = first.model_copy(update={"expect": wrong})
    defect = TargetDefect(point_id=first.point_id, field=first.field, source=source, actual="Y", expect=wrong, rule_quote=first.rule_quote)
    forged = ClauseProof(target_checks=(changed,), outcomes=(Violated(defect=defect),))
    assert not ProofChecker.check_evidence(forged, **options, field_criteria=clause_4.field_criteria).ok
    assert not ProofChecker.check_evidence(forged, **options, review_of=baseline).ok
    missing_witness = baseline.model_copy(update={"outcomes": tuple(o for o in baseline.outcomes if isinstance(o, Violated))})
    assert not ProofChecker.check_evidence(missing_witness, **options, review_of=baseline).ok

    # The checker read both target cells. Discarding a row during assembly must not publish a result.
    from audit import clauses

    derive = clauses._derive

    def dropping_row(*args):
        current = derive(*args)
        proof = current.proof if isinstance(current, PreparedProof) else current
        kept = next(c for c in proof.target_checks if c.locator.cell == "M2")
        good = next(o for o in proof.outcomes if isinstance(o, Met) and any(s.locator == kept.locator for s in o.witnesses))
        return ClauseProof(target_checks=(kept,), outcomes=(good,))

    monkeypatch.setattr(clauses, "_derive", dropping_row)
    assert clause_4(original, batch).status == "ERR"


@pytest.mark.parametrize("claim", ["extra_unread_row", "replace_threshold_with_question", "reconfirm_readable_value"])
def test_review_cannot_reopen_two_verified_l06_processes_without_a_frozen_obligation(tmp_path, claim):
    from audit.proofs import FactQuestion, ReadScope, RuleGap, Undetermined

    path = tmp_path / "capacity.xlsx"
    book = Workbook()
    _capacity(book, 0)
    book.active["B2"], book.active["B5"] = "1.50", "1.59"
    book.save(path)
    book.close()

    doc = Original("target", path)
    rule = leaf_rules("理想", "L06")["rules"][0]
    baseline = _proof(doc, "L06:1", rule["rule_to_check"])
    assert baseline.status == "PASS"
    op10, op20 = baseline.target_checks
    assert [(op10.point_id, op10.locator.cell), (op20.point_id, op20.locator.cell)] == [("OP10 P阶段Cpk结果", "B2"), ("OP20 P阶段Cpk结果", "B5")]
    first, second = baseline.outcomes
    if claim == "extra_unread_row":
        proposed = ClauseProof(outcomes=(first, second), scope=ReadScope(total=3, checked=2, searched_sources=baseline.cited_sources()))
    elif claim == "replace_threshold_with_question":
        gap = RuleGap(point_id=op10.point_id, rule_quote="阿拉伯数字>1.33", question="OP10 是否必须大于 1.67？", sources=first.witnesses)
        proposed = ClauseProof(outcomes=(Undetermined(gap=gap), second))
    else:
        # Deep proposals cannot add fact questions. The shared proof checker also validates direct review callers.
        question = FactQuestion(file_version_id="target", field=op10.field, locator=op10.locator, prompt="是否需要重新确认 OP10 的已读值？", answer_type="boolean")
        proposed = ClauseProof(outcomes=(first, second), fact_questions=(question,))

    assert proposed.status == "UNABLE"
    checked = ProofChecker.check_evidence(
        proposed, target_version="target", allowed_versions={"target"}, rule_text=rule["rule_to_check"], text_reader=proof_text_reader({"target": path}), review_of=baseline
    )
    assert not checked.ok


@pytest.mark.parametrize(("value", "status"), [("ok / 合格,OK", "PASS"), ("OK(目视)", "NG"), ("O K", "NG"), ("合格/PASS", "NG")])
def test_non_dimension_each_cell_has_a_frozen_token_check(tmp_path, value, status):
    book = Workbook()
    _dimension(book, 0)
    book.active["E8"] = value
    path = tmp_path / "values.xlsx"
    book.save(path)
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:6")
    proof = _proof(Original("target", path), "L01:6", rule["rule_to_check"])
    assert proof.status == status
    assert {check.locator.cell for check in proof.target_checks} == {"E8", "F8"}


@pytest.mark.parametrize("clause_id", ["L04:1", "L13:1"])
@pytest.mark.parametrize(("value", "status"), [("说明", "NG"), ("=1/0", "UNABLE")])
def test_missing_table_needs_the_actual_header_search_not_only_the_tab_name(tmp_path, clause_id, value, status):
    from audit.models import ExcelRange

    path = tmp_path / "unnamed.xlsx"
    book = Workbook()
    book.active["B2"] = value
    book.save(path)
    book.close()
    proof = _proof(Original("target", path), clause_id, "规则 1")
    assert proof.status == status
    assert any(isinstance(s.locator, ExcelRange) and s.locator.end == "B2" for s in proof.cited_sources())


@pytest.mark.parametrize(("number", "cell", "invalid"), [(1, "B3", 0.125), (2, "E3", "-"), (3, "I3", "√"), (2, "H4", None), (3, "J4", None)])
def test_supplier_merged_part_checks_every_subrow(tmp_path, number, cell, invalid):
    book = Workbook()
    _supplier(book, 0)
    sheet = book.active
    sheet.append([c.value for c in sheet[2]])
    sheet.append([c.value for c in sheet[2]])
    sheet.merge_cells("A2:A4")
    sheet[cell] = invalid
    path = tmp_path / "supplier.xlsx"
    book.save(path)
    book.close()
    assert _proof(Original("target", path), f"L04:{number}", "审核零件清单").status == "NG"


@pytest.mark.parametrize(("outsourced", "status"), [(None, "PASS"), ("×", "NG")])
def test_approval_continuation_depends_on_first_part_and_its_own_condition(tmp_path, outsourced, status):
    book = Workbook()
    _supplier(book, 0)
    sheet = book.active
    sheet["A3"] = "=Z100"
    sheet["B3"] = 0.1234
    sheet["J3"] = outsourced
    sheet["M3"] = "N"
    path = tmp_path / "continuation.xlsx"
    book.save(path)
    book.close()
    proof = _proof(Original("target", path), "L04:4", "从首个零件号起检查外协行")
    assert proof.status == status
    if outsourced:
        assert proof.proof_points()[0].source.locator.cell == "M3"


@pytest.mark.parametrize(("cell", "title", "status"), [("A1", "全功能 检验报告", "PASS"), ("A1", "全功能检验报告：", "NG"), ("H5", "全功能检验报告", "NG")])
def test_dimension_title_matches_only_the_heading_above_the_table(tmp_path, cell, title, status):
    book = Workbook()
    _dimension(book, 1)
    book.active[cell] = title
    path = tmp_path / "title.xlsx"
    book.save(path)
    book.close()
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:1")
    assert _proof(Original("target", path), "L01:1", rule["rule_to_check"]).status == status


def test_dimension_footer_cannot_reuse_a_proof_after_the_first_label_changes(tmp_path):
    from audit.checkers.li.L01.checker import clause_8

    book = Workbook()
    _dimension(book, 0)
    path = tmp_path / "footer.xlsx"
    book.save(path)
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:8")
    proof = _proof(Original("target", path), "L01:8", rule["rule_to_check"])
    book.active["J1"], book.active["K1"] = "车型", None
    book.save(path)
    book.close()
    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version="target",
        allowed_versions={"target"},
        rule_text=rule["rule_to_check"],
        text_reader=proof_text_reader({"target": path}),
        field_criteria=clause_8.criteria_at(GroupContextInput().audit_at),
    )
    assert not checked.ok


@pytest.mark.parametrize(("number", "address", "value"), [(3, "F5", 11.1), (4, "D8", "目视或检查"), (5, "F5", 10), (6, "F8", "PASS"), (7, "D6", "卡尺")])
def test_inspection_requires_current_row_evidence(tmp_path, number, address, value):
    from audit.checkers.li.L01 import checker

    clause = getattr(checker, f"clause_{number}")
    rule = next(rule["rule_to_check"] for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == clause.identifier)
    book = Workbook()
    _dimension(book, 0)
    path = tmp_path / "current.xlsx"
    book.save(path)
    passing = _proof(Original("target", path), clause.identifier, rule)
    assert passing.status == "PASS"
    book.active[address] = value
    book.save(path)
    book.close()
    assert _proof(Original("target", path), clause.identifier, rule).status == "NG"
    checked = ProofChecker.verify_clause_proof(
        passing, target_version="target", allowed_versions={"target"}, rule_text=rule, text_reader=proof_text_reader({"target": path}), field_criteria=clause.criteria_at(GroupContextInput().audit_at)
    )
    assert not checked.ok


def test_dimension_tolerance_cites_the_offending_pdf_sample_when_conversion_loses_it(tmp_path, native_table_pdf, converted):
    path = tmp_path / "samples.pdf"
    rows = [
        ("序号", "检查项目", "判定标准", "供方检查方法/检查工具", "检查数据", None, None, None, None, "判定结果"),
        ("尺寸",),
        ("1", "长度", "10+1/-1", "卡尺", "10.1", "10.2", "10.3", "10.4", "12.25", "OK"),
    ]
    regions = native_table_pdf(path, rows)

    def workbook():
        book = Workbook()
        book.active.title = "尺寸检验报告"
        for row in rows:
            book.active.append(row)
        book.active["I3"] = None
        return book

    converted.update(workbook=workbook, cell_regions={0: regions})
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:3")
    proof = _proof(Original("target", path), rule["id"], rule["rule_to_check"])
    assert proof.status == "NG"
    defect = next(point for point in proof.proof_points() if isinstance(point, ScopeDefect) and "12.25" in point.observation)
    assert any(source.excerpt == "12.25" and source.locator.region == regions["I3"][1] for source in defect.sources)


@pytest.mark.parametrize("number", [3, 4, 5, 6, 7])
def test_dimension_checks_sections_before_the_first_legible_column_headings(tmp_path, number):
    book = Workbook()
    _dimension(book, number)
    sheet = book.active
    sheet.append([cell.value for cell in sheet[3]])
    sheet.delete_rows(3)
    sheet.append(["尺寸"])
    sheet.append([4, "厚度", "5±1", "卡尺", 5, 5.1, "OK"])
    path = tmp_path / "late-header.xlsx"
    book.save(path)
    book.close()
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == f"L01:{number}")
    assert _proof(Original("target", path), rule["id"], rule["rule_to_check"]).status == "NG"


def test_dimension_method_ignores_numbered_cover_rows_above_the_header(tmp_path):
    book = Workbook()
    _dimension(book, 0)
    book.active.insert_rows(3)
    book.active["A3"], book.active["B3"], book.active["D3"] = 1, "表号", "/"
    path = tmp_path / "cover.xlsx"
    book.save(path)
    book.close()
    assert _proof(Original("target", path), "L01:4", "检查明细区的供方检查方法/检查工具").status == "PASS"


@pytest.mark.parametrize(("first", "expected"), [(None, "PASS"), ("√√", "NG"), ("未选择", "NG")])
def test_importance_uses_first_written_value_even_beyond_twelve_columns(tmp_path, first, expected):
    book = Workbook()
    _dimension(book, 0)
    book.active["B2"] = first
    book.active["P2"] = "√"
    path = tmp_path / "inspection.xlsx"
    book.save(path)
    rule = next(rule for rule in leaf_rules("理想", "L01")["rules"] if rule["id"] == "L01:2")
    proof = _proof(Original("target", path), "L01:2", rule["rule_to_check"])
    assert proof.status == expected
