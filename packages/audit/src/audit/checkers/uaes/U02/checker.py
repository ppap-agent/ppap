"""UAES measurement comparison report."""

from dataclasses import replace

from audit.checker_lib.uaes.evidence import add_sources, original_evidence
from audit.checker_lib.uaes.measurement_comparison import FIELDS, FORMATS, SIGNERS, TITLE
from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import ClauseReadError, UnreadableOriginal, Verdict, clause, ng, ok, unable
from audit.contracts import EvidenceSource, GroupContextInput
from audit.document_tools import Original
from audit.tools.compare import all_of
from audit.tools.locate import form_labels
from audit.tools.read import FormInputError
from audit.tools.visual import is_present


@clause("MCMP:1", title="测量比较报告四方签字与供应商印章", formats=FORMATS)
def signed_and_sealed(doc: Original, batch: GroupContextInput) -> Verdict:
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

    def finish(decision: Verdict, visual: tuple[EvidenceSource, ...] = ()) -> Verdict:
        return replace(decision, evidence=add_sources(evidence, visual, scope=labels.scope), scope=labels.scope, priority="P0" if labels.inline_labels else "P1")

    if labels.missing:
        if labels.inline_labels:
            label = "”“".join(labels.missing)
            if labels.unread_reason:
                return finish(unable(f"未能从可读取原件确认“{label}”，图像或未知内容仍需核对。", None))
            return finish(ng(f"原件缺少“{label}”。", None))
        absent = TITLE if labels.missing == (TITLE,) else "报告底部同一行的" + "、".join(f"“{name}”" for name in labels.missing) + "字段"
        if labels.unread_reason:
            return finish(unable(f"原件文字中未读到{absent}；{labels.unread_reason}，需人工复核。", None))
        return finish(ng(f"原件中没有{absent}。", None))

    reading, error = read_visual_fields(batch.by_audit_id[doc.file_version_id], FIELDS, native=labels.inline_labels)
    if error:
        return finish(error, reading.sources)
    if not reading.sources:
        return finish(unable("测量比较报告签署区没有可定位的目视依据，需人工复核。", None))
    signatures = {name: reading.state(f"sign_{index}") for index, name in enumerate(SIGNERS)}
    seal = reading.state("supplier_seal")
    signed = all_of(is_present(value, unreadable=None) for value in (*signatures.values(), seal))
    if signed is False:
        problems = []
        unsigned = [f"“{name}”" for name, observed in signatures.items() if observed == "absent"]
        if unsigned:
            problems.append("、".join(unsigned) + "区域没有签字")
        if seal == "absent":
            problems.append("供应商签署区没有加盖供应商有效印章")
        return finish(ng("测量比较报告" + "；".join(problems) + "。", None), reading.sources)
    if signed is None:
        return finish(unable("测量比较报告底部四方签字或供应商印章尚未能从原件全部核实，需人工复核。", None), reading.sources)
    reason = "测量比较报告底部“供应商”“UAES技术中心”“UAES测量部门”“UAES供应商质量开发工程师”四方均已签字，供应商签署区有供应商印章。"
    decision = unable(reason + "；" + labels.conversion_gap, None) if labels.conversion_gap else ok(reason, None)
    return finish(decision, reading.sources)
