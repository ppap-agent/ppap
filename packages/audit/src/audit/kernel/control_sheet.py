"""Control observations and coverage."""

from __future__ import annotations

from audit.checker_lib.li.proof_shard_c import CP, CP_COLUMNS
from audit.engine.rule_engine import resolver
from audit.kernel.process_matrix import Proof, detail, first_sheet
from audit.proofs import DetailRows
from audit.tools.carrier_proofs import CarrierWorkbook, DetailBand, DetailLayout

_CLASS = "特殊特性分类"

_OP = "工序名称"


def _layout(carrier: CarrierWorkbook, rule: str, domain: DetailRows) -> DetailLayout:
    proof = Proof(carrier, rule)
    sheet = first_sheet(proof, CP)
    required = tuple(name for name in domain.row.columns if not domain.fallback_key or name != domain.key)
    table = (
        detail(
            proof,
            sheet,
            CP_COLUMNS,
            required,
            header_anchors=(_CLASS, _OP, "控制方法", "频率频次"),
            row_anchors=(),
            max_rows=40,
            max_cols=80,
            min_hits=1,
        )
        if sheet
        else None
    )
    if not table:
        return DetailLayout((), tuple(proof.outcomes))
    columns = {name: table.headers[name] for name in domain.row.columns if name in table.headers}
    header = max(resolver.data_start_row(table.sheet.ops, table.sheet.ws, *pos) for pos in columns.values()) - 1
    return DetailLayout((DetailBand(table.sheet.ws, header, columns, CP_COLUMNS[domain.key]),), tuple(proof.outcomes))
