"""NIO N14 生产系统产能评估报告: each clause reads the capacity evaluation sheet and returns a proof over located cells."""

from typing import Any

from audit.checker_lib.nio.proof_shard_d import (
    CAPACITY_BLANK,
    MONTHLY_FACTORS,
    capacity_complete,
    capacity_fields,
    capacity_formula,
    capacity_risk,
    jph_problem,
    monthly_problem,
    yield_problem,
)
from audit.checker_lib.report_headers import CAPACITY_FIELDS, CAPACITY_REPORT, required
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.audit_ir import RawFact
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook
from documents.original import Original

Result = ClauseProof | PreparedProof


@clause("N14:1", formats=STANDARD_TABLE_FORMATS, read=CAPACITY_REPORT, obligations=required("蔚来", CAPACITY_FIELDS, CAPACITY_BLANK))
def header_fields_filled(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, RawFact[Any]]:
    return capacity_fields(carrier, roles)


@clause("N14:2", formats=STANDARD_TABLE_FORMATS)
def capacity_rows_filled(doc: Original, batch: GroupContextInput) -> Result:
    return capacity_complete(doc, batch, "N14:2")


@clause("N14:3", formats=STANDARD_TABLE_FORMATS)
def risk_matches_conclusion(doc: Original, batch: GroupContextInput) -> Result:
    return capacity_risk(doc, batch, "N14:3")


@clause("N14:4", formats=STANDARD_TABLE_FORMATS)
def yield_is_qualified_over_output(doc: Original, batch: GroupContextInput) -> Result:
    roles = ("良率", "合格品数", "产出数量")
    return capacity_formula(doc, batch, "N14:4", roles, yield_problem, "“良率”须等于“合格品数”÷“产出数量”", "当每一行的“良率”=“合格品数”÷“产出数量”")


@clause("N14:5", formats=STANDARD_TABLE_FORMATS)
def jph_is_output_over_time_and_lines(doc: Original, batch: GroupContextInput) -> Result:
    roles = ("单线体/工序总产出JPH", "产出数量", "净利用时间（h）", "参与测试线体数量")
    return capacity_formula(
        doc, batch, "N14:5", roles, jph_problem, "“单线体/工序总产出JPH”须等于“产出数量”÷“净利用时间”÷“参与测试线体数量”", "“单线体/工序总产出JPH”=“产出数量”÷“净利用时间”÷“参与测试线体数量”"
    )


@clause("N14:6", formats=STANDARD_TABLE_FORMATS)
def monthly_capacity_is_product(doc: Original, batch: GroupContextInput) -> Result:
    roles = ("线体/工序预估月度产能", *MONTHLY_FACTORS)
    return capacity_formula(
        doc,
        batch,
        "N14:6",
        roles,
        monthly_problem,
        "“线体/工序预估月度产能”须等于各因子之积（小数时在向下取整与向上取整之间）",
        "计算值有小数时，“线体/工序预估月度产能”在计算值向下取整与向上取整之间即算相等",
    )
