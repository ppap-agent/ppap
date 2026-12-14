"""Exercise all six checks against Word and Excel originals and the actual PSW fields."""

import pytest
from audit.checker_core import ProofChecker
from audit.checkers.uaes.U15.checker import clause_1
from audit.contracts import AuditInput, GroupContextInput
from audit.evidence import resolve
from audit.presets import preset_rule
from audit.proofs import ClauseProof, EqualsExpect, ScopeDefect, TargetDefect, UnreadGap
from documents.original import Original
from docx import Document
from openpyxl import Workbook


def verified(result, target, **peers):
    proof = result.proof
    assert isinstance(proof, ClauseProof)
    assert proof.status == result.status
    assert proof.cited_sources() == result.evidence.sources
    rule_text = next(clause.text for clause in preset_rule("UAES", "U15").clauses if clause.id == result.clause_id)

    originals = {version: Original(version, path).snapshot for version, path in {target.name: target, **peers}.items()}

    def original_text(version, locator):
        observed = resolve(originals[version], locator)
        return "\n".join(observed.values) if observed.known else None

    checked = ProofChecker.check_evidence(proof, target_version=target.name, allowed_versions={target.name, *peers}, rule_text=rule_text, text_reader=original_text)
    assert checked.ok, checked.errors
    return proof


@pytest.fixture(params=["docx", "xlsx"])
def form(request, tmp_path):
    def save(name, rows):
        path = tmp_path / f"{name}.{request.param}"
        if request.param == "xlsx":
            book = Workbook()
            for row in rows:
                book.active.append(row)
            book.save(path)
            book.close()
        else:
            doc = Document()
            for row in rows:
                doc.add_paragraph("：".join(row))
            doc.save(path)
        return path

    return save


def signs(monkeypatch, values, *, located=True, bound_role="all"):
    def observe(item, fields, witness, **kwargs):
        if located:
            for row, role in enumerate(fields, 5):
                area = {"kind": "docx_paragraph", "paragraph": row} if item.file_url.endswith(".docx") else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": f"A{row}"}
                if bound_role == "all" or role == bound_role:
                    area.update(fact=role, coverage="complete", observed_value=values.get(role, True))
                witness(area, f"UAES {role}签署区", visual=True)
        return {field: values.get(field, True) for field in fields}

    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", observe)


def rows(pick="☑通过 □未通过", *, flow="流程結束 / 流 程 完 成", roles=("工艺", "质量")):
    return [["流转记录"], [flow], ["试装结论", pick], ["检验结论", "☑合格 □不合格"], *[[role + "工程师签字"] for role in roles], ["试装零件号", "AB-1"]]


def check(form, original, reference="ＡＢ１"):
    psw = form("PSW", [["客户零件号", reference]])
    batch = GroupContextInput(by_doc_type={"零件提交保证书": [AuditInput(audit_id="psw-version", file_url=str(psw))]})
    target = form("试装单", original)
    result = clause_1(target, batch)
    verified(result, target, **{"psw-version": psw})
    return result


def test_all_six_requirements_have_original_witnesses(form, monkeypatch):
    signs(monkeypatch, {})
    item = check(form, rows())
    assert item.status == "PASS"
    assert "检验结论勾选“合格”" in item.suggestions and all(f"UAES侧{role}栏已签署" in item.suggestions for role in ("工艺", "质量"))
    assert item.checks_performed == len(item.evidence.sources)
    assert any(s.kind == "visual" for s in item.evidence.sources)
    sources = {(s.file_version_id, s.excerpt) for s in item.evidence.sources}
    assert any(version == "psw-version" and "ＡＢ１" in excerpt for version, excerpt in sources)
    assert any(version != "psw-version" and "AB-1" in excerpt for version, excerpt in sources)


def test_a_proved_selection_failure_stops_further_reads(form, monkeypatch):
    read: list[str] = []
    monkeypatch.setattr("audit.checker_lib.visual_facts.read_original_visual_facts", lambda item, fields, witness, **kwargs: read.append(item.file_url) or {})
    result = check(form, rows("□通过 ☑未通过", roles=("工艺", "质量", "项目")), reference="ab1")
    assert result.status == "NG" and "勾选的是“未通过”" in result.suggestions
    points = {point.point_id: point for point in result.proof.proof_points()}
    assert isinstance(points["selection:试装结论"], ScopeDefect)
    # Neither the UAES signatures nor the PSW part number are read after the proved failure.
    assert not read and "part-number" not in points and "零件号不一致" not in result.suggestions
    assert all(s.file_version_id != "psw-version" for s in result.evidence.sources)


@pytest.mark.parametrize("bound", [True, False])
def test_an_unsigned_role_needs_a_located_visual_fact(form, monkeypatch, bound):
    signs(monkeypatch, {"工艺": False, "项目": None}, bound_role="工艺" if bound else None)
    result = check(form, rows(roles=("工艺", "质量", "项目")), reference="ab1" if bound else "ＡＢ１")
    assert result.status == ("NG" if bound else "UNABLE")
    points = {point.point_id: point for point in result.proof.proof_points()}
    assert isinstance(points["signature:工艺"], ScopeDefect if bound else UnreadGap)
    assert isinstance(points["signature:项目"], UnreadGap)
    assert "part-number" not in points
    assert any(s.file_version_id == "psw-version" for s in result.evidence.sources) == (not bound)


def test_only_the_located_unread_signature_can_be_confirmed(form, monkeypatch):
    signs(monkeypatch, {"质量": None})
    item = check(form, rows())
    assert item.status == "UNABLE"
    (q,) = item.proof.fact_questions
    assert q.field == "signature:质量" and q.answer_type == "boolean"
    assert q.when_false.sources[0].locator == q.locator
    assert getattr(q.locator, "cell", None) == "A6" or getattr(q.locator, "paragraph", None) == 6
    assert item.proof.fact_evaluation.facts == {q.field: None}

    signs(monkeypatch, {}, bound_role="工艺")
    ambiguous = check(form, rows())
    assert ambiguous.status == "UNABLE" and not ambiguous.proof.fact_questions
    assert [p.point_id for p in ambiguous.proof.proof_points()] == ["signature:质量"]


def test_part_number_mismatch_uses_the_psw_as_authority(form, monkeypatch):
    signs(monkeypatch, {})
    result = check(form, rows(), reference="ab1")
    assert result.status == "NG"
    (point,) = result.proof.proof_points()
    assert isinstance(point, TargetDefect)
    assert point.point_id == "part-number" and point.actual == "AB-1"
    assert isinstance(point.expect, EqualsExpect)
    assert point.expect.authority_role == "PSW客户零件号"
    assert point.expect.authority_source.file_version_id == "psw-version"
    assert point.expect.authority_value == "ab1"


def test_both_boxes_and_missing_mark_have_distinct_outcomes(form, monkeypatch):
    signs(monkeypatch, {})
    assert check(form, rows("☑通过 ☑未通过")).status == "UNABLE"
    assert check(form, rows("□通过 □未通过")).status == "NG"


def test_missing_sections_on_fully_readable_blank_form(form):
    path = form("空表", [["试装单"]])
    result = clause_1(path)
    verified(result, path)
    assert result.status == "NG"
    assert all(term in result.suggestions for term in ("流转记录", "签字栏")) and "基准" not in result.suggestions
    # The routing area was not identified, so its flow states were never read and are not claimed absent.
    assert "流程结束" not in result.suggestions and "section:流转记录" not in {point.point_id for point in result.proof.proof_points()}
    # The conclusion areas were not identified either, so their choice marks were never read.
    assert not {"selection:试装结论", "selection:检验结论"} & {point.point_id for point in result.proof.proof_points()}
    assert "的勾选" not in result.suggestions
    assert result.evidence.sources


def test_other_sections_cannot_prove_flow_completion(form, monkeypatch):
    signs(monkeypatch, {})
    result = check(form, [*rows(flow="流程已开始"), ["备注", "流程结束、流程完成"]])
    assert result.status == "NG" and "流转记录中的" in result.suggestions


def test_visual_answer_without_a_witness_leaves_signatures_unverified(form, monkeypatch):
    signs(monkeypatch, {}, located=False)
    assert check(form, rows()).status == "UNABLE"


def test_supplier_signature_fields_do_not_count_as_customer_signatures(form, monkeypatch):
    signs(monkeypatch, {})
    original = rows(roles=())
    original = [*original[:4], ["供应商签字"], ["工艺工程师签字"], ["质量工程师签字"], *original[4:]]
    assert check(form, original).status == "NG"


def test_unavailable_second_psw_cannot_establish_a_unique_basis(form, monkeypatch):
    signs(monkeypatch, {})
    psw = form("PSW", [["客户零件号", "AB1"]])
    batch = GroupContextInput(by_doc_type={"零件提交保证书": [AuditInput(audit_id="psw", file_url=str(psw))]}, unavailable_files={"unread-psw": "PSW"})
    result = clause_1(form("试装单", rows()), batch)
    assert result.status == "UNABLE" and "无法读取" in result.suggestions
    assert any(s.file_version_id == "psw" for s in result.evidence.sources)


def test_unrelated_later_checkbox_cannot_sign_an_empty_conclusion(form, monkeypatch):
    signs(monkeypatch, {})
    original = rows()
    original[2:3] = [["试装结论"], ["备注"], ["☑通过 □未通过"]]
    result = check(form, original)
    assert result.status == "NG" and "试装结论”的勾选" in result.suggestions


@pytest.mark.parametrize("field", [[["1.试装结论☑通过 □未通过"]], [["（1）试装结论"], ["☑通过 □未通过"]]])
def test_numbered_and_inline_options_on_the_original(form, monkeypatch, field):
    signs(monkeypatch, {})
    original = rows()
    original[2:3] = field
    assert check(form, original).status == "PASS"


def test_instruction_example_is_not_a_selected_conclusion(form, monkeypatch):
    signs(monkeypatch, {})
    original = rows()
    original[2] = ["试装结论：例如☑通过 □未通过"]
    assert check(form, original).status == "NG"


@pytest.mark.parametrize(("identities", "other", "expected"), [([], ["x"], None), (["a", "b"], ["b"], None), (["a"], ["a", "A"], None), (["a", "a"], ["b"], False), (["b"], ["b"], True)])
def test_equality_requires_unique_keys_on_both_sides(identities, other, expected):
    from audit.tools.compare import same_unique

    assert same_unique(identities, other, key=str.strip) is expected


def test_same_round_part_evidence_cannot_come_from_a_different_role_or_type(form, monkeypatch):
    signs(monkeypatch, {})
    actual = form("真实PSW", [["供应商零件号", "AB1"]])
    other_type = form("其他文件", [["客户零件号", "AB1"]])
    batch = GroupContextInput(
        by_doc_type={
            "零件提交保证书": [AuditInput(audit_id="psw-supplier-field", file_url=str(actual))],
            "图纸": [AuditInput(audit_id="other-type", file_url=str(other_type))],
        }
    )
    result = clause_1(form("本轮试装单", rows()), batch)
    assert result.status == "UNABLE" and "读取客户零件号" in result.suggestions
    assert all(source.file_version_id != "other-type" for source in result.evidence.sources)


def test_one_matching_psw_cannot_hide_conflicting_same_role_in_another(form, monkeypatch):
    signs(monkeypatch, {})
    batch = GroupContextInput(
        by_doc_type={"零件提交保证书": [AuditInput(audit_id=f"basis-{index}", file_url=str(form(f"PSW-{index}", [["客户零件号", identity]]))) for index, identity in enumerate(("ＡＢ１", "AB_1"))]}
    )
    result = clause_1(form("本轮试装单", rows()), batch)
    assert result.status == "UNABLE" and "不能确定唯一" in result.suggestions
    assert {"basis-0", "basis-1"} <= {source.file_version_id for source in result.evidence.sources}


@pytest.mark.parametrize(("number", "status"), [("AB-1", "PASS"), ("AB-2", "NG")])
def test_psw_pdf_part_uses_its_native_value_cell(form, monkeypatch, tmp_path, native_table_pdf, number, status):
    from audit.models import PdfCell

    signs(monkeypatch, {})
    psw = tmp_path / "PSW.pdf"
    native_table_pdf(psw, [["PSW", ""], ["客户零件号", number]])
    batch = GroupContextInput(by_doc_type={"PSW": [AuditInput(audit_id="psw-version", file_url=str(psw))]})
    target = form("试装单", rows())
    result = clause_1(target, batch)
    assert result.status == status
    proof = verified(result, target, **{"psw-version": psw})
    assert any(s.file_version_id == "psw-version" and s.excerpt == number and s.locator == PdfCell(page=1, row=2, column=2) for s in proof.cited_sources())


def test_inline_labelled_psw_cell_passes_host_proof_verification(form, monkeypatch):
    from audit.checker_core import ScalarObservation, proof_text_reader, review_observations
    from audit.proofs import ConflictDefect, TargetDefect

    signs(monkeypatch, {})
    psw = form("PSW", [["客户零件号：AB-2"]])
    batch = GroupContextInput(by_doc_type={"零件提交保证书": [AuditInput(audit_id="psw-inline", file_url=str(psw))]})
    target = form("试装单", rows())
    result = clause_1(target, batch)
    assert result.status == "NG"
    proof = verified(result, target, **{"psw-inline": psw})
    assert any(isinstance(point, (ConflictDefect, TargetDefect)) and point.point_id == "part-number" for point in proof.proof_points())

    # Inline-labelled target cell with exact peer cell carries inline_label so Deep review can re-evaluate it.
    from audit.models import ExcelCell

    exact_psw = form("PSW-Exact", [["客户零件号", "AB-2"]])
    inline_rows = [row if row != ["试装零件号", "AB-1"] else ["试装零件号：AB-1"] for row in rows()]
    inline_target = form("试装单-内联", inline_rows)
    exact_batch = GroupContextInput(by_doc_type={"零件提交保证书": [AuditInput(audit_id="psw-exact", file_url=str(exact_psw))]})
    inline_result = clause_1(inline_target, exact_batch)
    inline_proof = verified(inline_result, inline_target, **{"psw-exact": exact_psw})
    (defect,) = [p for p in inline_proof.proof_points() if isinstance(p, TargetDefect) and p.point_id == "part-number"]
    assert defect.inline_label == "试装零件号"
    if isinstance(defect.source.locator, ExcelCell):
        reader = proof_text_reader({inline_target.name: inline_target, "psw-exact": exact_psw})
        reviewed = review_observations(inline_proof, [ScalarObservation(point_id="part-number", excerpt=defect.source.excerpt)], reader)
        assert reviewed.status == "NG"
