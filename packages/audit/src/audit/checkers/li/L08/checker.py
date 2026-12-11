"""Control plan stage, classifications, inspection frequencies and header."""

from audit.checker_lib.li.proof_shard_c import (
    CP,
    NA_BLANK,
    SPECIAL_ALLOWED,
    SPECIAL_CONTROL,
    Proof,
    compact,
    control_detail,
    control_headers,
    control_stages,
    fact_sources,
    filled,
    first_sheet,
    frozen_text,
    open_process_workbook,
    raw,
    require_rows,
    word,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, violated_in_set
from documents.original import Original

_CLASS = "特殊特性分类"


@clause("L08:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=CP) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L08:1"))
        if (sheet := first_sheet(proof, CP)) and (checked := control_stages(proof, sheet)) is not None:
            if checked.keys() == {"生产"}:
                proof.met(*checked.values())
            else:
                selected = "、".join(checked) or "无"
                proof.fail("控制计划类型", "仅勾选生产或SOP", f"勾选的阶段为“{selected}”", *checked.values(), sheet.region(1, min(60, sheet.ws.max_row)))
        return proof.finish()


@clause("L08:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=CP) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L08:2"))
        if (
            (sheet := first_sheet(proof, CP))
            and (table := control_detail(proof, sheet, (_CLASS,), anchor=("工序名称", _CLASS)))
            and require_rows(proof, table, "工序名称" if "工序名称" in table.headers else _CLASS)
        ):
            for row in table.rows:
                field = table.fact(row, _CLASS)
                if not proof.observe(_CLASS, field):
                    continue
                source = fact_sources(field)[0]
                if word(raw(field)) in SPECIAL_ALLOWED:
                    proof.met(source)
                else:
                    proof.outcomes.append(
                        violated_in_set(
                            carrier,
                            point_id=proof.point(_CLASS),
                            field=_CLASS,
                            source=source,
                            allowed=SPECIAL_ALLOWED,
                            compact_match=False,
                            rule_text=proof.rule_text,
                            preferred_quotes=("关键特殊特性",),
                        )
                    )
        return proof.finish()


@clause("L08:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=CP) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L08:3"))
        if (sheet := first_sheet(proof, CP)) and (table := control_detail(proof, sheet, (_CLASS, "产品", "过程"), anchor=(_CLASS,))):
            proof.met(table.area)
            for fields in table.fields(_CLASS, "产品", "过程"):
                category, product, process = (fields[name] for name in (_CLASS, "产品", "过程"))
                if not proof.observe(_CLASS, category) or not filled(raw(category), NA_BLANK):
                    continue
                if filled(raw(product), NA_BLANK) or filled(raw(process), NA_BLANK):
                    proof.met(*fact_sources(category, product, process))
                elif proof.observe("产品和过程特性", product, process):
                    proof.fail("产品和过程特性", "为特殊特性填写产品或过程特性", "产品与过程特性均为空", *fact_sources(category, product, process))
        return proof.finish()


@clause("L08:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=CP) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L08:4"))
        if (sheet := first_sheet(proof, CP)) and (table := control_detail(proof, sheet, (_CLASS, "控制方法"), anchor=(_CLASS,))):
            proof.met(table.area)
            for fields in table.fields(_CLASS, "控制方法"):
                category = fields[_CLASS]
                if proof.observe(_CLASS, category) and compact(raw(category)).lower() in SPECIAL_CONTROL:
                    proof.require("控制方法", fields["控制方法"], NA_BLANK)
        return proof.finish()


@clause("L08:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=CP) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L08:5"))
        field = "频率频次"
        if (sheet := first_sheet(proof, CP)) and (table := control_detail(proof, sheet, ("工序名称", field), anchor=("工序名称",))) and require_rows(proof, table, "工序名称"):
            for row in table.rows:
                if proof.observe("工序名称", table.fact(row, "工序名称")):
                    proof.require("频率/频次", table.fact(row, field), NA_BLANK)
        return proof.finish()


@clause("L08:6", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=CP) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L08:6"))
        if sheet := first_sheet(proof, CP):
            control_headers(proof, sheet)
            checked = control_stages(proof, sheet)
            if checked is not None:
                if len(checked) == 1:
                    proof.met(*checked.values())
                else:
                    proof.fail("控制计划类型", "在控制计划类型中只勾选一个阶段", f"共勾选{len(checked)}个阶段", *checked.values(), sheet.region(1, min(60, sheet.ws.max_row)))
        return proof.finish()
