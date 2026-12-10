"""UAES measurement comparison report."""

from dataclasses import replace

from audit.checker_lib.uaes.evidence import add_sources, original_evidence
from audit.checker_lib.uaes.resources import PER_PAGE, WHOLE_SHEET_COLS, WHOLE_SHEET_ROWS
from audit.checker_lib.uaes.resources.measurement_comparison import FIELDS, FORMATS, SIGNERS, TITLE
from audit.checker_lib.uaes.visual import read_visual_fields
from audit.clauses import ClauseReadError, UnreadableOriginal, Verdict, clause, ng, unable
from audit.contracts import EvidenceSource, GroupContextInput
from audit.tools.audit_diagnostics import condition_failure, diagnosed, visual_witnesses
from audit.tools.compare import all_of
from audit.tools.locate import form_labels
from audit.tools.read import FormInputError
from audit.tools.rules import require
from audit.tools.visual import is_present
from documents.original import Original


@clause("MCMP:1", title="测量比较报告四方签字与供应商印章", formats=FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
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
        return replace(decision, evidence=add_sources(evidence, (*visual, *labels.searched), scope=labels.scope), scope=labels.scope, priority="P0" if labels.inline_labels else "P1")

    if labels.missing:

        def missing_labels(reason):
            points = [
                condition_failure(
                    point_id=f"missing-label:{label}",
                    requirement=(
                        "文件中有测量比较报告，标题写明“测量比较报告”" if label == TITLE else f"报告底部有“{label}”字段，对应区域有签字" + ("并加盖供应商有效印章" if label == "供应商" else "")
                    ),
                    observation="没有“测量比较报告”标题" if label == TITLE else f"报告底部没有“{label}”字段",
                    sources=labels.searched,
                )
                for label in labels.missing
            ]
            return finish(diagnosed(ng(reason, None), *points, complete=True))

        if labels.inline_labels:
            label = "”“".join(labels.missing)
            if labels.unread_reason:
                return finish(unable(f"未能从可读取原件确认“{label}”，图像或未知内容仍需核对。", None))
            return missing_labels(f"原件缺少“{label}”。")
        absent = TITLE if labels.missing == (TITLE,) else "报告底部签署区的" + "、".join(f"“{name}”" for name in labels.missing) + "字段"
        if labels.unread_reason:
            return finish(unable(f"原件文字中未读到{absent}；{labels.unread_reason}，需人工复核。", None))
        return missing_labels(f"原件中没有{absent}。")

    reading, error = read_visual_fields(batch.by_audit_id[doc.file_version_id], FIELDS, native=labels.inline_labels)
    if error:
        return finish(error, reading.sources)
    if not reading.sources:
        return finish(unable("测量比较报告签署区没有可定位的目视依据，需人工复核。", None))
    signatures = {name: reading.state(f"sign_{index}") for index, name in enumerate(SIGNERS)}
    seal = reading.state("supplier_seal")
    unsigned = [f"“{name}”" for name, observed in signatures.items() if observed == "absent"]
    problems = ["、".join(unsigned) + "区域没有签字"] if unsigned else []
    if seal == "absent":
        problems.append("供应商签署区没有加盖供应商有效印章")
    decision = require(
        all_of(is_present(value, unreadable=None) for value in (*signatures.values(), seal)),
        passed="测量比较报告底部“供应商”“UAES技术中心”“UAES测量部门”“UAES供应商质量开发工程师”四方均已签字，供应商签署区有供应商印章。",
        failed="测量比较报告" + "；".join(problems) + "。",
        unknown="测量比较报告底部四方签字或供应商印章尚未能从原件全部核实，需人工复核。",
    )
    if decision.status == "PASS" and labels.conversion_gap:
        decision = unable(decision.reason + "；" + labels.conversion_gap, None)
    if decision.status == "NG":
        points = [
            condition_failure(point_id=key, requirement=f"“{role}”区域有{mark}", observation=f"“{role}”区域没有{mark}", sources=visual_witnesses(reading.sources, key, False))
            for key, role, mark in [*((f"sign_{index}", name, "签字") for index, name in enumerate(SIGNERS)), ("supplier_seal", "供应商", "供应商有效印章")]
            if reading.state(key) == "absent"
        ]
        decision = diagnosed(decision, *points, complete=all(state in {"present", "absent"} for state in (*signatures.values(), seal)) and not labels.conversion_gap)
    return finish(decision, reading.sources)
