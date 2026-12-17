"""Located form and cross-file requirements, rather than guesses based on the final Chinese reason."""

import struct
from pathlib import Path

import fitz
import pytest
from audit.checker_core import ProofChecker
from audit.checker_core import proof_text_reader as _proof_text_reader
from audit.checker_lib.uaes import warrant as native_warrant
from audit.checkers.uaes.U12 import checker as scl
from audit.checkers.uaes.U17 import checker as psw
from audit.contracts import AuditInput, GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.proofs import ClauseProof, ConflictDefect, ScopeDefect, SupplyDefect, TargetDefect, UnreadGap
from documents.original import Original
from openpyxl import Workbook


def workbook(path, title, rows):
    book = Workbook()
    ws = book.active
    ws.title = title
    for row in rows:
        ws.append(row)
    book.save(path)
    book.close()
    return path


def submit(target, ref=None, kind="E12"):
    inputs = {target.file_version_id: AuditInput(audit_id=target.file_version_id, file_url=str(target.path))}
    if ref:
        inputs[ref.audit_id] = ref
    return GroupContextInput(by_audit_id=inputs, by_doc_type={kind: [ref]} if ref else {})


def checked_proof(result, target, *peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    leaf = "U12" if result.clause_id.startswith("SCL:") else "U17"
    text = next(rule["rule_to_check"] for rule in leaf_rules("UAES", leaf)["rules"] if rule["id"] == result.clause_id)
    paths = {target.file_version_id: target.path, **{peer.audit_id: Path(peer.file_url) for peer in peers}}
    checked = ProofChecker.check_evidence(proof, target_version=target.file_version_id, allowed_versions=paths, rule_text=text, text_reader=_proof_text_reader(paths))
    assert checked.ok, checked.errors
    assert result.evidence and tuple(result.evidence.sources) == proof.cited_sources()
    assert result.status == proof.status
    return proof


def anchors(result, point):
    if isinstance(point, TargetDefect):
        sources = (point.source,)
    elif isinstance(point, ConflictDefect):
        sources = (point.left_source, point.right_source, *point.extra_sources)
    else:
        sources = point.sources
    assert result.evidence and all(source in result.evidence.sources for source in sources)
    return [{**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} for source in sources]


def test_disjoint_part_sets_show_both_original_roles_not_an_instruction_to_change_the_list(tmp_path):
    path = workbook(
        tmp_path / "characteristics.xlsx",
        "产品特殊特性清单",
        [
            ("零件号", "编号", "特性名称", "规格/公差", "分类"),
            ("CAP-401", 1, "壁厚", "5±0.2", "CC"),
            ("CAP-402", 2, "宽度", "2±0.1", "SC"),
        ],
    )
    target = Original("list", path)
    peer = AuditInput(audit_id="pg", file_url=str(workbook(tmp_path / "customer.xlsx", "PGQP1", [("Part No/零件号:", "CAP-403")])), file_metadata={"role": "reference"})
    finding = scl.reciprocal_coverage(target, submit(target, peer))
    assert finding.status == "NG"
    point, gap = checked_proof(finding, target, peer).proof_points()
    assert isinstance(gap, UnreadGap) and gap.point_id == "coverage-unchecked"
    assert isinstance(point, ScopeDefect) and point.scope.is_complete and point.point_id == "part-scope"
    assert {(loc["file_version_id"], loc["cell"]) for loc in anchors(finding, point)} == {("list", "A2"), ("list", "A3"), ("pg", "B1")}
    assert {s.excerpt for s in point.sources} == {"CAP-401", "CAP-402", "CAP-403"}


def test_list_repairs_remove_only_the_exact_missing_cell(tmp_path):
    def check(spec):
        target = Original(
            "list",
            workbook(
                tmp_path / "body.xlsx",
                "产品特殊特性清单",
                [
                    ("零件号", "编号", "特性名称", "规格/公差", "分类"),
                    ("VAL-1", None, "壁厚", spec, "CC"),
                ],
            ),
        )
        result = scl.required_record_fields(target, submit(target))
        return result, checked_proof(result, target)

    before, before_proof = check(None)
    after, after_proof = check("3±0.1")
    assert before.status == after.status == "NG"

    def cells(result, proof):
        return {anchors(result, point)[0]["cell"] for point in proof.proof_points() if isinstance(point, TargetDefect)}

    assert cells(before, before_proof) == {"B2", "D2"}
    assert cells(after, after_proof) == {"B2"}


def warrant(tmp_path, *lines):
    path = tmp_path / "alternate.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate(("Part Submission Warrant", *lines), 1):
            page.insert_text((30, 28 * i), text)
        pdf.save(path)
    return Original("W", path)


@pytest.mark.parametrize(("psw_part", "record_status", "coverage_status"), [("CAP-401", "PASS", "NA"), ("CAP-402", "UNABLE", "NG")])
def test_mixed_list_uses_customer_part_on_warrant_to_resolve_its_scope(tmp_path, psw_part, record_status, coverage_status):
    target = Original(
        "list",
        workbook(
            tmp_path / "list.xlsx",
            "产品特殊特性清单",
            [
                ("零件号", "编号", "特性名称", "规格/公差", "分类"),
                ("CAP-401", 1, "直径", "5±0.2", "CC"),
                ("CAP-402", 2, "宽度", "2±0.1", "SC"),
            ],
        ),
    )
    plan = AuditInput(audit_id="plan", file_url=str(workbook(tmp_path / "plan.xlsx", "Control Plan", [("零件号", "CAP-401")])))
    doc = warrant(tmp_path, f"Customer Part Number: {psw_part}", "Drawing Number: CAP-999")
    psw_file = AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path))
    group = submit(target, plan, "控制计划")
    group.by_audit_id[psw_file.audit_id] = psw_file
    group.by_doc_type["零件提交保证书"] = [psw_file]

    records = scl.required_record_fields(target, group)
    checked_proof(records, target, plan, psw_file)
    assert records.status == record_status
    coverage = scl.reciprocal_coverage(target, group)
    proof = checked_proof(coverage, target, plan, psw_file)
    assert coverage.status == coverage_status
    if coverage_status == "NG":
        point = next(point for point in proof.proof_points() if point.point_id == "own-part")
        assert {source.file_version_id for source in point.sources} >= {"plan", "W"}
        assert any(psw_part in source.excerpt for source in point.sources if source.file_version_id == "W")


def test_mismatched_psw_name_is_located_at_both_original_values_without_guessing_which_to_fix(tmp_path):
    doc = warrant(tmp_path, "Customer Part Number: X-17", "Part Name: Valve")
    plan = AuditInput(audit_id="CP", file_url=str(workbook(tmp_path / "plan.xlsx", "购买件计划", [("零件号", "X-17"), ("零件名称", "Housing"), ("工序名称", "产品特性")])))
    result = psw.clause_7(doc, submit(doc, plan, "控制计划"))
    (point,) = checked_proof(result, doc, plan).proof_points()
    assert isinstance(point, ConflictDefect) and (point.left_value, point.right_value) == ("Valve", "Housing")
    left, right = anchors(result, point)
    assert (left["file_version_id"], left["kind"], left["page"]) == ("W", "pdf_page", 1)
    assert point.left_source.excerpt.endswith("Valve")
    assert (right["file_version_id"], right["cell"]) == ("CP", "B2")


def test_repeated_warrant_part_cites_each_page_and_the_control_plan(tmp_path):
    doc = Original("W", tmp_path / "pages.pdf")
    with fitz.open() as pdf:
        for n in (1, 2):
            page = pdf.new_page()
            for i, line in enumerate(("Part Submission Warrant", f"Page {n} of 2", "Customer Part Number: Ab-12", "Part Name: Valve"), 1):
                page.insert_text((30, 28 * i), line)
        pdf.save(doc.path)
    plan = AuditInput(audit_id="CP", file_url=str(workbook(tmp_path / "plan.xlsx", "CP", [("Part No.: AB-12",), ("零件名称", "Valve"), ("工序名称", "产品特性")])))
    result = psw.clause_7(doc, submit(doc, plan, "控制计划"))
    (point,) = checked_proof(result, doc, plan).proof_points()
    assert isinstance(point, SupplyDefect) and (point.mode, point.part_number, point.found_part_number) == ("wrong_part", "Ab-12", "AB-12")
    assert {s.locator.page for s in point.sources if s.file_version_id == "W"} == {1, 2}
    assert [s.locator.cell for s in point.sources if s.file_version_id == "CP"] == ["A1"]


def test_unlocated_warrant_part_does_not_prove_a_mismatch(tmp_path, monkeypatch):
    doc = warrant(tmp_path, "Customer Part Number: A-1", "Part Name: Valve")
    plan = AuditInput(audit_id="CP", file_url=str(workbook(tmp_path / "plan.xlsx", "CP", [("零件号", "A-2"), ("零件名称", "Valve"), ("工序名称", "产品特性")])))
    sources = native_warrant.WarrantFacts.sources_for
    monkeypatch.setattr(native_warrant.WarrantFacts, "sources_for", lambda self, key: () if key == "customer_part_number" else sources(self, key))
    result = psw.clause_7(doc, submit(doc, plan, "控制计划"))
    (point,) = checked_proof(result, doc, plan).proof_points()
    assert result.status == "UNABLE" and isinstance(point, UnreadGap)


def test_split_xls_customer_part_stops_before_supplier_number(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import xlrd

    row = ("零件名称", "Valve", "客户零件号 Customer Part Number：", "Ab-", "12", "供应商零件号", "AB-12")
    sheet = SimpleNamespace(name="PSW", nrows=1, ncols=len(row), merged_cells=[], cell_value=lambda r, c: row[c], cell=lambda r, c: xlrd.sheet.Cell(xlrd.XL_CELL_TEXT, row[c]))
    monkeypatch.setattr(xlrd, "open_workbook", lambda *args, **kwargs: SimpleNamespace(nsheets=1, sheets=lambda: [sheet], datemode=0))
    doc = Original("W", tmp_path / "split.xls")
    doc.path.touch()
    plan = AuditInput(audit_id="CP", file_url=str(workbook(tmp_path / "plan.xlsx", "CP", [("零件号", "AB-12"), ("零件名称", "Valve"), ("工序名称", "产品特性")])))
    result = psw.clause_7(doc, submit(doc, plan, "控制计划"))
    (point,) = checked_proof(result, doc, plan).proof_points()
    assert isinstance(point, SupplyDefect) and "".join(point.part_number.split()) == "Ab-12"
    (source,) = (s for s in point.sources if s.file_version_id == "W")
    assert (source.locator.start, source.locator.end) == ("C1", "E1")


@pytest.mark.parametrize(
    ("clause", "key"),
    [(psw.clause_1, "safety_government_regulation"), (psw.clause_2, "substances_of_concern_reported"), (psw.clause_4, "reason_for_submission"), (psw.clause_5, "requested_submission_level")],
)
def test_form_obligation_uses_its_own_checkbox_receipt(tmp_path, monkeypatch, clause, key):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        checked = key != "reason_for_submission"
        options = [{"label": label, "checked": checked} for label in ("Level 1", "Level 2")]
        return {key: {"present": True, "bbox": [200, 300, 475, 345], "options": options}}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = clause(doc, submit(doc))
    assert result.status == "NG", result.suggestions
    point = next(p for p in checked_proof(result, doc).proof_points() if p.point_id == key)
    assert isinstance(point, ScopeDefect) and point.scope.is_complete
    assert all(loc["kind"] == "pdf_page" and loc["page"] == 1 and loc["region"] for loc in anchors(result, point))


def test_warrant_rejection_needs_both_the_yes_and_the_negative_original_not_the_first_evidence(tmp_path, monkeypatch):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        return {
            "results_area": {"present": True, "bbox": [100, 180, 990, 700]},
            "material": {"present": True, "value": "NG", "bbox": [180, 250, 580, 310]},
            "meets_requirements": {"present": True, "options": [{"label": "是", "checked": True}], "bbox": [115, 521, 620, 553]},
        }

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = psw.clause_6(doc, submit(doc))
    assert result.status == "NG"
    points = checked_proof(result, doc).proof_points()
    point = next(p for p in points if p.point_id == "conclusion:material")
    assert len({tuple(loc["region"]) for loc in anchors(result, point)}) == 2
    assert any("NG" in source.excerpt for source in point.sources)
    assert {p.point_id for p in points if isinstance(p, UnreadGap)} == {"dimensional", "appearance", "statistical"}


@pytest.mark.parametrize("meets", [True, None])
def test_unsettled_result_keeps_the_results_diagnosis_incomplete(tmp_path, monkeypatch, meets):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        rest = {"present": True, "value": "OK", "bbox": [180, 320, 580, 370]} if meets else {"present": False}
        return {
            "results_area": {"present": True, "bbox": [100, 180, 990, 700]},
            "dimensional": rest,
            "material": {"present": True, "value": "NG" if meets else "OK", "bbox": [180, 250, 580, 310]},
            "appearance": {"present": True, "value": "部分不合格", "bbox": [180, 380, 580, 430]},
            "statistical": {"present": True, "value": "OK", "bbox": [180, 440, 580, 490]},
            "meets_requirements": {"present": True, "options": [{"label": "是", "checked": True}], "bbox": [115, 521, 620, 553]},
        }

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = psw.clause_6(doc, submit(doc))
    assert result.status == "NG", result.suggestions
    unread = next(p for p in checked_proof(result, doc).proof_points() if p.point_id == "appearance")
    assert isinstance(unread, UnreadGap) and unread.sources


def test_absent_results_area_does_not_claim_its_fields_checked(tmp_path, monkeypatch):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        return {"results_area": {"present": False}}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = psw.clause_6(doc, submit(doc))
    assert result.status == "NG"
    failure, gap = checked_proof(result, doc).proof_points()
    assert isinstance(failure, ScopeDefect) and failure.point_id == "results_area"
    assert isinstance(gap, UnreadGap) and gap.point_id == "results-unchecked"


def test_missing_list_column_does_not_hide_a_missing_number_in_an_existing_column(tmp_path):
    target = Original("list", workbook(tmp_path / "mixed-layout.xlsx", "产品特殊特性清单", [("零件号", "编号", "特性名称", "分类"), ("CAP-401", None, "直径", "CC")]))
    result = scl.required_record_fields(target, submit(target))
    assert result.status == "NG"
    failure, blank = checked_proof(result, target).proof_points()
    assert isinstance(failure, ScopeDefect) and failure.point_id == "column:特性及公差"
    assert blank.kind == "target_defect" and blank.source.locator.cell == "B2"


def test_crossfile_negative_join_cites_only_compared_fields_and_rows_of_this_part(tmp_path):
    target = Original(
        "list",
        workbook(
            tmp_path / "mixed.xlsx",
            "产品特殊特性清单",
            [
                ("物料编号", "CAP-401"),
                ("零件号", "编号", "特性名称", "规格/公差", "分类"),
                ("CAP-401", 1, "壁厚", "5±0.3", "CC"),
                ("CAP-402", 2, "宽度", "1±0.1", "CC"),
                ("CAP-401", 3, "内径", "2±0.2", "CC"),
            ],
        ),
    )
    peer = AuditInput(
        audit_id="pg",
        file_url=str(
            workbook(
                tmp_path / "different.xlsx", "PGQP1", [("Part No/零件号:", "CAP-401"), ("Items/项目", "SC/特殊特性", "Measuring Equipment\n测量设备", "规格/公差"), ("宽度", "CC", "卡尺", "1±0.1")]
            )
        ),
        file_metadata={"role": "reference"},
    )
    result = scl.reciprocal_coverage(target, submit(target, peer))
    assert result.status == "NG"
    points = checked_proof(result, target, peer).proof_points()
    located = anchors(result, next(p for p in points if p.point_id.startswith("coverage:")))
    assert {(loc["start"], loc["end"]) for loc in located if loc["file_version_id"] == "list"} == {("C3", "C3"), ("D3", "D3"), ("C5", "C5"), ("D5", "D5")}
    assert {loc["cell"] for loc in located if loc["file_version_id"] == "pg"} == {"A3", "B3", "D3"}


def test_absent_customer_area_does_not_claim_its_unchecked_fields(tmp_path, monkeypatch):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        box = {"bbox": [100, 100, 400, 140]}
        return {
            "organization_area": {"present": True, **box},
            "supplier_name": {"present": True, "value": "ACME", **box},
            "customer_area": {"present": False},
            "substances_of_concern_reported": {"present": True, "options": [{"label": "Yes", "checked": True}, {"label": "No", "checked": False}], **box},
            "imds_submission": {"present": True, "value": "IMDS 123", **box},
        }

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = psw.clause_2(doc, submit(doc))
    assert result.status == "NG"
    failure, gap = checked_proof(result, doc).proof_points()
    assert isinstance(failure, ScopeDefect) and failure.point_id == "customer_area"
    assert isinstance(gap, UnreadGap) and gap.point_id == "customer_area-unchecked"


def native_warrant_doc():
    samples = Path(__file__).resolve().parents[3] / "assets/uaes/samples/F01RD0YA40_机加工壳体/测试文件/16 零件提交保证书"
    return Original("W", samples / "F-PU-206_零件提交保证书_PartSubmissionWarrant_V03.xls")


@pytest.fixture
def xls_warrant():
    return native_warrant_doc()


def test_native_xls_checkbox_receipt_keeps_its_location_and_literal_excerpt(xls_warrant):
    doc = xls_warrant
    result = psw.clause_5(doc, submit(doc))
    assert result.status == "PASS", result.suggestions
    proof = checked_proof(result, doc)
    (receipt,) = proof.cited_sources()
    assert receipt.locator.kind == "xlsx_range"


def _warrant_stream(records):
    """Synthetic BIFF8 drawing stream. Each row has an independent anchor and zero or more OBJ records."""

    def record(kind, data):
        return struct.pack("<HH", kind, len(data)) + data

    def art(kind, data, container=False):
        return struct.pack("<HHI", 15 if container else 0, kind, len(data)) + data

    stream = record(0x85, struct.pack("<IHBB", 13, 0, 1, 0) + b"W") + record(0x809, b"")
    shapes = []
    for row, _ in records:
        anchor = art(0xF010, struct.pack("<9H", 0, 1, 0, row - 1, 0, 1, 0, row, 0))
        shapes.append(art(0xF004, anchor + art(0xF011, b""), True))
    root = art(0xF002, b"".join(shapes), True)
    for i, (_, states) in enumerate(records):
        stream += record(0xEC if i == 0 else 0x3C, root[:8] + shapes[i] if i == 0 else shapes[i])
        for state in states:
            obj = record(0x15, struct.pack("<HH", 0x0B, i + 1)) + record(0x12, struct.pack("<H", state))
            stream += record(0x5D, obj)
    return stream + record(0x0A, b"")


@pytest.mark.parametrize("states", [[], [False, True]])
def test_biff_missing_or_extra_object_keeps_adjacent_options_and_independent_sections(monkeypatch, states):
    # The form has reason boxes in rows 36–40 and level boxes at 42, 44, 47, 48, 50.
    doc = native_warrant_doc()
    stream = _warrant_stream([(36, [True]), (42, [False]), (44, states), (47, [True]), (48, [False]), (50, [False])])
    drawing = native_warrant._sheet_drawing(stream, "W")
    monkeypatch.setattr(native_warrant, "sheet_shapes", lambda *_: drawing)
    fields = native_warrant.WarrantFacts(doc, submit(doc)).transcription()
    levels = fields["requested_submission_level"]["options"]
    assert [option["checked"] for option in levels] == [False, None, True, False, False]
    assert [option["cell"] for option in levels] == [(43, 3), (45, 3), (47, 3), (49, 3), (51, 3)]
    result = psw.clause_5(doc, submit(doc))
    assert result.status == "UNABLE"
    (gap,) = checked_proof(result, doc).proof_points()
    assert isinstance(gap, UnreadGap) and "复选框" in gap.reason
    from openpyxl.worksheet.cell_range import CellRange

    assert any(source.locator.kind == "xlsx_range" and "B44" in CellRange(f"{source.locator.start}:{source.locator.end}") for source in gap.sources)
    independent = psw.clause_4(doc, submit(doc))
    assert independent.status == "PASS"
    checked_proof(independent, doc)


def test_native_warrant_continued_drawing_reads_the_checked_box_after_the_boundary(monkeypatch):
    doc = native_warrant_doc()
    stream = _warrant_stream([(42, [False]), (44, [False]), (47, [True]), (48, [False]), (50, [False])])
    monkeypatch.setattr(native_warrant, "sheet_shapes", lambda *_: native_warrant._sheet_drawing(stream, "W"))
    result = psw.clause_5(doc, submit(doc))
    assert result.status == "PASS"
    checked_proof(result, doc)


def test_negative_seal_search_cites_every_sheet_even_when_it_has_no_cells(xls_warrant, monkeypatch):
    import xlrd
    from audit.checker_lib.uaes.resources.warrant import EmbeddedMarks

    def no_marks(*args, **kwargs):
        return EmbeddedMarks(seal=False, seal_text=None, handwriting=False, detail="无印章或手写笔迹")

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", no_marks)
    proof = checked_proof(psw.clause_3(xls_warrant, submit(xls_warrant)), xls_warrant)
    seal = next(p for p in proof.proof_points() if p.point_id == "ink_seal")
    with xlrd.open_workbook(xls_warrant.path) as book:
        assert {s.locator.sheet for s in seal.sources} == set(book.sheet_names())
    assert all(s.locator.kind == "xlsx_sheet" and not s.excerpt for s in seal.sources)


def test_unread_submission_reason_has_one_proof_gap(tmp_path, monkeypatch):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        return {
            "reason_for_submission": {
                "present": True,
                "bbox": [100, 100, 400, 140],
                "options": [{"label": label, "checked": None} for label in ("首次", "其它")],
            }
        }

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = psw.clause_4(doc, submit(doc))
    assert result.status == "UNABLE"
    (point,) = checked_proof(result, doc).proof_points()
    assert isinstance(point, UnreadGap) and point.point_id == "reason_for_submission"


def test_native_list_with_embedded_objects_keeps_verifiable_ranges_and_its_question():
    folder = Path(__file__).resolve().parents[3] / "assets/uaes/samples/F01RD0YA40_机加工壳体/测试文件/11 特殊特性管控清单"
    doc = Original("list", folder / "特殊特性清单.xlsx")
    header = scl.required_fields_and_marks(doc, submit(doc))
    assert header.status == "NG"
    assert any(isinstance(point, ScopeDefect) for point in checked_proof(header, doc).proof_points())

    records = scl.required_record_fields(doc, submit(doc))
    assert records.status == "UNABLE"
    proof = checked_proof(records, doc)
    (question,) = proof.fact_questions
    assert question.field == "part-rows"
    assert question.locator.kind == "xlsx_range"
    assert all(source.locator != question.locator for source in proof.cited_sources())
