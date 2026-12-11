"""UAES order specification. Verify the imprint and both responsible signatures."""

from audit.checker_lib.uaes.order_spec import read_signatures
from audit.checker_lib.uaes.resources.order_spec import (
    IMPRINT_ROLES,
    SIGNATURE_ROLES,
)
from audit.clauses import ClauseReadError, PreparedProof, clause
from audit.contracts import EvidenceSource, GroupContextInput
from audit.engine.rule_engine.context import ReadAbort
from audit.proofs import ClauseProof, Met, ReadScope, ScopeDefect, Undetermined, UnreadGap, Violated
from audit.tools.compare import all_of, any_of
from documents.original import Original

_IMPRINT_QUOTE = "订货规范（BV）文件中必须包含受控章；没有受控章即不通过。存在疑似印章图形但章内文字或受控标识无法辨认的，按不通过处理并提示人工复核。"
_SIGNOFF_QUOTE = "供需双方的责任签署栏均须有对应负责人签字，存在空白未签栏位的按签署不闭环判。"


def _gap(point_id: str, label: str, reason: str, sources: tuple[EvidenceSource, ...]) -> Undetermined:
    return Undetermined(gap=UnreadGap(point_id=point_id, scope_label=label, reason=reason, sources=sources))


def _defect(point_id: str, requirement: str, observation: str, quote: str, witnesses: tuple[EvidenceSource, ...], read: tuple[EvidenceSource, ...]) -> Violated | Undetermined:
    """The witnesses of the failed fact when located; otherwise the read that observed it."""
    sources = witnesses or read
    if not sources:
        return _gap(point_id, requirement, observation + "，但缺少可定位的原件依据，需人工复核", ())
    return Violated(
        defect=ScopeDefect(
            point_id=point_id, requirement=requirement, observation=observation, rule_quote=quote, scope=ReadScope(total=len(sources), checked=len(sources), searched_sources=sources), sources=sources
        )
    )


@clause("ORD:1", title="订货规范受控章与供需双方签署闭环", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def clause_1(doc: Original, batch: GroupContextInput) -> PreparedProof:
    signed, evidence = read_signatures(doc, batch.by_audit_id[doc.file_version_id])
    read = tuple(evidence.sources)

    def finish(outcomes: tuple[Met | Violated | Undetermined, ...]) -> PreparedProof:
        unread = tuple(outcome.gap for outcome in outcomes if isinstance(outcome, Undetermined) and isinstance(outcome.gap, UnreadGap))
        extent = ReadScope(total=max(1, len(read)), checked=max(1, len(read)), unread=unread, searched_sources=read)
        return PreparedProof(ClauseProof(outcomes=outcomes, scope=extent), evidence=evidence, priority="P1")

    if isinstance(signed, ReadAbort):
        if signed.status == "ERR":
            raise ClauseReadError(signed.message, evidence, checks_performed=len(evidence.sources), priority="P1")
        return finish((_gap("order-read", "签署与印章", signed.message, read),))

    imprint = any_of(signed.marks[key] for key in IMPRINT_ROLES)
    responsible = all_of(signed.marks[key] for key in SIGNATURE_ROLES)
    # A missing role can be proved by complete inventory or assessed when an effective imprint is already located.
    # With neither, a failed read cannot establish that the document had no responsible signature.
    if responsible is False and (signed.blank_slot or not (signed.all_roles_inventoried or imprint is True)):
        responsible = None
    outcomes: list[Met | Violated | Undetermined] = []
    coverage = False

    if signed.blank_slot:
        outcomes.append(_defect("blank-slot", "供需双方已设的责任签署栏都由对应负责人签字", signed.blank_slot, _SIGNOFF_QUOTE, signed.witnesses.get("blank", ()), read))
        if not signed.all_roles_inventoried:
            # Later pages were not inventoried after the first blank slot, so the listed blanks are not the full set.
            label = "后续页面签署栏" if doc.path.suffix.lower() == ".pdf" else "其余责任签署栏"
            outcomes.append(_gap("uninventoried-pages", label, signed.coverage_basis, read))
    else:
        coverage = not signed.slots_complete

    if signed.unreadable_imprint or imprint is False:
        # Two acceptable imprints are alternatives of ONE obligation; never demand both.
        keys = ("unreadable_imprint",) if signed.unreadable_imprint else IMPRINT_ROLES
        witnesses = tuple(s for key in keys for s in signed.witnesses[key]) if all(signed.witnesses.get(key) for key in keys) else ()
        outcomes.append(
            _defect("imprint", "盖受控章，或在供方签署栏盖合同章；章内文字和受控标识清晰可辨", signed.unreadable_imprint or signed.seal_basis, _IMPRINT_QUOTE, witnesses, read),
        )
    elif imprint is None:
        outcomes.append(_gap("imprint", "受控章或供方签署栏合同章", signed.seal_basis, read))

    if responsible is False:
        outcomes.extend(
            _defect(f"signature:{key}", f"设{label}责任签署栏，并由{label}负责人签字", f"没有{label}负责人签字。{signed.signature_basis}", _SIGNOFF_QUOTE, signed.witnesses.get(key, ()), read)
            for key, label in (("customer", "需方"), ("supplier", "供方"))
            if signed.marks[key] is False
        )
    elif responsible is None and not signed.blank_slot:
        coverage = True
    if coverage:
        outcomes.append(_gap("signature-coverage", "供需双方责任签署栏", signed.coverage_basis, read))

    if signed.failure and not any(isinstance(outcome, Violated) for outcome in outcomes):
        raise ClauseReadError(signed.failure, evidence, checks_performed=len(evidence.sources), priority="P1")
    if signed.failure:
        outcomes.append(_gap("read-error", "后续图像读取", signed.failure, read))
    if not outcomes:
        outcomes.append(Met(witnesses=read, summary=signed.coverage_basis) if read else _gap("original-facts", "原件事实", "未取得可追溯的原件事实，不能判为通过", ()))
    return finish(tuple(outcomes))
