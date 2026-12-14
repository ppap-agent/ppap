"""Real checker results retain their scope and evidence through Agent projection."""

from pathlib import Path

import pytest
from audit.kinds import PpapDocumentType
from openpyxl import Workbook


def _project(identifier, read, doc):
    from audit.clauses import PreparedProof
    from audit.contracts import AuditResultItem, GroupContextInput, proof_result_fields

    observed = read(doc, GroupContextInput())
    prepared = observed if isinstance(observed, PreparedProof) else PreparedProof(observed)
    fields = proof_result_fields(prepared.proof, source_format=doc.path.suffix.lower().lstrip("."), clause_id=identifier, prepared=prepared.evidence)
    return AuditResultItem(clause_id=identifier, classification="规则审核", item="规则审核", priority="P0", **fields)


def test_truncated_cell_reads_remain_visible_but_are_not_a_complete_location(tmp_path: Path) -> None:
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.clauses import PreparedProof
    from audit.contracts import AuditEvidence, EvidenceDiagnostic, EvidenceSource, GroupContextInput
    from audit.models import ExcelCell
    from audit.proofs import ClauseProof, Met
    from documents.original import Original

    max_cell_reads = 100

    def check_wide(doc: Original, batch: GroupContextInput) -> PreparedProof:
        del batch
        sources = tuple(
            EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="过程流程图", cell=f"A{row}"), excerpt=f"r{row}") for row in range(1, max_cell_reads + 1)
        )
        return PreparedProof(
            proof=ClauseProof(outcomes=(Met(witnesses=sources, summary="已检查可见行"),)),
            evidence=AuditEvidence(
                required="structure",
                used="structure",
                source_format="xlsx",
                prepared_format="xlsx",
                sources=sources,
                diagnostics=(EvidenceDiagnostic(code="read_locations_truncated", stage="evaluation", severity="warning", message="引用定位已截断"),),
            ),
        )

    path = tmp_path / "target.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "过程流程图"
    for row in range(1, max_cell_reads + 3):
        sheet.cell(row, 1, f"r{row}")
    workbook.save(path)
    workbook.close()
    result = _project("A", check_wide, Original("version-1", path))

    assert result.status == "PASS"
    assert result.evidence is not None
    assert len(result.evidence.sources) == max_cell_reads
    assert result.evidence.diagnostics[0].severity == "warning"
    assert result.evidence.diagnostics[0].code == "read_locations_truncated"
    body = {"rule_profile": "v3", "type": PpapDocumentType.PROCESS_FLOW_CHART.get_type_name(), "rules": [{"id": "A", "category": "范围", "rule_to_check": "范围"}]}
    frozen = FrozenFile(
        file_version_id="version-1",
        file_id="file-1",
        role="target",
        filename="target.xlsx",
        sha256="a" * 64,
        rule_version_id="rule-1",
        rule_body=body,
    )
    response = checker_response(
        ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1"),
        [(frozen, [result])],
    )

    assert response.coverage.locator_gap is True
    assert response.findings[0].status == "PASS"
    assert response.findings[0].locator["semantic"]["evidence_incomplete"] is True
    assert len(response.findings[0].locator["semantic"]["sources"]) == max_cell_reads


def test_a_finished_scan_with_no_rows_does_not_pass_without_an_explicit_empty_scope(tmp_path: Path) -> None:
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.contracts import EvidenceSource, GroupContextInput
    from audit.models import ExcelCell
    from audit.proofs import ClauseProof, Met, NotApplicable, ReadScope
    from documents.original import Original
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ClauseProof(outcomes=(Met(witnesses=()),))

    def stated(doc: Original, batch: GroupContextInput) -> ClauseProof:
        del batch
        header = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet="过程流程图", cell="A1"), excerpt="工序号")
        return ClauseProof(
            outcomes=(NotApplicable(basis="规则写明没有工序时不适用", witnesses=(header,)),),
            scope=ReadScope(total=0, checked=0, empty_basis="规则写明没有工序时不适用", searched_sources=(header,)),
        )

    path = tmp_path / "empty.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "过程流程图"
    sheet.append(["工序号", "工序名称", "操作描述"])
    workbook.save(path)
    workbook.close()
    stated_result = _project("STATED", stated, Original("version-1", path))

    assert stated_result.status == "NA" and "规则写明没有工序时不适用" in stated_result.suggestions
    assert stated_result.empty_scope_basis == "规则写明没有工序时不适用"

    body = {"rules": [{"id": "STATED", "category": "写明空范围", "rule_to_check": "规则写明没有工序时不适用"}]}
    frozen = FrozenFile(
        file_version_id="version-1",
        file_id="file-1",
        role="target",
        filename="empty.xlsx",
        sha256="a" * 64,
        rule_version_id="rule-1",
        rule_body=body,
    )
    response = checker_response(
        ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1"),
        [(frozen, [stated_result])],
    )
    assert response.findings[0].status == "NA"
    assert response.findings[0].locator["semantic"]["empty_scope_basis"] == "规则写明没有工序时不适用"
    assert response.findings[0].locator["semantic"]["scope"] == {"total": 0, "checked": 0, "unknown": 0}
    counted = stated_result.model_copy(update={"checks_performed": 4, "scope": None})
    counted_response = checker_response(
        ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1"),
        [(frozen, [counted])],
    )
    assert "scope" not in counted_response.findings[0].locator["semantic"]


def test_clause_projects_every_distinct_related_document_obligation(tmp_path: Path) -> None:
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.contracts import GroupContextInput
    from audit.proofs import ClauseProof, SupplyDefect, Violated
    from documents.original import Original

    def missing_reports(doc: Original, batch: GroupContextInput) -> ClauseProof:
        return ClauseProof(
            outcomes=tuple(
                Violated(defect=SupplyDefect(point_id=f"document:测量报告:{part}", mode="missing", document="测量报告", part_number=part, checked_versions=(doc.file_version_id,)))
                for part in ("A", "B")
            )
        )

    result = _project("A", missing_reports, Original("version-1", tmp_path / "target.xlsx"))
    assert result.status == "NG"
    assert result.proof is not None
    assert [point.part_number for point in result.proof.proof_points() if point.kind == "supply_defect"] == ["A", "B"]
    body = {"rules": [{"id": "A", "category": "独立补件", "rule_to_check": "每个零件均须有报告"}]}
    frozen = FrozenFile(file_version_id="version-1", file_id="file-1", role="target", filename="target.xlsx", sha256="a" * 64, rule_version_id="rule-1", rule_body=body)
    request = ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1")
    response = checker_response(request, [(frozen, [result])])
    finding = response.findings[0]
    assert finding.status == "NG"
    points = finding.locator["semantic"]["proof_points"]
    assert [(point["part_number"], point["checked_versions"]) for point in points] == [("A", ["version-1"]), ("B", ["version-1"])]


def test_actual_wrong_photo_carrier_reaches_remediation_with_original_header_location(tmp_path):
    from hashlib import sha256

    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.checker_core import FrozenInput, FrozenTarget, RuleBinding, proof_text_reader, validate_results
    from audit.checkers.uaes.U13.checker import clause_1
    from audit.contracts import AuditInput, GroupContextInput
    from audit.customer_leaves import leaf_rules
    from documents.diagnostic_actions import project_diagnostic_actions
    from documents.location import location_label
    from documents.original import Original
    from PIL import Image

    path = tmp_path / "原件照片.jpg"
    Image.new("L", (3, 5)).save(path, format="GIF")
    digest = sha256(path.read_bytes()).hexdigest()
    version = "round-photo"
    rules = leaf_rules("UAES", "U13")
    group = GroupContextInput(by_audit_id={version: AuditInput(audit_id=version, file_url=str(path))})
    raw = clause_1(Original(version, path))
    frozen = FrozenInput(version, digest, "target", path.name)
    target = FrozenTarget(version, "rule-1", "photo", "a" * 64, rules, RuleBinding("photo", "b" * 64, {"PHOTO:1": "checker:clause_1"}, "c" * 64))
    findings = validate_results([raw], inputs=[frozen], target=target, text_reader=proof_text_reader({version: path}, group=group), clause_field_criteria={"PHOTO:1": clause_1.obligations})["findings"]
    published = FrozenFile(file_version_id=version, file_id="file-photo", role="target", filename=path.name, sha256=digest, rule_version_id="rule-1", rule_body=rules)
    response = checker_response(
        ExecuteRequest(protocol_revision="test", round_id="round-1", files=[published], executor="ppap-checker-core", executor_revision="rev", job_id="job-1"),
        [(published, findings)],
    )
    finding = response.findings[0].model_dump()
    evidence = finding["locator"]["semantic"]["sources"]
    assert finding["status"] == "NG"
    assert (locator := evidence[0]["locator"]) == {"kind": "file_version", "bytes": "0-15"}
    assert location_label(locator).startswith("文件头")
    (action,) = project_diagnostic_actions({"finding": finding, "evidence": evidence}, visible_file_ids={version}, target_file_version_id=version)
    assert action["action_kind"] == "verify" and "GIF" in action["instruction"]


def _frozen_proof_original(tmp_path, extension):
    import fitz
    from audit.models import ExcelCell, PdfBlock, WordParagraph
    from docx import Document
    from openpyxl import Workbook

    path = tmp_path / f"original.{extension}"
    if extension == "xlsx":
        book = Workbook()
        book.active["A1"] = "genuine"
        book.save(path)
        book.close()
        locator = ExcelCell(sheet="Sheet", cell="A1")
    elif extension == "docx":
        document = Document()
        document.add_paragraph("genuine")
        document.save(path)
        locator = WordParagraph(paragraph=1)
    else:
        with fitz.open() as document:
            document.new_page().insert_text((30, 30), "genuine")
            document.save(path)
        locator = PdfBlock(page=1, block=1)
    return path.read_bytes(), locator


@pytest.mark.parametrize(
    ("extension", "mutation"),
    [
        ("xlsx", None),
        ("docx", None),
        ("pdf", None),
        ("xlsx", "excerpt"),
        ("docx", "excerpt"),
        ("pdf", "excerpt"),
        ("xlsx", "blank"),
        ("xlsx", "quote"),
        ("xlsx", "invented_version"),
        ("xlsx", "reference_as_target"),
        ("xlsx", "cell_outside_original"),
    ],
)
def test_frozen_run_and_public_projection(stage_reads, tmp_path, extension, mutation):
    from hashlib import sha256

    from agent.execution.audit_runtime import run_audit
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest

    rule_text = "结果必须填写有效值。"
    original, locator = _frozen_proof_original(tmp_path, extension)
    excerpt = "genuine" if mutation != "excerpt" else "forged"
    if mutation == "blank":
        excerpt = ""
    version = {"invented_version": "outside-round", "reference_as_target": "reference"}.get(mutation, "target")
    quote = "篡改条文" if mutation == "quote" else rule_text
    address = locator.model_dump(mode="json") if mutation != "cell_outside_original" else {"kind": "xlsx_cell", "sheet": "Sheet", "cell": "C50"}
    from audit.contracts import EvidenceSource
    from audit.proofs import ClauseProof, InSetExpect, NonEmptyExpect, TargetDefect, Violated

    def check(doc, batch, requirement):
        source = EvidenceSource(file_version_id=version, kind="structure", locator=address, excerpt=excerpt)
        expect = InSetExpect(allowed=("accepted",)) if bool(excerpt) else NonEmptyExpect()
        return ClauseProof(outcomes=(Violated(defect=TargetDefect(point_id="result", field="结果", source=source, actual=excerpt, expect=expect, rule_quote=quote)),))

    program = stage_reads(check)
    files = {"checker.py": program}
    digest = checker_digest(files)
    sources = {"target": original, "reference": original}
    inputs = tuple(FrozenInput(key, sha256(value).hexdigest(), key, f"{key}.{extension}") for key, value in sources.items())
    rule_body = {"rules": [{"id": "L02:1", "category": "结果", "rule_to_check": rule_text}]}
    binding = RuleBinding("suite", digest, {"L02:1": "checker:check"})
    target = FrozenTarget("target", "revision", "suite", "a" * 64, rule_body, binding)
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, (target,), "runtime", "library", {}, round_id="round")
    (result,) = run_audit(snapshot, sources, {digest: files})["findings"]
    target_file, reference = [
        FrozenFile(
            file_version_id=item.file_version_id,
            file_id=item.file_version_id,
            role=item.role,
            filename=item.filename,
            sha256=item.sha256,
            rule_version_id="revision" if item.role == "target" else None,
            rule_body=rule_body if item.role == "target" else None,
        )
        for item in inputs
    ]
    spec = ExecuteRequest(protocol_revision="test", round_id="round", files=[target_file, reference], executor="ppap-checker-core", executor_revision="rev", job_id="job")
    (finding,) = checker_response(spec, [(target_file, [result])]).findings
    semantic = finding.locator["semantic"]
    if mutation is None:
        assert result["status"] == finding.status == "NG"
        assert semantic["diagnostic_schema_version"] == "2"
        assert semantic["clause_proof"] == result["proof"]
        assert semantic["proof_points"] == [result["proof"]["outcomes"][0]["defect"]]
        assert semantic["sources"][0]["excerpt"] == "genuine"
        assert "diagnostic_points" not in semantic
    else:
        assert result["status"] == finding.status == "ERR"
        assert result.get("proof") is None
        assert "clause_proof" not in semantic
        assert finding.suggestions == "检查程序产出的证明未通过宿主核验。"
        from documents.diagnostic_actions import project_diagnostic_actions

        assert semantic["diagnostic_schema_version"] == "2" and "diagnostic_points" not in semantic
        (action,) = project_diagnostic_actions({"finding": finding.model_dump(), "evidence": []}, visible_file_ids={"target"}, target_file_version_id="target")
        assert (action["kind"], action["action_kind"], action["sources"]) == ("execution_failed", "reread", [])


def test_layout_extractors_integrate_with_proof_checker_in_frozen_run(stage_reads, tmp_path):
    from hashlib import sha256

    from agent.execution.audit_runtime import run_audit
    from audit.checker_core import ExecutionSnapshot, FrozenInput, FrozenTarget, RuleBinding, checker_digest
    from openpyxl import Workbook

    rule_text = "结果必须填写有效值。"
    book = Workbook()
    ws = book.active
    ws.title = "封面"
    ws["A1"] = "零件号"
    ws["A2"] = "状态：草稿\n备注："
    for r in range(4, 150):
        for c in range(1, 32):
            ws.cell(r, c, "x" if r > 4 else f"列{c}")
    xlsx_path = tmp_path / "form.xlsx"
    book.save(xlsx_path)
    book.close()
    raw = xlsx_path.read_bytes()

    from audit.proofs import InSetExpect, NonEmptyExpect, proof_all
    from audit.tools.audit_ir import check_scalar
    from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec, bind_fields, scan_detail_rows
    from openpyxl import load_workbook

    def check(doc, batch, requirement):
        wb = load_workbook(doc.path, data_only=True)
        ws = wb["封面"]
        fields, _ = bind_fields(
            ws,
            {
                "part": FieldBindSpec(aliases=("零件号",)),
                "state": FieldBindSpec(aliases=("状态",)),
                "note": FieldBindSpec(aliases=("备注",), directions=("inline",)),
            },
            file_version_id=doc.file_version_id,
        )
        rows, _, r_scope = scan_detail_rows(
            ws,
            file_version_id=doc.file_version_id,
            columns={"c1": ColumnBindSpec(aliases=("列1",), exact=True)},
            required_columns=("c1",),
        )
        assert len(rows) == 145
        return proof_all(
            check_scalar(fields["part"], NonEmptyExpect(), point_id="part", field="零件号", rule_quote=rule_text),
            check_scalar(fields["state"], InSetExpect(allowed=("正式",)), point_id="state", field="状态", rule_quote=rule_text),
            check_scalar(fields["note"], NonEmptyExpect(), point_id="note", field="备注", rule_quote=rule_text),
            scope=r_scope,
        )

    program = stage_reads(check)
    files = {"checker.py": program}
    digest = checker_digest(files)
    sources = {"target": raw}
    inputs = (FrozenInput("target", sha256(raw).hexdigest(), "target", "target.xlsx"),)
    rule_body = {"rules": [{"id": "L02:1", "category": "封面", "rule_to_check": rule_text}]}
    target = FrozenTarget("target", "revision", "suite", "a" * 64, rule_body, RuleBinding("suite", digest, {"L02:1": "checker:check"}))
    snapshot = ExecutionSnapshot("tenant", "initiator", inputs, (target,), "runtime", "library", {}, round_id="round")
    (result,) = run_audit(snapshot, sources, {digest: files})["findings"]
    assert result["status"] == "NG"
    assert result["proof"]["outcomes"][0]["defect"]["point_id"] == "part"
    assert len(result["proof"]["outcomes"]) == 3


def test_finished_scan_scope_bounds_checked_rows_but_not_unknown_facts():
    from types import SimpleNamespace

    from agent.mapping import _finished_scan_scope

    assert _finished_scan_scope(SimpleNamespace(scope={"total": 1, "checked": 1, "unknown": 2})) == {"total": 1, "checked": 1, "unknown": 2}
    assert _finished_scan_scope(SimpleNamespace(scope={"total": 1, "checked": 2, "unknown": 0})) is None
