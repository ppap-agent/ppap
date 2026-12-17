"""Table boundaries and regional rereads use the frozen original's physical coordinates."""

from dataclasses import replace
from decimal import Decimal

import pytest
from audit.checker_core import ProofChecker, ScalarObservation, proof_text_reader, review_observations
from audit.checker_lib.li.proof_shard_c import SPECIAL_COLUMNS_REQUIRED
from audit.checkers.li.L04.checker import clause_4 as suppliers
from audit.checkers.li.L08.checker import clause_4 as control_plan
from audit.checkers.li.L11.checker import clause_4 as flow
from audit.checkers.li.L12.checker import clause_2 as special
from audit.clauses import evaluate
from audit.contracts import GroupContextInput, proof_result_fields
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, PdfCell, PdfPage
from audit.presets import preset_clause_text
from audit.proofs import (
    BoundReport,
    BoundsCriterion,
    ClauseProof,
    EachRow,
    ExactlyOne,
    FactQuestion,
    Met,
    NonEmptyExpect,
    ReadFailure,
    ReadScope,
    RowCondition,
    ScopeDefect,
    TargetCheckpoint,
    TargetDefect,
    Undetermined,
    UnreadGap,
)
from audit.tools.carrier_proofs import NumberedLayout
from audit.tools.layout_extractors import ColumnBindSpec, IncompleteTable
from audit.tools.unread_regions import aggregate_unread_gaps
from documents.diagnostic_actions import project_diagnostic_actions
from documents.original import Original
from openpyxl import Workbook

VERSION = "target"
RULE = "实测值不超过 5。"
NUMBERED = BoundReport(
    EachRow("理想", "序号", ("实测值",), BoundsCriterion(unit="原值", upper=Decimal(5), require_number=True)),
    NumberedLayout(
        PpapDocumentType.DVP_R,
        ("试验项目",),
        "序号",
        ("序号", "实测值"),
        (),
        (("序号", ColumnBindSpec(("序号",))), ("实测值", ColumnBindSpec(("实测值",)))),
        ("本页结束", "备注"),
    ),
)


def save(book, tmp_path):
    path = tmp_path / "detail.xlsx"
    book.save(path)
    book.close()
    return Original(VERSION, path)


def verified_clause(clause, book, tmp_path):
    doc = save(book, tmp_path)
    batch = GroupContextInput()
    item = clause(doc, batch)
    proof = item.proof
    assert proof is not None, item.suggestions
    result = ProofChecker.verify_clause_proof(
        proof,
        target_version=VERSION,
        allowed_versions={VERSION},
        rule_text=preset_clause_text("理想", clause.identifier),
        text_reader=proof_text_reader({VERSION: doc.path}, group=batch),
        field_criteria=clause.criteria_at(batch.audit_at),
    )
    assert result.ok, result.errors
    return proof


@pytest.mark.parametrize("divider", ["注：以上为自制件", "二、外购件"])
def test_supplier_divider_does_not_hide_later_bad_approval(tmp_path, divider):
    book = Workbook()
    ws = book.active
    ws.title = "分供清单"
    ws.append(["零件号", "单件重量", "国产", "进口", "完成PPAP"])
    ws.append(["上半部", 0.1234, "×", "-", "Y"])
    ws.append([divider])
    if divider.startswith("二"):
        ws.merge_cells("A3:E3")
    ws.append([None, 0.1234, "×", "-", "N"])
    ws.append(["下半部", 0.1234, "×", "-", "N"])
    proof = verified_clause(suppliers, book, tmp_path)
    assert proof.status == "NG"
    (failure,) = proof.proof_points()
    assert isinstance(failure, TargetDefect) and failure.source.locator == ExcelCell(sheet=ws.title, cell="E5")


@pytest.mark.parametrize("footer", [False, True])
def test_control_plan_repeats_header_with_reaction_plan(tmp_path, footer):
    book = Workbook()
    ws = book.active
    ws.title = "控制计划"
    headings = ["工序名称", "特殊特性分类", "控制方法", "反应计划"]
    ws.append(headings)
    ws.append(["10", "[G]", "异常时按反应计划处置", None])
    if footer:
        ws.append(["备注"])
    ws.append(headings)
    ws.append(["20", "[G]", None, None])
    proof = verified_clause(control_plan, book, tmp_path)
    assert proof.status == "NG"
    (failure,) = proof.proof_points()
    assert isinstance(failure, ScopeDefect) and ExcelCell(sheet=ws.title, cell=f"C{5 if footer else 4}") in {source.locator for source in failure.sources}


def test_control_plan_stop_with_unread_trailing_row_keeps_scope_open(tmp_path):
    book = Workbook()
    ws = book.active
    ws.title = "控制计划"
    ws.append(["工序名称", "特殊特性分类", "控制方法", "反应计划"])
    ws.append(["10", "[G]", "目视"])
    ws.append(["备注"])
    ws.append(["20", "[G]", "=1+1"])
    proof = verified_clause(control_plan, book, tmp_path)
    assert proof.status == "UNABLE"
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and gap.structural


def numbered_book():
    book = Workbook()
    ws = book.active
    ws.title = "试验项目"
    ws["B8"], ws["G8"] = "序号", "实测值"
    return book, ws


def numbered_proof(book, tmp_path, plan=NUMBERED, rule=RULE):
    doc = save(book, tmp_path)
    batch = GroupContextInput()
    proof = evaluate(plan, doc, batch, rule, "numbered")
    assert isinstance(proof, ClauseProof)
    # Use the wire format to check that structural gaps and regional receipts survive transport.
    proof = ClauseProof.model_validate_json(proof.model_dump_json())
    reader = proof_text_reader({VERSION: doc.path}, group=batch)
    check = ProofChecker.verify_clause_proof(proof, target_version=VERSION, allowed_versions={VERSION}, rule_text=rule, field_criteria=plan, text_reader=reader)
    assert check.ok, check.errors
    return proof, reader


@pytest.mark.parametrize("footer", ["本页结束", "备注"])
def test_numbered_table_checks_page_two_after_footer(tmp_path, footer):
    book, ws = numbered_book()
    ws["A9"], ws["B9"], ws["G9"] = "备注：本件需重测", 1, 4
    ws["A10"] = footer
    ws["B12"], ws["G12"] = "序号", "实测值"
    ws["B13"], ws["G13"] = 2, 6
    proof, _ = numbered_proof(book, tmp_path)
    assert proof.status == "NG"
    assert [check.locator.cell for check in proof.target_checks] == ["G9", "G13"]


@pytest.mark.parametrize("distinct_header", [False, True])
def test_numbered_stop_needs_trailing_witness_before_next_table(tmp_path, distinct_header):
    book, ws = numbered_book()
    ws["B9"], ws["G9"] = 1, 4
    ws["A10"] = "本页结束"
    if distinct_header:
        ws["A11"] = "Revision History"
    ws["B12"], ws["G12"] = "=1+1", 6
    proof, _ = numbered_proof(book, tmp_path)
    assert proof.scope is not None and proof.scope.is_complete == distinct_header
    if distinct_header:
        assert proof.status == "PASS"
    else:
        assert proof.status == "UNABLE"
        (gap,) = proof.proof_points()
        assert isinstance(gap, UnreadGap) and gap.structural
        assert gap.sources[0].locator == ExcelRange(sheet=ws.title, start="A11", end="G12")


@pytest.mark.parametrize("footer", [False, True])
def test_flow_instruction_in_value_does_not_end_the_detail_table(tmp_path, footer):
    book = Workbook()
    ws = book.active
    ws.title = "过程流程图"
    headings = ["工序号", "工序名称", "操作描述", "产品特殊特性", "过程特殊特性"]
    ws.append(headings)
    ws.append(["OP10", "装配", "见工艺说明", "外观", "温度"])
    if footer:
        ws.append(["说明：本页结束"])
        ws.append(headings)
    ws.append(["OP20", "包装", None, "标签", "封口"])
    proof = verified_clause(flow, book, tmp_path)
    assert proof.status == "NG"
    (defect,) = proof.proof_points()
    assert isinstance(defect, TargetDefect) and defect.source.locator == ExcelCell(sheet=ws.title, cell=f"C{5 if footer else 3}")


@pytest.mark.parametrize(("blanks", "status"), [(7, "NG"), (8, "PASS")])
def test_special_characteristics_stop_at_declared_empty_step_run(tmp_path, blanks, status):
    book = Workbook()
    ws = book.active
    ws.title = "特性管理清单"
    ws.append(list(SPECIAL_COLUMNS_REQUIRED))
    ws.append(["装配", *["有效值"] * 17])
    row = 3 + blanks
    ws.cell(row, 1, "包装")
    for col in range(2, 19):
        ws.cell(row, col, "有效值")
    ws.cell(row, 4).value = None
    proof = verified_clause(special, book, tmp_path)
    assert proof.status == status
    if status == "NG":
        (defect,) = proof.proof_points()
        assert isinstance(defect, TargetDefect) and defect.source.locator == ExcelCell(sheet=ws.title, cell=f"D{row}")


def diagnostic_actions(proof):
    semantic = {"clause_id": "numbered", "diagnostic_schema_version": "2", "proof_points": [p.model_dump(mode="json") for p in proof.proof_points()]}
    check = {
        "finding": {"status": proof.status, "locator": {"semantic": semantic}},
        "evidence": [s.model_dump(mode="json") for s in proof.cited_sources()],
    }
    return project_diagnostic_actions(check, visible_file_ids={VERSION}, target_file_version_id=VERSION)


def test_scalar_reread_keeps_each_rows_own_choice_witnesses(tmp_path):
    labels = ("序号", "甲", "乙")
    rule = "甲、乙两栏都要填写，未选栏记 -，每行只能选一项。"
    columns = tuple((name, ColumnBindSpec((name,))) for name in labels)
    plan = BoundReport(
        EachRow("理想", labels[0], labels[1:], ExactlyOne("结果", NonEmptyExpect(blank_tokens=("-",))), RowCondition(labels[1:], NonEmptyExpect(), required=NonEmptyExpect())),
        replace(NUMBERED.layout, anchors=labels[:2], columns=columns),
    )
    book = Workbook()
    ws = book.active
    ws.title = "试验项目"
    ws.append(labels)
    ws.append([1, "X", "-"])
    ws.append([2, "-", "X"])
    baseline, reader = numbered_proof(book, tmp_path, plan, rule)

    def verify(proof):
        return ProofChecker.verify_clause_proof(proof, target_version=VERSION, allowed_versions={VERSION}, rule_text=rule, field_criteria=plan, text_reader=reader, review_of=baseline)

    first, second = [o for o in baseline.outcomes if isinstance(o, Met) and o.point_id]
    field = next(c for c in baseline.target_checks if c.locator.cell == "B2")
    reviewed = review_observations(baseline, [ScalarObservation(point_id=field.point_id, excerpt="X")], reader)
    result = verify(reviewed)
    assert result.ok and result.proof is not None, result.errors
    assert {o for o in result.proof.outcomes if isinstance(o, Met) and o.point_id} == {first, second}

    for witnesses in (second.witnesses, first.witnesses[::-1], first.witnesses[1:]):
        borrowed = first.model_copy(update={"witnesses": witnesses})
        forged = baseline.model_copy(update={"outcomes": tuple(borrowed if o == first else o for o in baseline.outcomes)})
        assert not verify(forged).ok


@pytest.mark.parametrize(("read_count", "last_value", "status"), [(25, "4", "PASS"), (25, "6", "NG"), (15, "4", "UNABLE")])
def test_contiguous_formula_region_keeps_scalar_review_and_row_coverage(tmp_path, read_count, last_value, status):
    book, ws = numbered_book()
    for row in range(9, 34):
        ws[f"B{row}"], ws[f"G{row}"] = row - 8, "=1+1"
    proof, reader = numbered_proof(book, tmp_path)
    assert proof.status == "UNABLE"
    assert [p.locator.cell for p in proof.target_checks] == [f"G{row}" for row in range(9, 34)]
    (gap,) = proof.proof_points()
    assert isinstance(gap, UnreadGap) and "共25处" in gap.scope_label
    assert gap.sources[0].locator == ExcelRange(sheet=ws.title, start="G9", end="G33")
    assert aggregate_unread_gaps(proof) == proof
    assert proof.scope is not None and (proof.scope.checked, proof.scope.total, proof.scope.unread) == (0, 25, (gap,))
    assert proof_result_fields(proof, source_format="xlsx")["scope"] == {"total": 25, "checked": 0, "unknown": 25}
    (action,) = diagnostic_actions(proof)
    assert action["action_kind"] == "reread"

    values = {check.locator: "4" for check in proof.target_checks[:read_count]}
    values[proof.target_checks[read_count - 1].locator] = last_value

    class Reread:
        search_inputs = reader.search_inputs
        locator_exists = reader.locator_exists

        def __call__(self, version, locator):
            return values[locator] if locator in values else reader(version, locator)

    reread = Reread()
    observations = [ScalarObservation(point_id=check.point_id, excerpt=values[check.locator]) for check in proof.target_checks[:read_count]]
    corrected = review_observations(proof, observations, reread)
    assert corrected.status == status
    assert corrected.target_checks == proof.target_checks
    assert corrected.scope is not None and (corrected.scope.checked, corrected.scope.total) == (read_count, 25)
    checked = ProofChecker.verify_clause_proof(corrected, target_version=VERSION, allowed_versions={VERSION}, rule_text=RULE, field_criteria=NUMBERED, text_reader=reread, review_of=proof)
    assert checked.ok, checked.errors
    if read_count == 15:
        (remaining,) = corrected.proof_points()
        assert isinstance(remaining, UnreadGap) and "共10处" in remaining.scope_label
        assert remaining.sources[0].locator == ExcelRange(sheet=ws.title, start="G24", end="G33")
        assert corrected.scope.unread == (remaining,)
        overbroad = remaining.model_copy(update={"sources": (remaining.sources[0].model_copy(update={"locator": ExcelRange(sheet=ws.title, start="G23", end="G33")}),)})
        forged = corrected.model_copy(update={"outcomes": tuple(Undetermined(gap=overbroad) if isinstance(o, Undetermined) else o for o in corrected.outcomes)})
        rejected = ProofChecker.verify_clause_proof(forged, target_version=VERSION, allowed_versions={VERSION}, rule_text=RULE, field_criteria=NUMBERED, text_reader=reread, review_of=proof)
        assert not rejected.ok and "checkpoint_readable" in rejected.errors


def test_excel_regions_keep_readable_rows_and_different_reasons_separate(tmp_path):
    book, ws = numbered_book()
    for row in range(9, 23):
        ws[f"B{row}"] = row - 8
        ws[f"G{row}"] = "=1+1" if row <= 11 or row >= 20 else 4
    proof, _ = numbered_proof(book, tmp_path)
    assert [p.sources[0].locator for p in proof.proof_points()] == [
        ExcelRange(sheet=ws.title, start="G9", end="G11"),
        ExcelRange(sheet=ws.title, start="G20", end="G22"),
    ]
    a, b = (
        UnreadGap(point_id=str(row), scope_label="实测值", reason=reason, sources=(EvidenceSource(file_version_id=VERSION, kind="structure", locator=ExcelCell(sheet=ws.title, cell=f"G{row}")),))
        for row, reason in [(9, "公式无缓存"), (10, "转写不清")]
    )
    row_gap = UnreadGap(point_id="scope", scope_label="读取范围", reason=f"{a.reason}；{b.reason}", sources=(*a.sources, *b.sources))
    proof = aggregate_unread_gaps(ClauseProof(outcomes=(Undetermined(gap=a), Undetermined(gap=b)), scope=ReadScope(total=2, checked=0, unread=(row_gap,))))
    assert proof.proof_points() == (a, b)
    assert proof.scope is not None and proof.scope.unread == (row_gap,)


@pytest.mark.parametrize("staggered", [False, True])
def test_two_unread_fields_close_by_row_and_merge_exact_regions(tmp_path, staggered):
    plan = replace(
        NUMBERED,
        criterion=replace(NUMBERED.criterion, fields=("实测值", "复测值")),
        layout=replace(NUMBERED.layout, columns=(*NUMBERED.layout.columns, ("复测值", ColumnBindSpec(("复测值",))))),
    )
    book, ws = numbered_book()
    ws["H8"] = "复测值"
    for row in range(9, 12):
        ws[f"B{row}"], ws[f"G{row}"], ws[f"H{row}"] = row - 8, "=1+1", "=1+1"
    if staggered:
        ws["G11"], ws["H9"] = 4, 4
    proof, reader = numbered_proof(book, tmp_path, plan)
    if staggered:
        assert [p.sources[0].locator for p in proof.proof_points()] == [
            ExcelRange(sheet=ws.title, start="G9", end="G10"),
            ExcelRange(sheet=ws.title, start="H10", end="H11"),
        ]
        closed = [c for c in proof.target_checks if c.locator.cell in {"G9", "H11"}]
        pending = {ExcelRange(sheet=ws.title, start="G10", end="H10")}
    else:
        (gap,) = proof.proof_points()
        assert gap.sources[0].locator == ExcelRange(sheet=ws.title, start="G9", end="H11")
        closed = proof.target_checks[:3]
        pending = {ExcelCell(sheet=ws.title, cell="G11"), ExcelRange(sheet=ws.title, start="H10", end="H11")}
    assert all(s.excerpt or not isinstance(s.locator, ExcelCell) for s in proof.cited_sources())
    locations = {c.locator for c in closed}

    class Reread:
        search_inputs = reader.search_inputs
        locator_exists = reader.locator_exists

        def __call__(self, version, locator):
            return "4" if locator in locations else reader(version, locator)

    reread = Reread()
    observed = [ScalarObservation(point_id=c.point_id, excerpt="4") for c in closed]
    reviewed = review_observations(proof, observed, reread)
    assert reviewed.scope is not None and (reviewed.scope.checked, reviewed.scope.total) == (2 if staggered else 1, 3)
    assert {p.sources[0].locator for p in reviewed.proof_points()} == pending
    checked = ProofChecker.verify_clause_proof(reviewed, target_version=VERSION, allowed_versions={VERSION}, rule_text=RULE, field_criteria=plan, text_reader=reread, review_of=proof)
    assert checked.ok, checked.errors


def test_read_timeout_does_not_hide_a_separate_obscured_field_on_the_same_page():
    page = EvidenceSource(file_version_id=VERSION, kind="structure", locator=PdfPage(page=2))
    obscured = UnreadGap(point_id="value", scope_label="实测值", reason="内容未能确认", sources=(page,))
    timeout = UnreadGap(point_id="unit", scope_label="单位", reason=obscured.reason, sources=(page,), failure=ReadFailure.TIMEOUT)
    proof = ClauseProof(outcomes=(Undetermined(gap=obscured), Undetermined(gap=timeout)), scope=ReadScope(total=2, checked=0, unread=(obscured, timeout)))
    regional = aggregate_unread_gaps(proof)
    assert regional.proof_points() == (obscured, timeout)
    assert regional.scope is not None and regional.scope.unread == (obscured, timeout)


def test_pdf_page_is_one_fault_domain():
    page = EvidenceSource(file_version_id=VERSION, kind="structure", locator=PdfPage(page=2))
    locators = (PdfCell(page=2, row=1, column=1), *(PdfPage(page=2, region=(20, top, 30, top + 10)) for top in range(20, 210, 10)))
    checkpoints = tuple(
        TargetCheckpoint(point_id=f"row-{row}", field="尺寸", file_version_id=VERSION, locator=loc, source_kind="structure", rule_quote=RULE, expect=NonEmptyExpect())
        for row, loc in enumerate(locators)
    )
    proof = ClauseProof(
        outcomes=tuple(Undetermined(gap=UnreadGap(point_id=check.point_id, scope_label=check.field, reason="扫描页模糊", sources=(page,))) for check in checkpoints),
        target_checks=checkpoints,
    )
    regional = aggregate_unread_gaps(proof)
    (gap,) = regional.proof_points()
    assert regional.status == "UNABLE" and aggregate_unread_gaps(regional) == regional
    assert isinstance(gap, UnreadGap) and gap.sources == (page,) and gap.scope_label == "尺寸（第2页，共20处）"
    assert regional.target_checks == checkpoints
    reviewed = review_observations(regional, [ScalarObservation(point_id=c.point_id, excerpt="4") for c in checkpoints], lambda _, locator: "4" if locator in locators else None)
    assert reviewed.status == "PASS"


def test_rectangles_preserve_holes_and_independent_obligations():
    def source(cell):
        return EvidenceSource(file_version_id=VERSION, kind="structure", locator=ExcelCell(sheet="明细", cell=cell))

    def gap(cell, cls=UnreadGap):
        return cls(point_id=cell, scope_label="尺寸", reason="公式无缓存", sources=(source(cell),))

    structural = gap("G8", IncompleteTable)
    question = gap("H9")
    independent = FactQuestion(file_version_id=VERSION, field=question.point_id, prompt="有签字吗？", answer_type="boolean", locator=source("H9").locator)
    outcome_gaps = tuple(map(gap, ("G9", "G10", "H10", "H11", "G13", "H13", "G14", "H14")))
    proof = ClauseProof(outcomes=tuple(Undetermined(gap=g) for g in (structural, *outcome_gaps, question)), fact_questions=(independent,))
    aggregated = aggregate_unread_gaps(proof)
    first, left, right, block, last = aggregated.proof_points()
    assert first == structural and last == question
    assert [point.sources[0].locator for point in (left, right, block)] == [
        ExcelRange(sheet="明细", start="G9", end="G10"),
        ExcelRange(sheet="明细", start="H10", end="H11"),
        ExcelRange(sheet="明细", start="G13", end="H14"),
    ]


@pytest.mark.parametrize("same_page", [False, True])
def test_mixed_pdf_preserves_scan_frames_native_scores_and_unlocated_pages(tmp_path, same_page):
    from types import SimpleNamespace

    import fitz
    from audit.checkers.uaes.U07.checker import compare_row_values
    from audit.clauses import inspect_original, scan_survey_scope, survey_delta, verify_plan
    from audit.engine.runtime import bind_runtime
    from audit.proofs import Violated
    from audit.tools import scan_transcription as scan
    from documents.conversion import convert_pdf_to_excel_auto

    labels = ["潜在失效模式", "潜在失效原因", "严重度", "频度", "探测度", "RPN", "建议措施", "采取的措施"]
    blank = [""] * len(labels)
    source, readable = tmp_path / "mixed.pdf", tmp_path / "readable.pdf"

    def draw(page, *rows, ruled=True):
        if ruled:
            for x in range(10, 571, 70):
                page.draw_line((x, 20), (x, 370))
            for y in range(20, 371, 70):
                page.draw_line((10, y), (570, y))
        for i, values in enumerate((labels, *rows)):
            for col, text in enumerate(values):
                if text:
                    page.insert_text((12 + 70 * col, 50 + 70 * i), text, fontname="china-s", fontsize=8)

    scan_row = ["A", "B", "11", "4", "2", "88", "", ""]
    obscured = ["E", "F", "■", "4", "2", "", "", ""]
    with fitz.open() as pdf, fitz.open() as native:
        page = pdf.new_page()
        panel = native.new_page(width=595, height=400)
        draw(panel, scan_row, obscured)
        bottom = 800 if same_page else 400
        page.insert_image((0, bottom - 400, 595, bottom), stream=panel.get_pixmap(dpi=150).tobytes("png"))
        native_row = ["C", "D", "12", "4", "2", "96", "", ""]
        if same_page:
            draw(page, native_row)
        flat = native.new_page()
        draw(flat, obscured, ruled=False)
        page = pdf.new_page()
        page.insert_image(page.rect, stream=flat.get_pixmap().tobytes("png"))
        if not same_page:
            draw(pdf.new_page(), native_row)
        pdf.save(source)

    def pair(*rows, grids=()):
        table = {"title": None, "columns": blank, "rows": [labels, *rows, *[blank] * (5 - len(rows))]}
        reading = {"title": None, "header": [], "tables": [table]}
        return scan.ScanPair(rotation=0, dpis=(150, 200), readings=(reading, reading), grids=grids)

    with fitz.open(source) as pdf:
        grids = scan._page_grids(pdf[0], 0, scan._render(pdf, 0, 150, 0))
        assert len(grids) == 1
        pages = {1: pair(scan_row, obscured, grids=grids), 2: pair(obscured)}
        manifest = scan._draw_scans(pdf, readable, pages, {}, {})

    def detail(**kw):
        title = kw["response_schema"]["schema"]["title"]
        if title == "_CellText":
            return {"text": "11"}
        if title == "GridSurvey":
            return {"cells": [{"row": 3, "column": 3, "text": "11"}]}
        if title == "GridRemainder":
            return {"cells": [{"row": 3, "column": 4, "text": "4"}]}
        return {"cells": [{"row": 4, "column": 3, "text": None}]}

    group = GroupContextInput()
    doc = Original(VERSION, source)
    plan = compare_row_values.criteria_at(group.audit_at)
    rule = preset_clause_text("UAES", "PFMEA:2")
    with bind_runtime(SimpleNamespace(readable_pdf=lambda _: (str(readable), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto, read_ocr_visual_facts=detail)):
        base = compare_row_values(doc, group).proof
        deep = inspect_original(plan, doc, group, rule, base)
    for proof in (base, deep):
        assert proof is not None
        flagged = [out.defect for out in proof.outcomes if isinstance(out, Violated)]
        assert sorted(defect.actual for defect in flagged) == ["11", "12"]
        defects = {defect.actual: defect.source.locator for defect in flagged}
        assert defects["11"].page == 1 and defects["11"].region
        assert defects["12"].page == (1 if same_page else 3)
        assert any(isinstance(out, Undetermined) and out.gap.point_id.endswith("/score-S") for out in proof.outcomes)
        assert any(isinstance(out, Undetermined) and "第2页" in out.gap.reason for out in proof.outcomes)
        assert verify_plan(plan, doc, group, rule, proof) == proof
    delta = survey_delta(base, deep)
    assert [(s.page, s.table, s.checked) for s in scan_survey_scope(base, delta)] == [(1, 1, 2), (2, None, 0)]
    assert inspect_original(plan, doc, group, rule, base, delta) == deep
