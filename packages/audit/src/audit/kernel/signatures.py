"""Evaluate signature and imprint obligations over every page of the frozen original."""

from __future__ import annotations

from documents.original import Original

from audit.checker_lib.uaes.measurement_comparison import comparison_tables
from audit.clauses import ClauseReadError, PreparedProof, UnreadableOriginal
from audit.contracts import AuditInput, EvidenceSource
from audit.engine.rule_engine.context import ReadAbort
from audit.kernel.measurement_comparison import prove_comparison
from audit.models import PdfPage
from audit.proofs import ClauseProof, Met, OrderSignatures, PointOutcome, ReadScope, SignedForm, Undetermined, UnreadGap, Violated, observed_defect, proof_all
from audit.tools.audit_diagnostics import visual_field_defect
from audit.tools.locate import form_labels
from audit.tools.read import FormInputError, add_sources, original_evidence
from audit.tools.signatures import FormLayout, SignatureFacts
from audit.tools.visual import VisualReading, boolean_visual_proof, read_visual_fields


def pages_text(numbers) -> str:
    """Every page, consecutive pages as a range: 第1–5、9、17页."""
    runs: list[list[int]] = []
    for n in sorted(set(numbers)):
        if runs and n == runs[-1][-1] + 1:
            runs[-1].append(n)
        else:
            runs.append([n])
    return "第" + "、".join(f"{run[0]}–{run[-1]}" if len(run) > 2 else "、".join(map(str, run)) for run in runs) + "页"


def prove_signatures(doc: Original, rule: OrderSignatures, facts: SignatureFacts) -> PreparedProof:
    reading = facts.reading
    sources = tuple(facts.evidence.sources)
    outcomes: list[PointOutcome] = []

    def gap(key: str, role: str, reason: str, unclear: list[int] | None = None) -> None:
        receipts = sources if unclear is None else tuple(s for s in sources if isinstance(s.locator, PdfPage) and s.locator.page in unclear and s.locator.region is None)
        outcomes.append(Undetermined(gap=UnreadGap(point_id=key, scope_label=role, reason=reason, sources=receipts)))

    def finish() -> PreparedProof:
        return PreparedProof(ClauseProof.from_points(outcomes, sources), evidence=facts.evidence, priority="P1")

    if isinstance(reading, ReadAbort):
        if reading.status == "ERR":
            raise ClauseReadError(reading.message, facts.evidence, checks_performed=len(sources), priority="P1")
        gap("order-read", "签署与印章", reading.message)
        return finish()

    roles = {"supplier": "供方", "customer": "需方"}
    absent: dict[str, tuple[EvidenceSource, ...]] = {}
    signature_basis = "已设的责任签署栏未见对应负责人签字"
    seal_basis = "原件未见受控章或供方签署栏合同章。"
    blank_basis = "存在已设但空白未签的供需责任签署栏，签署不闭环。"
    both_signed = False
    has_slots = False
    if isinstance(reading, VisualReading):
        if doc.path.suffix.lower() == ".pdf":
            raise ClauseReadError("PDF 缺少逐页观察。", facts.evidence)
        blanks = reading.witnesses("blank", True)
        illegible = reading.witnesses("unreadable_imprint", True)
        absent = {key: reading.witnesses(key, False) or reading.witnesses(f"{key}_slot", True) for key in roles if reading.state(f"{key}_slot") == "present" and reading.state(key) == "absent"}
        missing_signatures = reading.state("blank") in ("unknown", "unreadable") or any(
            reading.state(key) != "present"
            and (reading.state(f"{key}_slot") in ("unknown", "unreadable") or (reading.state(f"{key}_slot") == "present" and reading.state(key) in ("unknown", "unreadable")))
            for key in roles
        )
        both_signed = all(reading.state(key) == "present" for key in roles)
        has_slots = any(reading.state(f"{key}_slot") == "present" or reading.state(key) == "present" for key in roles)
        alternatives = ("controlled", "contract")
        confirmed = tuple(s for key in alternatives if reading.state(key) == "present" for s in reading.witnesses(key, True))
        no_seal = all(reading.state(key) == "absent" for key in alternatives)
        negative = tuple(s for key in alternatives for s in reading.witnesses(key, False)) if no_seal else ()
        missing_seals = (not no_seal and not any(reading.state(key) == "present" for key in alternatives)) or reading.state("unreadable_imprint") in ("unknown", "unreadable")
        if missing_seals:
            gap("imprint-coverage", "印迹可辨性", "原件印迹尚未核实。")
        if missing_signatures:
            gap("signature-coverage", "供需双方责任签署栏", "供需双方责任签署栏尚未全部核实。")
    else:
        import fitz

        with fitz.open(doc.path) as pdf:
            count = len(pdf)
        pages = {row.page: row for row in reading}
        if len(pages) != len(reading) or any(n < 1 or n > count for n in pages):
            raise ClauseReadError("页码与原件不一致。", facts.evidence)
        for row in reading:
            for source in (row.slots, row.seals, *(mark.source for mark in row.marks)):
                if source is not None and (source not in sources or not isinstance(source.locator, PdfPage) or source.locator.page != row.page):
                    raise ClauseReadError("签署或印迹来源与原件页不一致。", facts.evidence)
        unread = [n for n in range(1, count + 1) if n not in pages]
        slots = tuple(row.slots for row in reading if row.slots)
        seals = tuple(row.seals for row in reading if row.seals)
        marks = [m for row in reading for m in row.marks]
        blanks = tuple(m.source for m in marks if m.state == "blank")
        if blanks:
            blank_basis = "；".join(f"第{row.page}页责任签署栏空白未签" for row in reading if any(m.state == "blank" for m in row.marks))
        illegible = tuple(m.source for m in marks if m.kind == "unreadable_stamp")
        missing_signatures = len(slots) != count
        missing_seals = len(seals) != count
        signed_roles = {m.kind for m in marks if m.kind in ("supplier_slot", "customer_slot") and m.state == "signed"}
        both_signed = signed_roles == {"supplier_slot", "customer_slot"}
        has_slots = any(m.kind in ("supplier_slot", "customer_slot") for m in marks)
        confirmed = tuple(m.source for m in marks if m.kind in ("controlled_stamp", "contract_seal"))
        negative = seals if not missing_seals and not confirmed else ()
        for key, role, unclear in (
            ("imprint-coverage", "印迹", [row.page for row in reading if row.seals is None]),
            ("signature-coverage", "责任签署栏", [row.page for row in reading if row.slots is None]),
        ):
            if unread or unclear:
                reason = "；".join(filter(None, (pages_text(unread) + "未能看过" if unread else "", f"{pages_text(unclear)}有未能核实的{role}" if unclear else "")))
                gap(key, role, reason, unclear)

    if blanks:
        outcomes.append(observed_defect("blank-slot", "供需双方已设的责任签署栏都由对应负责人签字", blank_basis, rule.signoff_quote, blanks))
    if illegible or negative:
        observation = "原件存在疑似印迹但章内标识不可辨，请人工复核。" if illegible else seal_basis
        outcomes.append(observed_defect("imprint", "盖受控章，或在供方签署栏盖合同章；章内文字和受控标识清晰可辨", observation, rule.imprint_quote, illegible or negative))
    for key, witnesses in absent.items():
        name = roles[key]
        outcomes.append(observed_defect(f"signature:{key}", f"已设的{name}责任签署栏由{name}负责人签字", f"没有{name}负责人签字。{signature_basis}", rule.signoff_quote, witnesses))
    if facts.failure:
        if not any(isinstance(o, Violated) for o in outcomes):
            raise ClauseReadError(facts.failure, facts.evidence, checks_performed=len(sources), priority="P1")
        gap("read-error", "后续图像读取", facts.failure)
    if outcomes and confirmed:
        outcomes.append(Met(witnesses=confirmed, summary="已核实受控章或供方签署栏合同章的印迹。"))
    if not outcomes:
        if sources:
            if both_signed:
                summary = "受控章或供方签署栏合同章已核实，供需双方均签字且无空白责任栏。"
            elif has_slots:
                summary = "受控章或供方签署栏合同章已核实，已设责任签署栏均已签字且无空白未签栏位。"
            else:
                summary = "受控章已核实；文件版式未设供需双方责任签署栏，无空白未签栏位。"
            outcomes.append(Met(witnesses=sources, summary=summary))
        else:
            gap("original-facts", "原件事实", "未取得可追溯的原件事实。")
    return finish()


def prove_form_signatures(doc: Original, item: AuditInput, selection: SignedForm, layout: FormLayout) -> PreparedProof:
    try:
        labels = form_labels(doc, selection.title, selection.roles, layout=layout.pdf, rows=layout.rows, columns=layout.columns)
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
    comparison = prove_comparison(comparison_tables(doc), selection)

    def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...]) -> Undetermined:
        return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))

    def finish(outcomes: tuple[PointOutcome | ClauseProof, ...], visual: tuple[EvidenceSource, ...] = ()) -> PreparedProof:
        read = tuple(dict.fromkeys((*labels.sources, *visual, *labels.searched)))
        scope = ReadScope(total=len(read), checked=len(read), searched_sources=read)
        parts = tuple(item if isinstance(item, ClauseProof) else ClauseProof(outcomes=(item,)) for item in outcomes)
        if comparison is not None:
            parts = (*parts, comparison)
        return PreparedProof(proof_all(*parts, scope=scope), evidence=evidence, priority=priority)

    if labels.missing:
        if labels.unread_reason:
            if labels.inline_labels:
                quoted = "”“".join(labels.missing)
                return finish((_gap("missing-label", f"“{quoted}”", "未能从可读取原件确认，图像或未知内容仍需核对", labels.searched),))
            absent = selection.title if labels.missing == (selection.title,) else "报告底部签署区的" + "、".join(f"“{name}”" for name in labels.missing) + "字段"
            return finish((_gap("missing-label", absent, f"原件文字中未读到；{labels.unread_reason}，需人工复核", labels.searched),))
        located = labels.searched or labels.sources
        return finish(
            tuple(
                observed_defect(
                    f"missing-label:{label}",
                    f"文件中有{selection.title}，标题写明“{selection.title}”"
                    if label == selection.title
                    else f"报告底部有“{label}”字段，对应区域有签字" + ("并加盖供应商有效印章" if label == selection.seal_role else ""),
                    f"没有“{selection.title}”标题" if label == selection.title else f"报告底部没有“{label}”字段",
                    selection.signoff_quote,
                    located,
                )
                for label in labels.missing
            )
        )

    questions = {f"sign_{index}": f"{selection.title}底部“{name}”字段对应区域有真实签字；预印姓名、其他位置的签字或空白为false。" for index, name in enumerate(selection.roles)}
    questions["supplier_seal"] = f"{selection.title}底部“{selection.seal_role}”签署区盖有{selection.seal_role}的有效印章；只有“盖章”文字或空白为false。"
    reading, error = read_visual_fields(item, questions, native=labels.inline_labels)
    if error:
        if error.status == "ERR":
            observed = (*reading.sources, *labels.searched)
            count = labels.checks_performed + len(observed) if labels.checks_performed is not None else None
            raise ClauseReadError(error.message, add_sources(evidence, observed), checks_performed=count, priority=priority)
        return finish((_gap("visual-read", "签署区的签字和印章", error.message, reading.sources),), reading.sources)
    if not reading.sources:
        return finish((_gap("visual-read", f"{selection.title}签署区", "没有可定位的目视依据，需人工复核", ()),))

    checks = [*((f"sign_{index}", name, "签字") for index, name in enumerate(selection.roles)), ("supplier_seal", selection.seal_role, "供应商有效印章")]
    outcomes: list[PointOutcome | ClauseProof] = []
    for key, role, mark in checks:
        state = reading.state(key)
        quote = selection.imprint_quote if key == "supplier_seal" else selection.signoff_quote
        requirement = f"“{role}”区域有{mark}"
        absent = f"“{role}”区域没有{mark}"
        if state == "absent":
            outcomes.append(
                visual_field_defect(
                    point_id=key,
                    requirement=requirement,
                    observation=absent,
                    rule_quote=quote,
                    witnesses=reading.witnesses(key, False),
                    fallback=reading.sources,
                )
            )
        elif state != "present":
            outcomes.append(
                boolean_visual_proof(
                    point_id=key,
                    scope_label=f"“{role}”区域的{mark}",
                    reason="尚未能从原件核实，需人工复核",
                    requirement=requirement,
                    absent_observation=absent,
                    rule_quote=quote,
                    sources=reading.witnesses(key, None) or reading.sources,
                )
            )
    if labels.conversion_gap and (not outcomes or any(isinstance(item, ClauseProof) and item.fact_questions for item in outcomes)):
        outcomes.append(_gap("conversion-gap", "PDF转换后的签署区表格", labels.conversion_gap, reading.sources))
    if not outcomes:
        parties = "”“".join(selection.roles)
        passed = f"{selection.title}底部“{parties}”均已签字，{selection.seal_role}签署区有{selection.seal_role}印章"
        outcomes.append(Met(witnesses=reading.sources, summary=passed))
    return finish(tuple(outcomes), reading.sources)
