"""Fixed document checks consume located observations, never model verdicts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import fitz

from audit.contracts import AuditEvidence, AuditResultItem, EvidenceDiagnostic, EvidenceSource

_FIXTURE_FIELDS = {
    "fixture_list_present": "原件中是否存在检具清单的实际表格，不以目录或附件名称代替。",
    "fixture_report_present": "原件中是否存在检具认可报告的实际表格，不以目录或附件名称代替。",
    "fixture_numbered_cells_filled": (
        "检具清单及认可报告中，全部有序号的行，除备注列外的必填单元格是否都有可见内容。"
        "斜杠/、NA、N/A是占位空值；零件号、字母数字连字符、姓名和日期是内容。不检查无序号的空白预留行。"
        "只有所有相关表格完整可读才能返回true，明确空格可返回false，模糊或范围不全返回null。"
    ),
    "fixture_attachments_present": "检具认可报告内是否存在实际的所附文件/附件状态勾选区域。",
    "fixture_attachment_choices_readable": "所附文件区域全部适用附件的状态选项是否清楚且能唯一确定实际选择；未选择、模糊或多选冲突返回null。",
    "fixture_negative_attachment_selected": "所附文件中是否有实际勾选不合格或未完成；不能用未勾选的选项印刷文字代替。只有全部附件状态完整可读才能确认false。",
    "fixture_conclusion_present": "对应附件状态的结论区域是否填写了可见内容；完整可见但空白为false，不可读为null。",
}


def _observe(agent: Any, fields: dict[str, str], operation: str) -> tuple[dict[str, Any], AuditEvidence]:
    from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
    from audit.tools.read import evidence_source

    sources: list[EvidenceSource] = []

    def witness(locator: dict[str, Any], excerpt: str, *, visual: bool = False) -> None:
        source = evidence_source(agent.audit_file.audit_id, locator, excerpt, visual=visual)
        if source not in sources:
            sources.append(source)

    cache = getattr(agent, "_visual_fact_cache", None)
    if cache is None:
        cache = agent._visual_fact_cache = {}
    with fitz.open(Path(agent.audit_file.file_url)) as document:
        pages = tuple(range(1, len(document) + 1))
    facts = read_original_pdf_visual_facts(agent.audit_file, fields, witness, operation=operation, cache=cache, source_pages=pages)
    kinds = {source.kind for source in sources}
    evidence = AuditEvidence(
        required="structure_or_visual",
        used="both" if len(kinds) == 2 else next(iter(kinds), "none"),
        source_format="pdf",
        prepared_format="pdf",
        sources=tuple(sources),
    )
    return facts, evidence


def _result(agent: Any, index: int, status: str, message: str, evidence: AuditEvidence | None = None) -> AuditResultItem:
    rule = agent.get_rule_by_index(index) or {}
    return AuditResultItem(
        classification=rule.get("category") or "原件图形检查",
        item=rule.get("rule_to_check") or f"规则{index + 1}",
        priority=rule.get("priority") or "P0",
        status=status,
        suggestions=message,
        evidence=evidence,
    )


def _failure(agent: Any, index: int, exc: Exception) -> AuditResultItem:
    from audit.engine.rule_engine import ReadAbort
    from audit.tools.visual import VisualFactsUnavailable

    unavailable = isinstance(exc, VisualFactsUnavailable) or (isinstance(exc, ReadAbort) and str(exc.status) == "UNABLE")
    status = "UNABLE" if unavailable else "ERR"
    message = "相关原件图形事实尚不能确认，请核对原件。" if unavailable else "原件图形读取发生技术错误，未作业务判断。"
    evidence = AuditEvidence(
        required="visual",
        used="none",
        source_format="pdf",
        prepared_format="pdf",
        diagnostics=(EvidenceDiagnostic(code="visual.fact_unconfirmed" if unavailable else "visual.runtime_error", stage="visual", severity="warning" if unavailable else "error", message=message),),
    )
    return _result(agent, index, status, message, evidence)


def fixture_visual_check(agent: Any, index: int, *, attachments: bool) -> AuditResultItem:
    try:
        with fitz.open(agent.audit_file.file_url) as document:
            native_complete = bool(len(document)) and all(
                not page.get_image_info() and not page.get_drawings() and not list(page.annots() or ()) and not list(page.widgets() or ()) for page in document
            )
            text = "\n".join(page.get_text() for page in document)
        if native_complete:
            required = ("检具认可报告", "所附文件") if attachments else ("检具清单", "检具认可报告")
            missing = [title for title in required if title not in text]
            if missing:
                return _result(agent, index, "NG", "缺少必要部分: " + "、".join(missing))
        facts, evidence = _observe(agent, _FIXTURE_FIELDS, "fixture_original_facts")
    except Exception as exc:
        return _failure(agent, index, exc)
    if not attachments:
        values = [facts.get(key) for key in ("fixture_list_present", "fixture_report_present", "fixture_numbered_cells_filled")]
        status = "NG" if False in values else "PASS" if all(value is True for value in values) else "UNABLE"
        message = {"PASS": "检具清单及认可报告所需内容已填写。", "NG": "原件明确缺少所需表格或编号行的非备注字段未填写。", "UNABLE": "无法完整确认检具表格及编号行的填写情况。"}[status]
    else:
        report, section = facts.get("fixture_report_present"), facts.get("fixture_attachments_present")
        readable = facts.get("fixture_attachment_choices_readable")
        negative, conclusion = facts.get("fixture_negative_attachment_selected"), facts.get("fixture_conclusion_present")
        if report is False or section is False:
            status, message = "NG", "原件明确缺少检具认可报告或所附文件区域。"
        elif negative is True and conclusion is False:
            status, message = "NG", "附件勾选了不合格或未完成，但对应结论未填写。"
        elif report is True and section is True and readable is True and (negative is False or (negative is True and conclusion is True)):
            status, message = "PASS", "附件状态与对应结论满足条款。"
        else:
            status, message = "UNABLE", "无法完整确认附件实际勾选及对应结论。"
    return _result(agent, index, status, message, evidence)
