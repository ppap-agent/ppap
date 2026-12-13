"""Li Auto L03 DV报告/PV报告/试验报告: the report number, result, test type, seal, phase pictures and sample quantity are read from the original."""

from audit.checker_lib.li.proof_shard_b import (
    DPVR_PASS_RESULTS,
    DPVR_PHASE_NAMES,
    DPVR_TEST_TYPES,
    dpvr_phase_pictures,
    open_dpvr,
    phase_report,
    report_values,
)
from audit.checker_lib.report_headers import REPORT_NUMBER, SAMPLE_QUANTITY, TEST_REPORT
from audit.checker_lib.report_seal import report_seal
from audit.clauses import SearchInput, clause
from audit.proofs import DiagramPage, EachCriterion, ReportSeal, SearchCriterion, SearchFacts
from audit.tools.carrier_proofs import STANDARD_TABLE_FORMATS, CarrierWorkbook, SelectedFields
from documents.original import Original


@clause("L03:1", title="报告编号不为空", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachCriterion("理想", ("报告编号",), REPORT_NUMBER))
def clause_1(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return report_values(carrier, rule, role)


@clause("L03:2", title="试验判定或结论合格", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachCriterion("理想", ("判定或结论",), DPVR_PASS_RESULTS))
def clause_2(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return report_values(carrier, rule, role)


@clause("L03:3", title="试验类型为DV或PV", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachCriterion("理想", ("试验类型",), DPVR_TEST_TYPES))
def clause_3(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return report_values(carrier, rule, role)


SEAL_DESCRIPTION = (
    "原件中是否存在实际印章。本条仅判断是否存在，不要求完整圆形、完整章名、日期或鉴真。"
    "被页面裁切后仍可见的印章弧线及沿弧排列的文字，足以确认印章存在。"
    "单独的红色线条、公司标识或印章字段文字不能代替实际印章。"
)


@clause("L03:4", title="报告含印章", formats=STANDARD_TABLE_FORMATS, obligations=ReportSeal("理想", SEAL_DESCRIPTION))
def clause_4(query: SearchInput[ReportSeal]):
    return report_seal(query, lambda carrier: open_dpvr(carrier).sheets)


@clause(
    "L03:5",
    title="试验前中后阶段图片",
    formats=STANDARD_TABLE_FORMATS,
    read=phase_report,
    obligations=SearchCriterion.group("phase", "三个阶段都须有实际图片", {key: f"{name}须有实际图片" for key, name in DPVR_PHASE_NAMES.items()}),
)
def clause_5(report: Original | CarrierWorkbook, observations: tuple[DiagramPage, ...] | None) -> SearchFacts:
    return dpvr_phase_pictures(report)


@clause("L03:6", title="样品数量不为空", formats=STANDARD_TABLE_FORMATS, read=TEST_REPORT, obligations=EachCriterion("理想", ("样品数量",), SAMPLE_QUANTITY))
def clause_6(carrier: CarrierWorkbook, rule: str, role: str) -> SelectedFields:
    return report_values(carrier, rule, role)
