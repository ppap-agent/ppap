"""PFMEA header, risk analysis and links to the process flow diagram."""

from audit.checker_lib.li.proof_shard_c import (
    PFMEA,
    PFMEA_FIELDS,
    RATING_REQUIRED,
    Proof,
    check_scores,
    compact,
    fact_sources,
    first_sheet,
    flow_comparison,
    frozen_text,
    open_process_workbook,
    pfmea_dates,
    pfmea_detail,
    pfmea_fields,
    raw,
    require_rows,
    select,
)
from audit.clauses import PreparedProof, clause
from audit.contracts import GroupContextInput
from audit.proofs import ClauseProof
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS
from audit.tools.pfmea_scores import DIMENSIONS, PfmeaScoreFormula
from documents.original import Original

_HEADER = tuple(name for name in PFMEA_FIELDS if name != "代码")
_DATES = ("PFMEA开始日期", "PFMEA修订日期")


@clause("L07:1", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:1"))
        sheets = select(carrier, PFMEA)
        if sheets:
            for field, fact in pfmea_fields(sheets, _HEADER).items():
                proof.require(field, fact, ("none", "nan", "na"))
        else:
            first_sheet(proof, PFMEA)
        return proof.finish()


@clause("L07:2", formats=STANDARD_TABLE_FORMATS)
def clause_2(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:2"))
        sheets = select(carrier, PFMEA)
        if not sheets:
            first_sheet(proof, PFMEA)
        history = first_sheet(proof, PFMEA, history=True)
        if sheets and history is not None:
            pfmea_dates(proof, pfmea_fields(sheets, _DATES), history)
        return proof.finish()


@clause("L07:3", formats=STANDARD_TABLE_FORMATS)
def clause_3(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:3"))
        if sheet := first_sheet(proof, PFMEA, unique=True):
            flow_comparison(proof, batch, sheet, special=False)
        return proof.finish()


@clause("L07:4", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:4"))
        field = "过程项功能"
        if (sheet := first_sheet(proof, PFMEA, unique=True)) and (table := pfmea_detail(proof, sheet, (field,), anchor=field)) and require_rows(proof, table, field):
            for row in table.rows:
                fact = table.fact(row, field)
                if not proof.observe(field, fact):
                    continue
                text = compact(raw(fact))
                if all(any(alias in text for alias in options) for options in DIMENSIONS):
                    proof.met(*fact_sources(fact))
                else:
                    proof.fail(field, "填写内部、客户工厂、最终用户三个维度的过程项功能", "过程项功能缺少一个或多个维度", *fact_sources(fact))
        return proof.finish()


@clause("L07:5", formats=STANDARD_TABLE_FORMATS)
def clause_5(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:5"))
        if sheet := first_sheet(proof, PFMEA, unique=True):
            flow_comparison(proof, batch, sheet, special=True)
        return proof.finish()


@clause("L07:6", formats=STANDARD_TABLE_FORMATS, field_criteria={"严重度": (RATING_REQUIRED, PfmeaScoreFormula.MAX_NAMED_DIMENSIONS)})
def clause_6(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:6"))
        if sheet := first_sheet(proof, PFMEA, unique=True):
            check_scores(proof, sheet, PfmeaScoreFormula.MAX_NAMED_DIMENSIONS)
        return proof.finish()


@clause("L07:7", formats=STANDARD_TABLE_FORMATS, field_criteria={"探测度": (RATING_REQUIRED, PfmeaScoreFormula.MIN_BRACKETED_MEASURES)})
def clause_7(doc: Original, batch: GroupContextInput) -> ClauseProof | PreparedProof:
    with open_process_workbook(doc, doc_type=PFMEA) as carrier:
        proof = Proof(carrier, frozen_text(doc, batch, "L07:7"))
        if sheet := first_sheet(proof, PFMEA, unique=True):
            check_scores(proof, sheet, PfmeaScoreFormula.MIN_BRACKETED_MEASURES)
        return proof.finish()
