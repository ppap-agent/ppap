"""Contract tests for `python -m agent.look` and Stage 2 targeted gap recovery in standard online execution."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import docx
import fitz
import openpyxl
from agent import look
from agent.deep_review import OriginalReader
from agent.execution.audit_runtime import _host_criteria, _validate_output, run_audit
from agent.execution.checker_runtime import CheckerRuntime
from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
from audit.proofs import ClauseProof
from audit.standard_suites import predefined_directory_suites
from documents.model_access import ModelAccess, model_access_scope
from pydantic import SecretStr


def _frozen_single(source_path: str, clause_id: str, raw: bytes, filename: str):
    suite = next(s for s in predefined_directory_suites() if s.source_path == source_path)
    rules = json.loads(suite.files["rules.json"])
    rules["rules"] = [row for row in rules["rules"] if row["id"] == clause_id]
    entrypoints = {clause_id: suite.entrypoints[clause_id]}
    rules["checker_binding"] = entrypoints
    program_files = suite.program_files
    digest = checker_digest(program_files)
    # Use full suite rules when _installed_clauses checks frozen rule equality.
    full_rules = json.loads(suite.files["rules.json"])
    full_binding = RuleBinding(suite.suite_key, digest, suite.entrypoints)
    inp = FrozenInput("file-a", hashlib.sha256(raw).hexdigest(), "target", filename, document_type=suite.document_type, customer=suite.customer)
    target = FrozenTarget("file-a", suite.revision_digest, suite.suite_key, suite.revision_digest, full_rules, full_binding)
    snap = ExecutionSnapshot("tenant", "initiator", (inp,), (target,), "runtime", "library", {}, round_id="round-gap")
    return snap, {"file-a": raw}, {digest: program_files}


def _controlled_models() -> ModelAccess:
    return ModelAccess(api_key=SecretStr("controlled"), model="gpt-6.1-terra", base_url="http://127.0.0.1:9/v1", reasoning_effort="high")


def test_look_cli_reads_workbooks_pdfs_and_docx_accurately(tmp_path: Path, capsys):
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "控制计划"
    ws["A1"] = "工序号"
    ws["B1"] = "特性名称"
    ws.merge_cells("A2:A3")
    ws["A2"] = "OP10"
    ws["B2"] = "壳体孔径"
    ws["B3"] = "=SUM(D2:D3)"
    ws["B10"] = "末尾检验"
    xlsx_path = tmp_path / "cp.xlsx"
    wb.save(xlsx_path)
    wb.close()

    assert look.main(["outline", str(xlsx_path)]) == 0
    outline_out = capsys.readouterr().out
    assert "工作表「控制计划」" in outline_out
    assert "合并区域 1 处" in outline_out
    assert "无缓存值的公式 1 格" in outline_out

    assert look.main(["cells", str(xlsx_path), "--sheet", "控制计划", "--rows", "4"]) == 0
    cells_out = capsys.readouterr().out
    assert "A2=OP10" in cells_out
    assert "合并区域（宿主按左上角主格取值）：A2:A3" in cells_out
    assert "公式无缓存值" in cells_out
    assert "未显示：第 5–10 行" in cells_out

    assert look.main(["cells", str(xlsx_path), "--sheet", "控制计划", "--range", "A3:B4"]) == 0
    sub_out = capsys.readouterr().out
    assert "A3=〔合并自 A2〕OP10" in sub_out

    pdf_path = tmp_path / "sample.pdf"
    with fitz.open() as doc:
        p1 = doc.new_page(width=400, height=300)
        p1.insert_text((40, 60), "Part F01R10Y776 Controlled")
        doc.new_page(width=400, height=300)  # blank/scan-like page
        doc.save(pdf_path)

    assert look.main(["outline", str(pdf_path)]) == 0
    pdf_outline = capsys.readouterr().out
    assert "有文字层 1 页，扫描页 1 页（第 2 页）" in pdf_outline

    assert look.main(["find", str(tmp_path), "F01R10Y776", "壳体孔径"]) == 0
    find_out = capsys.readouterr().out
    assert "sample.pdf page:1=" in find_out
    assert "cp.xlsx 控制计划!B2=壳体孔径" in find_out
    assert "sample.pdf 第 2 页（扫描页）" in find_out

    rendered = tmp_path / "page1.png"
    assert look.main(["render", str(pdf_path), "--page", "1", "--grid", "-o", str(rendered)]) == 0
    assert rendered.is_file() and rendered.stat().st_size > 100

    docx_path = tmp_path / "note.docx"
    word = docx.Document()
    word.add_paragraph("PPAP 提交说明")
    tbl = word.add_table(rows=1, cols=2)
    tbl.rows[0].cells[0].text = "零件号"
    tbl.rows[0].cells[1].text = "F01R10Y776"
    word.save(str(docx_path))
    capsys.readouterr()
    assert look.main(["page", str(docx_path)]) == 0
    docx_out = capsys.readouterr().out
    assert "[paragraph:1] PPAP 提交说明" in docx_out
    assert "C2=F01R10Y776" in docx_out


def test_look_scan_separates_merged_and_uncached_blanks_and_verifies_row_arithmetic(tmp_path: Path, capsys):
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "PFMEA"
    ws.append(["工序", "失效模式", "S", "O", "D", "RPN"])
    ws.merge_cells("A2:A3")
    ws["A2"] = "OP10"
    ws["B2"] = "孔径超差"
    ws["C2"], ws["D2"], ws["E2"], ws["F2"] = 7, 4, 3, 84
    ws["B3"] = "毛刺"
    ws["C3"], ws["D3"], ws["E3"], ws["F3"] = 6, 3, 2, 99  # RPN mismatch: 6*3*2=36 != 99
    ws["A4"] = "OP20"
    ws["B4"] = "=CONCATENATE(H4,I4)"  # uncached formula, NOT blank
    ws["C4"], ws["D4"], ws["E4"], ws["F4"] = 5, 2, 2, 20
    ws["A5"] = ""  # true blank
    ws["B5"] = "磕碰"
    xlsx_path = tmp_path / "pfmea.xlsx"
    wb.save(xlsx_path)
    wb.close()

    assert (
        look.main(
            [
                "scan",
                str(xlsx_path),
                "--sheet",
                "PFMEA",
                "--range",
                "A2:F5",
                "--empty",
                "A,B",
                "--distinct",
                "A",
                "--check",
                "C * D * E = F",
                "--columns",
                "A,B,F",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "列 A：有值 2 行；合并延续（主格有值）1 行（3）；真空白 1 行（5）" in out
    assert "列 B：有值 3 行；公式无缓存（值未知，非空白）1 行（4）；真空白 0 行" in out
    assert "可算 3 行：满足 2 行，不符 1 行" in out
    assert "第 3 行（C3=6, D3=3, E3=2, F3=99）：左=36 不满足 == 右=99" in out
    assert "R3: A3=〔合并自 A2〕OP10 | B3=毛刺 | F3=99" in out


def _history_workbook_with_embedded_image() -> bytes:
    from openpyxl.drawing.image import Image as XlsxImage
    from PIL import Image as Raster

    picture = io.BytesIO()
    Raster.new("RGB", (4, 4), "black").save(picture, "PNG")
    book = openpyxl.Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["版本号", "修改日期", "修改内容", "修改人"])
    sheet.append(["B", "2026-04-17", "变更加工参数", "编制人甲"])
    sheet.append(["附件"])
    sheet.add_image(XlsxImage(picture), "D3")
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def _inline_pdf(label: str) -> bytes:
    with fitz.open() as doc:
        page = doc.new_page(width=400, height=300)
        page.insert_text((40, 60), label)
        return doc.tobytes()


def test_standard_recover_gaps_resolves_visual_unread_gap_and_passes_host_verification(tmp_path: Path, monkeypatch):
    raw_xlsx = _history_workbook_with_embedded_image()
    snap, sources, programs = _frozen_single("uaes/U07", "PFMEA:1", raw_xlsx, "study.xlsx")

    # Without Stage 2 recovery, PFMEA:1 leaves the embedded image unread (UNABLE) rather than guessing whether it holds initial history.
    baseline = run_audit(snap, sources, programs, runtime=CheckerRuntime(allow_model_tools=False), recover_gaps=False)
    pfmea1_before = next(row for row in baseline["findings"] if row["clause_id"] == "PFMEA:1")
    assert pfmea1_before["status"] == "UNABLE"

    # With Stage 2 targeted gap recovery enabled under a valid model grant, PFMEA:1 inspects the visual attachment,
    # settles UNABLE -> NG when the attachment is only a logo, and passes offline host ProofChecker verification.
    monkeypatch.setattr("audit.tools.survey.render_xlsx_pdf", lambda *args, **kwargs: _inline_pdf("版本号"))
    monkeypatch.setattr(
        "audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts",
        lambda **kwargs: {"anchor": "版本号", "illustrations": ["logo"], "clipped_headings": [], "case_notes": [], "unclear": []},
    )
    with model_access_scope(_controlled_models()):
        recovered = run_audit(snap, sources, programs, runtime=CheckerRuntime(allow_model_tools=True), recover_gaps=True)

    pfmea1_after = next(row for row in recovered["findings"] if row["clause_id"] == "PFMEA:1")
    assert pfmea1_after["status"] == "NG"
    proof = ClauseProof.model_validate(pfmea1_after["proof"])
    assert len(proof.image_readings) == 1

    # Independent host verification (zero model access) must replay and accept the recovered proof.
    from datetime import datetime

    now = datetime.now()
    validated = _validate_output(
        snap,
        recovered,
        reader=OriginalReader(snap, sources, tmp_path, audit_at=now),
        criteria=_host_criteria(snap, programs, now),
    )
    host_pfmea1 = next(row for row in validated["findings"] if row["clause_id"] == "PFMEA:1")
    assert host_pfmea1["status"] == "NG"


def test_standard_recover_gaps_falls_back_cleanly_to_stage1_on_recovery_error(monkeypatch):
    raw_xlsx = _history_workbook_with_embedded_image()
    snap, sources, programs = _frozen_single("uaes/U07", "PFMEA:1", raw_xlsx, "study.xlsx")

    def boom(**kwargs):
        raise RuntimeError("transient transport error")

    monkeypatch.setattr("audit.tools.survey.render_xlsx_pdf", lambda *args, **kwargs: _inline_pdf("版本号"))
    monkeypatch.setattr("audit.engine.checkers.ocr_visual_facts.request_ocr_visual_facts", boom)
    with model_access_scope(_controlled_models()):
        result = run_audit(snap, sources, programs, runtime=CheckerRuntime(allow_model_tools=True), recover_gaps=True)

    pfmea1 = next(row for row in result["findings"] if row["clause_id"] == "PFMEA:1")
    assert pfmea1["status"] == "UNABLE"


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
        run0 = ClauseExecution(identifier="C:0", checkpoints=None)
        tok0 = active_clause.set(run0)
        try:
            with pytest.raises(AIError):
                transcribe([b"png-bytes"], "read part", SimpleBox, frames=(frame,))
        finally:
            active_clause.reset(tok0)

        run1 = ClauseExecution(identifier="C:1", checkpoints=None)
        tok1 = active_clause.set(run1)
        try:
            res1 = transcribe([b"png-bytes"], "read part", SimpleBox, frames=(frame,))
        finally:
            active_clause.reset(tok1)

        run2 = ClauseExecution(identifier="C:2", checkpoints=None)
        tok2 = active_clause.set(run2)
        try:
            res2 = transcribe([b"png-bytes"], "read part", SimpleBox, frames=(frame,))
        finally:
            active_clause.reset(tok2)

    assert calls == 2
    assert res1.part_number == "F01RD0Y776" and res2.part_number == "F01RD0Y776"
    assert len(run1.image_readings) == 1 and len(run2.image_readings) == 1
