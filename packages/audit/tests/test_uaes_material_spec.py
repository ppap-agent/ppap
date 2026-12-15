"""Check a material specification with the original records that establish its verdict."""

from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker, proof_text_reader
from audit.checkers.uaes.U10.checker import required_mark_and_agreement
from audit.contracts import AuditInput, GroupContextInput
from audit.presets import preset_rule
from audit.proofs import ClauseProof, ConflictDefect, NotApplicable, ScopeDefect, UnreadGap, ValueComparison
from docx import Document
from openpyxl import Workbook


def verified(result, target, **peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    rule_text = next(clause.text for clause in preset_rule("UAES", "U10").clauses if clause.id == result.clause_id)

    originals = {target.name: target, **peers}
    checked = ProofChecker.check_evidence(proof, target_version=target.name, allowed_versions={target.name, *peers}, rule_text=rule_text, text_reader=proof_text_reader(originals))
    assert checked.ok, checked.errors
    return proof


@pytest.fixture
def specification(tmp_path, monkeypatch):
    path = tmp_path / "材料规范.docx"
    doc = Document()
    doc.add_paragraph()
    doc.add_paragraph("牌号：AA")
    doc.add_paragraph("执行标准：STD 1")
    doc.save(path)

    def stamp(item, fields, witness, **kwargs):
        observed_fields_map = {"controlled_stamp": True}
        for key, value in observed_fields_map.items():
            witness({"kind": "docx_paragraph", "paragraph": 1, "fact": key, "observed_value": value, "coverage": "complete" if value is not None else "unreadable"}, "印迹", visual=True)
        return observed_fields_map

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", stamp)
    return path


def check(specification, drawing):
    reference = AuditInput(audit_id="drawing-version", file_url=str(drawing))
    result = required_mark_and_agreement(specification, GroupContextInput(by_doc_type={"图纸": [reference]}))
    verified(result, specification, **{"drawing-version": drawing})
    sources = [({**item.locator.model_dump(mode="json"), "file_version_id": item.file_version_id}, item.excerpt) for item in result.evidence.sources]
    assert result.checks_performed == len(sources)
    spec_fields = [(loc["paragraph"], text) for loc, text in sources if loc["file_version_id"] == specification.name and loc["kind"] == "docx_paragraph" and text in {"AA", "STD 1"}]
    assert spec_fields == [(2, "AA"), (3, "STD 1")]
    return result, [(loc, text) for loc, text in sources if loc["file_version_id"] == "drawing-version"]


@pytest.mark.parametrize(("grade", "expected"), [("AA", "PASS"), ("ＡＡ", "NG"), ("BB", "NG"), ("ＢＢ", "NG")])
def test_two_word_originals_cite_both_records(specification, tmp_path, grade, expected):
    path = tmp_path / "图纸.docx"
    drawing = Document()
    drawing.add_paragraph(f"牌号：{grade}")
    drawing.add_paragraph("执行标准：STD 1")
    drawing.save(path)
    result, sources = check(specification, path)
    assert (result.status, result.checks_performed) == (expected, 5)
    assert [(loc["paragraph"], text) for loc, text in sources] == [(1, grade), (2, "STD 1")]
    grade_check = next(check for check in result.proof.relation_checks if check.field == "材料牌号")
    assert (grade_check.left_value, grade_check.right_value) == ("AA", grade)
    assert (grade_check.left_source.locator.paragraph, grade_check.right_source.locator.paragraph) == (2, 1)
    if expected == "NG":
        (point,) = result.proof.proof_points()
        assert isinstance(point, ConflictDefect)
        assert (point.left_value, point.right_value) == ("AA", grade)
        assert [(source.file_version_id, source.locator.paragraph) for source in (point.left_source, point.right_source)] == [(specification.name, 2), ("drawing-version", 1)]
    else:
        assert not result.proof.proof_points()


def test_combined_field_cites_its_value_cell(specification, tmp_path):
    path = tmp_path / "图纸.xlsx"
    book = Workbook()
    book.active.append(["材料", "ＡＡ STD 1"])
    book.save(path)
    book.close()
    result, [(loc, text)] = check(specification, path)
    assert (result.status, result.checks_performed) == ("PASS", 4)
    assert (loc["sheet"], loc["cell"], text) == ("Sheet", "B1", "ＡＡ STD 1")
    grade, standard = result.proof.relation_checks
    assert (grade.left_value, grade.right_value, grade.evaluate()) == ("AA", "ＡＡ", True)
    assert (standard.left_value, standard.right_value, standard.evaluate()) == ("STD 1", "STD 1", True)
    assert grade.right_source.excerpt == standard.right_source.excerpt == "ＡＡ STD 1"


@pytest.mark.parametrize(("spec_grade", "written_grade"), [("A1", "A①"), ("AIV", "AⅣ")])
@pytest.mark.parametrize("combined", [True, False])
def test_compatibility_symbols_cannot_stand_for_a_digit_or_letters(specification, tmp_path, spec_grade, written_grade, combined):
    spec = Document()
    spec.add_paragraph()
    spec.add_paragraph(f"牌号：{spec_grade}")
    spec.add_paragraph("执行标准：STD 1")
    spec.save(specification)
    path = tmp_path / "图纸.xlsx"
    book = Workbook()
    if combined:
        book.active.append(["材料", f"{written_grade} STD 1"])
    else:
        book.active.append(["牌号", written_grade])
        book.active.append(["执行标准", "STD 1"])
    book.save(path)
    book.close()
    peer = AuditInput(audit_id="drawing", file_url=str(path))
    result = required_mark_and_agreement(specification, GroupContextInput(by_doc_type={"图纸": [peer]}))
    proof = verified(result, specification, drawing=path)
    assert not ValueComparison("compatibility_text").matches(spec_grade, written_grade)
    if combined:
        assert proof.status == "UNABLE" and all(isinstance(p, UnreadGap) for p in proof.proof_points())
        assert any(s.file_version_id == "drawing" and s.locator.cell == "B1" and s.excerpt == f"{written_grade} STD 1" for s in result.evidence.sources)
    else:
        (point,) = proof.proof_points()
        assert proof.status == "NG" and isinstance(point, ConflictDefect)
        assert (point.left_value, point.right_value, point.right_source.locator.cell) == (spec_grade, written_grade, "B1")


def test_word_table_text_points_into_its_cell_not_a_body_paragraph(specification, tmp_path):
    path = tmp_path / "图纸.docx"
    drawing = Document()
    drawing.add_paragraph("标题")
    row = drawing.add_table(rows=1, cols=3).rows[0]
    row.cells[0].merge(row.cells[1])
    row.cells[2].text = "材料：AA STD 1"
    drawing.save(path)
    result, [(loc, text)] = check(specification, path)
    assert result.status == "PASS"
    assert (loc["kind"], loc["table"], loc["row"], loc["column"]) == ("docx_cell", 1, 1, 3)
    assert text in Document(path).tables[0].cell(0, 2).text


@pytest.mark.parametrize(("field", "expected"), [("AA STD 1", "PASS"), (None, "UNABLE")])
def test_drawing_title_cites_the_rendered_region(specification, tmp_path, monkeypatch, field, expected):
    path = tmp_path / "图纸.pdf"
    with fitz.open() as drawing:
        page = drawing.new_page(width=200, height=300)
        page.insert_text((12, 20), "Drawing")
        drawing.save(path)

    def transcribe(images, prompt, schema, *, frames):
        (frame,) = frames
        assert frame.file_version_id == "drawing-version" and frame.locator.page == 1
        assert frame.locator.region == pytest.approx((110, 210, 200, 300))
        assert len(images) == 1 and images[0].startswith(b"\x89PNG")
        return schema(material=field)

    monkeypatch.setattr("audit.checker_lib.uaes.material_spec.transcribe", transcribe)
    result, [(loc, text)] = check(specification, path)
    assert (result.status, result.checks_performed) == (expected, 4)
    assert (loc["kind"], loc["page"], loc["region"], text) == ("pdf_page", 1, pytest.approx([110, 210, 200, 300]), field or "")


def test_no_counterpart_leaves_grade_check_inapplicable(specification):
    result = required_mark_and_agreement(specification)
    assert (result.status, result.checks_performed, result.priority) == ("NA", 1, "P1")
    (outcome,) = verified(result, specification).outcomes
    assert isinstance(outcome, NotApplicable)
    assert outcome.witnesses == result.evidence.sources


def test_incomplete_record_cites_the_field_that_was_read(specification, tmp_path):
    path = tmp_path / "图纸.docx"
    drawing = Document()
    drawing.add_paragraph("牌号")
    drawing.add_paragraph("AA")
    drawing.save(path)
    result, sources = check(specification, path)
    assert result.status == "UNABLE"
    assert [(loc["paragraph"], text) for loc, text in sources] == [(1, "牌号"), (2, "AA")]


@pytest.mark.parametrize(("unavailable", "status"), [("图纸", "UNABLE"), (None, "UNABLE"), ("包装方案", "NA")])
def test_missing_bytes_and_unsubmitted_counterpart_are_distinct(specification, unavailable, status):
    batch = GroupContextInput(unavailable_files={"missing-version": unavailable})
    assert required_mark_and_agreement(specification, batch).status == status


@pytest.mark.parametrize("broken_first", [True, False])
def test_a_broken_counterpart_does_not_hide_proven_mismatch(specification, tmp_path, broken_first):
    corrupt = tmp_path / "损坏图纸.docx"
    corrupt.write_bytes(b"not an original")
    wrong = tmp_path / "可读图纸.docx"
    doc = Document()
    doc.add_paragraph("牌号：BB")
    doc.add_paragraph("执行标准：STD 1")
    doc.save(wrong)
    peers = [AuditInput(audit_id=f"drawing-{i}", file_url=str(p)) for i, p in enumerate((corrupt, wrong))]
    result = required_mark_and_agreement(specification, GroupContextInput(by_doc_type={"图纸": peers if broken_first else peers[::-1]}))
    assert result.status == "NG"
    assert "BB" in result.suggestions and "读取" in result.suggestions
    assert any(s.excerpt == "BB" for s in result.evidence.sources)
    proof = verified(result, specification, **{item.audit_id: Path(item.file_url) for item in peers})
    assert {type(point) for point in proof.proof_points()} == {ConflictDefect, UnreadGap}


@pytest.mark.parametrize("incomplete_source", ["specification", "peer"])
@pytest.mark.parametrize(("peer_grade", "status"), [("BB", "NG"), ("AA", "PASS")])
def test_independent_grade_mismatch_survives_unread_execution_standard(specification, tmp_path, incomplete_source, peer_grade, status):
    if incomplete_source == "specification":
        doc = Document()
        doc.add_paragraph()
        doc.add_paragraph("牌号：AA")
        doc.save(specification)
    path = tmp_path / "图纸.docx"
    doc = Document()
    doc.add_paragraph(f"牌号：{peer_grade}")
    if incomplete_source != "peer":
        doc.add_paragraph("执行标准：STD 1")
    doc.save(path)
    result = required_mark_and_agreement(specification, GroupContextInput(by_doc_type={"图纸": [AuditInput(audit_id="drawing-version", file_url=str(path))]}))
    assert result.status == status
    assert "标准" in result.suggestions
    if status == "NG":
        assert "牌号不一致" in result.suggestions
        assert {item.excerpt for item in result.evidence.sources} >= {"AA", "BB"}


@pytest.mark.parametrize(("third", "status"), [("AA", "PASS"), ("AC", "UNABLE")])
def test_conflicting_partial_material_record_cannot_be_dropped(tmp_path, specification, third, status):
    peer = tmp_path / "peer.xlsx"
    workbook = Workbook()
    for row in [["牌号", "AA"], ["执行标准", "STD 1"], ["牌号", third]]:
        workbook.active.append(row)
    workbook.save(peer)
    workbook.close()
    result, sources = check(specification, peer)
    assert result.status == status, result.suggestions
    assert any(loc.get("cell") == "B3" and text == third for loc, text in sources)


def test_two_partial_material_records_do_not_choose_one_grade(specification, tmp_path):
    path = tmp_path / "图纸.docx"
    doc = Document()
    doc.add_paragraph("牌号：AA")
    doc.add_paragraph("其他部位")
    doc.add_paragraph("牌号：BB")
    doc.save(path)
    result = required_mark_and_agreement(specification, GroupContextInput(by_doc_type={"图纸": [AuditInput(audit_id="drawing-version", file_url=str(path))]}))
    assert result.status == "UNABLE"


def test_matching_combined_text_cannot_override_multiple_explicit_records(specification, tmp_path):
    path = tmp_path / "图纸.docx"
    doc = Document()
    doc.add_paragraph("牌号：AA")
    doc.add_paragraph("其他部位")
    doc.add_paragraph("牌号：BB")
    doc.add_paragraph("材料：AA STD 1")
    doc.save(path)
    result = required_mark_and_agreement(specification, GroupContextInput(by_doc_type={"图纸": [AuditInput(audit_id="drawing-version", file_url=str(path))]}))
    assert result.status == "UNABLE"


def test_conflicting_peer_standards_keep_both_originals(specification, tmp_path):
    spec = Document()
    spec.add_paragraph()
    spec.add_paragraph("牌号：AA")
    spec.save(specification)
    peers = {}
    for identity, standard in (("drawing", "STD 1"), ("isir", "STD 2")):
        counterpart = Document()
        counterpart.add_paragraph("牌号：AA")
        counterpart.add_paragraph(f"执行标准：{standard}")
        path = tmp_path / f"{identity}.docx"
        counterpart.save(path)
        peers[identity] = path
    batch = GroupContextInput(
        by_doc_type={
            "图纸": [AuditInput(audit_id="drawing", file_url=str(peers["drawing"]))],
            "ISIR材料报告": [AuditInput(audit_id="isir", file_url=str(peers["isir"]))],
        }
    )
    result = required_mark_and_agreement(specification, batch)
    (point,) = verified(result, specification, **peers).proof_points()
    assert isinstance(point, ScopeDefect)
    assert point.point_id == "peer-standards" and point.scope.is_complete
    assert {(source.file_version_id, source.excerpt) for source in point.sources} == {("drawing", "STD 1"), ("isir", "STD 2")}


def test_review_cannot_reopen_a_matching_grade_by_citing_one_readable_operand(specification, tmp_path):
    from audit.proofs import Undetermined

    drawing = tmp_path / "图纸.docx"
    doc = Document()
    doc.add_paragraph("牌号：AA")
    doc.add_paragraph("执行标准：STD 1")
    doc.save(drawing)
    result, _ = check(specification, drawing)
    baseline = result.proof
    grade = next(pair for pair in baseline.relation_checks if pair.field == "材料牌号")
    assert baseline.status == "PASS" and grade.left_value == grade.right_value == "AA"

    gap = UnreadGap(point_id=grade.point_id, scope_label=grade.field, reason="材料规范牌号无法读取", sources=(grade.left_source,))
    proposed = ClauseProof(outcomes=(Undetermined(gap=gap),))
    files = {specification.name: specification, "drawing-version": drawing}
    rule = next(rule for rule in preset_rule("UAES", "U10").clauses if rule.id == "MSPEC:1")
    reviewed = ProofChecker.check_evidence(proposed, target_version=specification.name, allowed_versions=set(files), rule_text=rule.text, text_reader=proof_text_reader(files), review_of=baseline)
    assert not reviewed.ok


def test_different_grade_and_standard_each_have_their_own_conflict(specification, tmp_path):
    drawing = tmp_path / "图纸.docx"
    doc = Document()
    doc.add_paragraph("牌号：BB")
    doc.add_paragraph("执行标准：STD 2")
    doc.save(drawing)
    result, _ = check(specification, drawing)
    assert {(p.field, p.left_value, p.right_value) for p in result.proof.proof_points()} == {("材料牌号", "AA", "BB"), ("执行标准", "STD 1", "STD 2")}


def test_one_proven_material_conflict_cannot_hide_a_second_counterpart(specification, tmp_path):
    peers = {}
    for version, grade in (("drawing", "BB"), ("isir", "CC")):
        doc = Document()
        doc.add_paragraph(f"牌号：{grade}")
        doc.add_paragraph("执行标准：STD 1")
        peers[version] = tmp_path / f"{version}.docx"
        doc.save(peers[version])
    inputs = {kind: [AuditInput(audit_id=key, file_url=str(peers[key]))] for key, kind in (("drawing", "图纸"), ("isir", "ISIR材料报告"))}
    baseline = verified(required_mark_and_agreement(specification, GroupContextInput(by_doc_type=inputs)), specification, **peers)
    conflicts = [p for p in baseline.proof_points() if isinstance(p, ConflictDefect)]
    assert {p.right_value for p in conflicts} == {"BB", "CC"}
    reduced = baseline.model_copy(update={"outcomes": tuple(o for o in baseline.outcomes if getattr(o, "defect", None) != conflicts[1])})
    assert reduced.status == "NG"
    files = {specification.name: specification, **peers}
    text = next(r.text for r in preset_rule("UAES", "U10").clauses if r.id == "MSPEC:1")
    for prior in (None, baseline):
        checked = ProofChecker.check_evidence(reduced, target_version=specification.name, allowed_versions=set(files), rule_text=text, text_reader=proof_text_reader(files), review_of=prior)
        assert not checked.ok, checked.errors
