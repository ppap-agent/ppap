"""UAES order specification. Verify the imprint and both responsible signatures."""

from dataclasses import replace

from audit.checker_lib.uaes.order_spec import read_signatures
from audit.checker_lib.uaes.resources.order_spec import (
    IMPRINT_ROLES,
    SIGNATURE_ROLES,
)
from audit.clauses import Verdict, clause
from audit.contracts import GroupContextInput
from audit.tools.audit_diagnostics import condition_failure, diagnosed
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
    if required_imprint.status == "NG":
        # Two acceptable imprints are alternatives of ONE obligation; never demand both.
        keys = ("unreadable_imprint",) if signed.unreadable_imprint else IMPRINT_ROLES
        witnesses = tuple(s for key in keys for s in signed.witnesses[key]) if all(signed.witnesses.get(key) for key in keys) else ()
        observed = "疑似印章的章内文字或受控标识认不出" if signed.unreadable_imprint else "没有受控章，供方签署栏也没有合同章"
        required_imprint = diagnosed(
            required_imprint,
            condition_failure(point_id="imprint", requirement="盖受控章，或在供方签署栏盖合同章；章内文字和受控标识清晰可辨", observation=observed, sources=witnesses),
            complete=True,
        )
    if required_roles.status == "NG":
        required_roles = diagnosed(
            required_roles,
            *(
                condition_failure(point_id=f"signature:{key}", requirement=f"设{label}责任签署栏，并由{label}负责人签字", observation=f"没有{label}负责人签字", sources=signed.witnesses.get(key, ()))
                for key, label in (("customer", "需方"), ("supplier", "供方"))
                if signed.marks[key] is False
            ),
            complete=all(signed.marks[key] is not None for key in SIGNATURE_ROLES),
        )
    if required_slots.status == "NG":
        sides = "、".join(side for side in ("需方", "供方") if side + "责任签署栏空白" in signed.blank_slot)
        required_slots = diagnosed(
            required_slots,
            condition_failure(point_id="blank-slot", requirement="供需双方已设的责任签署栏都由对应负责人签字", observation=f"{sides}责任签署栏空白未签", sources=signed.witnesses.get("blank", ())),
            complete=signed.all_roles_inventoried,
        )
    reading_errors = (Verdict("ERR", signed.failure, None),) if signed.failure else ()
    requirements = (required_imprint, required_roles, required_slots, *reading_errors)
    decision = rule_all(*requirements, passed=signed.coverage_basis)
    if decision.status == "NG":
        # Preserve distinct, proved defects; an unknown or failed read is not a second defect.
        defects = tuple(requirement for requirement in (required_slots, required_imprint, required_roles) if requirement.status == "NG")
        combined = decision
        decision = defects[0] if len(defects) == 1 else rule_all(*defects)
        decision = replace(decision, diagnostic_complete=combined.diagnostic_complete)
    elif decision.status != "PASS":
        decision = next(requirement for requirement in requirements if requirement.status == decision.status)
    return replace(decision, evidence=evidence, scope=scope, priority="P1")
