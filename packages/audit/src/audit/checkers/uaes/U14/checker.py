"""UAES order specification. Verify the imprint and both responsible signatures."""

from dataclasses import replace

from audit.checker_lib.uaes.order_spec import read_signatures
from audit.clauses import Verdict, clause, ng, ok, unable
from audit.contracts import GroupContextInput
from documents.original import Original


@clause("ORD:1", title="订货规范受控章与供需双方签署闭环", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def order_signatures(doc: Original, batch: GroupContextInput) -> Verdict:
    signed, evidence, scope = read_signatures(doc, batch.by_audit_id[doc.file_version_id])
    if isinstance(signed, Verdict):
        decision = signed
    elif signed.blank_slot or signed.unreadable_imprint:
        decision = ng(signed.blank_slot or signed.unreadable_imprint, evidence)
    elif signed.seal.value is False:
        decision = ng(signed.seal.basis, evidence)
    elif signed.both_signed.value is False and (signed.all_roles_inventoried or signed.seal.value is True):
        decision = ng(signed.both_signed.basis, evidence)
    elif signed.failure:
        decision = Verdict("ERR", signed.failure, evidence)
    elif signed.seal.value is None:
        decision = unable(signed.seal.basis, evidence)
    elif signed.all_slots_checked.value is not True:
        decision = unable(signed.all_slots_checked.basis, evidence)
    else:
        decision = ok(signed.all_slots_checked.basis, evidence)
    return replace(decision, evidence=evidence, scope=scope, priority="P1")
