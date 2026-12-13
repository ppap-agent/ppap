"""An incomplete companion is visible, but cannot veto an independent, located existence witness."""

from agent.mapping import checker_response
from agent.protocol import ExecuteRequest, FrozenFile
from audit.checker_lib.uaes.capability import DRAWING, combine
from audit.checker_lib.uaes.evidence import OriginalReads
from audit.checker_lib.uaes.tables import TableFacts
from audit.contracts import AuditEvidence, AuditResultItem, EvidenceDiagnostic, EvidenceSource, proof_result_fields
from audit.engine.rule_engine import RuleContext
from audit.kernel.table_receipts import finish_table
from audit.models import ExcelCell, PdfPage
from audit.proofs import ClauseProof, Met
from audit.tools.audit_ir import SourceCoverage
from documents.original import Original
from openpyxl import Workbook


def test_related_page_gap_does_not_undo_a_verified_existential_witness(tmp_path):
    path = tmp_path / "original.xlsx"
    wb = Workbook()
    wb.active.append(["有效见证"])
    wb.save(path)
    try:
        doc = Original("primary", path)
        scope = RuleContext(None, wb, combine(DRAWING), str(path), file_version_id=doc.file_version_id)
        source = OriginalReads(doc)
        source.record({"kind": "xlsx_cell", "sheet": wb.active.title, "cell": "A1"}, wb.active["A1"].value)
        facts = TableFacts(scope, source, "", None, {})
        receipt = AuditEvidence(
            required="structure",
            used="none",
            source_format="pdf",
            prepared_format="pdf",
            sources=(EvidenceSource(kind="structure", file_version_id="other", locator=PdfPage(page=2)),),
            diagnostics=(EvidenceDiagnostic(code="page_location_failed", stage="structure", severity="error", message="第2页未读到。"),),
        )
        facts.related_reads.append(SourceCoverage("other", "附件.pdf", "原件定位或转换未完成", receipt))
        witness = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=ExcelCell(sheet=wb.active.title, cell="A1"), excerpt=str(wb.active["A1"].value))
        prepared = finish_table(facts, ClauseProof(outcomes=(Met(witnesses=(witness,), summary="至少一份原件中已读到明确见证"),)))

        body = {"rules": [{"id": "A", "category": "存在性", "rule_to_check": "至少有一个见证"}]}
        primary = FrozenFile(file_version_id="primary", file_id="doc", role="target", filename="original.xlsx", sha256="a" * 64, rule_version_id="r", rule_body=body)
        other = FrozenFile(file_version_id="other", file_id="attachment", role="reference", filename="附件.pdf", sha256="b" * 64)
        result = AuditResultItem(
            clause_id="A", classification="存在性", item="存在性", priority="P0", **proof_result_fields(prepared.proof, source_format="xlsx", clause_id="A", prepared=prepared.evidence)
        )
        assert result.status == "PASS" and result.evidence.diagnostics[-1].blocks_pass is False
        projected = checker_response(
            ExecuteRequest(protocol_revision="test", round_id="round", files=[primary, other], executor="ppap-checker-core", executor_revision="rev", job_id="j"), [(primary, [result])]
        )
        assert projected.findings[0].status == "PASS"
        semantic = projected.findings[0].locator["semantic"]
        assert "evidence_incomplete" not in semantic
        assert semantic["diagnostics"][-1]["blocks_pass"] is False
        assert any(item.code == "page_location_failed" for item in result.evidence.diagnostics)
    finally:
        wb.close()
