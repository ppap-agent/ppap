"""Read original process-chain tables and assemble verifiable clause evidence."""

from __future__ import annotations

import logging
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, cast

import fitz
from documents.original import Original
from documents.pdf.observations import native_form_text
from documents.table.address import ref
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU, points_to_pixels
from openpyxl.worksheet.worksheet import Worksheet

from audit.clauses import PreparedProof, UnreadableOriginal, clause_rule_text, quote_clause
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.control_plan_section_headers import detail_section_header_merge, detail_table_bounds
from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
from audit.engine.rule_engine import resolver
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, FileSpan, PdfPage
from audit.proofs import ClauseProof, Met, NonEmptyExpect, PointOutcome, ReadScope, RuleGap, ScopeDefect, TargetCheckpoint, Undetermined, UnreadGap, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, check_pfmea_score, check_scalar
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    check_calendar_day,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    open_related_carriers,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.measurement_formula import ScoreOperands
from audit.tools.pfmea_scores import PfmeaScoreFormula
from audit.tools.read import evidence_source
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.visual import VisualFactsUnavailable

logger = logging.getLogger(__name__)

PFMEA = PpapDocumentType.PFMEA
CP = PpapDocumentType.CONTROL_PLAN
FLOW = PpapDocumentType.PROCESS_FLOW_CHART
SPECIAL = PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST
NA_BLANK = ("none", "nan", "na")
RATING_REQUIRED = NonEmptyExpect(blank_tokens=NA_BLANK)
DEFAULT_BLANK = ("none", "nan")

PFMEA_FIELDS = {
    "公司名称": (("公司名称", "公司名称：", "公司名称:"), 16),
    "车型项目": (("车型项目", "车型项目：", "车型项目:"), 16),
    "零件名称": (("零件名称", "零件名称：", "零件名称:"), 16),
    "零件号": (("零件号", "零件号：", "零件号:"), 16),
    "制造地址": (("制造地址", "制造地址：", "制造地址:"), 16),
    "代码": (("代码", "代码：", "代码:"), 16),
    "PFMEA开始日期": (("PFMEA开始日期", "PFMEA开始日期：", "PFMEA开始日期:", "pfmea开始日期"), 16),
    "PFMEA修订日期": (("PFMEA修订日期", "PFMEA修订日期：", "PFMEA修订日期:", "pfmea修订日期"), 16),
    "跨职能团队": (("跨职能团队", "跨职能团队：", "跨职能团队:"), 16),
}
PFMEA_COLUMNS = {
    "过程项功能": ("过程项功能", "过程项/功能", "1.过程项功能", "1、过程项功能"),
    "失效影响": ("失效影响", "1.失效影响FE", "1、失效影响FE"),
    "严重度": ("严重度",),
    "现行探测控制": ("现行探测控制", "现行探测控制(DC)", "现行探 测控制", "现行探测控制dc"),
    "探测度": ("探测度",),
    "过程步骤": ("过程步骤", "过程/流程步骤"),
    "特殊特性": ("特殊特性", "特殊特性分类"),
}

CP_FIELDS = {
    "控制计划类型": (("控制计划类型", "control plan type", "控制计划类别"), 1),
    "控制计划编号": (("控制计划编号",), 8),
    "联系人电话": (("联系人contact/电话phone", "联系人/电话", "联系人电话"), 8),
    "日期编制": (("日期date（编制compi.）", "日期date(编制compi.)", "日期date（编制comp.）"), 8),
    "日期修订": (("日期date（修订update）", "日期date(修订update)", "日期date（修订 update）", "日期date(update)"), 8),
    "版本": (("版本rev.", "版本rev", "版本"), 1),
    "页数": (("页数（pp.）", "页数(pp.)", "页数"), 8),
    "页码": (("页码（p.）", "页码(p.)", "页码"), 8),
    "零件号": (("零件号partnumber", "零件号"), 1),
    "零件名称": (("零件名称partname", "零件名称"), 1),
    "多功能小组": (("多功能小组mulfunctionteam", "多功能小组"), 1),
    "公司": (("公司company", "公司"), 1),
    "公司代码": (("公司代码companycode", "公司代码"), 1),
    "公司批准日期": (("公司批准/日期companyappr./date", "公司批准/日期"), 1),
    "其它批准日期": (("其它批准/日期（如需要）otherappro./date(ifneed)", "其它批准/日期（如需要）", "其它批准/日期(如需要)"), 1),
    "顾客工程批准日期": (("顾客工程批准/日期(如需要）customerengneeringappro./date(ifneed)", "顾客工程批准/日期(如需要）", "顾客工程批准/日期(如需要)"), 1),
    "顾客质量批准日期": (("顾客质量批准/日期(如需要)customerqualityappro./date(ifneed)", "顾客质量批准/日期(如需要)"), 1),
}
CP_COLUMNS = {
    "工序名称": ("工序名称", "过程名称", "工序", "过程步骤"),
    "特殊特性分类": ("特殊特性分类", "特殊特性", "特性分类", "特殊特性分类type", "special char. class"),
    "产品": ("产品", "产品product", "产 品", "产 品 product"),
    "过程": ("过程", "过程process", "过 程", "过 程 process"),
    "控制方法": ("控制方法", "控制方法control method", "控制方法controlmethod"),
    "频率频次": ("频率", "频次", "频率freq", "频次freq", "频 率", "频 次", "频 率 freq.", "频 次 freq.", "频率 freq.", "频次 freq."),
}

FLOW_FIELDS = {
    "零件号": (("零件号", "零件号partnumber"), 1),
    "零件名称": (("零件名称", "零件名称partname"), 1),
    "项目车型": (("项目车型",), 1),
    "供应商名称": (("供应商名称", "供应商名称suppliername"), 1),
    "代码": (("代码", "代码code"), 1),
    "编制日期": (("编制日期", "编制日期date"), 1),
    "修订日期": (("修订日期", "修订日期date", "修订日期update"), 1),
    "版本": (("版本", "版本rev"), 1),
    "团队": (("团队", "团队team"), 1),
}
FLOW_COLUMNS = {
    "工序号": ("工序号",),
    "工序名称": ("工序名称",),
    "操作描述": ("操作描述",),
    "产品特殊特性": ("产品特殊特性",),
    "过程特殊特性": ("过程特殊特性",),
    "制造": ("制造",),
    "运输": ("运输",),
    "存储": ("存储",),
    "检验": ("检验",),
    "返工": ("返工",),
    "报废": ("报废",),
}

SPECIAL_FIELDS = {"零件名称": (("零件名称",), 4), "零件号": (("零件号", "零件编号"), 3), "供应商名称": (("供应商名称",), 6), "供应商编码": (("供应商编码",), 3)}
SPECIAL_COLUMNS = {
    "过程/流程步骤": ("过程/流程步骤", "过程步骤", "工序/流程步骤"),
    "部件(来料检时涉及)": ("部件(来料检时涉及)", "部件（来料检时涉及）"),
    "客户要求/功能要求": ("客户要求/功能要求",),
    "特性名称": ("特性名称",),
    "检验岗位": ("检验岗位",),
    "产品/过程特性分类": ("产品/过程特性分类",),
    "名义值/规格中心值": ("名义值/规格中心值",),
    "规格下限": ("规格下限",),
    "规格上限": ("规格上限",),
    "T1-特性监控方法": ("T1-特性监控方法",),
    "测量设备": ("测量设备",),
    "测量方式": ("测量方式",),
    "防错控制": ("防错控制",),
    "检查控制": ("检查控制",),
    "抽样频率": ("抽样频率",),
    "SPC监控": ("SPC监控",),
    "SPC线上管理计划时间": ("SPC线上管理计划时间",),
    "说明（关键要求/操作参数等）": ("说明（关键要求/操作参数等）", "说明(关键要求/操作参数等)"),
    "现有管理方式风险评估": ("现有管理方式风险评估", "现有管理方式风险"),
    "高风险管理项预防措施": ("高风险管理项预防措施",),
    "序号": ("序号",),
    "零件编号": ("零件编号", "零件号", "零件\n编号"),
    "零件名称": ("零件名称", "零件\n名称"),
    "特性分类": ("特性分类",),
    "特性描述": ("特性描述",),
    "特性值": ("特性值",),
    "特性类别": ("特殊特性类别", "特性类别"),
    "特殊特性种类": ("特殊特性种类",),
    "控制方法（制造过程）": ("控制方法（制造过程）", "控制方法(制造过程)", "控制方法"),
    "防错方案描述": ("防错方案描述",),
    "频次": ("频次", "频率"),
    "样本数": ("样本数", "数量"),
}

PFMEA_ANCHORS = ("过程项功能", "失效影响", "严重度", "现行探测控制", "探测度")
FLOW_MAIN = ("工序名称", "操作描述", "产品特殊特性", "过程特殊特性")
FLOW_TYPES = ("制造", "运输", "存储", "检验", "返工", "报废")
SPECIAL_STEP = "过程/流程步骤"
SPECIAL_RISK = "现有管理方式风险评估"
SPECIAL_PREVENTION = "高风险管理项预防措施"
SPECIAL_COLUMNS_REQUIRED = tuple(SPECIAL_COLUMNS)[:18]
SPECIAL_PARENT = "T1-特性监控方法"
SPECIAL_ALLOWED = ("关键特殊特性", "重要特殊特性", "NA", "[G]", "[Z]", "G", "Z")
SPECIAL_CONTROL = frozenset(x.lower() for x in SPECIAL_ALLOWED if x != "NA")
FLOW_GZ = frozenset(("【g】", "【z】", "[g]", "[z]", "g", "z"))
FLOW_GZX = FLOW_GZ | {"【x】", "[x]", "x"}


@contextmanager
def open_process_workbook(doc: Original, *, doc_type: PpapDocumentType) -> Iterator[CarrierWorkbook]:
    with open_carrier_workbook(doc, doc_type=doc_type) as carrier:
        yield carrier


def frozen_text(doc: Original, batch: GroupContextInput, clause_id: str) -> str:
    return clause_rule_text(doc, batch, customer="理想", clause_id=clause_id)


def word(raw: object) -> str:
    return "" if raw is None else str(raw).strip()


def compact(raw: object) -> str:
    return "".join(word(raw).split())


def label_key(raw: object) -> str:
    return compact(raw).lower().replace("（", "(").replace("）", ")")


def filled(raw: object, blank: Sequence[str] = DEFAULT_BLANK) -> bool:
    return bool(word(raw)) and word(raw).lower() not in blank


def fact_sources(*facts: RawFact[Any]) -> tuple[EvidenceSource, ...]:
    return tuple(dict.fromkeys(src for fact in facts for src in (fact.searched.searched_sources if isinstance(fact, MissingSlot) else (fact.source,)) if src is not None))


def raw(fact: RawFact[Any]) -> Any:
    return fact.raw if isinstance(fact, Read) else None


class Proof:
    """Collect independent checks and retain the original evidence for each one."""

    def __init__(self, carrier: CarrierWorkbook, rule_text: str) -> None:
        self.carrier = carrier
        self.rule_text = rule_text
        self.outcomes: list[PointOutcome] = []
        self.target_checks: list[TargetCheckpoint] = []
        self.witnesses: dict[EvidenceSource, None] = {}
        self.ids: set[str] = set()

    def point(self, field: str) -> str:
        return unique_point_id(self.ids, field)

    def met(self, *sources: EvidenceSource) -> None:
        self.witnesses.update(dict.fromkeys(sources))

    def observe(self, field: str, *facts: RawFact[Any]) -> bool:
        unread = tuple(fact for fact in facts if isinstance(fact, Unread))
        if unread:
            self.gap(field, "；".join(dict.fromkeys(fact.reason for fact in unread)), *fact_sources(*unread))
        return not unread

    def gap(self, field: str, reason: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(field), scope_label=field, reason=reason, sources=sources))

    def fail(self, field: str, requirement: str, observation: str, *sources: EvidenceSource, scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier, point_id=self.point(field), requirement=requirement, observation=observation, rule_text=self.rule_text, preferred_quotes=(field,), sources=sources, scope=scope
            )
        )

    def require(self, field: str, fact: RawFact[Any], blank: Sequence[str] = DEFAULT_BLANK) -> bool:
        if not self.observe(field, fact):
            return False
        if isinstance(fact, MissingSlot):
            self.fail(field, f"提供“{field}”字段并填写内容", f"未找到“{field}”字段", *fact_sources(fact))
            return False
        assert isinstance(fact, Read)
        if filled(fact.raw, blank):
            if self.carrier.source_format == "pdf" and isinstance(fact.source.locator, ExcelCell):
                # Presence is decided on the full printed value. This does not certify scalar equality.
                printed = self.carrier.printed_cell(fact.source.locator, presence_only=True)
                if printed is None or not filled(printed.excerpt, blank):
                    self.gap(field, "无法在原件核实该字段的填写内容", fact.source)
                    return False
                self.met(printed)
                return True
            self.met(fact.source)
            return True
        source = self.carrier.translate_source(fact.source)
        if word(fact.raw) == source.excerpt.strip():
            self.outcomes.append(violated_non_empty(self.carrier, point_id=self.point(field), field=field, source=fact.source, blank_tokens=blank, rule_text=self.rule_text, preferred_quotes=(field,)))
        else:
            self.fail(field, f"“{field}”必须填写有效内容", f"“{field}”没有有效内容", *(s for s in (fact.label_source, fact.source) if s is not None))
        return False

    def finish(self) -> ClauseProof | PreparedProof:
        if self.carrier.issue is not None:
            return issue_proof(self.carrier, rule_text=self.rule_text, requirement="提供可审核表格")
        if self.witnesses or not self.outcomes:
            summary = "部分核对项符合要求" if self.outcomes else ""
            self.outcomes.append(met_outcome(self.carrier, *self.witnesses, summary=summary))
        return finish_carrier(self.carrier, self.outcomes, target_checks=self.target_checks)


def sheet_region(carrier: CarrierWorkbook, sheet: Worksheet, start: int = 1, end: int | None = None, width: int | None = None) -> EvidenceSource:
    return EvidenceSource(
        file_version_id=carrier.file_version_id,
        kind="structure",
        locator=ExcelRange(sheet=sheet.title, start=f"A{start}", end=f"{get_column_letter(width or sheet.max_column)}{max(start, end or sheet.max_row)}"),
    )


class Sheet:
    def __init__(self, carrier: CarrierWorkbook, ws: Worksheet) -> None:
        self.carrier = carrier
        self.ws = ws
        self.ops = DefaultExcelOps()

    def region(self, start: int = 1, end: int | None = None, width: int | None = None) -> EvidenceSource:
        return sheet_region(self.carrier, self.ws, start, end, width)

    def merge(self, row: int, col: int) -> Any:
        return self.ops.get_detailed_merge_info(self.ws, row, col)

    def cell(self, row: int, col: int, *, inherit: bool = True, label: EvidenceSource | None = None) -> RawFact[Any]:
        merged = self.merge(row, col) if inherit else None
        if merged is not None:
            row, col = merged.min_row, merged.min_col
        cell = self.ws.cell(row, col)
        value = cell.value
        source = EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=ExcelCell(sheet=self.ws.title, cell=cell.coordinate), excerpt=word(value)[:500])
        if cell.data_type == "e" or UNREADABLE in word(value) or (value is None and self.carrier.uncomputed(self.ws, row, col)):
            return Unread("原件单元格的值无法读取", source)
        return Read(value, source, label)

    def right_of(self, row: int, col: int) -> int:
        merged = self.merge(row, col)
        return (merged.max_col if merged is not None else col) + 1

    def find_label(self, aliases: tuple[str, ...], max_rows: int, max_cols: int) -> tuple[int, int] | None:
        return resolver.find_field_label(self.ops, self.ws, aliases=aliases, max_row=max_rows, max_col=max_cols)

    def header(self, anchors: Mapping[str, tuple[str, ...]], *, hits: int, max_rows: int, max_cols: int, compact_match: bool = True) -> int | None:
        return resolver.find_header_row(self.ops, self.ws, keyword_map=anchors, header_hit=hits, max_row=max_rows, max_col=max_cols, compact_match=compact_match)

    def original_header(self, aliases: Mapping[str, tuple[str, ...]], *, hits: int) -> int | None:
        """Search only written cells, including header rows beyond the template's normal bounds."""
        labels = {label_key(alias) for choices in aliases.values() for alias in choices}
        candidates: dict[int, list[int]] = {}
        for row, col in self.ops.iter_filled_cell_positions(self.ws, row_min=1, row_max=self.ws.max_row, col_min=1, col_max=self.ws.max_column):
            value = label_key(self.ws.cell(row, col).value)
            if any(label in value for label in labels):
                candidates.setdefault(row, []).append(col)
        best_row, best_count = None, hits - 1
        for row, cols in candidates.items():
            if len(cols) <= best_count:
                continue
            found, _ = resolver.find_columns_near_header(self.ops, self.ws, header_row=row, keyword_map=aliases, band=0, max_col=max(cols), compact_match=True)
            count = len(set(found.values()))
            if count > best_count:
                best_row, best_count = row, count
                if count == len(aliases):
                    break
        return best_row


def select(carrier: CarrierWorkbook, kind: PpapDocumentType, *, history: bool = False, embedded: bool = False) -> tuple[Sheet, ...]:
    if carrier.workbook is None:
        return ()
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    if history:
        include, exclude = ("变更履历", "更新履历"), ()
    elif embedded:
        include, exclude = ("流程图", "flow"), ()
    elif kind == PFMEA:
        include, exclude = ("pfmea",), ("变更", "更新", "评分", "准则", "評分", "準則", "数据库", "rating", "ap")
    elif kind == CP:
        include, exclude = ("控制计划", "总成"), ("变更",)
    elif kind == FLOW:
        include, exclude = ("过程流程图", "pfc", "pfd", "process flow", "流程图"), ()
    else:
        include, exclude = ("特性清单",), ("变更", "填写说明")
    selected, _ = carrier.select_sheets(include=include, exclude=exclude)
    eligible = tuple(
        Sheet(carrier, ws) for ws in carrier.workbook.worksheets if (kind in (CP, FLOW) and not embedded or ws.sheet_state == "visible") and not any(term in ws.title.lower() for term in exclude)
    )
    named = tuple(sheet for sheet in eligible if sheet.ws in selected)
    if named or embedded:
        return named
    if kind == CP and not history:
        return tuple(Sheet(carrier, ws) for ws in carrier.workbook.worksheets[:1])
    aliases: Mapping[str, tuple[str, ...]]
    if history:
        aliases, count, limits = {"修订日期": ("修订日期",)}, 1, (120, 40)
    elif kind == PFMEA:
        aliases = {key: PFMEA_COLUMNS[key] for key in PFMEA_ANCHORS}
        return tuple(sheet for sheet in eligible if sheet.original_header(aliases, hits=2) is not None)
    elif kind == FLOW:
        aliases, count, limits = {key: FLOW_COLUMNS[key] for key in FLOW_MAIN}, 2, (80, 80)
    else:
        aliases, count, limits = SPECIAL_COLUMNS, 2, (12, 64)
    return tuple(sheet for sheet in eligible if sheet.header(aliases, hits=count, max_rows=limits[0], max_cols=limits[1]) is not None)


def first_sheet(proof: Proof, kind: PpapDocumentType, *, unique: bool = False, history: bool = False) -> Sheet | None:
    sheets = select(proof.carrier, kind, history=history)
    if sheets and (not unique or len(sheets) == 1):
        return sheets[0]
    if proof.carrier.issue is None:
        name = "变更履历表" if history else kind.get_type_name()
        proof.fail(name, f"提供一张可识别的{name}主表", f"找到{len(sheets)}张{name}表", *(sheet.region() for sheet in sheets))
    return None


def right_fields(
    sheet: Sheet, specs: Mapping[str, tuple[tuple[str, ...], int]], *, max_rows: int, max_cols: int, blockers: Mapping[str, tuple[tuple[str, ...], int]] | None = None
) -> dict[str, RawFact[Any]]:
    # One-column slots also occur vertically merged. For longer slots, a
    # following label terminates the search, including bilingual labels.
    stop_specs = blockers if blockers is not None else specs
    bounded = sheet.region(1, min(max_rows, sheet.ws.max_row), min(max_cols, sheet.ws.max_column))
    facts: dict[str, RawFact[Any]] = {}
    for name, (aliases, width) in specs.items():
        label = sheet.find_label(aliases, max_rows, max_cols)
        if label is None:
            facts[name] = MissingSlot(ReadScope(total=1, checked=1, searched_sources=(bounded,)))
            continue
        row, col = label
        marker = sheet.cell(row, col)
        assert isinstance(marker, Read)
        start = sheet.right_of(row, col)
        fact = sheet.cell(row, start, label=marker.source)
        for candidate in range(start, min(start + width, sheet.ws.max_column + 1)):
            observed = sheet.cell(row, candidate, label=marker.source)
            if isinstance(observed, Unread):
                fact = observed
                break
            text = label_key(raw(observed)).rstrip(":：")
            if any(text == label_key(alias).rstrip(":：") or (blockers is not None and inline_match(text, alias)) for other, (options, _) in stop_specs.items() if other != name for alias in options):
                fact = Read(None, marker.source, marker.source)
                break
            if word(raw(observed)):
                fact = observed
                break
        facts[name] = fact
    return facts


def pfmea_fields(sheets: Sequence[Sheet], names: Sequence[str]) -> dict[str, RawFact[Any]]:
    fields: dict[str, RawFact[Any]] = {}
    for sheet in sheets:
        found = right_fields(sheet, {name: PFMEA_FIELDS[name] for name in names}, max_rows=60, max_cols=40)
        fields.update({name: fact for name, fact in found.items() if name not in fields or isinstance(fields[name], MissingSlot)})
    return fields


@dataclass(frozen=True)
class Detail:
    sheet: Sheet
    headers: dict[str, tuple[int, int]]
    rows: tuple[int, ...]
    area: EvidenceSource

    def column(self, name: str) -> int:
        return self.headers[name][1]

    def fact(self, row: int, name: str) -> RawFact[Any]:
        return self.sheet.cell(row, self.column(name))

    def fields(self, *names: str) -> Iterator[dict[str, RawFact[Any]]]:
        return ({name: self.fact(row, name) for name in names if name in self.headers} for row in self.rows)


def detail(
    proof: Proof,
    sheet: Sheet,
    aliases: Mapping[str, tuple[str, ...]],
    required: Sequence[str],
    *,
    header_anchors: Sequence[str],
    row_anchors: Sequence[str],
    max_rows: int,
    max_cols: int,
    min_hits: int = 2,
    band: int = 2,
    stops: Sequence[str] = (),
    blank_streak: int | None = None,
    blank: Sequence[str] = DEFAULT_BLANK,
    expand: bool = True,
    section_headers: bool = False,
    compact_match: bool = True,
    first: bool = True,
) -> Detail | None:
    anchor_aliases = {name: aliases[name] for name in header_anchors}
    header = sheet.header(anchor_aliases, hits=min_hits, max_rows=max_rows, max_cols=max_cols, compact_match=compact_match)
    region = sheet.region(1, min(max_rows, sheet.ws.max_row), min(max_cols, sheet.ws.max_column))
    if header is None:
        proof.fail("明细表表头", "提供含所需列的明细表", "未找到明细表表头", region)
        return None
    headers, _ = resolver.find_columns_near_header(
        sheet.ops,
        sheet.ws,
        header_row=header,
        keyword_map=aliases,
        band=band,
        max_col=max_cols,
        compact_match=compact_match,
    )
    missing = [name for name in required if name not in headers]
    if missing:
        for name in missing:
            proof.fail(name, f"在明细表中提供“{name}”列", f"明细表缺少“{name}”列", region)
        return None
    if not row_anchors:
        return Detail(sheet, headers, (), sheet.region(header))
    anchor_names = [name for name in row_anchors if name in headers]
    if first:
        anchor_names = anchor_names[:1]
    used = set(required) | set(anchor_names)
    start = max(resolver.data_start_row(sheet.ops, sheet.ws, *headers[name]) for name in used)
    left, right = detail_table_bounds(sheet.ws, header_row=header, columns=(headers[name][1] for name in used)) if section_headers else (1, 1)
    rows: list[int] = []
    blank_count = 0
    row = start
    stop = tuple(label_key(value) for value in stops)
    repeated = {name: tuple(label_key(value) for value in aliases[name]) for name in used}
    last = sheet.ws.max_row
    while row <= last:
        if stop and any(any(token in label_key(value) for token in stop) for value in sheet.ops.iter_effective_row_values(sheet.ws, row)):
            break
        anchor_facts = [sheet.cell(row, headers[name][1]) for name in anchor_names]
        active = any(isinstance(fact, Unread) or filled(raw(fact), blank) for fact in anchor_facts)
        if not active:
            blank_count += bool(rows)
            if blank_streak is not None and blank_count >= blank_streak:
                break
            row += 1
            continue
        blank_count = 0
        values = {name: label_key(raw(sheet.cell(row, headers[name][1]))) for name in used}
        matches = {name for name, value in values.items() if value and any(token == value or (len(token) >= 3 and token in value) for token in repeated[name])}
        is_repeat = bool(matches.intersection(anchor_names)) and len(matches) >= min(2, len(used))
        is_section = section_headers and detail_section_header_merge(sheet.ws, row, table_left=left, table_right=right) is not None
        if not (is_repeat or is_section):
            rows.append(row)
        merged = sheet.merge(row, headers[anchor_names[0]][1]) if not expand and anchor_names else None
        row = merged.max_row + 1 if merged is not None else row + 1
    return Detail(sheet, headers, tuple(rows), sheet.region(header, max(header, row - 1)))


def require_rows(proof: Proof, table: Detail, field: str) -> bool:
    if table.rows:
        return True
    proof.fail(field, f"填写至少一行“{field}”", f"没有“{field}”有内容的数据行", table.area)
    return False


def inline_match(text: str, alias: str) -> bool:
    return resolver.label_prefix_match(text, label_key(alias).rstrip(":："))


def inline_value(value: object, aliases: Sequence[str]) -> str:
    text = label_key(value)
    options = sorted({label_key(alias) for alias in aliases}, key=len, reverse=True)
    while matched := next((alias for alias in options if text.startswith(alias)), None):
        text = text[len(matched) :].lstrip(":：")
    return text.strip()


CP_INLINE = {
    "版本": ("版本", "rev.", "rev"),
    "零件号": ("零件号", "partnumber", "partno."),
    "零件名称": ("零件名称", "partname"),
    "多功能小组": ("多功能小组", "mulfunctionteam", "multifunctionteam"),
    "公司": ("公司", "company"),
    "公司代码": ("公司代码", "companycode"),
    "公司批准日期": ("公司批准/日期", "companyappr./date", "companyappr/date", "comparyappr./date"),
    "其它批准日期": ("其它批准/日期(如需要)", "其它批准/日期", "otherappro./date(ifneed)"),
    "顾客工程批准日期": ("顾客工程批准/日期(如需要)", "customerengneeringappro./date(ifneed)", "customerengineeringappro./date(ifneed)"),
    "顾客质量批准日期": ("顾客质量批准/日期(如需要)", "customerqualityappro./date(ifneed)"),
}
STAGE = {
    "样件": re.compile(r"样件|\b(?:sample|ots)\b", re.ASCII),
    "试生产": re.compile(r"试生产|\b(?:pre-launch|pp)\b", re.ASCII),
    "生产": re.compile(r"(?<!试)生产|\b(?:production|sop)\b", re.ASCII),
}
CHECKED = frozenset("■☑✓√✔")
BOX = re.compile(r"([^■☑✓√✔□☐]+)([■☑✓√✔□☐])")


def control_stages(proof: Proof, sheet: Sheet) -> dict[str, EvidenceSource] | None:
    aliases = CP_FIELDS["控制计划类型"][0]
    position = sheet.find_label(aliases, 140, 80)
    if position is None:
        # A converted cell can contain both the type label and its first option.
        for row, col in sheet.ops.iter_filled_cell_positions(sheet.ws, row_min=1, row_max=60, col_min=1, col_max=40):
            text = str(sheet.ws.cell(row, col).value or "")
            remainder = inline_value(text, aliases)
            if remainder != label_key(text) and any(pattern.search(remainder) for pattern in STAGE.values()):
                position = row, col
                break
    if position is None:
        proof.fail("控制计划类型", "填写控制计划类型并勾选适用阶段", "表头缺少“控制计划类型”字段", sheet.region(1, min(60, sheet.ws.max_row)))
        return None
    start, end = max(1, position[0] - 2), min(sheet.ws.max_row, position[0] + 2)
    cells: dict[tuple[int, int], Read[Any]] = {}
    for row, col in sheet.ops.iter_filled_cell_positions(sheet.ws, row_min=start, row_max=end, col_min=1, col_max=40):
        fact = sheet.cell(row, col)
        if not proof.observe("控制计划类型", fact):
            return None
        assert isinstance(fact, Read)
        text = label_key(fact.raw)
        if any(inline_match(text, alias) for field, (aliases, _) in CP_FIELDS.items() if field != "控制计划类型" for alias in aliases):
            continue
        cells[row, col] = fact
    checked = {position: fact for position, fact in cells.items() if CHECKED.intersection(word(fact.raw))}
    result: dict[str, EvidenceSource] = {}
    for (row, col), cell in cells.items():
        text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", word(cell.raw).lower())
        options = BOX.findall(text)
        if len(options) >= 2:
            for option, mark in options:
                if mark in CHECKED:
                    for role, pattern in STAGE.items():
                        if pattern.search(option):
                            result[role] = cell.source
            continue
        mark_source = None
        if (row, col) in checked:
            mark_source = cell.source
        elif not {"□", "☐"}.intersection(text):
            mark_source = next((fact.source for (r, c), fact in checked.items() if abs(row - r) <= 1 and abs(col - c) <= 1), None)
        if mark_source is not None:
            for role, pattern in STAGE.items():
                if pattern.search(text):
                    result[role] = mark_source
    return result


def control_headers(proof: Proof, sheet: Sheet) -> None:
    right = {name: spec for name, spec in CP_FIELDS.items() if name not in CP_INLINE and name != "控制计划类型"}
    for name, fact in right_fields(sheet, right, max_rows=140, max_cols=80, blockers=CP_FIELDS).items():
        proof.require(name, fact, NA_BLANK)

    seen: set[str] = set()
    for row, col in sheet.ops.iter_filled_cell_positions(sheet.ws, row_min=1, row_max=60, col_min=1, col_max=40):
        cell = sheet.cell(row, col)
        assert not isinstance(cell, MissingSlot)
        text = label_key(sheet.ws.cell(row, col).value)
        for role, aliases in CP_INLINE.items():
            if role in seen and role != "其它批准日期":
                continue
            labels = CP_FIELDS[role][0] + (aliases[:2] if role == "其它批准日期" else ())
            if not any(inline_match(text, alias) for alias in labels):
                continue
            seen.add(role)
            if isinstance(cell, Unread):
                proof.observe(role, cell)
            else:
                proof.require(role, Read(inline_value(cell.raw, aliases), cell.source), NA_BLANK)
    for role in CP_INLINE.keys() - seen:
        proof.fail(role, f"提供并填写“{role}”", f"表头缺少“{role}”字段", sheet.region(1, min(60, sheet.ws.max_row), min(40, sheet.ws.max_column)))


def control_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, anchor: Sequence[str]) -> Detail | None:
    return detail(
        proof,
        sheet,
        CP_COLUMNS,
        required,
        header_anchors=("特殊特性分类", "工序名称", "控制方法", "频率频次"),
        row_anchors=anchor,
        max_rows=40,
        max_cols=80,
        min_hits=1,
        stops=("反应计划", "reaction plan", "备注"),
        blank_streak=20,
        blank=NA_BLANK,
        section_headers=True,
    )


def pfmea_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, anchor: str | None = None) -> Detail | None:
    candidates = tuple(dict.fromkeys((*PFMEA_ANCHORS, *required)))
    return detail(
        proof,
        sheet,
        PFMEA_COLUMNS,
        required,
        header_anchors=candidates,
        row_anchors=(anchor,) if anchor else (),
        max_rows=120,
        max_cols=40,
        blank_streak=200,
        blank=NA_BLANK,
        expand=False,
    )


def flow_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, definitions: bool = False) -> Detail | None:
    return detail(
        proof,
        sheet,
        FLOW_COLUMNS,
        required,
        header_anchors=("工序名称", *FLOW_TYPES) if definitions else FLOW_MAIN,
        row_anchors=("工序名称",),
        max_rows=80,
        max_cols=80,
        stops=("说明",),
        expand=not definitions,
        section_headers=True,
        compact_match=False,
    )


def special_detail(proof: Proof, sheet: Sheet, required: Sequence[str], *, risk: bool = False) -> Detail | None:
    return detail(
        proof,
        sheet,
        SPECIAL_COLUMNS,
        required,
        header_anchors=tuple(SPECIAL_COLUMNS),
        row_anchors=(SPECIAL_STEP, SPECIAL_RISK) if risk else (SPECIAL_STEP,),
        max_rows=12,
        max_cols=64,
        blank_streak=8,
        stops=("备注",),
        first=not risk,
    )


def pfmea_dates(proof: Proof, fields: Mapping[str, RawFact[Any]], history: Sheet) -> None:
    header = history.find_label(("修订日期",), max_rows=120, max_cols=40)
    if header is None:
        proof.fail("修订日期", "在变更履历中提供修订日期列", "未找到修订日期列", history.region(1, min(120, history.ws.max_row), min(40, history.ws.max_column)))
        return
    header_row, column = header
    dates: list[RawFact[Any]] = []
    for row in range(resolver.data_start_row(history.ops, history.ws, header_row, column), history.ws.max_row + 1):
        merged = history.merge(row, column)
        if merged is not None and merged.min_row != row:
            continue
        date = history.carrier.translate_fact(history.cell(row, column))
        if isinstance(date, Unread) or (filled(raw(date), NA_BLANK) and label_key(raw(date)) != "修订日期"):
            dates.append(date)
    if not dates:
        proof.fail("修订日期", "填写至少一行修订日期", "变更履历没有修订日期", history.region(header_row))
        return
    for name, authority in (("PFMEA开始日期", dates[0]), ("PFMEA修订日期", dates[-1])):
        checked = check_calendar_day(
            proof.carrier, fields[name], authority, point_id=proof.point(name), field=name, authority_role="变更履历的修订日期", rule_text=quote_clause(proof.rule_text, "为同一天")
        )
        proof.outcomes.extend(checked.outcomes)
        proof.target_checks.extend(checked.target_checks)


def check_scores(proof: Proof, sheet: Sheet, formula: PfmeaScoreFormula) -> None:
    severity = formula.maximum
    field, score = ("失效影响", "严重度") if severity else ("现行探测控制", "探测度")
    table = pfmea_detail(proof, sheet, (field, score))
    if table is None:
        return
    requirement = "为三个维度逐一填写括号内的严重度分值" if severity else "在每个探测措施后填写括号内的探测度分值"
    found = False
    for row, details, rating in proof.carrier.score_rows(sheet.ws, table.headers[field], table.headers[score]):
        if isinstance(details, Read) and not word(details.raw):
            continue
        found = True
        if not proof.observe(field, details):
            continue
        required = check_scalar(rating, RATING_REQUIRED, field=score, point_id=proof.point(f"{score}-{row}-填写"), rule_quote=quote_clause(proof.rule_text, score))
        proof.outcomes.extend(required.outcomes)
        proof.target_checks.extend(required.target_checks)
        values, _ = formula.scores(word(raw(details)))
        if not values:
            proof.fail(field, requirement, f"“{field}”未逐项填写括号内的分值", *fact_sources(details))
        elif required.status == "PASS" and isinstance(details, Read) and isinstance(rating, Read):
            if not re.fullmatch(r"[+-]?\d+", word(rating.raw)):
                proof.fail(score, f"“{score}”须为整数", f"“{score}”的原值为“{word(rating.raw)}”", rating.source)
                continue
            operands = ScoreOperands(formula=formula, description=details.source, scores=values)
            checked = check_pfmea_score(rating, operands, point_id=proof.point(f"{score}-{row}"), field=score, rule_quote=quote_clause(proof.rule_text, score))
            proof.outcomes.extend(checked.outcomes)
            proof.target_checks.extend(checked.target_checks)
    if not found:
        proof.fail(field, f"填写至少一行“{field}”", f"没有“{field}”有内容的数据行", table.area)


def connector_rows(
    carrier: CarrierWorkbook,
    ws: Worksheet,
    *,
    row_min: int,
    row_max: int,
    col_min: int,
    col_max: int,
) -> set[int] | None:
    """
    Return rows covered by connectors whose endpoints attach to process symbols.
    None means the drawing could not be read (unsupported format or parse failure).
    """
    if carrier.source_format not in ("xlsx", "xlsm"):
        return None

    evidence_rows: set[int] = set()
    excel_ops = DefaultExcelOps()
    ns_rel = {"rel": "http://schemas.openxmlformats.org/package/2006/relationships"}
    drawing_rel_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    ns_xdr = {"xdr": "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"}
    try:
        with zipfile.ZipFile(carrier.doc.path) as zf:
            sheet_xml_path = excel_ops._resolve_sheet_xml_path(zf, ws.title)
            if not sheet_xml_path:
                return None

            sheet_xml = ET.fromstring(zf.read(sheet_xml_path))
            rels_path = excel_ops._sheet_rels_path(sheet_xml_path)
            if rels_path not in zf.namelist():
                return set()

            rels_xml = ET.fromstring(zf.read(rels_path))
            rel_map = {rel.attrib.get("Id", ""): rel.attrib.get("Target", "") for rel in rels_xml.findall("rel:Relationship", ns_rel)}
            drawing_targets: list[str] = []
            for node in sheet_xml.iter():
                if excel_ops._xml_local_name(node.tag) != "drawing":
                    continue
                rel_id = node.attrib.get(drawing_rel_attr, "")
                target = excel_ops._normalize_zip_target(posixpath.dirname(sheet_xml_path), rel_map.get(rel_id, ""))
                if target and target in zf.namelist():
                    drawing_targets.append(target)

            for drawing_path in drawing_targets:
                drawing_xml = ET.fromstring(zf.read(drawing_path))
                for anchor in drawing_xml.findall("xdr:twoCellAnchor", ns_xdr):
                    if anchor.find("xdr:cxnSp", ns_xdr) is None:
                        continue
                    from_node = anchor.find("xdr:from", ns_xdr)
                    to_node = anchor.find("xdr:to", ns_xdr)
                    if from_node is None or to_node is None:
                        continue

                    def child_int(node: ET.Element, tag: str) -> int:
                        child = node.find(tag, ns_xdr)
                        return int((child.text if child is not None else None) or "0")

                    from_row = child_int(from_node, "xdr:row") + 1
                    from_col = child_int(from_node, "xdr:col") + 1
                    from_row_offset = child_int(from_node, "xdr:rowOff")
                    from_col_offset = child_int(from_node, "xdr:colOff")
                    to_row = child_int(to_node, "xdr:row") + 1
                    to_col = child_int(to_node, "xdr:col") + 1
                    to_row_offset = child_int(to_node, "xdr:rowOff")
                    to_col_offset = child_int(to_node, "xdr:colOff")

                    connector = anchor.find("xdr:cxnSp", ns_xdr)
                    assert connector is not None
                    ns_transform = {**ns_xdr, "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
                    transform = connector.find("xdr:spPr/a:xfrm", ns_transform)
                    flip_h = transform is not None and transform.attrib.get("flipH") in {"1", "true"}
                    flip_v = transform is not None and transform.attrib.get("flipV") in {"1", "true"}

                    first_row = to_row if flip_v else from_row
                    first_row_offset = to_row_offset if flip_v else from_row_offset
                    first_col = to_col if flip_h else from_col
                    first_col_offset = to_col_offset if flip_h else from_col_offset
                    second_row = from_row if flip_v else to_row
                    second_row_offset = from_row_offset if flip_v else to_row_offset
                    second_col = from_col if flip_h else to_col
                    second_col_offset = from_col_offset if flip_h else to_col_offset

                    shape_row_min = min(first_row, second_row)
                    shape_row_max = max(first_row, second_row)
                    shape_col_min = min(first_col, second_col)
                    shape_col_max = max(first_col, second_col)
                    rows_overlap = not (shape_row_max < row_min or shape_row_min > row_max)
                    cols_overlap = not (shape_col_max < col_min or shape_col_min > col_max)
                    if not (rows_overlap and cols_overlap):
                        continue

                    same_symbol_column = first_col == second_col
                    if not (
                        _connector_endpoint_is_attached(
                            excel_ops,
                            ws,
                            row=first_row,
                            col=first_col,
                            row_offset=first_row_offset,
                            col_offset=first_col_offset,
                            same_symbol_column=same_symbol_column,
                        )
                        and _connector_endpoint_is_attached(
                            excel_ops,
                            ws,
                            row=second_row,
                            col=second_col,
                            row_offset=second_row_offset,
                            col_offset=second_col_offset,
                            same_symbol_column=same_symbol_column,
                        )
                    ):
                        continue

                    overlap_start = max(row_min, shape_row_min)
                    overlap_end = min(row_max, shape_row_max)
                    for row in range(overlap_start, overlap_end + 1):
                        evidence_rows.add(row)

                    # Merged cells share the same visual endpoint area. If a connector
                    # endpoint lands inside a merged cell within the process-flow area,
                    # treat all rows in that merged range as covered evidence rows.
                    for endpoint_row, endpoint_col in ((first_row, first_col), (second_row, second_col)):
                        if not (row_min <= endpoint_row <= row_max and col_min <= endpoint_col <= col_max):
                            continue
                        merged_endpoint = excel_ops.get_detailed_merge_info(ws, endpoint_row, endpoint_col)
                        if not merged_endpoint:
                            continue
                        if merged_endpoint.max_col < col_min or merged_endpoint.min_col > col_max:
                            continue
                        merged_row_start = max(row_min, merged_endpoint.min_row)
                        merged_row_end = min(row_max, merged_endpoint.max_row)
                        for row in range(merged_row_start, merged_row_end + 1):
                            evidence_rows.add(row)
        return evidence_rows
    except (OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile):
        logger.warning("流程图连线解析失败")
        return None


def _connector_endpoint_is_attached(
    excel_ops: DefaultExcelOps,
    ws: Worksheet,
    *,
    row: int,
    col: int,
    row_offset: int,
    col_offset: int,
    same_symbol_column: bool,
) -> bool:
    if not excel_ops.get_effective_cell_value(ws, row, col, strip=True):
        return False

    column_dimension = ws.column_dimensions.get(get_column_letter(col))
    column_width = getattr(column_dimension, "width", None)
    if column_width is None:
        column_width = ws.sheet_format.defaultColWidth or 8.43
    column_emu = pixels_to_EMU(max(1, int(float(column_width) * 7 + 5)))
    if not 0.2 <= col_offset / column_emu <= 0.8:
        return False

    if same_symbol_column:
        return True

    row_height = ws.row_dimensions[row].height or ws.sheet_format.defaultRowHeight or 15
    row_emu = int(pixels_to_EMU(max(1, points_to_pixels(float(row_height)))))
    return bool(0.2 <= row_offset / row_emu <= 0.8)


def flow_definitions(proof: Proof, table: Detail, *, connections: bool) -> None:
    if not require_rows(proof, table, "工序名称"):
        return
    rows: dict[int, set[str] | None] = {}
    witnesses: dict[int, tuple[EvidenceSource, ...]] = {}
    for row in table.rows:
        name = table.fact(row, "工序名称")
        values = tuple(table.fact(row, field) for field in FLOW_TYPES)
        present = {field for field, fact in zip(FLOW_TYPES, values, strict=True) if filled(raw(fact))}
        # These two clauses count written marks, never drawings over empty cells.
        # A positive mark needs its own cell. A negative search needs the complete band.
        marked = fact_sources(name, *(fact for fact in values if filled(raw(fact))))
        if present and not connections:
            witnesses[row] = marked
        else:
            columns = [table.column(field) for field in ("工序名称", *FLOW_TYPES)]
            band = ExcelRange(sheet=table.sheet.ws.title, start=ref(row, min(columns)), end=ref(row, max(columns)))
            area = EvidenceSource(file_version_id=proof.carrier.file_version_id, kind="structure", locator=band)
            witnesses[row] = (*marked, area)
        if not proof.observe("工序名称", name):
            rows[row] = None
        elif any(isinstance(fact, Unread) for fact in values) and (not present or connections):
            proof.observe("工序定义", *values)
            rows[row] = None
        else:
            rows[row] = present
            if present:
                proof.met(*witnesses[row])
            else:
                proof.fail("工序定义", "在制造、运输、存储、检验、返工、报废中至少填一列", "该工序的六类定义均为空", *witnesses[row])

    if not connections or len(rows) < 2:
        return
    columns = [table.column(name) for name in ("工序名称", *FLOW_TYPES)]
    evidence = connector_rows(proof.carrier, table.sheet.ws, row_min=min(rows), row_max=max(rows), col_min=min(columns), col_max=max(columns))
    for previous, current in zip(table.rows, table.rows[1:]):
        before, after = rows[previous], rows[current]
        if before is None or after is None or before & after:
            continue
        sources = (*witnesses[previous], *witnesses[current])
        if evidence is None:
            proof.gap("工序连线", "无法读取图形连线，需确认相邻工序是否相连", *sources)
        elif not all(index in evidence for index in range(previous, current + 1)):
            proof.fail("工序连线", "用连接线连接相邻工序的有内容区域", "两道相邻工序没有同列标记，也没有连接其有内容区域的连线", *sources)


def split_lines(value: object) -> list[str]:
    return [word(line) for line in word(value).splitlines() if word(line)]


def native_flow_rows(carrier: CarrierWorkbook) -> Iterator[dict[str, Read[str]]]:
    """Read operation records from PDF geometry when conversion joined original rows."""
    fields = ("工序名称", "操作描述", "过程特殊特性")
    layout: dict[str, fitz.Rect] = {}
    with fitz.open(carrier.doc.path) as document:
        for page in document:
            if "代码填写供应商代码" in compact(page.get_text()):
                continue
            words = page.get_text("words")
            cell_text: dict[tuple[float, ...], str] = {}
            for table in page.find_tables().tables:
                if table.col_count < 10:
                    continue
                header_bottom = table.bbox[1]
                headers: dict[str, fitz.Rect] = {}
                categories: list[fitz.Rect] = []
                for index, values in enumerate(table.extract()[:10]):
                    for column, value in enumerate(values):
                        name = compact(value)
                        bounds = table.rows[index].cells[column]
                        if bounds and name in fields:
                            headers[name] = fitz.Rect(bounds)
                        if bounds and name == "特性类别":
                            categories.append(fitz.Rect(bounds))
                if len(headers) == len(fields) and len(categories) >= 2:
                    layout = {**headers, "过程特性类别": max(categories, key=lambda cell: cell.x0)}
                    header_bottom = max(cell.y1 for cell in layout.values())
                if not layout:
                    continue
                cells = [fitz.Rect(bounds) for bounds in table.cells if bounds]
                for native_row in table.rows:
                    top, bottom = native_row.bbox[1], native_row.bbox[3]
                    if top < header_bottom - 0.1:
                        continue
                    y = top + min(0.1, (bottom - top) / 2)
                    record: dict[str, Read[str]] = {}
                    for name, column in layout.items():
                        x = (column.x0 + column.x1) / 2
                        matches = [cell for cell in cells if cell.x0 < x < cell.x1 and cell.y0 < y < cell.y1]
                        bounds = min(matches, key=lambda cell: cell.get_area()) if matches else fitz.Rect(column.x0, top, column.x1, bottom)
                        bounds = bounds & fitz.Rect(column.x0, bounds.y0, column.x1, bounds.y1)
                        if name == "操作描述" and "工序名称" in record:
                            location = record["工序名称"].source.locator
                            assert isinstance(location, PdfPage) and location.region is not None
                            bounds = fitz.Rect(column.x0, location.region[1], column.x1, location.region[3])
                        identity = tuple(bounds)
                        if identity not in cell_text:
                            groups: dict[tuple[int, int], list[Any]] = {}
                            for word_info in words:
                                center = fitz.Point((word_info[0] + word_info[2]) / 2, (word_info[1] + word_info[3]) / 2)
                                if center in bounds:
                                    groups.setdefault((word_info[5], word_info[6]), []).append(word_info)
                            cell_text[identity] = "\n".join(" ".join(item[4] for item in sorted(group, key=lambda item: item[0])) for group in groups.values())
                        original = cell_text[identity]
                        locator = PdfPage(page=page.number + 1, region=identity)
                        record[name] = Read(original, EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=locator))
                    if record["工序名称"].raw:
                        yield record


def check_native_flow(proof: Proof, field: str) -> None:
    try:
        records = tuple(native_flow_rows(proof.carrier))
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnreadableOriginal("PDF 原件流程图无法读取", None) from exc
    if not records:
        proof.gap(field, "无法确认 PDF 原件的流程图行列对应关系", proof.carrier.file_scope())
        return
    for row in records:
        category = row["过程特性类别"]
        if field == "过程特殊特性" and compact(category.raw).lower() not in FLOW_GZX:
            proof.outcomes.append(Met(witnesses=(category.source,)))
            continue
        if row[field].raw:
            proof.outcomes.append(Met(witnesses=(row[field].source,)))
        else:
            sources = (row["工序名称"].source, row[field].source)
            proof.outcomes.append(
                Violated(
                    defect=ScopeDefect(
                        point_id=proof.point(field),
                        requirement=f"为该工序填写“{field}”",
                        observation=f"“{row['工序名称'].raw}”工序的“{field}”为空",
                        rule_quote=quote_clause(proof.rule_text, field),
                        scope=ReadScope(total=1, checked=1, searched_sources=sources),
                        sources=sources,
                    )
                )
            )


def _category_sources(proof: Proof, *facts: RawFact[Any]) -> Iterator[EvidenceSource]:
    """The category condition tests letters. Do not infer an empty field from an absent code."""
    for source in fact_sources(*facts):
        if proof.carrier.source_format == "pdf" and isinstance(source.locator, ExcelCell) and not source.excerpt:
            printed = proof.carrier.printed_cell(source.locator, letters_only=True)
            if printed is not None and not printed.excerpt:
                yield printed
                continue
        yield source


def process_category(proof: Proof, table: Detail, field: str) -> int | None:
    sheet = table.sheet
    row, col = table.headers[field]
    right = sheet.right_of(row, col)
    second = sheet.cell(row, right)
    if not proof.observe("特性类别", second):
        return None
    if "特性类别" not in compact(raw(second)):
        proof.fail("特性类别", "在过程特殊特性列右侧紧邻设置特性类别列", "未找到过程特殊特性对应的类别列", *fact_sources(second))
        return None
    preceding = [sheet.cell(row, index) for index in range(1, col)]
    first = next((fact for fact in preceding if "特性类别" in compact(raw(fact))), None)
    if first is None:
        if proof.observe("特性类别", *preceding):
            proof.fail("特性类别", "提供两个特性类别列", "过程特殊特性之前缺少第一个特性类别表头", sheet.region(row, row, right))
        return None
    proof.met(*fact_sources(first, second))
    return right


def flow_content(proof: Proof, table: Detail, field: str, *, category: bool = False) -> None:
    if not require_rows(proof, table, "工序名称"):
        return
    sheet = table.sheet
    category_col = process_category(proof, table, field) if category else None
    if category and category_col is None:
        return
    records = []
    for row in table.rows:
        name, fact = table.fact(row, "工序名称"), table.fact(row, field)
        if not proof.observe("工序名称", name):
            continue
        if category_col is not None:
            marker = sheet.cell(row, category_col)
            merged = sheet.merge(row, category_col)
            if merged is not None and merged.min_col < category_col:
                proof.gap("特性类别", "特性类别与左侧字段合并，无法独立核实本行类别", *fact_sources(marker))
                continue
            if not proof.observe("特性类别", marker):
                continue
            if compact(raw(marker)).lower() not in FLOW_GZX:
                proof.met(*_category_sources(proof, marker))
                continue
        serials = table.fact(row, "工序号") if "工序号" in table.headers else None
        if serials is not None and not proof.observe("工序号", serials):
            continue
        serial_count = len(split_lines(raw(serials))) if serials is not None else 0
        expected = max(serial_count, len(split_lines(raw(name)))) if not category else serial_count
        too_few = filled(raw(fact)) and serial_count >= 2 and len(split_lines(raw(fact))) < expected
        if too_few and proof.carrier.source_format == "pdf":
            check_native_flow(proof, field)
            return
        records.append((fact, serials, too_few))

    for fact, serials, too_few in records:
        if proof.require(field, fact) and too_few and serials is not None:
            proof.fail(field, f"逐道填写“{field}”", f"“{field}”的条目少于对应工序数量", *fact_sources(fact, serials))


def product_special(proof: Proof, table: Detail) -> None:
    left, right = (table.column(name) for name in ("产品特殊特性", "过程特殊特性"))
    if right <= left + 1:
        proof.fail("特性类别", "在产品特殊特性和过程特殊特性之间设置特性类别列", "两列之间缺少特性类别列", table.area)
        return
    if not require_rows(proof, table, "工序名称"):
        return
    for row in table.rows:
        if not proof.observe("工序名称", table.fact(row, "工序名称")):
            continue
        categories = tuple(table.sheet.cell(row, col) for col in range(left + 1, right))
        if any(compact(raw(fact)).lower() in FLOW_GZ for fact in categories):
            proof.require("产品特殊特性", table.fact(row, "产品特殊特性"))
        elif proof.observe("特性类别", *categories):
            proof.met(*_category_sources(proof, *categories))


_FLOW_REVIEW = "找到过程流程图表时，两表内容的比对目前不能自动完成，判为无法判断，转人工"


def _pdf_absence(carrier: CarrierWorkbook, terms: Sequence[str], *, unread_graphics: dict[int, fitz.Rect] | None = None) -> tuple[list[EvidenceSource], list[EvidenceSource]]:
    """Only a fully read native page without any of the labels can exclude that label."""
    checked: list[EvidenceSource] = []
    pending: list[EvidenceSource] = []
    with fitz.open(carrier.doc.path) as original:
        for page in original:
            source = EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=PdfPage(page=page.number + 1))
            regions: list[fitz.Rect] = []
            text = native_form_text(page, printed_labels=True, unread_regions=regions if unread_graphics is not None else None)
            if text is not None and not any(label_key(term) in label_key(text) for term in terms) and regions and unread_graphics is not None:
                # All searchable original text excludes these terms. Zoom the union of *all* remaining graphics, in page context.
                bounds = fitz.Rect(regions[0])
                for region in regions[1:]:
                    bounds |= region
                crop = (bounds + (-6, -6, 6, 6)) & page.rect
                if not crop.is_empty and crop.get_area() < page.rect.get_area() / 2:
                    unread_graphics[page.number + 1] = crop
            if text is None or regions or any(label_key(term) in label_key(text) for term in terms):
                pending.append(source)
            else:
                checked.append(source)
    return checked, pending


_FLOW_TITLE = "flow_table_title"
_FLOW_TITLE_DESCRIPTION = (
    "本页是否有一张表的实际印刷表名含“流程图”或“flow”（英文忽略大小写）。"
    "正文提到流程图、目录条目、工序列名均不是表名。仅在整页的表名及可能含表名的图像都可辨认时才可答否。"
    "发现这样的表名才答是；有疑问返回null。"
)


def _flow_page_facts(
    carrier: CarrierWorkbook, batch: GroupContextInput, page: int, fields: dict[str, str], *, detail_region: fitz.Rect | None = None
) -> dict[str, tuple[bool, tuple[EvidenceSource, ...]]]:
    original = batch.by_audit_id.get(carrier.file_version_id)
    audit = original.model_copy(update={"file_url": str(carrier.doc.path)}) if original else AuditInput(audit_id=carrier.file_version_id, file_url=str(carrier.doc.path))
    cache = cast(dict[Any, Any], carrier.doc.read_cache).setdefault("li-flow-table-page-facts", {})
    witnesses: dict[tuple[str, bool], list[EvidenceSource]] = {}

    def witness(locator: Mapping[str, Any], excerpt: str, *, visual: bool = False) -> None:
        field, value = locator.get("fact"), locator.get("observed_value")
        if visual and field in fields and type(value) is bool and locator.get("page") == page and locator.get("coverage") == "complete":
            label = "表名含“流程图”或“flow”" if field == _FLOW_TITLE else f"流程图表有“{field}”列"
            witnesses.setdefault((field, value), []).append(evidence_source(carrier.file_version_id, locator, f"{label}：{'是' if value else '否'}", visual=True))

    try:
        facts = read_original_pdf_visual_facts(audit, fields, witness, source_pages=[page], cache=cache, operation="flow_table_page", detail_region=detail_region)
    except VisualFactsUnavailable:
        return {}
    return {field: (value, tuple(dict.fromkeys(sources))) for (field, value), sources in witnesses.items() if facts.get(field) is value}


def _visual_flow_headers(proof: Proof, carrier: CarrierWorkbook, batch: GroupContextInput, page: int, required: Sequence[str], title: tuple[EvidenceSource, ...]) -> tuple[EvidenceSource, ...]:
    fields = {field: f"本页流程图表的列标题是否有“{field}”？只看实际表名含流程图或flow的该表。若无法确定唯一流程图表或无法看全其表头（含横向分页），返回null。" for field in required}
    observed = _flow_page_facts(carrier, batch, page, fields)
    headers: list[EvidenceSource] = []
    for field in required:
        if field not in observed:
            proof.gap(field, f"流程图表的“{field}”列尚未读清。", *title)
        elif observed[field][0]:
            headers.extend(observed[field][1])
        else:
            proof.fail(field, f"流程图表设置“{field}”列", f"流程图表头缺少“{field}”列", *title, *observed[field][1])
    return tuple(headers) if all(field in observed and observed[field][0] for field in required) else ()


def _flow_sheets(carrier: CarrierWorkbook) -> tuple[tuple[Sheet, tuple[EvidenceSource, ...]], ...]:
    if carrier.source_format in {"xlsx", "xlsm", "xls"}:
        return tuple((sheet, ()) for sheet in select(carrier, FLOW, embedded=True))
    # A converted workbook's sheet tabs do not name the original table.
    if carrier.workbook is None or carrier.source_format == "pdf" and not any("流程图" in label_key(text) or "flow" in label_key(text) for text in carrier.page_texts()):
        return ()
    found = []
    for ws in carrier.workbook.worksheets:
        sheet = Sheet(carrier, ws)
        for row, col in sheet.ops.iter_filled_cell_positions(ws, row_min=1, row_max=ws.max_row, col_min=1, col_max=ws.max_column):
            value = word(ws.cell(row, col).value)
            if not value:
                continue
            # The printed form title can precede the header. References in body rows do not establish the table identity.
            if re.fullmatch(r"(?:过程|工艺)?流程图(?:[（(].+[）)])?|(?:process\s+)?flow(?:\s*(?:chart|diagram))?", value, re.IGNORECASE):
                fact = carrier.translate_fact(sheet.cell(row, col))
                if isinstance(fact, Read):
                    found.append((sheet, (fact.source,)))
            break
    return tuple(found)


def _comparison_headers(proof: Proof, sheet: Sheet, aliases: Mapping[str, tuple[str, ...]], required: Sequence[str]) -> tuple[EvidenceSource, ...]:
    """Bind column labels, independently of the data rows that the frozen clause sends for review."""
    rows, cols = sheet.ws.max_row, sheet.ws.max_column
    header = sheet.original_header(aliases, hits=1)
    found: dict[str, tuple[int, int]] = {}
    if header is not None:
        found, _ = resolver.find_columns_near_header(sheet.ops, sheet.ws, header_row=header, keyword_map=aliases, band=2, max_col=cols, compact_match=True)
    sources: list[EvidenceSource] = []
    for field in required:
        if field in found:
            fact = sheet.carrier.translate_fact(sheet.cell(*found[field]))
            if proof.observe(field, fact):
                sources.extend(fact_sources(fact))
            continue
        start, end = (max(1, header - 2), min(rows, header + 2)) if header else (1, rows)
        region = sheet_region(sheet.carrier, sheet.ws, start, end)
        search = [region]
        known = False
        if sheet.carrier.source_format in {"xlsx", "xlsm", "xls"}:
            try:
                known = resolve(sheet.carrier.doc.snapshot, region.locator).known
            except ValueError:
                pass
        elif sheet.carrier.source_format == "pdf":
            checked, pending = _pdf_absence(sheet.carrier, aliases[field])
            known, search = bool(checked) and not pending, pending or checked
        if known:
            proof.fail(field, f"“{sheet.ws.title}”表设置“{field}”列", f"明细表头缺少“{field}”列", *search)
        else:
            proof.gap(field, f"“{sheet.ws.title}”表头尚未读全，无法确认是否有“{field}”列", *(sheet.carrier.translate_source(source, unread=True) for source in search))
    return tuple(sources) if len(sources) == len(required) else ()


def flow_comparison(proof: Proof, batch: GroupContextInput, *, special: bool) -> None:
    required = ("过程步骤", "特殊特性") if special else ("过程步骤",)
    sheets = select(proof.carrier, PFMEA)
    target_headers: tuple[EvidenceSource, ...] = ()
    if len(sheets) == 1:
        target_headers = _comparison_headers(proof, sheets[0], PFMEA_COLUMNS, required)
        proof.met(*target_headers)
    elif proof.carrier.source_format in {"xlsx", "xlsm", "xls"}:
        proof.fail("PFMEA表", "提供一张可识别的可见PFMEA表", f"找到{len(sheets)}张PFMEA表", *(sheet.region() for sheet in sheets))
    else:
        proof.gap("PFMEA表", "原件无法确认唯一的可见PFMEA表", proof.carrier.file_scope())
    flow_fields = ("工序号", "工序名称", "特性类别") if special else ("工序号", "工序名称")
    question = (
        "请按工序名称找到 PFMEA 中对应的过程步骤，核对流程图特性类别为【G】或【Z】的各行与 PFMEA 的特殊特性标记是否一致。" if special else "请核对过程流程图中的工序名称与 PFMEA 中的过程步骤是否一致。"
    )

    def compare(title_sources: tuple[EvidenceSource, ...], headers: tuple[EvidenceSource, ...]) -> None:
        if target_headers and headers:
            proof.outcomes.append(
                Undetermined(gap=RuleGap(point_id=proof.point("PFMEA与过程流程图比对"), mode="review", rule_quote=_FLOW_REVIEW, question=question, sources=(*target_headers, *title_sources, *headers)))
            )

    def review(sheets: Sequence[tuple[Sheet, tuple[EvidenceSource, ...]]]) -> None:
        for flow, title_sources in sheets:
            headers = _comparison_headers(proof, flow, {**FLOW_COLUMNS, "特性类别": ("特性类别",)}, flow_fields)
            compare(title_sources, headers)

    if inline := _flow_sheets(proof.carrier):
        review(inline)
        return
    with ExitStack() as stack:
        try:
            references, outcome = stack.enter_context(open_related_carriers(batch, proof.carrier, FLOW, identifies=lambda carrier: bool(_flow_sheets(carrier))))
        except UnreadableOriginal as exc:
            if not any(isinstance(point, Violated) for point in proof.outcomes):
                raise
            proof.outcomes.append(Undetermined(gap=UnreadGap(point_id=proof.point("过程流程图表"), scope_label="所提交的关联流程图表", reason=str(exc))))
            return
        if isinstance(outcome, Undetermined):
            proof.outcomes.append(outcome)
        flows = tuple(flow for carrier in references for flow in _flow_sheets(carrier))
        if flows:
            review(flows)
        elif not isinstance(outcome, Undetermined):
            carriers = (proof.carrier, *references)
            checked: list[EvidenceSource] = []
            pending: list[EvidenceSource] = []
            found_title = False
            checked_count = 0
            for carrier in carriers:
                if carrier.source_format == "pdf":
                    graphics: dict[int, fitz.Rect] = {}
                    excluded, remaining = _pdf_absence(carrier, ("流程图", "flow"), unread_graphics=graphics)
                    checked.extend(excluded)
                    checked_count += len(excluded)
                    for source in remaining:
                        assert isinstance(source.locator, PdfPage)
                        page = source.locator.page
                        detail = graphics.get(page)
                        description = _FLOW_TITLE_DESCRIPTION
                        if detail is not None:
                            description = (
                                "程序已查完本页原生文字层，其中没有“流程图”或“flow”。第一幅是整页。第二幅放大显示本页所有其余可能含文字的图形区域。"
                                "这些图形中是否印有含“流程图”或“flow”的表格名称？只看放大图中的图形，可用整页确认位置。"
                                "如果其余图形只含品牌标记、表格底色、线框或数据符号，且没有该表名，答false；看不清时答null。"
                            )
                        title = _flow_page_facts(carrier, batch, page, {_FLOW_TITLE: description}, detail_region=detail).get(_FLOW_TITLE)
                        if title is None:
                            pending.append(source)
                        elif not title[0]:
                            checked.extend(title[1])
                            checked_count += 1
                        else:
                            found_title = True
                            compare(title[1], _visual_flow_headers(proof, carrier, batch, page, flow_fields, title[1]))
                else:
                    source = EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=FileSpan())
                    if carrier.source_format in {"xlsx", "xlsm", "xls"} and carrier.issue is None:
                        checked.append(source)
                        checked_count += 1
                    else:
                        pending.append(source)
            if found_title:
                return
            if pending:
                proof.gap("过程流程图表", "原件中仍有区域未能确认表格名称，需人工核实是否有过程流程图表。", *pending)
            else:
                scope = ReadScope(total=checked_count, checked=checked_count, searched_sources=tuple(checked))
                proof.fail("过程流程图表", "提供名称含“流程图”或“flow”的可见过程流程图表", "已核对原件的可见工作表或全部原页，未找到过程流程图表", *checked, scope=scope)
