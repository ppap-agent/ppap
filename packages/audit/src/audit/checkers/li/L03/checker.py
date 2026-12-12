"""Li Auto L03 DV报告/PV报告/试验报告: the report number, result, test type, seal, phase pictures and sample quantity are read from the original."""

from audit.checker_lib.li.proof_shard_b import (
    DPVR_PASS_RESULTS,
    DPVR_PHASE_NAMES,
    DPVR_TEST_TYPES,
    dpvr_phase_pictures,
    dpvr_report_number,
    dpvr_results,
    dpvr_sample_quantity,
    dpvr_seal,
    dpvr_test_type,
    phase_report,
)
from audit.clauses import clause
from audit.contracts import GroupContextInput
from audit.proofs import DiagramPage, SearchCriterion, SearchFacts
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook
from documents.original import Original


@clause("L03:1", title="报告编号不为空", formats=STANDARD_TABLE_FORMATS)
def clause_1(doc: Original, batch: GroupContextInput):
    return dpvr_report_number(doc, batch)


@clause("L03:2", title="试验判定或结论合格", formats=STANDARD_TABLE_FORMATS, field_criteria={"判定或结论": DPVR_PASS_RESULTS})
def clause_2(doc: Original, batch: GroupContextInput):
    return dpvr_results(doc, batch)


@clause("L03:3", title="试验类型为DV或PV", formats=STANDARD_TABLE_FORMATS, field_criteria={"试验类型": DPVR_TEST_TYPES})
def clause_3(doc: Original, batch: GroupContextInput):
    return dpvr_test_type(doc, batch)


@clause("L03:4", title="报告含印章", formats=STANDARD_TABLE_FORMATS)
def clause_4(doc: Original, batch: GroupContextInput):
    return dpvr_seal(doc, batch)


@clause(
    "L03:5",
    title="试验前中后阶段图片",
    formats=STANDARD_TABLE_FORMATS,
    read=phase_report,
    obligations=SearchCriterion("phase", "三个阶段都须有实际图片", {key: f"{name}须有实际图片" for key, name in DPVR_PHASE_NAMES.items()}),
)
def clause_5(report: Original | CarrierWorkbook, observations: tuple[DiagramPage, ...] | None) -> SearchFacts:
    return dpvr_phase_pictures(report)


@clause("L03:6", title="样品数量不为空", formats=STANDARD_TABLE_FORMATS)
def clause_6(doc: Original, batch: GroupContextInput):
    return dpvr_sample_quantity(doc, batch)
