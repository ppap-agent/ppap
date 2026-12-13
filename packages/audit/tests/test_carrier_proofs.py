"""Multi-carrier workbook opening and ProofChecker verification tests."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import docx
import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.clauses import PreparedProof, clause, clause_rule_text, quote_clause, rebind_clause
from audit.contracts import AuditInput, GroupContextInput, RuleInput
from audit.kinds import PpapDocumentType
from audit.proofs import SupplyDefect, Violated
from audit.tools.audit_ir import Read, check_equals, check_in_bounds, check_in_set
from audit.tools.carrier_proofs import (
    DOCX_TABLE_FORMATS,
    EQUIPMENT_DOCX_CONTRACT,
    STANDARD_TABLE_FORMATS,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    open_related_carriers,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec
from documents.contracts import ConversionArtifact
from documents.original import Original
from openpyxl import Workbook


def test_xlsx_datetime_float_and_rightmost_blank_verify_under_proof_checker(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "sample.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "计划"
    ws["A1"], ws["B1"], ws["C1"] = "零件号", "P-100", "编制日期"
    ws["A3"], ws["B3"], ws["C3"] = "项目", "Cpk", "结论"
    ws["A4"], ws["B4"], ws["C4"] = "孔径", 1.20, "NOK"
    ws["A5"], ws["B5"], ws["C5"] = "日期项", datetime(2026, 3, 1, 0, 0), "OK"
    wb.save(xlsx_path)
    wb.close()

    doc = Original("target", xlsx_path)
    rule_text = "编制日期必填，Cpk≥1.33，结论须为OK"
    text_reader = _proof_text_reader({"target": xlsx_path})

    with open_carrier_workbook(doc) as carrier:
        sheets, sheet_scope = carrier.select_sheets(include=("计划",))
        assert len(sheets) == 1
        fields, field_scope = carrier.bind_fields(
            sheets[0],
            {
                "零件号": FieldBindSpec(("零件号",)),
                "编制日期": FieldBindSpec(("编制日期",)),
            },
            max_rows=2,
        )
        rows, _headers, row_scope = carrier.scan_detail_rows(
            sheets[0],
            columns={
                "项目": ColumnBindSpec(("项目",)),
                "Cpk": ColumnBindSpec(("Cpk",)),
                "结论": ColumnBindSpec(("结论",)),
            },
            required_columns=("项目", "Cpk", "结论"),
        )
        assert len(rows) == 2
        seen: set[str] = set()
        date_fact = fields["编制日期"]
        assert isinstance(date_fact, Read)
        cpk_fact = rows[0].fields["Cpk"]
        verdict_fact = rows[0].fields["结论"]
        assert isinstance(cpk_fact, Read) and isinstance(verdict_fact, Read)

        outcomes = [
            violated_non_empty(
                carrier,
                point_id=unique_point_id(seen, "date"),
                field="编制日期",
                source=date_fact.source,
                rule_text=rule_text,
                preferred_quotes=("编制日期必填",),
                scope=field_scope,
            ),
            check_in_bounds(carrier.translate_fact(cpk_fact), point_id=unique_point_id(seen, "cpk"), field="Cpk", rule_quote="Cpk≥1.33", unit="无量纲", lower=Decimal("1.33")).outcomes[0],
            check_in_set(verdict_fact, point_id=unique_point_id(seen, "verdict"), field="结论", allowed=("OK",), rule_quote="结论须为OK").outcomes[0],
        ]
        result = finish_carrier(carrier, outcomes, scope=row_scope)
        proof = result.proof if isinstance(result, PreparedProof) else result

    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version="target",
        allowed_versions={"target"},
        rule_text=rule_text,
        text_reader=text_reader,
    )
    assert checked.ok, checked.errors
    assert [p.kind for p in proof.proof_points()] == ["target_defect", "target_defect", "target_defect"]


def test_pdf_blank_and_filled_cells_verify_under_proof_checker_and_cleanup_temps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native_table_pdf) -> None:
    pdf_path = tmp_path / "suppliers.pdf"
    regions = native_table_pdf(pdf_path, [("零件号", "单件重量", "备注"), ("PART-001", "3.189", None)])

    converted_path = tmp_path / "converted.xlsx"
    wb = Workbook()
    wb.active.title = "材料产品及分供方清单"
    wb.active.append(["零件号", "单件重量", "备注"])
    wb.active.append(["PART-001", "3.189", None])
    wb.save(converted_path)
    wb.close()
    aux_path = tmp_path / "converted.html"
    aux_path.write_text("diag", encoding="utf-8")

    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(
            success=True,
            xlsx_path=str(converted_path),
            strategy_used="mock_pdf",
            cell_regions={0: regions},
            temp_files=[str(converted_path), str(aux_path)],
        ),
    )

    doc = Original("pdf-target", pdf_path)
    rule_text = "单件重量必须是四位小数，备注必填"
    text_reader = _proof_text_reader({"pdf-target": pdf_path})

    with open_carrier_workbook(doc) as carrier:
        assert not converted_path.exists() and not aux_path.exists()
        assert carrier.workbook is not None
        rows, _headers, scope = carrier.scan_detail_rows(
            carrier.workbook.active,
            columns={
                "单件重量": ColumnBindSpec(("单件重量",)),
                "备注": ColumnBindSpec(("备注",)),
            },
            required_columns=("单件重量", "备注"),
        )
        weight_fact = rows[0].fields["单件重量"]
        remark_fact = rows[0].fields["备注"]
        assert isinstance(weight_fact, Read) and isinstance(remark_fact, Read)
        assert weight_fact.source.locator.kind == "pdf_cell"

        outcomes = [
            violated_scope(
                carrier,
                point_id="weight",
                requirement="单件重量为四位小数",
                observation="单件重量为 3.189，仅三位小数",
                rule_text=rule_text,
                preferred_quotes=("单件重量必须是四位小数",),
                sources=(weight_fact.source,),
                scope=scope,
            ),
            violated_non_empty(
                carrier,
                point_id="remark",
                field="备注",
                source=remark_fact.source,
                rule_text=rule_text,
                preferred_quotes=("备注必填",),
                scope=scope,
            ),
        ]
        finished = finish_carrier(carrier, outcomes, scope=scope)
        assert isinstance(finished, PreparedProof)
        assert finished.evidence is not None and finished.evidence.conversion_strategies == ("mock_pdf",)

    checked = ProofChecker.verify_clause_proof(
        finished.proof,
        target_version="pdf-target",
        allowed_versions={"pdf-target"},
        rule_text=rule_text,
        text_reader=text_reader,
    )
    assert checked.ok, checked.errors


def test_docx_primary_table_maps_word_cells_and_verifies_under_proof_checker(tmp_path: Path) -> None:
    docx_path = tmp_path / "equipment.docx"
    document = docx.Document()
    document.add_paragraph("设备清单")
    table = document.add_table(rows=2, cols=4)
    for col_idx, title in enumerate(("产线/工序", "设备开发", "设备验收", "验收结果")):
        table.cell(0, col_idx).text = title
    for col_idx, val in enumerate(("OP10", "供应商A", "已验收", "OK")):
        table.cell(1, col_idx).text = val
    document.save(docx_path)

    doc = Original("docx-target", docx_path)
    text_reader = _proof_text_reader({"docx-target": docx_path})

    with open_carrier_workbook(doc, docx_contract=EQUIPMENT_DOCX_CONTRACT) as carrier:
        assert carrier.issue is None and carrier.workbook is not None
        sheets, _ = carrier.select_sheets(include=("设备验收清单",))
        rows, _headers, scope = carrier.scan_detail_rows(
            sheets[0],
            columns={"验收结果": ColumnBindSpec(("验收结果",))},
            required_columns=("验收结果",),
        )
        res_fact = rows[0].fields["验收结果"]
        assert isinstance(res_fact, Read)
        assert res_fact.source.locator.kind == "docx_cell"
        finished = finish_carrier(carrier, (met_outcome(carrier, res_fact.source),), scope=scope)
        proof = finished.proof if isinstance(finished, PreparedProof) else finished

    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version="docx-target",
        allowed_versions={"docx-target"},
        rule_text="验收结果必须填写",
        text_reader=text_reader,
    )
    assert checked.ok, checked.errors
    assert proof.status == "PASS"


def test_rebind_clause_resolves_custom_rule_text_and_unsupported_format_carries_proof(tmp_path: Path) -> None:
    @clause("N05:6", formats=STANDARD_TABLE_FORMATS)
    def check_n05_6(doc: Original, batch: GroupContextInput):
        text = clause_rule_text(doc, batch, default="默认条文")
        with open_carrier_workbook(doc) as carrier:
            if carrier.issue is not None:
                return issue_proof(carrier, rule_text=text, requirement="表格读取")
            src = carrier.file_scope()
            return finish_carrier(
                carrier,
                (
                    violated_scope(
                        carrier,
                        point_id="p1",
                        requirement="入料工序",
                        observation="未找到入料工序",
                        rule_text=text,
                        preferred_quotes=("不存在的候选短语",),
                        sources=(src,),
                    ),
                ),
            )

    txt_path = tmp_path / "note.txt"
    txt_path.write_text("plain text", encoding="utf-8")
    unsupported = check_n05_6(Original("txt-v", txt_path))
    assert unsupported.status == "UNABLE" and unsupported.proof is not None

    xlsx_path = tmp_path / "flow.xlsx"
    wb = Workbook()
    wb.active.title = "流程图"
    wb.active["A1"] = "工序名称"
    wb.save(xlsx_path)
    wb.close()

    custom_rule = "客户自定义条文：必须包含进料检验"
    aliased = rebind_clause(check_n05_6, "custom-start")
    batch = GroupContextInput(
        rules_by_id={
            "flow-v": RuleInput(
                rule_id="r1",
                type="过程流程图",
                rules=[{"id": "custom-start", "rule_to_check": custom_rule}],
            )
        }
    )
    item = aliased(Original("flow-v", xlsx_path), batch)
    assert item.clause_id == "custom-start" and item.status == "NG" and item.proof is not None
    checked = ProofChecker.verify_clause_proof(
        item.proof,
        target_version="flow-v",
        allowed_versions={"flow-v"},
        rule_text=custom_rule,
        text_reader=_proof_text_reader({"flow-v": xlsx_path}),
    )
    assert checked.ok, checked.errors
    batch.rules_by_id["flow-v"].rules = [{"id": "N05:6", "rule_to_check": "其它检查点的条文"}]
    missing = aliased(Original("flow-v", xlsx_path), batch)
    assert missing.status == "ERR" and missing.proof is None
    assert "custom-start" in missing.suggestions
    batch.rules_by_id = {"other-file": RuleInput(rule_id="r2", rules=[{"id": "custom-start", "rule_to_check": custom_rule}])}
    wrong_file = aliased(Original("flow-v", xlsx_path), batch)
    assert wrong_file.status == "ERR" and wrong_file.proof is None
    assert quote_clause(custom_rule, "不存在") == custom_rule
    assert DOCX_TABLE_FORMATS > STANDARD_TABLE_FORMATS


def test_related_carriers_supply_defect_and_equality_verify(tmp_path: Path) -> None:
    target_path = tmp_path / "cp.xlsx"
    ref_path = tmp_path / "pfd.xlsx"
    for path, part in ((target_path, "P-CP"), (ref_path, "P-PFD")):
        wb = Workbook()
        wb.active.title = "主表"
        wb.active["A1"], wb.active["B1"] = "零件号", part
        wb.save(path)
        wb.close()

    doc = Original("cp", target_path)
    empty_batch = GroupContextInput(by_audit_id={"cp": AuditInput(audit_id="cp", file_url=str(target_path))})
    with open_carrier_workbook(doc) as carrier:
        with open_related_carriers(empty_batch, carrier, PpapDocumentType.PROCESS_FLOW_CHART) as (related, missing):
            assert related == () and isinstance(missing, Violated) and isinstance(missing.defect, SupplyDefect) and missing.defect.mode == "missing"

        ref_input = AuditInput(audit_id="pfd", file_url=str(ref_path))
        full_batch = GroupContextInput(
            by_audit_id={"cp": AuditInput(audit_id="cp", file_url=str(target_path)), "pfd": ref_input},
            by_doc_type={"过程流程图": [ref_input]},
        )
        with open_related_carriers(full_batch, carrier, PpapDocumentType.PROCESS_FLOW_CHART) as (related, missing):
            assert missing is None and len(related) == 1
            cp_fields, _ = carrier.bind_fields(carrier.workbook.active, {"零件号": FieldBindSpec(("零件号",))})
            pfd_fields, _ = related[0].bind_fields(related[0].workbook.active, {"零件号": FieldBindSpec(("零件号",))})
            cp_part, pfd_part = cp_fields["零件号"], pfd_fields["零件号"]
            assert isinstance(cp_part, Read) and isinstance(pfd_part, Read)
            eq = check_equals(
                cp_part, point_id="eq", field="零件号", authority_value=str(pfd_part.raw), authority_source=pfd_part.source, authority_role="过程流程图", rule_quote="零件号须与过程流程图一致"
            )
            finished = finish_carrier(carrier, eq.outcomes, target_checks=eq.target_checks)
            proof = finished.proof if isinstance(finished, PreparedProof) else finished

    checked = ProofChecker.verify_clause_proof(
        proof,
        target_version="cp",
        allowed_versions={"cp", "pfd"},
        rule_text="零件号须与过程流程图一致",
        text_reader=_proof_text_reader({"cp": target_path, "pfd": ref_path}),
    )
    assert checked.ok, checked.errors
    assert [p.kind for p in proof.proof_points()] == ["target_defect"]


def test_unmapped_converted_pdf_cell_degrades_to_unread_without_filespan_excerpt(tmp_path, monkeypatch, native_table_pdf):
    from audit.tools.audit_ir import Unread

    pdf_path = tmp_path / "partial.pdf"
    regions = native_table_pdf(pdf_path, [("零件号", "单件重量"), ("PART-001", None), ("PART-002", "HALLUCINATED-9.99")])

    converted_path = tmp_path / "converted.xlsx"
    wb = Workbook()
    wb.active.title = "材料产品及分供方清单"
    wb.active.append(["零件号", "单件重量"])
    wb.active.append(["PART-001", "HALLUCINATED-9.99"])
    wb.save(converted_path)
    wb.close()

    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=True, xlsx_path=str(converted_path), strategy_used="mock_pdf", cell_regions={0: regions}),
    )

    with open_carrier_workbook(Original("pdf-target", pdf_path)) as carrier:
        assert carrier.workbook is not None
        rows, _, scope = carrier.scan_detail_rows(
            carrier.workbook.active,
            columns={"零件号": ColumnBindSpec(("零件号",)), "单件重量": ColumnBindSpec(("单件重量",))},
            required_columns=("零件号", "单件重量"),
        )
        assert isinstance(rows[0].fields["零件号"], Read)
        assert isinstance(rows[0].fields["单件重量"], Unread)
        assert not scope.is_complete
        assert all(not (s.locator.kind == "file_version" and s.excerpt) for gap in scope.unread for s in gap.sources)


def test_a_converted_pdf_cell_cannot_borrow_words_from_another_record(tmp_path, monkeypatch):
    from audit.tools.audit_ir import Unread

    pdf_path = tmp_path / "prose.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_htmlbox(
            fitz.Rect(36, 36, 560, 400),
            "<p>试验项目 试验要求 备注</p><p>与座椅靠背的间隙不应大于</p><p>头枕测试方案参考GB15083规定，要求头型的最大允许后移量X应\n小于82mm。</p>",
        )
        doc.save(pdf_path)

    converted_path = tmp_path / "converted_prose.xlsx"
    wb = Workbook()
    wb.active.title = "试验要求栏"
    wb.active.append(["试验要求", "备注"])
    wb.active.append(
        [
            "头枕测试方案参考GB15083规定，要求头型的最大允许后移量X应 与座椅靠背的间隙不应大于\n小于82mm。",
            "头枕测试方案参考GB15083规定\n完全不存在的捏造段落内容一二三四五六七八九十",
        ]
    )
    wb.save(converted_path)
    wb.close()

    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda file_ref, *, enable_cache=True, doc_type=None: ConversionArtifact(success=True, xlsx_path=str(converted_path), strategy_used="mock_pdf", temp_files=[]),
    )

    with open_carrier_workbook(Original("pdf-prose", pdf_path)) as carrier:
        assert carrier.workbook is not None
        rows, _, _ = carrier.scan_detail_rows(
            carrier.workbook.active,
            columns={"试验要求": ColumnBindSpec(("试验要求",)), "备注": ColumnBindSpec(("备注",))},
            required_columns=("试验要求", "备注"),
        )
        req_fact = rows[0].fields["试验要求"]
        note_fact = rows[0].fields["备注"]
        assert isinstance(req_fact, Unread)
        assert isinstance(note_fact, Unread)


@pytest.mark.parametrize("customer", ["li", "nio"])
@pytest.mark.parametrize("fault", [None, "drop_outcomes", "repeat_cell", "repeat_instead_of_last"])
def test_physical_process_rows_determine_the_stage_check(tmp_path, monkeypatch, customer, fault):
    from dataclasses import replace

    from audit.checkers.li.L06.checker import clause_1 as li_stage
    from audit.checkers.nio.N10.checker import clause_1 as nio_stage
    from audit.proofs import Met
    from audit.tools.layout_extractors import WorksheetFacts

    path = tmp_path / "ccsc.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "产品过程CCSC特性管理清单"
    sheet.append(["工序/流程编号", "P阶段Cpk结果"])
    for pair in (("OP10", 1.5), ("OP10", 1.45), ("OP20", 1.33), (None, None), ("OP30", 1.25)):
        sheet.append(pair)
    book.save(path)
    book.close()

    entry = li_stage if customer == "li" else nio_stage
    if fault in {"drop_outcomes", "repeat_instead_of_last"}:
        check = entry.check

        def only_first_passing(doc, batch):
            result = check(doc, batch)
            proof = result.proof if isinstance(result, PreparedProof) else result
            passing = next(outcome for outcome in proof.outcomes if isinstance(outcome, Met))
            if fault == "repeat_instead_of_last":
                checks = (*proof.target_checks[:-1], proof.target_checks[0].model_copy(update={"point_id": proof.target_checks[-1].point_id}))
                return proof.model_copy(update={"outcomes": (*proof.outcomes[:-1], passing), "target_checks": checks})
            return proof.model_copy(update={"outcomes": (passing,), "target_checks": proof.target_checks[:1]})

        entry = replace(entry, check=only_first_passing)
    elif fault == "repeat_cell":
        read = WorksheetFacts.read

        def read_previous(self, row, col, **kwargs):
            return read(self, 2 if (row, col) == (4, 2) else row, col, **kwargs)

        monkeypatch.setattr(WorksheetFacts, "read", read_previous)
    result = entry(path)
    if fault:
        assert result.status == "ERR"
        return
    assert result.status == "NG"
    expected = ["B2", "B3", "B4"] + (["B6"] if customer == "li" else [])
    assert [check.locator.cell for check in result.proof.target_checks] == expected
    assert [point.source.locator.cell for point in result.proof.proof_points()] == expected[2:]


@pytest.mark.parametrize("customer", ["li", "nio"])
def test_fixing_a_requirement_preserves_the_other_row(tmp_path, customer):
    from audit.checkers.li.L06.checker import clause_1 as li_stage
    from audit.checkers.nio.N10.checker import clause_1 as nio_stage

    entry = li_stage if customer == "li" else nio_stage
    for a, b, expected in ((1.33, 1.2, ["B2", "B3"]), (1.5, 1.2, ["B3"]), (1.5, 1.6, [])):
        book = Workbook()
        sheet = book.active
        sheet.title = "产品过程CCSC特性管理清单"
        sheet.append(["工序/流程编号", "P阶段Cpk结果"])
        sheet.append(["OP10", a])
        sheet.append(["OP20", b])
        path = tmp_path / "ccsc.xlsx"
        book.save(path)
        book.close()
        item = entry(path)
        assert item.status == ("NG" if expected else "PASS")
        assert [point.source.locator.cell for point in item.proof.proof_points()] == expected
        assert [c.locator.cell for c in item.proof.target_checks] == ["B2", "B3"]


def test_an_unread_search_range_cannot_be_replaced_by_its_first_cell(tmp_path):
    from audit.models import EvidenceSource, ExcelRange
    from audit.proofs import Undetermined
    from audit.tools.carrier_proofs import violated_scope

    book = Workbook()
    sheet = book.active
    sheet.append(["说明", "=1/0"])
    path = tmp_path / "header.xlsx"
    book.save(path)
    book.close()
    area = EvidenceSource(file_version_id="target", kind="structure", locator=ExcelRange(sheet=sheet.title, start="A1", end="B1"))
    with open_carrier_workbook(Original("target", path)) as carrier:
        assert carrier.translate_source(area) == area
        outcome = violated_scope(carrier, point_id="header", requirement="有版本列", observation="未找到", rule_text="有版本列", sources=[area])
        assert isinstance(outcome, Undetermined)
        assert outcome.gap.sources == (area,)


def test_a_caption_search_does_not_read_text_from_a_floating_picture(tmp_path):
    from io import BytesIO

    from audit.models import ExcelCell, ExcelRange
    from openpyxl.drawing.image import Image as WorkbookImage
    from PIL import Image

    picture = BytesIO()
    Image.new("RGB", (16, 16), "gray").save(picture, format="PNG")
    book = Workbook()
    sheet = book.active
    sheet.append(["说明", None, "表头", "=1/0"])
    sheet.add_image(WorkbookImage(picture), "B1")
    path = tmp_path / "drawing.xlsx"
    book.save(path)
    book.close()

    reader = _proof_text_reader({"target": path})
    assert reader.text_window("target", ExcelRange(sheet=sheet.title, start="A1", end="C1"))
    assert not reader.text_window("target", ExcelRange(sheet=sheet.title, start="B1", end="B1"))
    assert not reader.text_window("target", ExcelRange(sheet=sheet.title, start="A1", end="D1"))
    assert reader("target", ExcelCell(sheet=sheet.title, cell="B1")) is None


def test_unmapped_operands_cannot_borrow_the_first_cell(tmp_path):
    from audit.models import EvidenceSource, ExcelCell, ExcelRange
    from audit.proofs import Undetermined
    from audit.tools.audit_ir import Unread

    path = tmp_path / "source.xlsx"
    book = Workbook()
    book.active["A1"] = "零件号"
    book.save(path)
    book.close()
    with open_carrier_workbook(Original("source", path)) as carrier:

        def located(locator):
            return EvidenceSource(file_version_id="source", kind="structure", locator=locator)

        actual = located(ExcelCell(sheet="Sheet", cell="A1"))
        absent = located(ExcelCell(sheet="other", cell="B9"))
        beyond = located(ExcelRange(sheet="Sheet", start="F5", end="H7"))
        assert carrier.try_translate_source(beyond) is None
        assert isinstance(carrier.translate_fact(Read("零件号", actual, absent)), Unread)
        for sources in [(), (absent,), (actual, absent), (beyond,)]:
            assert isinstance(met_outcome(carrier, *sources, summary="有签字"), Undetermined)
            assert isinstance(violated_scope(carrier, point_id="signature", requirement="有签字", observation="无签字", rule_text="有签字", sources=sources), Undetermined)
        assert isinstance(violated_non_empty(carrier, point_id="signature", field="签字", source=absent, rule_text="有签字"), Undetermined)


def test_pdf_range_addresses_every_mapped_page_and_never_a_neighboring_cell(tmp_path, monkeypatch):
    from audit.models import EvidenceSource, ExcelRange, PdfPage

    pdf = tmp_path / "report.pdf"
    with fitz.open() as doc:
        for i in range(3):
            doc.new_page().insert_text((50, 50), str(i + 1))
        doc.save(pdf)
    converted = tmp_path / "converted.xlsx"
    book = Workbook()
    for i in range(3):
        book.active.append([str(i + 1)])
    book.save(converted)
    book.close()
    bounds = {f"A{i}": (i, (40, 30, 80, 60)) for i in range(1, 4)}
    monkeypatch.setattr(
        "documents.conversion.pipeline.convert_pdf_to_excel_auto",
        lambda *args, **kwargs: ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: bounds}),
    )
    with open_carrier_workbook(Original("target", pdf)) as carrier:

        def area(start, end):
            return EvidenceSource(file_version_id="target", kind="structure", locator=ExcelRange(sheet="Sheet", start=start, end=end))

        block = area("A2", "A3")
        assert carrier.try_translate_source(block) is None
        assert [s.locator for s in carrier.located_sources((block,))] == [PdfPage(page=2), PdfPage(page=3)]
        assert carrier.located_sources((block, area("B1", "B3"))) == ()


def test_printed_pdf_value_wins_over_an_empty_grid_cell(tmp_path, monkeypatch):
    from audit.models import EvidenceSource, ExcelCell, PdfCell, PdfPage

    path = tmp_path / "proof.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 50), "ACTUAL")
        pdf.save(path)
    converted = tmp_path / "grid.xlsx"
    book = Workbook()
    book.active["A1"] = "ACTUAL"
    book.save(converted)
    book.close()
    where = (1, (30, 30, 100, 70))
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *a, **kw: ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: {"A1": where}}))
    with open_carrier_workbook(Original("target", path)) as carrier:
        carrier._native_pdf_cells[where] = (PdfCell(page=1, row=1, column=1), "")
        cell = ExcelCell(sheet="Sheet", cell="A1")
        empty = EvidenceSource(file_version_id="target", kind="structure", locator=cell)
        assert carrier.try_translate_source(empty) is None
        assert carrier.try_translate_source(empty.model_copy(update={"excerpt": "ACT"})) is None
        actual = carrier.try_translate_source(empty.model_copy(update={"excerpt": "ACTUAL"}))
        assert actual is not None and actual.locator == PdfPage(page=1, region=where[1])


@pytest.mark.parametrize(("other", "inside", "blank"), [("ASSEMBLY", "", True), ("ASSEMBLY", "OK", False), ("UNKNOWN", "", False)])
def test_pdf_word_overflow_requires_a_complete_neighbor_witness(tmp_path, monkeypatch, other, inside, blank):
    from audit.models import EvidenceSource, ExcelCell, PdfCell

    path = tmp_path / "overflow.pdf"
    where = (1, (78, 30, 150, 85))
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 50), "ASSEMBLY")
        if inside:
            page.insert_text((98, 75), inside)
        assert page.get_text(clip=fitz.Rect(where[1])).strip()
        pdf.save(path)
    converted = tmp_path / "grid.xlsx"
    book = Workbook()
    book.active["A1"] = other
    book.save(converted)
    book.close()
    monkeypatch.setattr("documents.conversion.pipeline.convert_pdf_to_excel_auto", lambda *a, **kw: ConversionArtifact(success=True, xlsx_path=str(converted), cell_regions={0: {"B1": where}}))
    with open_carrier_workbook(Original("target", path)) as carrier:
        carrier._native_pdf_cells[where] = (PdfCell(page=1, row=1, column=2), "")
        carrier._native_pdf_cells[1, (30, 30, 78, 85)] = (PdfCell(page=1, row=1, column=1), other)
        empty = EvidenceSource(file_version_id="target", kind="structure", locator=ExcelCell(sheet="Sheet", cell="B1"))
        assert (carrier.try_translate_source(empty) is not None) is blank


@pytest.mark.parametrize("returned", [("零件号",), ("零件号", "名称", "备注")])
def test_selector_must_account_for_exactly_the_declared_roles(tmp_path, returned):
    from audit.checker_lib.report_headers import absent_header, required
    from audit.clauses import ClauseReadError
    from audit.tools.carrier_proofs import prove_form

    path = tmp_path / "header.xlsx"
    Workbook().save(path)
    form = required("理想", ("零件号", "名称"))
    with open_carrier_workbook(Original("target", path)) as carrier:
        with pytest.raises(ClauseReadError, match="字段与条款声明不一致"):
            prove_form(carrier, "零件号及名称必填", form, lambda book, _: absent_header(book, returned))
        assert prove_form(carrier, "零件号及名称必填", form, absent_header).status == "NG"


@pytest.mark.parametrize("leaf", ["L02", "L07", "L10", "L11", "L12", "L14", "L15", "N02", "N05", "N14", "N15"])
def test_one_actual_value_cannot_prove_the_whole_header(tmp_path, leaf):
    from importlib import import_module

    from audit.presets import preset_clause_text
    from audit.proofs import ClauseProof, Met

    family, customer = ("li", "理想") if leaf.startswith("L") else ("nio", "蔚来")
    entry = "header_fields_filled" if leaf in ("N14", "N15") else "clause_1"
    check = getattr(import_module(f"audit.checkers.{family}.{leaf}.checker"), entry)
    book = Workbook()
    sheet = book.active
    if leaf == "L02":
        sheet.title = "子计划 - 试验项目"
        sheet.append(["版本号", "修订日期", "修订部门/姓名"])
        sheet.append(["A", "2026-01-01", "工程部"])
        sheet.append(["零件/总成名称", "支架", "适用车型", "M", "零件/总成编号", "X1", "供应商名称", "示例"])
    elif leaf == "L10":
        sheet.title = "模具验收报告"
        sheet.append(["零件供应商名称：支架", "提交日期", "2026-01-01"])
    elif leaf in ("L07", "N02"):
        sheet.title = "PFMEA"
        for label in ("公司名称", "车型项目", "零件名称", "零件号", "制造地址", "PFMEA开始日期", "PFMEA修订日期", "跨职能团队"):
            sheet.append([label, "支架" if label == "零件名称" else "示例"])
    elif leaf in ("L11", "N05"):
        sheet.title = "过程流程图"
        for label in ("零件号", "零件名称", "项目车型", "供应商名称", "代码", "编制日期", "修订日期", "版本", "团队"):
            sheet.append([label, "支架" if label == "零件名称" else "示例"])
    else:
        sheet.title = {"12": "特性清单", "14": "产能测试及评估", "15": "项目问题清单汇总"}[leaf[1:]]
        sheet.append(["供应商名称", "示例"])
        sheet.append(["零件名称", "支架"])
        sheet.append(["零件号", "X1"])
        if leaf.endswith("15"):
            sheet.append(["车型", "M"])
        else:
            sheet.append(["供应商编码", "T1"])
            if leaf.endswith("14"):
                sheet.append(["产能评估总体结论", "通过"])
    path = tmp_path / "header.xlsx"
    if leaf == "L12":
        sheet.title = "特性管理清单"
        book.save(path)
        # Without a matching sheet name, this fallback also needs the detail column headings.
        assert check(Original("no-table", path)).status == "NG"
        sheet.title = "特性清单"
    book.save(path)
    book.close()
    result = check(Original("target", path))
    assert result.status == "PASS", result.suggestions

    def verify(proof):
        return ProofChecker.verify_clause_proof(
            proof,
            target_version="target",
            allowed_versions={"target"},
            rule_text=preset_clause_text(customer, check.identifier),
            text_reader=_proof_text_reader({"target": path}),
            field_criteria=check.criteria_at(None),
        )

    assert verify(result.proof).ok

    actual = next(s for s in result.proof.cited_sources() if "支架" in s.excerpt)
    incomplete = ClauseProof(outcomes=(Met(witnesses=(actual,)),))
    assert "selected_field_mismatch" in verify(incomplete).errors


@pytest.mark.parametrize("customer", ["理想", "蔚来"])
@pytest.mark.parametrize("number", [3, 4])
def test_issue_proof_must_cover_later_described_rows(tmp_path, customer, number):
    from importlib import import_module

    from audit.presets import preset_clause_text

    module = import_module("audit.checkers.li.L15.checker" if customer == "理想" else "audit.checkers.nio.N15.checker")
    entry = f"clause_{number}" if customer == "理想" else {3: "corrective_actions_complete_and_current", 4: "risk_classification_is_yes_or_no"}[number]
    check = getattr(module, entry)
    book = Workbook()
    sheet = book.active
    sheet.title = "项目问题清单汇总"
    sheet.append(["问题描述", "对应措施", "时间节点", "负责人", "SOP+3产能风险"])
    sheet.append(["异响", "更换", "2031/06/16", "甲", "Yes"])
    sheet.append(["NA", None, None, None, None])
    path = tmp_path / "issues.xlsx"
    batch = GroupContextInput(audit_at=datetime(2031, 6, 15, 14, 30))
    book.save(path)
    initial = check(Original("target", path), batch)
    assert initial.status == "PASS", initial.suggestions
    sheet.append(["毛刺", None, None, None, "未评估"])
    book.save(path)
    book.close()
    assert check(Original("target", path), batch).status == "NG"
    checked = ProofChecker.verify_clause_proof(
        initial.proof,
        target_version="target",
        allowed_versions={"target"},
        rule_text=preset_clause_text(customer, check.identifier),
        text_reader=_proof_text_reader({"target": path}),
        field_criteria=check.criteria_at(batch.audit_at),
    )
    assert not checked.ok


@pytest.mark.parametrize("customer", ["理想", "蔚来"])
def test_issue_closure_requires_the_trigger_and_the_description_from_the_same_sheet(tmp_path, customer):
    from audit.checkers.li.L15.checker import clause_2
    from audit.checkers.nio.N15.checker import open_status_has_issue_description
    from audit.presets import preset_clause_text
    from audit.proofs import ClauseProof, Met

    check = clause_2 if customer == "理想" else open_status_has_issue_description
    book = Workbook()
    sheet = book.active
    sheet.title = "项目问题清单汇总"
    sheet.append(["过程审核问题是否完全关闭？", "检验体系审核问题是否完全关闭？", "供应商追溯体系评审问题是否完全关闭？", "其他专项问题"])
    sheet.append(["Yes", "Yes", "Yes", "No"])
    sheet.append(["问题描述"])
    sheet.append(["划痕"])
    path = tmp_path / "issues.xlsx"
    batch = GroupContextInput(audit_at=datetime(2031, 6, 15))
    book.save(path)
    result = check(Original("target", path), batch)
    assert result.status == "PASS"

    def verify(proof):
        return ProofChecker.verify_clause_proof(
            proof,
            target_version="target",
            allowed_versions={"target"},
            rule_text=preset_clause_text(customer, check.identifier),
            text_reader=_proof_text_reader({"target": path}),
            field_criteria=check.criteria_at(batch.audit_at),
        )

    assert verify(result.proof).ok
    description = next(s for s in result.proof.cited_sources() if s.excerpt == "划痕")
    assert not verify(ClauseProof(outcomes=(Met(witnesses=(description,)),))).ok
    sheet["A4"] = "#DIV/0!"
    book.save(path)
    assert check(Original("target", path), batch).status == "UNABLE"
    sheet["A4"] = "NA"
    book.save(path)
    assert check(Original("target", path), batch).status == "NG"
    sheet["D2"] = "No:"
    book.save(path)
    book.close()
    assert check(Original("target", path), batch).status == "PASS"


@pytest.mark.parametrize("customer", ["理想", "蔚来"])
@pytest.mark.parametrize("number", [1, 3, 6])
def test_annual_fields_apply_to_each_selected_sheet(tmp_path, customer, number):
    from audit.checkers.li.L16 import checker as li
    from audit.checkers.nio.N16 import checker as nio
    from audit.presets import preset_clause_text

    check = (
        {1: li.clause_1, 3: li.clause_3, 6: li.clause_6}[number]
        if customer == "理想"
        else {
            1: nio.quality_level_is_a_listed_level,
            3: nio.supplier_name_is_code_dash_full_name,
            6: nio.vehicle_model_is_filled,
        }[number]
    )
    book = Workbook()
    first = book.active
    first.title = "年度试验甲"
    first.append(["质量等级", "供应商名称", "车型"])
    first.append(["一般件", "A9-测试-工厂", "A1"])
    path = tmp_path / "annual.xlsx"
    batch = GroupContextInput(audit_at=datetime(2031, 6, 15))
    book.save(path)
    original = check(Original("target", path), batch)
    assert original.status == "PASS"
    second = book.copy_worksheet(first)
    second.title = "年度试验乙"
    second["A2"], second["B2"], second["C2"] = "其他", "无代码", "NA"
    book.save(path)
    assert check(Original("target", path), batch).status == "NG"
    verified = ProofChecker.verify_clause_proof(
        original.proof,
        target_version="target",
        allowed_versions={"target"},
        rule_text=preset_clause_text(customer, check.identifier),
        text_reader=_proof_text_reader({"target": path}),
        field_criteria=check.criteria_at(batch.audit_at),
    )
    assert not verified.ok
    second["A2"], second["B2"] = None, None
    second["A16"], second["B16"], second["C16"] = "重要件", "A8-测试", "A2"
    book.save(path)
    book.close()
    assert check(Original("target", path), batch).status == "PASS"


@pytest.mark.parametrize("customer", ["理想", "蔚来"])
@pytest.mark.parametrize("number", [2, 4, 5])
def test_annual_rows_require_the_actual_item_and_all_populated_rows(tmp_path, customer, number):
    from audit.checkers.li.L16 import checker as li
    from audit.checkers.nio.N16 import checker as nio
    from audit.presets import preset_clause_text

    check = (
        {2: li.clause_2, 4: li.clause_4, 5: li.clause_5}[number]
        if customer == "理想"
        else {
            2: nio.test_frequency_matches_item,
            4: nio.sample_quantity_has_a_digit,
            5: nio.test_requirement_columns_filled,
        }[number]
    )
    book = Workbook()
    sheet = book.active
    sheet.title = "表格"
    sheet.append(["试验项目", "测试频率", "样本数量", "试验要求", "试验标准/方法"])
    sheet.append(["盐雾", "每年", "3件", "24h", "标准"])
    path = tmp_path / "annual.xlsx"
    batch = GroupContextInput(audit_at=datetime(2031, 6, 15))
    book.save(path)
    original = check(Original("target", path), batch)
    assert original.status == "PASS"
    sheet.append(["EMC试验", "每年", "若干", None, "标准"])
    book.save(path)
    book.close()
    assert check(Original("target", path), batch).status == "NG"
    verified = ProofChecker.verify_clause_proof(
        original.proof,
        target_version="target",
        allowed_versions={"target"},
        rule_text=preset_clause_text(customer, check.identifier),
        text_reader=_proof_text_reader({"target": path}),
        field_criteria=check.criteria_at(batch.audit_at),
    )
    assert not verified.ok


@pytest.mark.parametrize("customer", ["理想", "蔚来"])
def test_annual_frequency_checks_every_row_of_a_merged_item(tmp_path, customer):
    from audit.checkers.li.L16.checker import clause_2
    from audit.checkers.nio.N16.checker import test_frequency_matches_item
    from audit.presets import preset_clause_text

    check = clause_2 if customer == "理想" else test_frequency_matches_item
    batch = GroupContextInput(audit_at=datetime(2031, 6, 15))
    book = Workbook()
    sheet = book.active
    sheet.title = "表格"
    sheet.append(["试验项目", "测试频率"])
    sheet.append(["EMC试验", "每两年"])
    sheet.append([None, "每两年"])
    sheet.merge_cells("A2:A3")
    path = tmp_path / "annual.xlsx"
    book.save(path)
    assert check(Original("target", path), batch).status == "PASS"

    sheet["B3"] = "每年"
    book.save(path)
    book.close()
    result = check(Original("target", path), batch)
    assert result.status == "NG"
    assert [point.locator.cell for point in result.proof.target_checks] == ["B2", "B3"]
    assert ProofChecker.verify_clause_proof(
        result.proof,
        target_version="target",
        allowed_versions={"target"},
        rule_text=preset_clause_text(customer, check.identifier),
        text_reader=_proof_text_reader({"target": path}),
        field_criteria=check.criteria_at(batch.audit_at),
    ).ok
