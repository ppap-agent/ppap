"""Located form and cross-file requirements, rather than guesses based on the final Chinese reason."""

import fitz
import pytest
from audit.checkers.uaes.U12 import checker as scl
from audit.checkers.uaes.U17 import checker as psw
from audit.contracts import AuditInput, GroupContextInput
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


def anchors(result, point):
    assert result.evidence and all(source in result.evidence.sources for source in point.sources)
    return [{**source.locator.model_dump(mode="json"), "file_version_id": source.file_version_id} for source in point.sources]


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
    (point,) = finding.diagnostic_points
    assert point.kind == "condition_failed" and point.point_id == "part-scope"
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
        return scl.required_record_fields(target, submit(target))

    before, after = check(None), check("3±0.1")
    assert before.status == after.status == "NG"

    def cells(result):
        return {anchors(result, point)[0]["cell"] for point in result.diagnostic_points if point.kind == "missing_required_field"}

    assert cells(before) == {"B2", "D2"}
    assert cells(after) == {"B2"}


def warrant(tmp_path, *lines):
    path = tmp_path / "alternate.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        for i, text in enumerate(("Part Submission Warrant", *lines), 1):
            page.insert_text((30, 28 * i), text)
        pdf.save(path)
    return Original("W", path)


def test_mismatched_psw_name_is_located_at_both_original_values_without_guessing_which_to_fix(tmp_path):
    doc = warrant(tmp_path, "Customer Part Number: X-17", "Part Name: Valve")
    plan = AuditInput(audit_id="CP", file_url=str(workbook(tmp_path / "plan.xlsx", "购买件计划", [("零件号", "X-17"), ("零件名称", "Housing"), ("工序名称", "产品特性")])))
    result = psw.clause_7(doc, submit(doc, plan, "控制计划"))
    (point,) = result.diagnostic_points
    assert point.kind == "mismatch" and (point.expected, point.actual) == ("Valve", "Housing")
    left, right = anchors(result, point)
    assert (left["file_version_id"], left["kind"], left["page"]) == ("W", "pdf_page", 1)
    assert point.sources[0].excerpt.endswith("Valve")
    assert (right["file_version_id"], right["cell"]) == ("CP", "B2")
    assert result.diagnostic_complete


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
    point = next(p for p in result.diagnostic_points if p.point_id == key)
    assert point.kind == "condition_failed"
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
    point = next(p for p in result.diagnostic_points if p.point_id == "conclusion:material")
    assert len({tuple(loc["region"]) for loc in anchors(result, point)}) == 2
    assert any("NG" in source.excerpt for source in point.sources)
    assert not result.diagnostic_complete  # Other results are still unread.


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
    unread = next(p for p in result.diagnostic_points if p.point_id == "appearance")
    assert unread.kind == "unread" and unread.sources
    assert not result.diagnostic_complete  # Whether the appearance result is a rejection was not settled.


@pytest.mark.parametrize(("clause", "key"), [(psw.clause_3, "supplier_authorized_signature"), (psw.clause_6, "results_area")])
def test_absent_section_failure_does_not_claim_its_independent_requirements_checked(tmp_path, monkeypatch, clause, key):
    doc = warrant(tmp_path)

    def transcribe(image, prompt, schema, subject, **kwargs):
        return {key: {"present": False}}

    monkeypatch.setattr("audit.checker_lib.uaes.warrant.transcribe_field", transcribe)
    result = clause(doc, submit(doc))
    assert result.status == "NG" and not result.diagnostic_complete
    assert [point.point_id for point in result.diagnostic_points] == [key]


def test_missing_list_column_does_not_claim_row_contents_checked(tmp_path):
    target = Original("list", workbook(tmp_path / "mixed-layout.xlsx", "产品特殊特性清单", [("零件号", "编号", "特性名称", "分类"), ("CAP-401", None, "直径", "CC")]))
    result = scl.required_record_fields(target, submit(target))
    assert result.status == "NG" and not result.diagnostic_complete
    assert [point.point_id for point in result.diagnostic_points] == ["column:特性及公差"]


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
    assert result.status == "NG" and not result.diagnostic_complete
    located = anchors(result, next(p for p in result.diagnostic_points if p.point_id.startswith("coverage:")))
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
    assert result.status == "NG" and not result.diagnostic_complete
    assert [point.point_id for point in result.diagnostic_points] == ["customer_area"]
