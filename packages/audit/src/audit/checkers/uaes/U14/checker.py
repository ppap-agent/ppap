"""UAES order specification. Verify the imprint and both responsible signatures."""

from dataclasses import replace

from audit.checker_lib.uaes.order_spec import read_signatures
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import GroupContextInput
from audit.tools.compare import all_of, any_of
from documents.original import Original


@clause("ORD:1", title="订货规范受控章与供需双方签署闭环", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    signed, evidence, scope = read_signatures(doc, batch.by_audit_id[doc.file_version_id])
    if isinstance(signed, Verdict):
        return replace(signed, evidence=evidence, scope=scope, priority="P1")
    seal = any_of(signed.marks[key] for key in ("controlled", "contract"))
    signatures = all_of(signed.marks[key] for key in ("supplier", "customer"))
    if signed.blank_slot or signed.unreadable_imprint:
        decision = ng(signed.blank_slot or signed.unreadable_imprint, evidence)
    elif seal is False:
        decision = ng(signed.seal_basis, evidence)
    elif signatures is False and (signed.all_roles_inventoried or seal is True):
        decision = ng(signed.signature_basis, evidence)
    elif signed.failure:
        decision = Verdict("ERR", signed.failure, evidence)
    elif seal is None:
        decision = unable(signed.seal_basis, evidence)
    elif all_of((seal, signatures, signed.slots_complete)) is not True:
        decision = unable(signed.coverage_basis, evidence)
    else:
        decision = ok(signed.coverage_basis, evidence)
    return replace(decision, evidence=evidence, scope=scope, priority="P1")
