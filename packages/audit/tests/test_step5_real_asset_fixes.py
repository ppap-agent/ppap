"""Regression and contract tests for real-asset findings in PFMEA, MSA, PSW, and Excel region rendering."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import fitz
import openpyxl
from audit.checker_lib.uaes.resources.warrant import SignatureCrop, StampCrop, StampSearch
from audit.checker_lib.uaes.score_descriptions import PREVENT, _literal_description
from audit.checkers.uaes.U05.checker import clause_6
from audit.checkers.uaes.U07.checker import compare_row_values, cover_by_number_and_name
from audit.checkers.uaes.U17 import checker as warrant
from audit.contracts import AuditInput, GroupContextInput
from audit.proofs import ScopeDefect, Violated
from documents.excel.visual import _MAIN, _region_print_copy
from documents.original import Original


def _original(path: Path, version: str = "target") -> Original:
    return Original(version, path)


def test_pfmea2_prevention_controls_with_parameter_card_regulation_or_training_are_deterministic_other(tmp_path: Path):
    for text in (
        "按工艺参数设定",
        "进料检验作业指导书和色标管理规定",
        "按作业指导书设定工艺参数",
        "模具作业员作业技能培训",
        "切边模定期保养",
        "依据压铸工艺卡执行",
    ):
        assert _literal_description(PREVENT, text) == "other", text

    # Physical poka-yoke, automatic lock, and negated statements must not be short-circuited to 'other'.
    assert _literal_description(PREVENT, "机械防错装置及定期保养") is None
    assert _literal_description(PREVENT, "全自动锁死及参数设定") is None
    assert _literal_description(PREVENT, "未实施工艺参数设定") is None

    # End-to-end PFMEA:2 offline check: O=2 with '进料检验作业指导书和色标管理规定' passes without LLM gap,
    # whereas S=9, O=1 with '按工艺参数设定' fails the S>=9 O=1 lock/poka-yoke rule deterministically.
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "PFMEA"
    ws.append(["潜在失效模式", "潜在失效后果", "严重度", "潜在失效原因", "频度", "预防控制", "探测控制", "探测度", "RPN", "建议措施", "责任人", "目标完成日期"])
    ws.append(["混料", "轻微外观", 4, "标识错误", 2, "进料检验作业指导书和色标管理规定", "检验报告", 4, 32, "无", "", ""])
    p_pass = tmp_path / "pfmea_ok.xlsx"
    wb.save(p_pass)
    res_ok = compare_row_values(_original(p_pass))
    assert res_ok.status == "PASS", res_ok.suggestions

    ws.append(["法规超标", "法规", 9, "参数漂移", 1, "按工艺参数设定", "检验报告", 4, 36, "加装传感器防错", "张三", "2026-06-01"])
    p_ng = tmp_path / "pfmea_s9_o1.xlsx"
    wb.save(p_ng)
    res_ng = compare_row_values(_original(p_ng))
    assert res_ng.status == "NG", res_ng.suggestions


def test_pfmea_bottom_up_bilingual_revision_footer_is_excluded_from_pfmea5_and_pfmea2(tmp_path: Path):
    pfd_wb = openpyxl.Workbook()
    pfd_ws = pfd_wb.active
    assert pfd_ws is not None
    pfd_ws.title = "过程流程图"
    pfd_ws.append(["STP工序号", "OPERATION DESCRIPTION过程描述"])
    pfd_ws.append(["10", "产品出货"])
    pfd_path = tmp_path / "pfd.xlsx"
    pfd_wb.save(pfd_path)

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Table_1"
    ws.append(["过程编号", "项目/功能", "潜在失效模式", "潜在失效后果", "S", "潜在失效原因", "O", "预防控制", "探测控制", "D", "RPN"])
    ws.append(["10", "产品出货", "车辆晚到", "轻微外观", 4, "未提前预约", 2, "车辆管理规定", "出货检验报告", 6, 48])
    # Blank rows 3..4 followed by a bottom-up revision entry at row 5 and its bilingual caption bar at row 6.
    ws.cell(5, 1, "0")
    ws.cell(5, 3, "24.8.26")
    ws.cell(5, 4, "新作 New")
    ws.merge_cells("D5:H5")
    ws.cell(5, 9, "A0")
    ws.cell(6, 1, "编号 No.")
    ws.cell(6, 3, "日期 Date")
    ws.cell(6, 4, "改版理由和内容 Revision reason")
    ws.merge_cells("D6:H6")
    ws.cell(6, 9, "版本号 Rev.")
    ws.cell(6, 10, "作成 Made by")
    ws.merge_cells("J6:K6")
    pfmea_path = tmp_path / "pfmea.xlsx"
    wb.save(pfmea_path)

    f_pfd = AuditInput(audit_id="pfd", file_url=str(pfd_path), file_metadata={"original_filename": "pfd.xlsx"})
    f_pfmea = AuditInput(audit_id="pfmea", file_url=str(pfmea_path), file_metadata={"original_filename": "pfmea.xlsx"})
    grp = GroupContextInput(by_audit_id={"pfd": f_pfd, "pfmea": f_pfmea}, by_doc_type={"过程流程图": [f_pfd]})

    r5 = cover_by_number_and_name(_original(pfmea_path, "pfmea"), grp)
    assert r5.status == "PASS", r5.suggestions
    r2 = compare_row_values(_original(pfmea_path, "pfmea"), grp)
    assert r2.status == "PASS", r2.suggestions


def test_region_print_copy_strips_manual_page_breaks():
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Kappa"
    ws["A1"] = "零件号"
    ws["B1"] = "F01RD0Y776"
    from openpyxl.worksheet.pagebreak import Break

    ws.row_breaks.append(Break(id=20))
    ws.col_breaks.append(Break(id=8))
    buf = io.BytesIO()
    wb.save(buf)

    cleaned = _region_print_copy(buf.getvalue(), sheet_name="Kappa", cell_range="A1:Z50", max_bytes=10 * 1024 * 1024)
    with zipfile.ZipFile(io.BytesIO(cleaned)) as zf:
        sheet_xml = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
    assert sheet_xml.findall(f"{{{_MAIN}}}rowBreaks") == []
    assert sheet_xml.findall(f"{{{_MAIN}}}colBreaks") == []


def test_psw_seal_expands_clipped_uncertain_candidate_and_splits_unfinished_half(tmp_path: Path, monkeypatch):
    pdf_path = tmp_path / "psw.pdf"
    with fitz.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((60, 80), "Part Submission Warrant")
        page.draw_rect(fitz.Rect(130, 690, 158, 722), color=(0.2, 0.2, 0.2), width=1.5)
        doc.save(pdf_path)

    facts = {k: {"present": True, "value": v} for k, v in {"print_name": "Jane", "title": "Quality Manager", "phone": "4155550100", "email": "q@test.com", "signed_date": "2025-03-01"}.items()}
    facts["title"]["role_as_written"] = "Quality Manager"
    facts["supplier_authorized_signature"] = {"present": True, "field_box": [130, 630, 470, 690]}

    search_calls = 0
    crop_calls = 0

    def fake_transcribe(image, prompt, schema, subject, **kwargs):
        nonlocal search_calls, crop_calls
        if schema is SignatureCrop:
            return SignatureCrop(label="Supplier Authorized Signature", entire_field=True, mark="handwriting", detail="手写签名")
        if schema is StampSearch:
            search_calls += 1
            if search_calls == 1:
                # Top half initially reports unfinished without candidates -> triggers sub-band split.
                return StampSearch(fully_examined=None, candidates=[])
            if search_calls in (2, 3):
                # Sub-bands of top half clear completely.
                return StampSearch(fully_examined=True, candidates=[])
            # Bottom half reports one tight candidate around the checkbox/icon.
            return StampSearch(fully_examined=True, candidates=[[215, 670, 270, 745]])
        if schema is StampCrop:
            crop_calls += 1
            if crop_calls == 1:
                # Tight crop is clipped -> uncertain.
                return StampCrop(kind="uncertain", detail="局部框线被截断")
            # Expanded neighborhood crop reveals it is a printed checkbox + digital signature mark, not a seal.
            return StampCrop(kind="digital_signature", detail="选项勾选框与电子签名小图标，无公章印迹")
        return {key: {**val, "bbox": [100, 500, 300, 520]} for key, val in facts.items()}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", fake_transcribe)
    res = warrant.clause_3(_original(pdf_path))
    assert res.status == "NG", res.suggestions
    assert crop_calls == 2
    assert search_calls == 4


def test_msa6_comprehensive_fixture_report_with_placeholder_spec_proves_ng(tmp_path: Path):
    kappa_wb = openpyxl.Workbook()
    ws = kappa_wb.active
    assert ws is not None
    ws.title = "sheet1"
    ws["A1"] = "Gage Repeatability and Reproducibility Report"
    ws["A3"] = "Product name:磁性罩"
    ws["E3"] = "Applicable Gage:综合检具"
    ws["A5"] = "Product number:F01R20V040"
    ws["E5"] = "Gage Number:综合检具"
    ws["A7"] = "Total Tol."
    ws["A8"] = "/"
    ws["C8"] = "Spec."
    ws["D8"] = "/"
    ws["B74"] = "Kappa"
    ws["C74"] = 0.85
    ws["B80"] = "Kappa"
    ws["C80"] = 0.92
    ws["B108"] = "Conclusion结论:"
    ws["E108"] = "GAGE IS OK TO USE!"
    kappa_path = tmp_path / "kappa-检具.xlsx"
    kappa_wb.save(kappa_path)

    pg_wb = openpyxl.Workbook()
    pg_ws = pg_wb.active
    assert pg_ws is not None
    pg_ws.title = "PGQP1"
    pg_ws.append(["Part No/零件号:", "F01R20V040"])
    pg_ws.append(["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"])
    pg_ws.append(["46.4 +0.2/-0.1", "SC/2", "综合检具"])
    pg_path = tmp_path / "pgqp1.xlsx"
    pg_wb.save(pg_path)

    f_msa = AuditInput(audit_id="f02", file_url=str(kappa_path), file_metadata={"original_filename": kappa_path.name})
    f_pg = AuditInput(audit_id="f_pg", file_url=str(pg_path), file_metadata={"original_filename": pg_path.name, "role": "reference"})
    grp = GroupContextInput(by_audit_id={"f02": f_msa, "f_pg": f_pg}, by_doc_type={"测量系统分析评价": [f_msa], "E12": [f_pg]})

    result = clause_6(_original(kappa_path, "f02"), grp)
    assert result.status == "NG", result.suggestions
    assert result.proof is not None
    defects = [o.defect for o in result.proof.outcomes if isinstance(o, Violated) and isinstance(o.defect, ScopeDefect)]
    assert len(defects) == 1
    assert "没有写所判特性" in defects[0].observation
    assert any(getattr(s.locator, "cell", None) == "D8" and s.excerpt == "/" for s in defects[0].sources)


def test_msa6_study_layout_enlarges_complete_header_and_footer_blocks(tmp_path: Path):
    from audit.clauses import inspect_original
    from audit.customer_leaves import leaf_rules
    from audit.models import ExcelRange
    from audit.proofs import ImageReading
    from audit.tools.visual import visual_frame

    plug_wb = openpyxl.Workbook()
    plug_ws = plug_wb.active
    assert plug_ws is not None
    plug_ws.title = "报告"
    plug_ws.append(["量具名称", "塞规", "计数型分析"])
    plug_ws.append(["零件号", "F01RD0Y704"])
    plug_ws.append(["结论", "可接受"])
    plug_path = tmp_path / "MSA-5-塞规.xlsx"
    plug_wb.save(plug_path)

    kappa_wb = openpyxl.Workbook()
    kws = kappa_wb.active
    assert kws is not None
    kws.title = "Kappa"
    kws["A3"] = "零件号 Part Number"
    kws["A4"] = "F01RD0Y776"
    kws["I3"] = "评价者A / Appraiser A"
    kws["I5"] = "评价者B / Appraiser B"
    kws["C8"] = "Spec."
    kws["D8"] = "Go/No-Go"
    kws["H9"] = "评估人 Appraiser"
    kws["A12"] = "Appraiser-Trail"
    for r in range(14, 65):
        kws.cell(r, 1, r - 13)
        kws.cell(r, 2, 1)
    kws["B65"] = "数据汇总 Data Summary"
    kws["B74"] = "Kappa"
    kws["C74"] = 1.0
    kws["B108"] = "Conclusion:"
    kws["C108"] = "PASS"
    kappa_path = tmp_path / "776-Kappa.xlsx"
    kappa_wb.save(kappa_path)

    pg_wb = openpyxl.Workbook()
    pg_ws = pg_wb.active
    assert pg_ws is not None
    pg_ws.title = "PGQP1"
    pg_ws.append(["Part No/零件号:", "F01RD0Y776"])
    pg_ws.append(["Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备"])
    pg_ws.append(["2#螺栓孔", "SC", "塞规"])
    pg_path = tmp_path / "pgqp1.xlsx"
    pg_wb.save(pg_path)

    f_plug = AuditInput(audit_id="f07", file_url=str(plug_path), file_metadata={"original_filename": plug_path.name})
    f_kappa = AuditInput(audit_id="f02", file_url=str(kappa_path), file_metadata={"original_filename": kappa_path.name, "role": "reference"})
    f_pg = AuditInput(audit_id="f17", file_url=str(pg_path), file_metadata={"original_filename": pg_path.name, "role": "reference"})
    grp = GroupContextInput(
        by_audit_id={"f07": f_plug, "f02": f_kappa, "f17": f_pg},
        by_doc_type={"测量系统分析评价": [f_kappa, f_plug], "E12": [f_pg]},
    )

    baseline = clause_6(_original(plug_path, "f07"), grp).proof
    assert baseline is not None and baseline.status == "UNABLE"

    frames = (
        visual_frame(ExcelRange(sheet="Kappa", start="A1", end="I108"), version="f02"),
        visual_frame(ExcelRange(sheet="Kappa", start="A1", end="I13"), version="f02"),
        visual_frame(ExcelRange(sheet="Kappa", start="A65", end="C86"), version="f02"),
        visual_frame(ExcelRange(sheet="Kappa", start="A87", end="C108"), version="f02"),
    )
    reading = ImageReading(
        operation="StudyLayout",
        frames=frames,
        facts={
            "coverage": "complete",
            "part_number": "F01RD0Y776",
            "appraiser_heading": "评价者A / Appraiser A",
            "gauge_names": [],
            "measured_features": [],
        },
    )
    rule_text = next(r["rule_to_check"] for r in leaf_rules("UAES", "U05")["rules"] if r["id"] == "MSA:6")
    recovered = inspect_original(clause_6.obligations, _original(plug_path, "f07"), grp, rule_text, baseline, (reading,))
    assert recovered is not None
    assert recovered.status == "NG"


def test_checker_runtime_reuses_identical_image_observations_across_clauses_without_caching_errors(monkeypatch):
    import pytest
    from agent.execution.checker_runtime import CheckerRuntime
    from audit.clause_execution import ClauseExecution, active_clause
    from audit.engine.runtime import bind_runtime
    from audit.models import ExcelRange, ModelObservation
    from audit.tools.visual import transcribe, visual_frame
    from documents.ai import AIError

    class SimpleBox(ModelObservation):
        part_number: str

    calls = 0

    def fake_request_image(inputs, instructions, response_schema):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AIError("timeout")
        return {"part_number": "F01RD0Y776"}

    monkeypatch.setattr("audit.tools.visual._request_image", fake_request_image)
    frame = visual_frame(ExcelRange(sheet="S1", start="A1", end="C5"), version="f01")
    rt = CheckerRuntime(allow_model_tools=True)
    with bind_runtime(rt):
        # Transient timeout must not be cached.
        run0 = ClauseExecution(identifier="C:0", checkpoints=None)
        tok0 = active_clause.set(run0)
        try:
            with pytest.raises(AIError):
                transcribe([b"png-bytes"], "read part", SimpleBox, frames=(frame,))
        finally:
            active_clause.reset(tok0)

        # Clause 1 succeeds and populates the round cache.
        run1 = ClauseExecution(identifier="C:1", checkpoints=None)
        tok1 = active_clause.set(run1)
        try:
            res1 = transcribe([b"png-bytes"], "read part", SimpleBox, frames=(frame,))
        finally:
            active_clause.reset(tok1)

        # Clause 2 / Target 2 reuses the verified observation with zero extra model calls while recording its own ImageReading receipt.
        run2 = ClauseExecution(identifier="C:2", checkpoints=None)
        tok2 = active_clause.set(run2)
        try:
            res2 = transcribe([b"png-bytes"], "read part", SimpleBox, frames=(frame,))
        finally:
            active_clause.reset(tok2)

    assert calls == 2
    assert res1.part_number == "F01RD0Y776" and res2.part_number == "F01RD0Y776"
    assert len(run1.image_readings) == 1 and len(run2.image_readings) == 1
