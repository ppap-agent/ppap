"""UAES measurement comparison report."""

from audit.checker_lib.uaes.evidence import add_sources, original_evidence
from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources.measurement_comparison import FIELDS, FORMATS, SIGNERS, TITLE
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import ClauseReadError, PreparedProof, UnreadableOriginal, clause
from audit.contracts import EvidenceSource, GroupContextInput
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.audit_diagnostics import visual_field_defect, visual_witnesses
from audit.tools.locate import form_labels
from audit.tools.read import FormInputError
from documents.original import Original

_SIGNOFF_QUOTE = "文件必须包含测量比较报告；该报告底部必须有“供应商”“UAES 技术中心”“UAES 测量部门”“UAES 供应商质量开发工程师”四个字段，且四个对应区域均有签字。缺报告、缺字段或任一签字缺失均不通过。"
_SEAL_QUOTE = "供应商侧签署区除签字外还须加盖供应商有效印章。"


def _read(sources: tuple[EvidenceSource, ...]) -> ReadScope:
    return ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...]) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _defect(
    point_id: str,
    requirement: str,
    observation: str,
    quote: str,
    sources: tuple[EvidenceSource, ...],
    fallback: tuple[EvidenceSource, ...] = (),
) -> Violated | Undetermined:
    """A located absence is a defect; one without a located witness is only an open reading."""
    if not sources:
        return _gap(point_id, requirement, observation + "，但缺少可定位的原件依据，需人工复核", fallback)
    return Violated(defect=ScopeDefect(point_id=point_id, requirement=requirement, observation=observation, rule_quote=quote, scope=_read(sources), sources=sources))


@clause("MCMP:1", title="测量比较报告四方签字与供应商印章", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> PreparedProof:
    try:
        labels = form_labels(doc, TITLE, SIGNERS, layout=PER_PAGE, rows=WHOLE_SHEET_ROWS, columns=WHOLE_SHEET_COLS)
    except FormInputError as exc:
        suffix = doc.path.suffix.lower()[1:]
        carrier = "PDF" if suffix == "pdf" else "Excel"
        raise UnreadableOriginal(f"无法读取{carrier}原件，未取得审核结论。", original_evidence(suffix, ())) from exc
    except Exception as exc:
        if doc.path.suffix.lower() == ".docx":
            raise ClauseReadError("原件读取或检查执行失败，尚未取得业务结论。", original_evidence("docx", ()), priority="P0") from exc
        raise

    evidence = original_evidence(doc.path.suffix[1:].lower(), labels.sources)
    if labels.conversion:
        evidence = add_sources(labels.conversion, labels.sources)
    elif not labels.inline_labels and labels.sources:
        evidence = evidence.model_copy(update={"required": "structure", "diagnostics": ()})
    priority = "P0" if labels.inline_labels else "P1"

    def finish(outcomes: tuple[Violated | Undetermined | Met, ...], visual: tuple[EvidenceSource, ...] = ()) -> PreparedProof:
        read = tuple(dict.fromkeys((*labels.sources, *visual, *labels.searched)))
        return PreparedProof(ClauseProof(outcomes=outcomes, scope=_read(read)), evidence=evidence, priority=priority)

    if labels.missing:
        if labels.unread_reason:
            if labels.inline_labels:
                quoted = "”“".join(labels.missing)
                return finish((_gap("missing-label", f"“{quoted}”", "未能从可读取原件确认，图像或未知内容仍需核对", labels.searched),))
            absent = TITLE if labels.missing == (TITLE,) else "报告底部签署区的" + "、".join(f"“{name}”" for name in labels.missing) + "字段"
            return finish((_gap("missing-label", absent, f"原件文字中未读到；{labels.unread_reason}，需人工复核", labels.searched),))
        located = labels.searched or labels.sources
        return finish(
            tuple(
                _defect(
                    f"missing-label:{label}",
                    "文件中有测量比较报告，标题写明“测量比较报告”" if label == TITLE else f"报告底部有“{label}”字段，对应区域有签字" + ("并加盖供应商有效印章" if label == "供应商" else ""),
                    "没有“测量比较报告”标题" if label == TITLE else f"报告底部没有“{label}”字段",
                    _SIGNOFF_QUOTE,
                    located,
                )
                for label in labels.missing
            )
        )

    reading, error = read_visual_fields(batch.by_audit_id[doc.file_version_id], FIELDS, native=labels.inline_labels)
    if error:
        if error.status == "ERR":
            observed = (*reading.sources, *labels.searched)
            count = labels.checks_performed + len(observed) if labels.checks_performed is not None else None
            raise ClauseReadError(error.message, add_sources(evidence, observed), checks_performed=count, priority=priority)
        return finish((_gap("visual-read", "签署区的签字和印章", error.message, reading.sources),), reading.sources)
    if not reading.sources:
        return finish((_gap("visual-read", "测量比较报告签署区", "没有可定位的目视依据，需人工复核", ()),))

    checks = [*((f"sign_{index}", name, "签字") for index, name in enumerate(SIGNERS)), ("supplier_seal", "供应商", "供应商有效印章")]
    outcomes: list[Violated | Undetermined | Met] = []
    shared_area = reading.sources if not reading.observations and len(reading.sources) == 1 else ()
    for key, role, mark in checks:
        state = reading.state(key)
        if state == "absent":
            quote = _SEAL_QUOTE if key == "supplier_seal" else _SIGNOFF_QUOTE
            outcomes.append(
                visual_field_defect(
                    point_id=key,
                    requirement=f"“{role}”区域有{mark}",
                    observation=f"“{role}”区域没有{mark}",
                    rule_quote=quote,
                    witnesses=visual_witnesses(reading, key, False) or shared_area,
                    fallback=reading.sources,
                )
            )
        elif state != "present":
            outcomes.append(_gap(key, f"“{role}”区域的{mark}", "尚未能从原件核实，需人工复核", reading.sources))
    if not outcomes:
        passed = "测量比较报告底部“供应商”“UAES技术中心”“UAES测量部门”“UAES供应商质量开发工程师”四方均已签字，供应商签署区有供应商印章"
        if labels.conversion_gap:
            outcomes.append(_gap("conversion-gap", "PDF转换后的签署区表格", labels.conversion_gap, reading.sources))
        else:
            outcomes.append(Met(witnesses=reading.sources, summary=passed))
    return finish(tuple(outcomes), reading.sources)
