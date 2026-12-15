"""A readable copy must not turn a partial scan into proof that an optional table is absent."""

from types import SimpleNamespace

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U05.checker import clause_1
from audit.checkers.uaes.U12.checker import required_record_fields
from audit.contracts import GroupContextInput
from audit.engine.runtime import bind_runtime
from audit.presets import preset_rule
from audit.proofs import Undetermined, Violated
from audit.tools import scan_transcription as scan
from documents.conversion import convert_pdf_to_excel_auto
from documents.original import Original


def observation(columns, rows):
    return {"title": None, "header": [], "tables": [{"title": None, "columns": columns, "rows": rows}]}


def check_scan(tmp_path, clause, kind, identifier, first, second):
    source = tmp_path / "study.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_image(page.rect, stream=page.get_pixmap().tobytes("png"))
        pdf.save(source)

    pair = scan.ScanPair(rotation=0, dpis=(150, 200), readings=(first, second))
    copy = tmp_path / "copy.pdf"
    with fitz.open(source) as pdf:
        manifest = scan._draw_scans(pdf, copy, {1: pair}, {}, {})
    runtime = SimpleNamespace(readable_pdf=lambda _: (str(copy), manifest), convert_pdf_to_excel=convert_pdf_to_excel_auto)
    group = GroupContextInput()
    with bind_runtime(runtime):
        proof = clause(Original("study", source), group).proof
    copy.unlink()
    rule = next(c.text for c in preset_rule("UAES", kind).clauses if c.id == identifier)
    assert ProofChecker.verify_clause_proof(
        proof,
        target_version="study",
        allowed_versions={"study"},
        rule_text=rule,
        text_reader=proof_text_reader({"study": source}, group=group),
        field_criteria=clause.criteria_at(group.audit_at),
    ).ok
    return proof


@pytest.mark.parametrize("partial", [True, False])
def test_unconfirmed_plan_columns_cannot_prove_the_plan_is_absent(tmp_path, partial):
    index = observation(["序号"], [["1"], ["2"]])
    plan = observation(["序号", "量具名称", "特性名称"], [["1", "卡尺", "孔深"], ["2", "量规", "内径"]])
    proof = check_scan(tmp_path, clause_1, "U05", "MSA:1", plan if partial else index, index)
    assert proof.status == ("UNABLE" if partial else "NA")
    if partial:
        assert "第1页" in proof.derive_reason()


def test_partial_headers_do_not_prove_required_characteristic_columns_missing(tmp_path):
    index = observation(["序号"], [["1"], ["2"]])
    features = observation(["序号", "产品特性", "特性值", "特性类别"], [["1", "长度", "10", "SC"], ["2", "高度", "20", "SC"]])
    proof = check_scan(tmp_path, required_record_fields, "U12", "SCL:2", index, features)
    assert proof.status == "UNABLE" and "第1页" in proof.derive_reason()


def test_unconfirmed_second_row_keeps_the_first_rows_proven_missing_gauge_id(tmp_path):
    columns = ["序号", "零件号", "量具名称", "量具编号", "测量参数", "分析类型"]
    rows = [["1", "AB-4", "卡尺", "", "长度", "GR&R"], ["2", "AB-4", "量规", "G2", "孔径", "GR&R"]]
    proof = check_scan(tmp_path, clause_1, "U05", "MSA:1", observation(columns, rows), observation(columns, rows[:1]))
    assert proof.status == "NG"
    (defect,) = (point.defect for point in proof.outcomes if isinstance(point, Violated))
    assert "量具编号" in defect.observation and "第1页" in defect.observation
    assert any(isinstance(point, Undetermined) for point in proof.outcomes)
