"""Real checker results retain their scope and evidence through Agent projection."""

from pathlib import Path

import pytest
from audit.checker_lib.nio.excel_agent import ExcelAgent, rule
from audit.contracts import AuditInput, RuleInput
from audit.engine.rule_engine.context import RuleContext
from audit.kinds import PpapDocumentType
from openpyxl import Workbook


def rule_input(*items: tuple[str, str]) -> RuleInput:
    return RuleInput(
        rule_id="confirmed-clauses",
        type=PpapDocumentType.PROCESS_FLOW_CHART.get_type_name(),
        rules=[{"id": clause_id, "category": category, "rule_to_check": category} for clause_id, category in items],
    )


def test_truncated_cell_reads_remain_visible_but_are_not_a_complete_location(tmp_path: Path) -> None:
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.engine.rule_engine.context import MAX_CELL_READS

    class WideAudit(ExcelAgent):
        DOC_TYPE = PpapDocumentType.PROCESS_FLOW_CHART
        CLAUSE_BOUND_CHECKS = True
        EXPECTED_RULE_CATEGORIES = ("范围",)

        @rule("范围", clause_id="A")
        def rule_1(self, ctx: RuleContext) -> tuple[str, str]:
            ctx.record_execution()
            for row in range(1, MAX_CELL_READS + 3):
                ctx.note_cell("过程流程图", row, 1, file_version_id="version-1")
            return "PASS", "已检查可见行"

    path = tmp_path / "target.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "过程流程图"
    for row in range(1, MAX_CELL_READS + 3):
        sheet.cell(row, 1, f"r{row}")
    workbook.save(path)
    workbook.close()
    agent = WideAudit(
        AuditInput(audit_id="version-1", file_url=str(path), file_metadata={"file_version_id": "version-1"}),
        rule_input(("A", "范围")),
    )
    try:
        result = agent.check(0)
    finally:
        agent.close()

    assert result is not None
    assert result.status == "PASS"
    assert result.evidence is not None
    assert len(result.evidence.sources) == MAX_CELL_READS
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
    assert len(response.findings[0].locator["semantic"]["sources"]) == MAX_CELL_READS


def test_a_finished_scan_with_no_rows_does_not_pass_without_an_explicit_empty_scope(tmp_path: Path) -> None:
    from audit.engine.rule_engine.fluent import Table

    class EmptyScanAudit(ExcelAgent):
        DOC_TYPE = PpapDocumentType.PROCESS_FLOW_CHART
        CLAUSE_BOUND_CHECKS = True

        @rule("空表", clause_id="EMPTY")
        def empty(self, ctx: RuleContext) -> tuple[str, str]:
            ctx.record_execution()
            section = Table(ctx).sheet("过程流程图").section("过程流程主数据区")
            rows = list(section.rows_from(section.columns("工序名称")))
            assert rows == []
            return "PASS", "没有工序也通过"

        @rule("写明空范围", clause_id="STATED")
        def stated(self, ctx: RuleContext) -> tuple[str, str]:
            ctx.record_execution()
            ctx.record_empty_scope("NA", "规则写明没有工序时不适用")
            section = Table(ctx).sheet("过程流程图").section("过程流程主数据区")
            list(section.rows_from(section.columns("工序名称")))
            return "PASS", "方法末尾通过"

    path = tmp_path / "empty.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "过程流程图"
    sheet.append(["工序号", "工序名称", "操作描述"])
    workbook.save(path)
    workbook.close()
    agent = EmptyScanAudit(
        AuditInput(audit_id="target", file_url=str(path)),
        rule_input(("EMPTY", "空表"), ("STATED", "写明空范围")),
    )
    try:
        results = [check.check() for check in agent.checks or ()]
    finally:
        agent.close()

    by_id = {result.clause_id: result for result in results}
    assert by_id["EMPTY"].status == "ERR"
    assert by_id["EMPTY"].empty_scope_basis is None
    assert "空范围不能判为通过" in by_id["EMPTY"].suggestions
    assert (by_id["STATED"].status, by_id["STATED"].suggestions) == ("NA", "规则写明没有工序时不适用")
    assert by_id["STATED"].empty_scope_basis == "规则写明没有工序时不适用"

    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile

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
        [(frozen, [by_id["STATED"]])],
    )
    assert response.findings[0].status == "NA"
    assert response.findings[0].locator["semantic"]["empty_scope_basis"] == "规则写明没有工序时不适用"
    assert response.findings[0].locator["semantic"]["scope"] == {"total": 0, "checked": 0, "unknown": 0}
    counted = by_id["STATED"].model_copy(update={"checks_performed": 4, "scope": None})
    counted_response = checker_response(
        ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1"),
        [(frozen, [counted])],
    )
    assert "scope" not in counted_response.findings[0].locator["semantic"]


def test_clause_projects_every_distinct_related_document_obligation(tmp_path: Path) -> None:
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.clauses import Verdict, clause, ng
    from audit.contracts import GroupContextInput
    from audit.tools.audit_diagnostics import missing_document
    from documents.original import Original

    first = missing_document("测量报告", part_number="A")
    second = missing_document("测量报告", part_number="B")

    @clause("A")
    def missing_reports(doc: Original, batch: GroupContextInput) -> Verdict:
        return ng("两个零件各缺一个报告。", None, diagnostic_points=(first, second), diagnostic_complete=True)

    result = missing_reports(Original("version-1", tmp_path / "target.xlsx"))
    assert result.status == "NG"
    assert [point.part_number for point in result.diagnostic_points if point.kind == "missing_document"] == ["A", "B"]
    body = {"rules": [{"id": "A", "category": "独立补件", "rule_to_check": "每个零件均须有报告"}]}
    frozen = FrozenFile(file_version_id="version-1", file_id="file-1", role="target", filename="target.xlsx", sha256="a" * 64, rule_version_id="rule-1", rule_body=body)
    request = ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1")
    response = checker_response(request, [(frozen, [result])])
    finding = response.findings[0]
    assert finding.status == "NG"
    points = finding.locator["semantic"]["diagnostic_points"]
    assert [(point["part_number"], point["checked_versions"]) for point in points] == [("A", ["version-1"]), ("B", ["version-1"])]


def test_citations_do_not_repair_a_known_zero_assertion_pass() -> None:
    from agent.mapping import unproven_pass

    assert unproven_pass("PASS", 100, None, "只读了原件", assertions=0) == "零断言不能判为通过。"
    assert unproven_pass("PASS", 100, None, "旧入口未提供独立断言计数") is None
    assert unproven_pass("PASS", 0, "规则明确了空范围", "原件确实没有项目", assertions=0) is None


def test_typed_field_finding_requires_a_cited_target_location():
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.contracts import AuditEvidence, AuditResultItem, MissingFieldPoint
    from audit.tools.read import evidence_source

    body = {"rule_profile": "v3", "type": PpapDocumentType.PROCESS_FLOW_CHART.get_type_name(), "rules": [{"id": "A", "category": "范围", "rule_to_check": "填写期限"}]}
    target = FrozenFile(file_version_id="target", file_id="file-1", role="target", filename="target.xlsx", sha256="a" * 64, rule_version_id="rule-1", rule_body=body)
    reference = FrozenFile(file_version_id="reference", file_id="file-2", role="reference", filename="reference.xlsx", sha256="b" * 64)
    request = ExecuteRequest(protocol_revision="test", round_id="round-1", files=[target, reference], executor="ppap-checker-core", executor_revision="rev", job_id="job-1")
    location = {"kind": "xlsx_cell", "sheet": "封面", "cell": "A9"}
    cited = evidence_source("target", location, "偏差认可")
    wrong_target = evidence_source("reference", location, "偏差认可")
    not_cited = evidence_source("target", {**location, "cell": "A10"}, "偏差认可")
    result = AuditResultItem(
        classification="范围",
        item="填写期限",
        priority="P1",
        status="NG",
        suggestions="未填写期限。",
        clause_id="A",
        evidence=AuditEvidence(required="structure", used="structure", source_format="xlsx", prepared_format="xlsx", sources=(cited, wrong_target)),
    )

    for anchor in (cited, wrong_target, not_cited):
        checked = result.model_copy(update={"diagnostic_points": (MissingFieldPoint(point_id="deadline", field="期限", sources=(anchor,)),)})
        finding = checker_response(request, [(target, [checked])]).findings[0]
        assert finding.status == "NG" and finding.locator is not None
        semantic = finding.locator["semantic"]
        if anchor == cited:
            assert semantic["diagnostic_points"][0]["sources"][0]["locator"] == location
        else:
            assert not any(point["kind"] == "missing_required_field" for point in semantic.get("diagnostic_points", ()))


def test_point_projection_refuses_unbound_evidence_duplicate_ids_and_unproven_field_actions():
    from agent.mapping import _checked_diagnostic_points
    from audit.contracts import BlockedByPoint, MissingFieldPoint, RuleUnderspecifiedPoint
    from audit.tools.read import evidence_source

    location = {"kind": "xlsx_cell", "sheet": "计划", "cell": "A9"}
    bound = evidence_source("file-1", location, "原值")
    outside = evidence_source("other", location, "原值")
    facts = {"file-1": ("file.xlsx", "target"), "other": ("other.xlsx", "reference")}
    public = {"file_version_id": "file-1", "filename": "file.xlsx", "role": "target", "kind": "structure", "locator": location, "excerpt": "原值"}

    field = MissingFieldPoint(point_id="part", field="零件号", sources=(bound,))
    blocked = BlockedByPoint(point_id="select", dependency_clause_id="MSA:1", dependency_point_id="part", sources=(bound,))
    kwargs = {"target_version": "file-1", "cited": [public], "file_facts": facts, "frozen_sha256": {}}
    assert _checked_diagnostic_points((field,), status="NG", **kwargs)[0]["sources"] == [public]
    assert _checked_diagnostic_points((blocked,), status="UNABLE", **kwargs)[0]["dependency_clause_id"] == "MSA:1"
    assert not _checked_diagnostic_points((field,), status="UNABLE", **kwargs)
    assert not _checked_diagnostic_points((field, field), status="NG", **kwargs)
    unclear = RuleUnderspecifiedPoint(point_id="scope", rule_quote="范围内", question="是否包括复测？", sources=(bound,))
    assert not _checked_diagnostic_points((unclear,), status="UNABLE", rule_text="核对全部", **kwargs)
    assert _checked_diagnostic_points((unclear,), status="UNABLE", rule_text="核对范围内全部", **kwargs)
    assert not _checked_diagnostic_points((field.model_copy(update={"sources": (outside,)}),), status="NG", **kwargs)


def test_run_projector_keeps_located_sibling_and_sanitizes_reader_metadata():
    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.contracts import AuditEvidence, AuditResultItem, ConditionFailedPoint, EvidenceSource
    from audit.models import PdfPage

    receipt = EvidenceSource(
        file_version_id="version-1",
        kind="visual",
        locator=PdfPage(page=2, region=(1, 2, 30, 40)),
        excerpt="已读印迹不符合",
    )
    unsupported = EvidenceSource(file_version_id="outside", kind="structure", locator=PdfPage(page=3))
    points = tuple(
        ConditionFailedPoint(point_id=point_id, requirement="要求实质标记", observation="实质条件未满足", sources=(source,))
        for point_id, source in [("standalone", receipt), ("unpublishable", unsupported)]
    )
    result = AuditResultItem(
        clause_id="A",
        classification="范围",
        item="范围",
        priority="P0",
        status="NG",
        suggestions="两项分别核实",
        evidence=AuditEvidence(required="visual", used="visual", source_format="pdf", prepared_format="pdf", sources=(receipt, unsupported)),
        diagnostic_points=points,
        diagnostic_complete=True,
    )
    frozen = FrozenFile(
        file_version_id="version-1",
        file_id="file-1",
        role="target",
        filename="target.pdf",
        sha256="a" * 64,
        rule_version_id="rule-1",
        rule_body={"rules": [{"id": "A", "category": "范围", "rule_to_check": "要求实质标记"}]},
    )
    response = checker_response(
        ExecuteRequest(protocol_revision="test", round_id="round-1", files=[frozen], executor="ppap-checker-core", executor_revision="rev", job_id="job-1"),
        [(frozen, [result])],
    )
    finding = response.findings[0]
    assert finding.status == "NG" and finding.suggestions == "两项分别核实"
    semantic = finding.locator["semantic"]
    assert not semantic["diagnostic_complete"]
    point, gap = semantic["diagnostic_points"]
    assert gap["kind"] == "diagnostic_unavailable"
    assert point["point_id"] == "standalone"
    assert point["sources"][0]["locator"] == {"kind": "pdf_page", "page": 2, "region": [1, 2, 30, 40]}


def test_actual_wrong_photo_carrier_reaches_remediation_with_original_header_location(tmp_path):
    from hashlib import sha256

    from agent.mapping import checker_response
    from agent.protocol import ExecuteRequest, FrozenFile
    from audit.checker_core import FrozenInput, FrozenTarget, RuleBinding, validate_results
    from audit.checkers.uaes.U13.checker import clause_1
    from documents.diagnostic_actions import project_diagnostic_actions
    from documents.location import location_label
    from documents.original import Original
    from PIL import Image

    path = tmp_path / "原件照片.jpg"
    Image.new("L", (3, 5)).save(path, format="GIF")
    digest = sha256(path.read_bytes()).hexdigest()
    version = "round-photo"
    rules = {"rules": [{"id": "PHOTO:1", "category": "样品照片", "rule_to_check": "提交的生产件样品照片文件必须为图片格式（jpg／jpeg／png／bmp／tif／tiff）；文件属于图片格式时通过，否则不通过。"}]}
    raw = clause_1(Original(version, path))
    frozen = FrozenInput(version, digest, "target", path.name)
    target = FrozenTarget(version, "rule-1", "photo", "a" * 64, rules, RuleBinding("photo", "b" * 64, {"PHOTO:1": "checker:clause_1"}, "c" * 64))
    findings = validate_results([raw], inputs=[frozen], target=target)["findings"]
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
def test_frozen_run_and_public_projection(tmp_path, extension, mutation):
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
    program = f"""
from audit.clauses import clause
from audit.contracts import EvidenceSource
from audit.proofs import ClauseProof, InSetExpect, NonEmptyExpect, TargetDefect, Violated

@clause("L02:1")
def check(doc, batch):
    source = EvidenceSource(file_version_id={version!r}, kind="structure", locator={address!r}, excerpt={excerpt!r})
    expect = InSetExpect(allowed=("accepted",)) if {bool(excerpt)!r} else NonEmptyExpect()
    return ClauseProof(outcomes=(Violated(defect=TargetDefect(
        point_id="result", field="结果", source=source, actual={excerpt!r}, expect=expect, rule_quote={quote!r}
    )),))
"""
    files = {"checker.py": program.encode()}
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
        assert result["diagnostic_points"] == semantic["diagnostic_points"] == [{"kind": "execution_failed", "point_id": "execution", "sources": []}]


def test_layout_extractors_integrate_with_proof_checker_in_frozen_run(tmp_path):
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

    program = f"""
from openpyxl import load_workbook
from audit.clauses import clause
from audit.proofs import proof_all
from audit.tools.audit_ir import check_in_set, check_non_empty
from audit.tools.layout_extractors import ColumnBindSpec, FieldBindSpec, bind_fields, scan_detail_rows

@clause("L02:1")
def check(doc, batch):
    wb = load_workbook(doc.path, data_only=True)
    ws = wb["封面"]
    fields, _ = bind_fields(
        ws,
        {{
            "part": FieldBindSpec(aliases=("零件号",)),
            "state": FieldBindSpec(aliases=("状态",)),
            "note": FieldBindSpec(aliases=("备注",), directions=("inline",)),
        }},
        file_version_id=doc.file_version_id,
    )
    rows, _, r_scope = scan_detail_rows(
        ws,
        file_version_id=doc.file_version_id,
        columns={{"c1": ColumnBindSpec(aliases=("列1",), exact=True)}},
        required_columns=("c1",),
    )
    assert len(rows) == 145
    return proof_all(
        check_non_empty(fields["part"], point_id="part", field="零件号", rule_quote={rule_text!r}),
        check_in_set(fields["state"], point_id="state", field="状态", allowed=("正式",), rule_quote={rule_text!r}),
        check_non_empty(fields["note"], point_id="note", field="备注", rule_quote={rule_text!r}),
        scope=r_scope,
    )
"""
    files = {"checker.py": program.encode()}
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
