"""Verify process-chain decisions and citations against actual originals."""

from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.checkers.li.L07 import checker as pfmea
from audit.checkers.li.L08 import checker as cp
from audit.checkers.li.L11 import checker as flow
from audit.checkers.li.L12 import checker as characteristic
from audit.contracts import AuditInput, GroupContextInput, RuleInput
from audit.customer_leaves import leaf_rules
from audit.engine.runtime import bind_runtime
from audit.models import ExcelCell
from audit.proofs import BlockedGap, RuleGap, ScopeDefect, TargetDefect, UnreadGap, Violated, outcome_sources
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook


def pfmea_book() -> Workbook:
    book = Workbook()
    sheet = book.active
    sheet.title = "PFMEA"
    for label, value in (
        ("公司名称", "供应商"),
        ("车型项目", "项目"),
        ("零件名称", "管"),
        ("零件号", "P-1"),
        ("制造地址", "/"),
        ("PFMEA开始日期", "2025/1/3"),
        ("PFMEA修订日期", "2024.01.02"),
        ("跨职能团队", "王工"),
    ):
        sheet.append([label, value])
    sheet.append(["过程步骤", "特殊特性", "过程项功能", "失效影响", "严重度", "现行探测控制", "探测度"])
    sheet.append(["装配", "G", "内部装配 主机厂安装 用户使用", "内部：返工（４）主机厂：停线（６）用户：异响（５）", 6, "抽检5根（7） 目视（4）", 4])
    history = book.create_sheet("变更履历")
    history.append(["修订日期"])
    history.append(["2025年1月3日"])
    history.append(["NA"])
    history.append(["2024-01-02"])
    return book


def control_book() -> Workbook:
    book = Workbook()
    sheet = book.active
    sheet.title = "控制计划"
    for row in (
        ["控制计划类型", "样件 sample □ 试生产 pre-launch □ 生产 production ■", "页数（pp.）", 2],
        ["控制计划编号", "CP-01", "联系人contact/电话phone", "张三 123"],
        ["日期date（编制compi.）", "2025/1/1", "日期date（修订update）", "2025/2/1"],
        ["页码（p.）", 1, "版本Rev.：A/1", "零件号part number: P-1"],
        ["零件名称part name: 管", "多功能小组 Mulfunction team：张三", "公司 company：公司甲", "公司代码 company code：S01"],
        ["公司批准/日期\ncompary appr./date：王五 2025/1/1", "其它批准/日期（如需要）：/", "顾客工程批准/日期(如需要)：/", "顾客质量批准/日期(如需要)：/"],
        ["其它批准/日期(如需要)\nother appro./date(if need)：/"],
        ["工序名称", "特殊特性分类", "控制方法", "频率", "产品", "过程"],
        ["装配", "[G]", "目视", "每班", "外观", None],
        ["包装段"],
        ["反应计划", "非法分类"],
        ["封箱", "非法分类"],
    ):
        sheet.append(row)
    sheet.merge_cells("A10:F10")
    return book


def flow_book() -> Workbook:
    book = Workbook()
    sheet = book.active
    sheet.title = "过程流程图"
    for label, value in (("零件号", "P-1"), ("零件名称", "管"), ("项目车型", "项目"), ("供应商名称", "供应商"), ("代码", "NA"), ("编制日期", "/"), ("版本", "A"), ("团队", "王工")):
        sheet.append([label, value])
    sheet.append(["工序号", "工序名称", "操作描述", "产品特殊特性", "特性类别", "过程特殊特性", "特性类别", "制造", "运输", "存储", "检验", "返工", "报废"])
    sheet.append(["OP10", "装配", "装配管路", "外观", "【G】", "温度", "G", "○"])
    return book


SPECIAL_HEADER = [
    "过程/流程步骤",
    "部件(来料检时涉及)",
    "客户要求/功能要求",
    "特性名称",
    "检验岗位",
    "产品/过程特性分类",
    "名义值/规格中心值",
    "规格下限",
    "规格上限",
    "T1-特性监控方法",
    "测量设备",
    "测量方式",
    "防错控制",
    "检查控制",
    "抽样频率",
    "SPC监控",
    "SPC线上管理计划时间",
    "说明（关键要求/操作参数等）",
    "现有管理方式风险评估",
    "高风险管理项预防措施",
]


def special_book() -> Workbook:
    book = Workbook()
    sheet = book.active
    sheet.title = "特性管理清单"
    sheet.append(["零件名称", "管", "零件号", "P-1"])
    sheet.append(["供应商名称", "供应商", "供应商编码", "S-1"])
    sheet.append(SPECIAL_HEADER)
    sheet.append(["装配", *["/"] * 8, None, *["/"] * 8, "高风险", "防错"])
    return book


BOOKS = {"L07": pfmea_book, "L08": control_book, "L11": flow_book, "L12": special_book}
MODULES = {"L07": pfmea, "L08": cp, "L11": flow, "L12": characteristic}


def save(book: Workbook, path: Path) -> Path:
    book.save(path)
    book.close()
    return path


def verify(tmp_path, identifier, book, *, related=None, role="过程流程图", unavailable=False, frozen_text=None, host_error=None):
    leaf, _, number = identifier.partition(":")
    check = getattr(MODULES[leaf], f"clause_{number}")
    assert check.identifier == identifier
    assert check.formats == STANDARD_TABLE_FORMATS
    text = frozen_text or next(rule["rule_to_check"] for rule in leaf_rules("理想", leaf)["rules"] if rule["id"] == identifier)
    target = Original("target", save(book, tmp_path / "target.xlsx"))
    batch = GroupContextInput(rules_by_id={"target": RuleInput(rule_id="frozen", rules=[{"id": identifier, "rule_to_check": text}])})
    paths = {"target": target.path}
    if related is not None:
        paths["reference"] = related if isinstance(related, Path) else save(related, tmp_path / "reference.xlsx")
        peer = AuditInput(audit_id="reference", file_url=str(paths["reference"]))
        batch.by_doc_type[role] = [peer]
        batch.by_audit_id["reference"] = peer
    if unavailable:
        batch.unavailable_files["reference"] = "过程流程图"
    result = check(target, batch)
    if result.status == "ERR":
        assert unavailable and result.proof is None
        return result
    proof = result.proof
    assert proof is not None
    validated = ProofChecker.verify_clause_proof(
        proof, target_version="target", allowed_versions=paths, rule_text=text, text_reader=_proof_text_reader(paths, group=batch), field_criteria=check.criteria_at(batch.audit_at)
    )
    assert validated.errors == ((host_error,) if host_error else ())
    return proof


@pytest.mark.parametrize(
    ("identifier", "cell", "bad_value"),
    [
        ("L07:1", "B5", "NA"),
        ("L07:2", "B6", "2024.1.2"),
        ("L07:4", "C10", "主机厂安装"),
        ("L07:6", "E10", 100),
        ("L07:7", "F10", "目视（4） 2、抽样"),
        ("L08:1", "B1", "☑试生产 □生产"),
        ("L08:2", "B9", "【G】"),
        ("L08:3", "E9", None),
        ("L08:4", "C9", "NA"),
        ("L08:5", "D9", None),
        ("L08:6", "A7", "其它批准/日期(如需要)\nother appro./date(if need)"),
        ("L11:1", "B5", None),
        ("L11:2", "D10", None),
        ("L11:3", "F10", None),
        ("L11:4", "C10", None),
        ("L11:5", "H10", None),
        ("L11:6", "H10", None),
        ("L12:1", "B1", None),
        ("L12:2", "K4", None),
        ("L12:3", "T4", None),
    ],
)
def test_proofs_for_all_clauses(tmp_path, identifier, cell, bad_value):
    book = BOOKS[identifier.partition(":")[0]]()
    good = verify(tmp_path, identifier, book)
    assert good.status == "PASS", good.derive_reason()

    book = BOOKS[identifier.partition(":")[0]]()
    book.active[cell] = bad_value
    proof = verify(tmp_path, identifier, book)
    assert proof.status == "NG", proof.derive_reason()
    assert proof.proof_points()


@pytest.mark.parametrize(("identifier", "description", "rating", "correct"), [("L07:6", "D", "E", 6), ("L07:7", "F", "G", 4)])
@pytest.mark.parametrize("row", [11, 240])
def test_pfmea_scores_each_written_operation_at_its_own_original_row(tmp_path, identifier, description, rating, correct, row):
    book = pfmea_book()
    sheet = book.active
    sheet["A" + str(row)] = "下一工序"
    if row == 11:
        sheet.merge_cells(f"{description}10:{description}11")
    else:
        sheet[description + str(row)] = sheet[description + "10"].value
    sheet[rating + str(row)] = 2
    proof = verify(tmp_path, identifier, book)
    assert proof.status == "NG"
    (point,) = [p for p in proof.proof_points() if isinstance(p, TargetDefect)]
    assert point.source.locator.cell == rating + str(row)
    assert point.expect.operands.description.locator.cell == description + str(row)
    assert {check.locator.cell for check in proof.target_checks} == {rating + "10", rating + str(row)}
    sheet[rating + str(row)] = correct
    assert verify(tmp_path, identifier, book).status == "PASS"


def test_lowercase_na_fails_at_the_classification_cell(tmp_path):
    book = control_book()
    book.active["B9"] = "na"

    proof = verify(tmp_path, "L08:2", book)

    assert proof.status == "NG"
    (point,) = proof.proof_points()
    assert point.kind == "target_defect" and point.source.locator.cell == "B9"
    assert point.expect == cp.clause_2.field_criteria["特殊特性分类"]
    assert point.expect.is_violated_by("na") and not point.expect.is_violated_by("NA")


@pytest.mark.parametrize("identifier", ["L07:3", "L07:5"])
@pytest.mark.parametrize("related", [False, True])
@pytest.mark.parametrize("changed", [False, True])
def test_pfmea_flow_comparison_requires_manual_review_in_either_workbook(tmp_path, identifier, related, changed):
    book, flow = pfmea_book(), flow_book()
    if changed:
        book.active["A10" if identifier == "L07:3" else "B10"] = "其他"
    if not related:
        sheet = book.create_sheet(flow.active.title)
        for row in flow.active.values:
            sheet.append(row)
    proof = verify(tmp_path, identifier, book, related=flow if related else None)
    (gap,) = proof.proof_points()
    assert proof.status == "UNABLE" and isinstance(gap, RuleGap) and gap.mode == "review"
    assert gap.rule_quote == "找到过程流程图表时，两表内容的比对目前不能自动完成，判为无法判断，转人工"
    assert all(field in gap.question for field in (("工序名称", "过程步骤") if identifier == "L07:3" else ("特性类别", "工序名称", "过程步骤", "特殊特性")))
    versions = {"target", "reference"} if related else {"target"}
    assert {source.file_version_id for source in gap.sources} == versions
    assert {source.excerpt for source in gap.sources} == ({"过程步骤", "工序号", "工序名称"} if identifier == "L07:3" else {"过程步骤", "特殊特性", "工序号", "工序名称", "特性类别"})


@pytest.mark.parametrize("identifier", ["L07:3", "L07:5"])
def test_flow_sheet_availability_and_visibility(tmp_path, identifier):
    missing = verify(tmp_path, identifier, pfmea_book()).proof_points()
    assert len(missing) == 1 and isinstance(missing[0], ScopeDefect) and "可见" in missing[0].requirement
    unavailable = verify(tmp_path, identifier, pfmea_book(), unavailable=True)
    assert unavailable.diagnostic_points[0].kind == "execution_failed"

    flow = flow_book()
    flow.create_sheet("概况")
    flow.active.sheet_state = "hidden"
    missing = verify(tmp_path, identifier, pfmea_book(), related=flow).proof_points()
    assert len(missing) == 1 and isinstance(missing[0], ScopeDefect)
    assert {s.file_version_id for s in missing[0].sources} == {"target", "reference"}

    flow = flow_book()
    flow.active.title = "Operation flow V2"
    proof = verify(tmp_path, identifier, pfmea_book(), related=flow, role="未知")
    assert proof.status == "UNABLE" and isinstance(proof.proof_points()[0], RuleGap)


@pytest.mark.parametrize("file", ["target", "reference"])
def test_flow_structural_defect_remains_with_its_own_original(tmp_path, file):
    book, flow = pfmea_book(), flow_book()
    if file == "target":
        book.active["B9"] = "备注"
    else:
        flow.active["E9"] = flow.active["G9"] = "备注"
    proof = verify(tmp_path, "L07:5", book, related=flow)
    (defect,) = proof.proof_points()
    assert proof.status == "NG" and isinstance(defect, ScopeDefect)
    assert {s.file_version_id for s in defect.sources} == {file}
    assert ("特殊特性" if file == "target" else "特性类别") in defect.observation


@pytest.mark.parametrize("identifier", ["L07:3", "L07:5"])
def test_manual_comparison_requires_the_frozen_referral_text(tmp_path, identifier):
    verify(tmp_path, identifier, pfmea_book(), related=flow_book(), frozen_text="应核对 PFMEA 的步骤与过程流程图的工序。", host_error="rule_quote_not_in_clause")


def test_missing_pfmea_and_flow_sheet_have_independent_findings(tmp_path):
    proof = verify(tmp_path, "L07:3", Workbook())
    assert proof.status == "NG"
    assert {point.point_id for point in proof.proof_points()} == {"PFMEA表", "过程流程图表"}


@pytest.mark.parametrize("identifier", ["L07:3", "L07:5"])
def test_unnamed_pfmea_is_identified_from_distinct_written_headers_anywhere_in_the_sheet(tmp_path, identifier):
    book = pfmea_book()
    sheet = book.active
    sheet.title = "分析明细"
    sheet.insert_rows(1, 130)
    sheet.insert_cols(1, 50)
    proof = verify(tmp_path, identifier, book, related=flow_book())
    (gap,) = proof.proof_points()
    assert isinstance(gap, RuleGap)
    assert any(source.locator == ExcelCell(sheet="分析明细", cell="AY139") and source.excerpt == "过程步骤" for source in gap.sources)


def test_unreadable_flow_cannot_hide_the_missing_pfmea_header(tmp_path):
    book = pfmea_book()
    book.active["B9"] = "备注"
    proof = verify(tmp_path, "L07:5", book, unavailable=True)
    assert proof.status == "NG"
    assert {type(point) for point in proof.proof_points()} == {ScopeDefect, UnreadGap}


def test_unreadable_caption_cannot_prove_the_flow_column_is_missing(tmp_path):
    flow = flow_book()
    flow.active["E9"] = '="特性类别"'
    flow.active["G9"] = "附注"
    proof = verify(tmp_path, "L07:5", pfmea_book(), related=flow)
    (gap,) = proof.proof_points()
    assert proof.status == "UNABLE" and isinstance(gap, UnreadGap)
    assert {source.file_version_id for source in gap.sources} == {"reference"}


@pytest.mark.parametrize(
    ("title", "note", "graphic", "kind"),
    [("Process Flow Diagram", "装配", None, RuleGap), ("Record", "装配", "cell_fill", ScopeDefect), ("Record", "装配", "mark", UnreadGap), ("Document No", "See process flow", None, UnreadGap)],
)
def test_pdf_flow_table_is_identified_from_its_printed_title(tmp_path, monkeypatch, native_table_pdf, title, note, graphic, kind):
    path = tmp_path / "reference.pdf"
    rows = [(title, "", ""), ("工序号", "工序名称", "特性类别"), ("OP10", note, "G")]
    regions = native_table_pdf(path, rows)
    if graphic:
        with fitz.open(path) as original:
            box = fitz.Rect(regions["B1"][1])
            if graphic == "mark":
                box = box + (15, 8, -15, -8)
            original[0].draw_rect(box, color=None, fill=(0.7, 0.7, 0.7))
            original.saveIncr()
    book = Workbook()
    book.active.title = "转换结果"
    for row in rows:
        book.active.append(row)
    converted = save(book, tmp_path / "converted.xlsx")
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *args, **kwargs: ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: regions}))
    # This test covers the native decision when a visual observation is unavailable.
    monkeypatch.setattr("audit.checker_lib.li.proof_shard_c.read_original_pdf_visual_facts", lambda *args, **kwargs: {})
    proof = verify(tmp_path, "L07:5", pfmea_book(), related=path)
    (point,) = proof.proof_points()
    assert isinstance(point, kind)
    if isinstance(point, RuleGap):
        assert {source.excerpt for source in point.sources if source.file_version_id == "reference"} == {title, "工序号", "工序名称", "特性类别"}
    elif isinstance(point, ScopeDefect):
        assert any(source.file_version_id == "reference" and source.locator.kind == "pdf_page" for source in point.sources)


@pytest.mark.parametrize(
    ("readings", "column", "expected"),
    [
        ((False, False), None, ScopeDefect),
        ((False, True), None, UnreadGap),
        ((None, None), None, UnreadGap),
        ((True, True), True, RuleGap),
        ((True, True), False, ScopeDefect),
        ((True, True), None, UnreadGap),
    ],
)
def test_flow_title_on_scanned_page_requires_complete_located_observations(tmp_path, monkeypatch, native_table_pdf, readings, column, expected):
    from documents.ocr.observation import current_ocr_observation

    scanned = tmp_path / "scanned.pdf"
    title = "Operation flow V2" if readings == (True, True) else "Record"
    rows = [(title, "", ""), ("工序号", "工序名称", "特性类别" if column else "备注"), ("OP10", "装配", "G")]
    native_table_pdf(tmp_path / "form.pdf", rows)
    with fitz.open(tmp_path / "form.pdf") as original, fitz.open() as combined:
        combined.new_page().insert_text((50, 50), "Cover")
        scan = combined.new_page()
        scan.insert_image(scan.rect, stream=original[0].get_pixmap().tobytes("png"))
        combined.save(scanned)
    converted = save(Workbook(), tmp_path / "untranscribed.xlsx")
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *a, **kw: ConversionArtifact(success=True, xlsx_path=str(converted)))
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled-ocr")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled-noncredential")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://ocr.invalid/v1")
    calls = []

    async def read(images, prompt, *, response_schema, **kwargs):
        observations = {}
        for field in response_schema["schema"]["properties"]:
            number = current_ocr_observation()
            calls.append((field, number))
            observations[field] = readings[number - 1] if field == "flow_table_title" else column if field == "特性类别" else True
        return observations

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", read)
    (point,) = verify(tmp_path, "L07:5", pfmea_book(), related=scanned).proof_points()
    assert isinstance(point, expected)
    assert [n for field, n in calls if field == "flow_table_title"] == [1, 2]
    assert {s.locator.page for s in point.sources if s.file_version_id == "reference" and s.kind == "visual"} == ({2} if readings in {(False, False), (True, True)} else set())
    if readings == (False, False):
        assert point.scope.checked == point.scope.total == 3  # Target workbook and both reference pages.
    elif readings == (True, True):
        assert {s.file_version_id for s in point.sources} == ({"reference", "target"} if column else {"reference"})
        if not column:
            assert point.point_id == "特性类别"
    else:
        assert {s.locator.page for s in point.sources} == {2}


def test_mixed_pdf_title_search_zooms_every_unread_graphic(tmp_path, monkeypatch, native_table_pdf):
    original = tmp_path / "reference.pdf"
    rows = [("Record", "", ""), ("工序号", "工序名称", "特性类别")]
    regions = native_table_pdf(original, rows)
    with fitz.open(original) as pdf:
        page = pdf[0]
        image = fitz.Pixmap(fitz.csRGB, (0, 0, 16, 8), 0)
        image.clear_with(0)
        page.insert_image(fitz.Rect(30, 30, 46, 38), pixmap=image)
        page.draw_circle((300, 110), 5)
        pdf.saveIncr()
    book = Workbook()
    for row in rows:
        book.active.append(row)
    converted = save(book, tmp_path / "converted.xlsx")
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *a, **kw: ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: regions}))
    monkeypatch.setenv("PPAP_MODEL_VISION_MODEL", "controlled-ocr")
    monkeypatch.setenv("PPAP_MODEL_VISION_API_KEY", "controlled-noncredential")
    monkeypatch.setenv("PPAP_MODEL_VISION_BASE_URL", "https://ocr.invalid/v1")

    async def observe(images, prompt, **kwargs):
        assert len(images) == 2
        return {"flow_table_title": False}

    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.read_visual_facts", observe)
    (defect,) = verify(tmp_path, "L07:3", pfmea_book(), related=original).proof_points()
    assert isinstance(defect, ScopeDefect)
    assert defect.scope.checked == defect.scope.total == 2
    full, detail = [fitz.Rect(source.locator.region) for source in defect.sources if source.kind == "visual"]
    assert full == fitz.Rect(0, 0, 595, 842)
    assert full.contains(detail) and detail != full
    assert detail.contains(fitz.Rect(30, 30, 46, 38)) and detail.contains(fitz.Rect(295, 105, 305, 115))


@pytest.mark.parametrize("printed", [False, True])
def test_word_flow_title_must_come_from_the_original_table(tmp_path, printed):
    from docx import Document

    path = tmp_path / "reference.docx"
    doc = Document()
    table = doc.add_table(rows=3, cols=3)
    rows = [("过程流程图" if printed else "编号", "", ""), ("工序号", "工序名称", "特性类别"), ("OP10", "装配", "G")]
    for row, values in zip(table.rows, rows, strict=True):
        for cell, text in zip(row.cells, values, strict=True):
            cell.text = text
    doc.save(path)
    proof = verify(tmp_path, "L07:5", pfmea_book(), related=path)
    (gap,) = proof.proof_points()
    assert proof.status == "UNABLE"
    if printed:
        assert isinstance(gap, RuleGap)
        assert any(source.locator.kind == "docx_cell" and source.excerpt == "过程流程图" for source in gap.sources)
    else:
        assert isinstance(gap, UnreadGap)


def test_control_plan_reads_each_merged_operation_row_and_preserves_frozen_quote(tmp_path):
    book = control_book()
    sheet = book.active
    sheet.unmerge_cells("A10:F10")
    sheet["A10"] = None
    sheet["A11"] = "反应计划"
    sheet.merge_cells("A9:A10")
    proof = verify(tmp_path, "L08:5", book, frozen_text="供应商应在每道工序填写允许的检查频率。")
    assert proof.status == "NG"
    point = proof.proof_points()[0]
    assert isinstance(point, TargetDefect)
    assert point.source.locator == ExcelCell(sheet="控制计划", cell="D10")
    assert point.rule_quote == "供应商应在每道工序填写允许的检查频率。"


@pytest.mark.parametrize(("identifier", "sheet", "cell"), [("L07:2", "PFMEA", "B6"), ("L07:2", "变更履历", "A2")])
def test_pfmea_comparison_keeps_an_unread_operand_at_its_original_cell(tmp_path, identifier, sheet, cell):
    from openpyxl.drawing.image import Image
    from PIL import Image as Bitmap

    book = pfmea_book()
    book[sheet][cell] = None
    image = tmp_path / "unread.png"
    Bitmap.new("RGB", (8, 8), "black").save(image)
    book[sheet].add_image(Image(image), cell)
    proof = verify(tmp_path, identifier, book)
    assert proof.status == "UNABLE"
    assert all(isinstance(point, UnreadGap) and any(src.locator == ExcelCell(sheet=sheet, cell=cell) for src in point.sources) for point in proof.proof_points())


@pytest.mark.parametrize("identifier", ["L11:5", "L11:6"])
@pytest.mark.parametrize(("cell_value", "status"), [(None, "NG"), ("=1/0", "UNABLE")])
def test_flow_shape_cannot_supply_or_obscure_the_written_mark(tmp_path, identifier, cell_value, status):
    from openpyxl.drawing.image import Image
    from PIL import Image as Bitmap

    book = flow_book()
    book.active["H10"] = cell_value
    image = tmp_path / "mark.png"
    Bitmap.new("RGB", (8, 8), "black").save(image)
    book.active.add_image(Image(image), "H10")
    assert verify(tmp_path, identifier, book).status == status


def test_flow_reports_a_missing_connector_only_when_drawing_is_readable(tmp_path):
    book = flow_book()
    book.active.append(["OP20", "检验", "测量", None, None, None, None, None, None, None, "◇"])
    proof = verify(tmp_path, "L11:6", book)
    assert proof.status == "NG"
    assert any(point.point_id == "工序连线" for point in proof.proof_points())


def test_characteristic_high_risk_beside_blank_step_is_still_checked(tmp_path):
    book = special_book()
    book.active.append([None] * 18 + ["中风险", "高风险"])
    proof = verify(tmp_path, "L12:3", book)
    assert proof.status == "NG"
    assert any(isinstance(point, TargetDefect) and point.source.locator.cell == "A5" for point in proof.proof_points())


@pytest.mark.parametrize(
    ("identifier", "row_offset", "col_offset"), [("L07:1", 130, 50), ("L07:2", 130, 50), ("L07:4", 130, 50), ("L08:6", 145, 0), ("L11:4", 90, 85), ("L12:1", 0, 70), ("L12:2", 14, 70)]
)
def test_shifted_forms_obey_declared_scope_without_template_windows(tmp_path, identifier, row_offset, col_offset):
    book = BOOKS[identifier.split(":")[0]]()
    for sheet in book:
        if row_offset:
            sheet.insert_rows(1, row_offset)
        if col_offset:
            sheet.insert_cols(1, col_offset)
    assert verify(tmp_path, identifier, book).status == "PASS"


def test_control_plan_retains_operations_with_a_late_header(tmp_path):
    book = control_book()
    sheet = book.active
    sheet.unmerge_cells("A10:F10")
    sheet.insert_rows(1, 50)
    sheet["B59"] = "不在清单内"
    proof = verify(tmp_path, "L08:2", book)
    assert any(isinstance(point, TargetDefect) and point.source.locator.cell == "B59" for point in proof.proof_points())


def test_pfmea_header_does_not_borrow_a_label_from_detail_rows(tmp_path):
    book = pfmea_book()
    sheet = book.active
    sheet["B1"] = None
    sheet["AA1"] = "生产单位"
    sheet["B3"] = None
    sheet["A3"] = None
    sheet["A11"], sheet["B11"] = "零件名称", "非表头"
    for cell in sheet[9]:
        sheet.cell(129, cell.column, cell.value)
    sheet["F9"] = sheet["G9"] = None
    proof = verify(tmp_path, "L07:1", book)
    assert proof.status == "NG"
    assert [point.point_id for point in proof.proof_points()] == ["零件名称"]


@pytest.mark.parametrize(("identifier", "missing"), [("L07:4", "C10"), ("L08:4", "C9"), ("L11:4", "C10"), ("L12:2", "D4")])
def test_fuller_repeat_does_not_replace_the_first_detail_section(tmp_path, identifier, missing):
    kind = identifier.split(":")[0]
    book = BOOKS[kind]()
    sheet = book.active
    header = {"L07": 9, "L08": 8, "L11": 9, "L12": 3}[kind]
    if kind == "L08":
        sheet.unmerge_cells("A10:F10")
        sheet.delete_rows(10, 3)
    for row in (header, header + 1):
        for cell in sheet[row]:
            sheet.cell(row + 90, cell.column, cell.value)
    if kind == "L07":
        sheet["F9"] = sheet["G9"] = None
    elif kind == "L08":
        sheet["D8"] = None
    elif kind == "L11":
        for col in range(4, sheet.max_column + 1):
            sheet.cell(9, col).value = None
        sheet["C9"] = "操作描述 Description"
        sheet["A11"], sheet["B11"], sheet["C11"] = "20", "装配", "操作描述"
    else:
        sheet["S3"] = sheet["T3"] = None
        sheet["A5"] = "备注"
    sheet[missing] = "主机厂安装" if kind == "L07" else None
    proof = verify(tmp_path, identifier, book)
    assert proof.status == "NG"
    assert any(isinstance(src.locator, ExcelCell) and src.locator.cell == missing for outcome in proof.outcomes if isinstance(outcome, Violated) for src in outcome_sources(outcome))


def test_mentioning_a_heading_in_a_value_does_not_skip_the_pfmea_row(tmp_path):
    book = pfmea_book()
    book.active.append(["包装", "Z", "过程项功能为装配", "误装（4）", 4, "目检（5）", 5])
    proof = verify(tmp_path, "L07:4", book)
    assert any(isinstance(src.locator, ExcelCell) and src.locator.cell == "C11" for outcome in proof.outcomes if isinstance(outcome, Violated) for src in outcome_sources(outcome))


def test_flow_column_labels_beside_a_symbol_key_remain_part_of_the_header(tmp_path):
    book = flow_book()
    sheet = book.active
    sheet.insert_rows(10)
    sheet.merge_cells("B9:B10")
    sheet["D9"], sheet["D10"], sheet["H10"] = "特殊特性", "产品特殊特性", "○"
    assert verify(tmp_path, "L11:2", book).status == "PASS"
    sheet["D11"] = None
    assert verify(tmp_path, "L11:2", book).status == "NG"


def test_parent_heading_beside_other_groups_does_not_replace_the_child_columns(tmp_path):
    book = special_book()
    sheet = book.active
    sheet.insert_rows(3)
    sheet["A3"], sheet["K3"], sheet["J4"] = "基本信息", "T1-特性监控方法", None
    sheet.merge_cells("A3:I3")
    sheet.merge_cells("K3:R3")
    assert verify(tmp_path, "L12:2", book).status == "PASS"
    sheet["K5"] = None
    proof = verify(tmp_path, "L12:2", book)
    assert any(isinstance(point, TargetDefect) and point.source.locator.cell == "K5" for point in proof.proof_points())


def test_special_risk_is_independent_of_the_detail_end(tmp_path):
    book = special_book()
    book.active["A5"] = "备注"
    book.active["A15"], book.active["S15"] = "包装", "高风险"
    assert verify(tmp_path, "L12:2", book).status == "PASS"
    proof = verify(tmp_path, "L12:3", book)
    assert any(isinstance(point, TargetDefect) and point.source.locator.cell == "T15" for point in proof.proof_points())


@pytest.mark.parametrize("key", ["=1/0", "包装"])
def test_unread_or_merged_step_does_not_count_as_eight_blanks(tmp_path, key):
    book = special_book()
    sheet = book.active
    sheet["A5"] = key
    if key == "包装":
        sheet.merge_cells("A5:A12")
    sheet["A13"] = "装运"
    proof = verify(tmp_path, "L12:2", book)
    assert proof.status == "NG"
    assert any(isinstance(point, TargetDefect) and point.source.locator.cell == "D13" for point in proof.proof_points())


def test_independent_defects_survive_unread_cells(tmp_path):
    book = special_book()
    book.active["K4"] = "=1/0"
    book.active["O4"] = None
    proof = verify(tmp_path, "L12:2", book)
    assert proof.status == "NG"
    assert any(isinstance(point, UnreadGap) for point in proof.proof_points())
    assert any(isinstance(point, TargetDefect) and point.source.locator.cell == "O4" for point in proof.proof_points())


def test_corrupt_original_is_a_read_error(tmp_path):
    path = tmp_path / "bad.xlsx"
    path.write_bytes(b"invalid workbook")
    assert flow.clause_4(Original("bad", path), GroupContextInput()).status == "ERR"


def test_adjacent_pdf_clauses_reuse_conversion_with_separate_temp_files(tmp_path, native_table_pdf):
    class Runtime:
        def __init__(self, artifact):
            self.artifact = artifact
            self.calls = 0

        def convert_pdf_to_excel(self, file_ref, *, enable_cache=True, doc_type=None):
            self.calls += 1
            return self.artifact

    pdf = tmp_path / "process.pdf"
    book = flow_book()
    regions = native_table_pdf(pdf, book.active.values)
    converted = save(book, tmp_path / "converted.xlsx")
    runtime = Runtime(ConversionArtifact(success=True, xlsx_path=str(converted), strategy_used="native", temp_files=[str(converted)], cell_regions={0: regions}))
    doc = Original("target", pdf)
    with bind_runtime(runtime):
        for number in (3, 4):
            result = getattr(flow, f"clause_{number}")(doc, GroupContextInput())
            assert result.proof.status == "PASS"
            rule_text = leaf_rules("理想", "L11")["rules"][number - 1]["rule_to_check"]
            verified = ProofChecker.check_evidence(result.proof, target_version="target", allowed_versions={"target"}, rule_text=rule_text, text_reader=_proof_text_reader({"target": pdf}))
            assert verified.ok, verified.errors
    assert runtime.calls == 1
    assert not converted.exists()


def test_control_plan_stage_with_type_label_and_first_option_in_one_cell(tmp_path):
    book = control_book()
    book.active["A1"] = "控制计划类型 样件 sample □"
    book.active["B1"] = "生产 production ■"
    assert verify(tmp_path, "L08:1", book).status == "PASS"


@pytest.mark.parametrize(("identifier", "address", "wrong", "scores"), [("L07:6", "E10", 4, (4, 6, 5)), ("L07:7", "G10", 7, (7, 4))])
def test_score_extremum_uses_all_scores_in_the_frozen_original(tmp_path, identifier, address, wrong, scores):
    from audit.tools.pfmea_scores import PfmeaScoreFormula

    book = pfmea_book()
    book.active[address] = wrong
    if identifier == "L07:6":
        # Public excerpts stop at 500 characters. The full original contains all three scores.
        book.active["D10"] = "内部：" + "说明" * 260 + "（４）主机厂：停线（６）用户：异响（５）"
    failed = verify(tmp_path, identifier, book)
    check = next(c for c in failed.target_checks if c.expect.kind == "in_bounds")
    (defect,) = failed.proof_points()
    assert failed.status == "NG" and isinstance(defect, TargetDefect)
    assert check.locator.cell == address and check.expect.operands.scores == scores
    assert check.expect.operands.formula == (PfmeaScoreFormula.MAX_NAMED_DIMENSIONS if identifier == "L07:6" else PfmeaScoreFormula.MIN_BRACKETED_MEASURES)
    assert str(wrong) in tuple(map(str, scores))


def test_an_empty_severity_cell_has_its_own_frozen_presence_requirement(tmp_path):
    book = pfmea_book()
    book.active["E10"] = None
    proof = verify(tmp_path, "L07:6", book)
    (defect,) = proof.proof_points()
    assert proof.status == "NG" and defect.actual == "" and defect.expect == pfmea.RATING_REQUIRED
    assert defect.source.locator.cell == "E10" and proof.target_checks[0].locator == defect.source.locator


@pytest.mark.parametrize("clause", [2, 3, 4])
def test_full_width_section_is_not_an_operation(tmp_path, clause):
    book = flow_book()
    sheet = book.active
    sheet.delete_rows(10)
    sheet["A10"] = "下道工序"
    sheet.merge_cells("A10:M10")
    proof = verify(tmp_path, f"L11:{clause}", book)
    (point,) = proof.proof_points()
    if clause == 2:
        assert proof.status == "NG" and isinstance(point, ScopeDefect) and point.point_id == "工序名称"
    else:
        assert proof.status == "UNABLE" and isinstance(point, BlockedGap)
        assert (point.dependency_clause_id, point.dependency_point_id) == ("L11:2", "工序名称")


def test_vertical_operation_merge_still_checks_the_last_classified_row(tmp_path):
    book = flow_book()
    sheet = book.active
    sheet.merge_cells("B10:B11")
    sheet["G11"] = "X"
    assert verify(tmp_path, "L11:3", book).status == "NG"


def test_category_cannot_shift_into_an_adjacent_column_after_a_merge(tmp_path):
    book = flow_book()
    sheet = book.active
    sheet.merge_cells("F10:G10")
    sheet["H10"] = "G"
    assert verify(tmp_path, "L11:3", book).status == "UNABLE"


@pytest.mark.parametrize("first", [None, "备注", "#DIV/0!"])
def test_category_requires_a_separate_first_header(tmp_path, first):
    book = flow_book()
    book.active["E9"] = first
    proof = verify(tmp_path, "L11:3", book)
    assert proof.status == ("UNABLE" if first == "#DIV/0!" else "NG")


def test_flow_checks_late_operations_until_the_notes_row(tmp_path):
    book = flow_book()
    sheet = book.active
    sheet["B93"], sheet["G93"] = "包装", "X"
    assert verify(tmp_path, "L11:3", book).status == "NG"
    sheet["A92"] = "说明"
    assert verify(tmp_path, "L11:3", book).status == "PASS"


@pytest.mark.parametrize(("identifier", "column", "value"), [("L08:2", 2, "【G】"), ("L08:3", 5, "NA"), ("L08:4", 3, "NA"), ("L08:5", 4, None)])
def test_control_plan_blank_rows_do_not_terminate_the_operation_range(tmp_path, identifier, column, value):
    book = control_book()
    sheet = book.active
    sheet.delete_rows(11, 2)
    for index, text in enumerate(["检验", "G", "目视", "每班", "外观", None], 1):
        sheet.cell(35, index).value = value if index == column else text
    assert verify(tmp_path, identifier, book).status == "NG"


def test_control_plan_classification_without_operation_column_includes_explicit_na(tmp_path):
    book = control_book()
    book.active["A8"] = "序号"
    book.active["B9"] = "NA"
    assert verify(tmp_path, "L08:2", book).status == "PASS"


@pytest.mark.parametrize(
    ("serials", "names", "description", "status"), [("10\n20", "装配\n检验", "装配", "NG"), ("10\n20", "装配\n检验", "装配\n检验", "PASS"), ("10\n20", "装配\n检验\n包装", "装配\n检验", "NG")]
)
def test_grouped_operation_requires_a_description_for_every_step(tmp_path, serials, names, description, status):
    book = flow_book()
    book.active["A10"] = serials
    book.active["B10"] = names
    book.active["C10"] = description
    assert verify(tmp_path, "L11:4", book).status == status


@pytest.mark.parametrize(("first_description", "later_description", "expected"), [("Finish", None, "PASS"), (None, "Finish", "NG")])
def test_grouped_flow_checks_only_the_selected_sheet_pages(tmp_path, converted, native_table_pdf, first_description, later_description, expected):
    def workbook():
        book = flow_book()
        book.active["A10"] = "10\n20"
        return book

    converted["workbook"] = workbook
    header = list(next(workbook().active.iter_rows(min_row=9, max_row=9, values_only=True)))
    path = tmp_path / "report.pdf"
    with fitz.open() as original:
        for n, desc in enumerate((first_description, later_description), 1):
            part = tmp_path / f"part{n}.pdf"
            region = native_table_pdf(part, [header, ["10", "Cut", "Cut"], ["20", "Finish", desc]])
            if n == 1:
                converted["cell_regions"] = {0: {"A10": region["A2"], "C10": region["C2"]}}
            with fitz.open(part) as page:
                original.insert_pdf(page)
        original.save(path)
    result = flow.clause_4(Original("target", path))
    assert result.status == expected
    assert {s.locator.page for s in result.proof.cited_sources()} == {1}


def test_revision_dates_follow_physical_order_and_skip_na_at_both_ends(tmp_path):
    book = pfmea_book()
    history = book["变更履历"]
    history.insert_rows(2)
    history["A2"] = "NA"
    history["A6"] = "NA"
    proof = verify(tmp_path, "L07:2", book)
    assert proof.status == "PASS"
    assert {point.field: point.expect.authority_source.locator.cell for point in proof.target_checks} == {"PFMEA开始日期": "A3", "PFMEA修订日期": "A5"}


@pytest.mark.parametrize("identifier", ["L07:3", "L07:5"])
def test_flow_headers_cannot_discharge_the_required_manual_comparison(tmp_path, identifier):
    from audit.proofs import ClauseProof, Met

    book = pfmea_book()
    flow = flow_book()
    sheet = book.create_sheet(flow.active.title)
    for row in flow.active.values:
        sheet.append(row)
    actual = verify(tmp_path, identifier, book)
    (gap,) = actual.proof_points()
    assert isinstance(gap, RuleGap)
    clause = getattr(pfmea, "clause_" + identifier.split(":")[1])
    batch = GroupContextInput()
    forged = ClauseProof(outcomes=(Met(witnesses=gap.sources),))
    checked = ProofChecker.verify_clause_proof(
        forged,
        target_version="target",
        allowed_versions={"target"},
        rule_text=next(r["rule_to_check"] for r in leaf_rules("理想", "L07")["rules"] if r["id"] == identifier),
        text_reader=_proof_text_reader({"target": tmp_path / "target.xlsx"}, group=batch),
        field_criteria=clause.criteria_at(batch.audit_at),
    )
    assert not checked.ok
