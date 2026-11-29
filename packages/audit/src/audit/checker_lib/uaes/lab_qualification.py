"""Read deadline, accreditation marks and report identities from UAES laboratory certificates."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from documents.files.text_rows import pdf_page_text, scanned_pages
from documents.original import Original

from audit.checker_lib.source_facts import MissingFact, UnknownFact
from audit.checker_lib.uaes.evidence import add_sources, original_evidence
from audit.checker_lib.uaes.native import NativeFacts
from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS, combine
from audit.clauses import ClauseReadError, UnreadableOriginal
from audit.contracts import AuditEvidence, EvidenceSource
from audit.engine.checkers.date_utils import normalize_excel_date
from audit.engine.checkers.excel_field_evidence import native_cell_evidence
from audit.engine.rule_engine import RuleContext, Sheet
from audit.fact_questions import BooleanFactEvaluation, FactQuestion
from audit.tools.read import FormInputError, evidence_source, labelled_values, retain_source, table_view

LAB_DEADLINE = ("截止日期", "有效期至", "有效期截止日期", "证书有效期至")
LAB_REPORT_NAMES = ("试验报告", "验证报告", "DVR", "DV报告", "PV报告")

HOLDER = ("实验室名称", "被认可机构名称", "被认可机构", "Name of laboratory", "Laboratory Name", "Name of conformity assessment body")
ISSUER = ("出具实验室", "出具实验室名称", "检测实验室名称", "检测机构", "报告签发机构", "Issuing Laboratory", "Testing Laboratory", "实验室名称", "Laboratory Name")
ISSUE_DATE = ("签发日期", "报告日期", "发布日期", "批准日期", "Date of issue", "Issue date", "Report date")


MARKS = {
    "cnas": "CNAS（含中国合格评定国家认可委员会全称）",
    "dakks": "DAkkS（含 Deutsche Akkreditierungsstelle）",
    "a2la": "A2LA",
    "ukas": "UKAS",
    "ilac_mra": "ILAC-MRA互认标志（不是单独的ILAC字样）",
    "other": "其他机构的认可标识，原件同时明确说明该签发机构是ILAC互认成员；成员资格无法从证书确认时返回未知，不靠常识猜",
}


FIELDS = {
    "issuer_seal": "证书上盖有发证机关（认可机构）的印章；只有文字“印章/盖章”或空白不算。",
    "iso17025": "原件明确以ISO/IEC 17025认可本证书所列实验室，而非引用试验方法、其他机构资质、未取得或待申请的认可。",
    "lab_name": "原件写明本证书实际认可的实验室名称且可读。空栏、占位词、客户名称或发证机关名称不能代替。",
    **{key: f"原件上是本证书为所列实验室实际签发的认可标识或等效签发字样：{label}。否定、示例、申请、无关机构的标识均不算。" for key, label in MARKS.items()},
}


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

    @property
    def priority(self) -> str:
        return "P0" if self.scope is None else "P1"


def _word_deadline(doc: Original) -> CertificateDeadline:
    sources: list[EvidenceSource] = []

    def witness(locator, value, version):
        source = evidence_source(version, locator, value)
        retain_source(sources, source)

    try:
        value = NativeFacts(str(doc.path), doc.file_version_id, witness).field(LAB_DEADLINE)
    except UnknownFact as exc:
        return CertificateDeadline(None, original_evidence("docx", sources), reason=str(exc), questions=tuple(exc.questions), evaluation=exc.evaluation)
    except MissingFact as exc:
        return CertificateDeadline(None, original_evidence("docx", sources), absent=True, reason=str(exc))
    except Exception as exc:
        raise ClauseReadError("原件读取或检查执行失败，尚未取得业务结论。", original_evidence("docx", sources), priority="P0") from exc
    evidence = original_evidence("docx", sources)
    deadline = normalize_excel_date(value)
    if deadline is None:
        return CertificateDeadline(None, evidence, reason="认可证书的截止日期未能可靠识别，需人工复核。")
    return CertificateDeadline(deadline, evidence)


def read_deadline(doc: Original) -> CertificateDeadline:
    suffix = doc.path.suffix.lower()[1:]
    if suffix == "docx":
        return _word_deadline(doc)
    evidence = original_evidence(suffix, ())
    try:
        with table_view(doc, PER_PAGE) as (book, conversion, gap):
            scope = RuleContext(None, book, combine(), str(doc.path), file_version_id=doc.file_version_id)
            if book is not None:
                scope.bind_workbook(book, doc.file_version_id)
            if scanned_pages(doc.path):
                return CertificateDeadline(None, conversion or evidence, scope, reason="证书原件是扫描页面（没有文字层），检查程序不读取扫描件，需人工复核。")
            values = []
            for ws in book.worksheets if book else ():
                values.extend(labelled_values(Sheet(scope, ws), LAB_DEADLINE, rows=min(ws.max_row, WHOLE_SHEET_ROWS), columns=min(ws.max_column, WHOLE_SHEET_COLS)))
            if suffix != "pdf":
                evidence = native_cell_evidence(scope, str(doc.path)) or evidence
            else:
                evidence = conversion or evidence
                labels = "|".join(map(re.escape, sorted(LAB_DEADLINE, key=len, reverse=True)))
                pattern = re.compile(rf"(?:{labels})\s*[:：]?\s*(\d{{4}}\s*[-/.年]\s*\d{{1,2}}\s*[-/.月]\s*\d{{1,2}})")
                observed = []
                for page, text in enumerate(pdf_page_text(str(doc.path)), 1):
                    for match in pattern.finditer(text):
                        values.append(re.sub(r"\s", "", match.group(1)))
                        observed.append(evidence_source(doc.file_version_id, {"kind": "pdf_page", "page": page}, match.group()))
                evidence = add_sources(evidence, observed, scope=scope)
    except (FormInputError, OSError, RuntimeError, ValueError) as exc:
        carrier = "PDF" if suffix == "pdf" else "Excel"
        raise UnreadableOriginal(f"无法读取{carrier}原件，未取得审核结论。", evidence) from exc
    dates = {day for value in values if (day := normalize_excel_date(value)) is not None}
    if len(dates) == 1:
        return CertificateDeadline(dates.pop(), evidence, scope, gap)
    if dates:
        reason = f"原件写有多个截止日期（{'、'.join(sorted(map(str, dates)))}），尚不能确定证书截止日期，需人工复核。"
    else:
        detail = f"（读到“{'、'.join(map(str, values))}”）" if values else ""
        reason = f"认可证书的截止日期未能可靠识别{detail}，需人工复核。"
    return CertificateDeadline(None, evidence, scope, reason=reason)
