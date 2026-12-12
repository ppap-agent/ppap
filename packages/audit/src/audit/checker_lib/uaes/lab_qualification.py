"""Read deadline, accreditation marks and report identities from UAES laboratory certificates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from documents.files.text_rows import pdf_page_text, scanned_pages
from documents.original import Original
from documents.pdf import PdfSpec
from documents.table.address import ref

from audit.checker_lib.source_facts import MissingFact, UnknownFact
from audit.checker_lib.uaes.evidence import add_sources, original_evidence
from audit.checker_lib.uaes.native import NativeFacts
from audit.checker_lib.uaes.resources import combine
from audit.clauses import ClauseReadError, UnreadableOriginal
from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.engine.checkers.excel_field_evidence import native_cell_evidence
from audit.engine.rule_engine import RuleContext
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.tools.read import FormInputError, evidence_source, labelled_values, retain_source, table_view, worksheets


@dataclass(frozen=True)
class CertificateDeadline:
    deadline: date | None
    evidence: AuditEvidence
    scope: RuleContext | None = None
    conversion_gap: str = ""
    absent: bool = False
    reason: str = ""
    questions: tuple[FactQuestion, ...] = ()
    evaluation: BooleanFactEvaluation | None = None
    field_observed: bool = False
    deadline_sources: tuple[EvidenceSource, ...] = ()


def _word_deadline(doc: Original, aliases: tuple[str, ...]) -> CertificateDeadline:
    sources: list[EvidenceSource] = []

    def witness(locator, value, version):
        source = evidence_source(version, locator, value)
        retain_source(sources, source)

    try:
        value = NativeFacts(str(doc.path), doc.file_version_id, witness).field(aliases, field="lab.deadline")
    except UnknownFact as exc:
        return CertificateDeadline(None, original_evidence("docx", sources), reason=str(exc), questions=tuple(exc.questions), evaluation=exc.evaluation)
    except MissingFact as exc:
        return CertificateDeadline(None, original_evidence("docx", sources), absent=True, reason=str(exc))
    except Exception as exc:
        raise ClauseReadError("原件读取或检查执行失败，尚未取得业务结论。", original_evidence("docx", sources), priority="P0") from exc
    evidence = original_evidence("docx", sources)
    deadline = normalize_excel_date(value)
    if deadline is None:
        return CertificateDeadline(None, evidence, reason="认可证书的截止日期未能可靠识别，需人工复核。", field_observed=True)
    return CertificateDeadline(
        deadline,
        evidence,
        deadline_sources=tuple(source for source in sources if source.excerpt.strip() == value or any(source.excerpt.rstrip().endswith(separator + value) for separator in (":", "：", ": ", "： "))),
    )


def read_deadline(doc: Original, *, aliases: tuple[str, ...], layout: PdfSpec, bounds: tuple[int, int]) -> CertificateDeadline:
    suffix = doc.path.suffix.lower()[1:]
    if suffix == "docx":
        return _word_deadline(doc, aliases)
    rows, columns = bounds
    evidence = original_evidence(suffix, ())
    try:
        with table_view(doc, layout) as (book, conversion, gap):
            scope = RuleContext(None, book, combine(), str(doc.path), file_version_id=doc.file_version_id)
            if book is not None:
                scope.bind_workbook(book, doc.file_version_id)
            if scanned_pages(doc.path):
                return CertificateDeadline(None, conversion or evidence, scope, reason="证书原件是扫描页面（没有文字层），检查程序不读取扫描件，需人工复核。")
            values = []
            dated_sources: list[tuple[str, EvidenceSource]] = []
            for sheet in worksheets(scope) if book is not None else ():

                def cite(cell, value):
                    locator = {"kind": "xlsx_cell", "sheet": sheet.title, "cell": ref(cell.row_index, cell.col_index)}
                    dated_sources.append((value, evidence_source(doc.file_version_id, locator, cell.value())))

                values.extend(labelled_values(sheet, aliases, rows=min(sheet.ws.max_row, rows), columns=min(sheet.ws.max_column, columns), witness=cite if suffix != "pdf" else None))
            if suffix != "pdf":
                evidence = native_cell_evidence(scope, str(doc.path)) or evidence
            else:
                evidence = conversion or evidence
                labels = "|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))
                pattern = re.compile(rf"(?:{labels})\s*[:：]?\s*(\d{{4}}\s*[-/.年]\s*\d{{1,2}}\s*[-/.月]\s*\d{{1,2}})")
                observed = []
                for page, text in enumerate(pdf_page_text(str(doc.path)), 1):
                    for match in pattern.finditer(text):
                        values.append(re.sub(r"\s", "", match.group(1)))
                        observed.append(evidence_source(doc.file_version_id, {"kind": "pdf_page", "page": page}, match.group()))
                        dated_sources.append((values[-1], observed[-1]))
                evidence = add_sources(evidence, observed)
    except (FormInputError, OSError, RuntimeError, ValueError) as exc:
        carrier = "PDF" if suffix == "pdf" else "Excel"
        raise UnreadableOriginal(f"无法读取{carrier}原件，未取得审核结论。", evidence) from exc
    dates = {day for value in values if (day := normalize_excel_date(value)) is not None}
    if len(dates) == 1:
        deadline = dates.pop()
        anchors = tuple(source for raw, source in dated_sources if normalize_excel_date(raw) == deadline)
        return CertificateDeadline(deadline, add_sources(evidence, anchors), scope, gap, deadline_sources=anchors)
    if dates:
        reason = f"原件写有多个截止日期（{'、'.join(sorted(map(str, dates)))}），尚不能确定证书截止日期，需人工复核。"
    else:
        detail = f"（读到“{'、'.join(map(str, values))}”）" if values else ""
        reason = f"认可证书的截止日期未能可靠识别{detail}，需人工复核。"
    return CertificateDeadline(None, evidence, scope, reason=reason, field_observed=bool(values))
