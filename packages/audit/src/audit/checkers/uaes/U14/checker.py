"""UAES order specification. Verify the imprint and both responsible signatures."""

from dataclasses import replace

from audit.checker_lib.uaes.order_spec import read_signatures
from audit.checker_lib.uaes.resources.order_spec import (
    IMPRINT_ROLES,
    SIGNATURE_ROLES,
)
from audit.clauses import Verdict, clause
from audit.contracts import GroupContextInput
from audit.tools.compare import all_of, any_of
from audit.tools.rules import require, rule_all
from documents.original import Original


@clause("ORD:1", title="订货规范受控章与供需双方签署闭环", formats=frozenset({".xlsx", ".xlsm", ".xls", ".docx", ".pdf"}))
def clause_1(doc: Original, batch: GroupContextInput) -> Verdict:
    signed, evidence, scope = read_signatures(doc, batch.by_audit_id[doc.file_version_id])
    if isinstance(signed, Verdict):
        return replace(signed, evidence=evidence, scope=scope, priority="P1")

    imprint = any_of(signed.marks[key] for key in IMPRINT_ROLES)
    responsible = all_of(signed.marks[key] for key in SIGNATURE_ROLES)
    # A missing role can be proved by complete inventory or assessed when an effective imprint is already located.
    # With neither, a failed read cannot establish that the document had no responsible signature.
    if responsible is False and (signed.blank_slot or not (signed.all_roles_inventoried or imprint is True)):
        responsible = None
    required_imprint = require(
        False if signed.unreadable_imprint else imprint,
        passed="",
        failed=signed.unreadable_imprint or signed.seal_basis,
        unknown=signed.seal_basis,
    )
    required_roles = require(responsible, passed="", failed=signed.signature_basis, unknown=signed.coverage_basis)
    required_slots = require(False if signed.blank_slot else signed.slots_complete or None, passed="", failed=signed.blank_slot, unknown=signed.coverage_basis)
    reading_errors = (Verdict("ERR", signed.failure, None),) if signed.failure else ()
    requirements = (required_imprint, required_roles, required_slots, *reading_errors)
    decision = rule_all(*requirements, passed=signed.coverage_basis)
    if decision.status == "NG":
        # Preserve distinct, proved defects; an unknown or failed read is not a second defect.
        defects = tuple(requirement for requirement in (required_slots, required_imprint, required_roles) if requirement.status == "NG")
        decision = defects[0] if len(defects) == 1 else rule_all(*defects)
    elif decision.status != "PASS":
        decision = next(requirement for requirement in requirements if requirement.status == decision.status)
    return replace(decision, evidence=evidence, scope=scope, priority="P1")
