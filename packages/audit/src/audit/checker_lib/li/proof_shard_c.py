"""Process matrix layout, roles and original observations."""

from __future__ import annotations

import logging
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

import fitz
from documents.files.printed import PrintedPage, printed_table
from documents.pdf.observations import native_form_text
from openpyxl.utils import get_column_letter
from openpyxl.utils.units import pixels_to_EMU, points_to_pixels
from openpyxl.worksheet.worksheet import Worksheet

from audit.checker_lib.report_headers import absent_header
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.visual_facts import read_original_pdf_visual_facts
from audit.engine.rule_engine import resolver
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, PdfPage
from audit.proofs import NonEmptyExpect, ReadScope
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    CheckedOptions,
    FormValue,
    HistoryColumn,
)
from audit.tools.read import evidence_source
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.visual import OpticalReads, VisualFactsUnavailable

CP_COLUMNS = {
    "工序名称": ("工序名称", "过程名称", "工序", "过程步骤"),
    "特殊特性分类": ("特殊特性分类", "特殊特性", "特性分类", "特殊特性分类type", "special char. class"),
    "产品": ("产品", "产品product", "产 品", "产 品 product"),
    "过程": ("过程", "过程process", "过 程", "过 程 process"),
    "控制方法": ("控制方法", "控制方法control method", "控制方法controlmethod"),
    "频率频次": ("频率", "频次", "频率freq", "频次freq", "频 率", "频 次", "频 率 freq.", "频 次 freq.", "频率 freq.", "频次 freq."),
}

logger = logging.getLogger(__name__)

PFMEA = PpapDocumentType.PFMEA

CP = PpapDocumentType.CONTROL_PLAN

FLOW = PpapDocumentType.PROCESS_FLOW_CHART

SPECIAL = PpapDocumentType.PROCESS_SPECIAL_CHARACTERISTIC_LIST

NA_BLANK = ("none", "nan", "na")

RATING_REQUIRED = NonEmptyExpect(blank_tokens=NA_BLANK)

DEFAULT_BLANK = ("none", "nan")

PFMEA_FIELDS = {
    "公司名称": (("公司名称", "公司名称：", "公司名称:"), None),
    "车型项目": (("车型项目", "车型项目：", "车型项目:"), None),
    "零件名称": (("零件名称", "零件名称：", "零件名称:"), None),
    "零件号": (("零件号", "零件号：", "零件号:"), None),
    "制造地址": (("制造地址", "制造地址：", "制造地址:"), None),
    "代码": (("代码", "代码：", "代码:"), None),
    "PFMEA开始日期": (("PFMEA开始日期", "PFMEA开始日期：", "PFMEA开始日期:", "pfmea开始日期"), None),
    "PFMEA修订日期": (("PFMEA修订日期", "PFMEA修订日期：", "PFMEA修订日期:", "pfmea修订日期"), None),
    "跨职能团队": (("跨职能团队", "跨职能团队：", "跨职能团队:"), None),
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

SPECIAL_COLUMNS_REQUIRED = {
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
}

SPECIAL_COLUMNS = {
    **SPECIAL_COLUMNS_REQUIRED,
    "现有管理方式风险评估": ("现有管理方式风险评估", "现有管理方式风险"),
    "高风险管理项预防措施": ("高风险管理项预防措施",),
}

PFMEA_ANCHORS = ("过程项功能", "失效影响", "严重度", "现行探测控制", "探测度")

FLOW_MAIN = ("工序名称", "操作描述", "产品特殊特性", "过程特殊特性")

FLOW_TYPES = ("制造", "运输", "存储", "检验", "返工", "报废")

SPECIAL_STEP = "过程/流程步骤"

SPECIAL_RISK = "现有管理方式风险评估"

SPECIAL_PREVENTION = "高风险管理项预防措施"

SPECIAL_PARENT = "T1-特性监控方法"

SPECIAL_ALLOWED = ("关键特殊特性", "重要特殊特性", "NA", "[G]", "[Z]", "G", "Z")

FLOW_GZ = frozenset(("【g】", "【z】", "[g]", "[z]", "g", "z"))

FLOW_GZX = FLOW_GZ | {"【x】", "[x]", "x"}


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

    def cell(self, row: int, col: int, *, inherit: bool = True, label: EvidenceSource | None = None) -> Read[Any] | Unread:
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

    def headings(self, row: int, aliases: Mapping[str, tuple[str, ...]], *, compact_match: bool = True) -> dict[str, tuple[int, int]]:
        return resolver.find_columns_near_header(self.ops, self.ws, header_row=row, keyword_map=aliases, band=0, max_col=self.ws.max_column, compact_match=compact_match)[0]

    def header(self, anchors: Mapping[str, tuple[str, ...]], *, hits: int, compact_match: bool = True) -> int | None:
        """The first heading band sets the scope. A fuller repeat cannot hide earlier entries."""
        fallback = None
        for row in sorted(self.ops.effective_row_columns(self.ws)):
            found = self.headings(row, anchors, compact_match=compact_match)
            count = len(set(found.values()))
            if count >= max(2, hits):
                return row
            if count >= hits and fallback is None:
                fallback = row
        return fallback

    def columns(self, header: int, aliases: Mapping[str, tuple[str, ...]], *, compact_match: bool = True) -> dict[str, tuple[int, int]]:
        """Only adjoining header tiers may supply additional columns."""
        found = self.headings(header, aliases, compact_match=compact_match)
        for rows in (range(header - 1, 0, -1), range(header + 1, self.ws.max_row + 1)):
            for row in rows:
                if found.keys() >= aliases.keys():
                    return found
                tier = self.headings(row, aliases, compact_match=compact_match)
                if not tier.keys() - found.keys():
                    break
                tier_columns = {col for _, col in tier.values()}
                # A vertically merged heading can sit beside a second tier
                # containing both column labels and symbol keys.
                inside_header = any(row < resolver.data_start_row(self.ops, self.ws, *pos) for pos in found.values())
                if not inside_header and any(col not in tier_columns and filled(raw(self.cell(row, col))) for _, col in found.values()):
                    break
                for name, position in tier.items():
                    found.setdefault(name, position)
        return found

    def header_end(self, columns: Mapping[str, tuple[str, ...]]) -> int:
        """A detail row cannot supply a missing form field."""
        header = self.header(columns, hits=2)
        return header - 1 if header is not None else self.ws.max_row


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
        return tuple(sheet for sheet in eligible if sheet.find_label(("修订日期",), sheet.ws.max_row, sheet.ws.max_column))
    elif kind == PFMEA:
        aliases = {key: PFMEA_COLUMNS[key] for key in PFMEA_ANCHORS}
    elif kind == FLOW:
        aliases = {key: FLOW_COLUMNS[key] for key in FLOW_MAIN}
    else:
        aliases = SPECIAL_COLUMNS
    return tuple(sheet for sheet in eligible if sheet.header(aliases, hits=2) is not None)


def right_fields(sheet: Sheet, specs: Mapping[str, tuple[tuple[str, ...], int | None]], *, max_rows: int, blockers: Mapping[str, tuple[tuple[str, ...], int | None]]) -> dict[str, RawFact[Any]]:
    # One-column slots also occur vertically merged. For longer slots, a
    # following label terminates the search, including bilingual labels.
    bounded = sheet.region(1, max(1, max_rows))
    facts: dict[str, RawFact[Any]] = {}
    for name, (aliases, width) in specs.items():
        label = sheet.find_label(aliases, max_rows, sheet.ws.max_column) if max_rows else None
        if label is None:
            facts[name] = MissingSlot(ReadScope(total=1, checked=1, searched_sources=(bounded,)))
            continue
        row, col = label
        marker = sheet.cell(row, col)
        assert isinstance(marker, Read)
        start = sheet.right_of(row, col)
        fact: RawFact[Any] = sheet.cell(row, start, label=marker.source)
        end = sheet.ws.max_column + 1
        for candidate in range(start, min(start + width, end) if width is not None else end):
            observed = sheet.cell(row, candidate, label=marker.source)
            if isinstance(observed, Unread):
                fact = observed
                break
            text = label_key(raw(observed)).rstrip(":：")
            if any(text == label_key(alias).rstrip(":：") or inline_match(text, alias) for other, (options, _) in blockers.items() if other != name for alias in options):
                fact = MissingSlot(ReadScope(total=1, checked=1, searched_sources=(marker.source, observed.source)))
                break
            if word(raw(observed)):
                fact = observed
                break
        facts[name] = fact
    return facts


def process_headers(carrier: CarrierWorkbook, roles: tuple[str, ...], kind: PpapDocumentType) -> dict[str, RawFact[Any]]:
    sheets = select(carrier, kind)
    if not sheets:
        return absent_header(carrier, roles)
    if kind == PFMEA:
        fields = pfmea_fields(sheets, roles)
    else:
        specs, rows = (FLOW_FIELDS, sheets[0].header_end(FLOW_COLUMNS)) if kind == FLOW else (SPECIAL_FIELDS, min(4, sheets[0].ws.max_row))
        fields = right_fields(sheets[0], {k: specs[k] for k in roles}, max_rows=rows, blockers=specs)
    return {name: fact if isinstance(fact, Read) and carrier.source_format == "pdf" else carrier.translate_fact(fact) for name, fact in fields.items()}


def pfmea_fields(sheets: Sequence[Sheet], names: Sequence[str]) -> dict[str, RawFact[Any]]:
    fields: dict[str, RawFact[Any]] = {}
    for sheet in sheets:
        found = right_fields(sheet, {name: PFMEA_FIELDS[name] for name in names}, max_rows=sheet.header_end(PFMEA_COLUMNS), blockers=PFMEA_FIELDS)
        for name, fact in found.items():
            previous = fields.get(name)
            if previous is None:
                fields[name] = fact
            elif isinstance(previous, MissingSlot):
                if isinstance(fact, MissingSlot):
                    sources = previous.searched.searched_sources + fact.searched.searched_sources
                    fact = MissingSlot(ReadScope(total=len(sources), checked=len(sources), searched_sources=sources))
                fields[name] = fact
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


def control_stages(sheet: Sheet, header_end: int) -> CheckedOptions | Unread | MissingSlot:
    aliases = CP_FIELDS["控制计划类型"][0]
    position = sheet.find_label(aliases, header_end, sheet.ws.max_column) if header_end else None
    if position is None:
        # A converted cell can contain both the type label and its first option.
        for row, col in sheet.ops.iter_filled_cell_positions(sheet.ws, row_min=1, row_max=header_end, col_min=1, col_max=sheet.ws.max_column):
            text = str(sheet.ws.cell(row, col).value or "")
            remainder = inline_value(text, aliases)
            if remainder != label_key(text) and any(pattern.search(remainder) for pattern in STAGE.values()):
                position = row, col
                break
    if position is None:
        return MissingSlot(ReadScope(total=1, checked=1, searched_sources=(sheet.region(1, max(1, header_end)),)))
    start, end = max(1, position[0] - 2), min(sheet.ws.max_row, position[0] + 2)
    cells: dict[tuple[int, int], Read[Any]] = {}
    for row, col in sheet.ops.iter_filled_cell_positions(sheet.ws, row_min=start, row_max=end, col_min=1, col_max=40):
        fact = sheet.cell(row, col)
        if isinstance(fact, Unread):
            return fact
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
    return CheckedOptions(result, sheet.region(start, end, 40))


def control_headers(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    sheets = select(carrier, CP)
    if not sheets:
        return dict.fromkeys(roles, MissingSlot(ReadScope(total=1, checked=1, searched_sources=(carrier.file_scope(),))))
    sheet = sheets[0]
    header_end = sheet.header_end(CP_COLUMNS)
    facts: dict[str, FormValue] = {"控制计划类型": control_stages(sheet, header_end)}
    if len(roles) == 1:
        return facts
    right = {name: spec for name, spec in CP_FIELDS.items() if name not in CP_INLINE and name != "控制计划类型"}
    facts.update(right_fields(sheet, right, max_rows=header_end, blockers=CP_FIELDS))
    inline: dict[str, list[RawFact[Any]]] = {name: [] for name in CP_INLINE}
    for row, col in sheet.ops.iter_filled_cell_positions(sheet.ws, row_min=1, row_max=header_end, col_min=1, col_max=sheet.ws.max_column):
        cell = sheet.cell(row, col)
        assert not isinstance(cell, MissingSlot)
        text = label_key(sheet.ws.cell(row, col).value)
        for role, aliases in CP_INLINE.items():
            if inline[role] and role != "其它批准日期":
                continue
            labels = CP_FIELDS[role][0] + (aliases[:2] if role == "其它批准日期" else ())
            if not any(inline_match(text, alias) for alias in labels):
                continue
            inline[role].append(cell if isinstance(cell, Unread) else Read(inline_value(cell.raw, aliases), cell.source))
    area = sheet.region(1, max(1, header_end))
    for name, values in inline.items():
        facts[name] = tuple(values) if values else MissingSlot(ReadScope(total=1, checked=1, searched_sources=(area,)))
    return facts


def pfmea_dates(carrier: CarrierWorkbook, roles: tuple[str, ...]) -> dict[str, FormValue]:
    sheets = select(carrier, PFMEA)
    histories = select(carrier, PFMEA, history=True)
    if not sheets or not histories:
        return dict(absent_header(carrier, roles))
    history = histories[0]
    header = history.find_label(("修订日期",), history.ws.max_row, history.ws.max_column)
    if header is None:
        return dict(absent_header(carrier, roles, ReadScope(total=1, checked=1, searched_sources=(history.region(),))))
    header_row, column = header
    dates = []
    for row in range(resolver.data_start_row(history.ops, history.ws, header_row, column), history.ws.max_row + 1):
        merged = history.merge(row, column)
        if merged is not None and merged.min_row != row:
            continue
        date = history.cell(row, column)
        if not isinstance(date, Read) or label_key(date.raw) != "修订日期":
            dates.append(date)
    scope = ReadScope(total=len(dates), checked=len(dates), searched_sources=(history.region(header_row),))
    entries = tuple(dates)
    return {role: HistoryColumn(target, entries, scope) for role, target in pfmea_fields(sheets, roles).items()}


def connector_pairs(carrier: CarrierWorkbook, ws: Worksheet, rows: tuple[int, ...], marks: set[int]) -> frozenset[tuple[int, int]] | None:
    """Retain both ends of one connector. Passing across a step does not connect it."""
    if carrier.source_format not in ("xlsx", "xlsm"):
        return None

    pairs: set[tuple[int, int]] = set()

    def steps(row: int, col: int) -> tuple[int, ...]:
        merged = excel_ops.get_detailed_merge_info(ws, row, col)
        if not merged:
            return (row,) if row in rows else ()
        return tuple(r for r in rows if merged.min_row <= r <= merged.max_row)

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
                return frozenset()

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

                    if first_col not in marks or second_col not in marks:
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

                    for start in steps(first_row, first_col):
                        for end in steps(second_row, second_col):
                            pairs.add((min(start, end), max(start, end)))
        return frozenset(pairs)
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


def native_flow_rows(carrier: CarrierWorkbook, area: EvidenceSource) -> Iterator[dict[str, Read[str] | Unread]]:
    """Read operation records from PDF geometry when conversion joined original rows."""
    fields = ("工序名称", "操作描述", "过程特殊特性")
    layout: dict[str, fitz.Rect] = {}
    with fitz.open(carrier.doc.path) as document:
        for source in carrier.located_sources((area,)):
            if not isinstance(source.locator, PdfPage):
                continue
            page = document[source.locator.page - 1]
            page.set_rotation(0)
            view = PrintedPage(page)
            readings: dict[tuple[float, ...], Read[str] | Unread] = {}
            for table in page.find_tables().tables:
                if table.col_count < 10:
                    continue
                header_bottom = table.bbox[1]
                headers: dict[str, fitz.Rect] = {}
                categories: list[fitz.Rect] = []
                for index, values in enumerate(printed_table(page, table)[:10]):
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
                    record: dict[str, Read[str] | Unread] = {}
                    operation: fitz.Rect | None = None
                    for name, column in layout.items():
                        x = (column.x0 + column.x1) / 2
                        matches = [cell for cell in cells if cell.x0 < x < cell.x1 and cell.y0 < y < cell.y1]
                        bounds = min(matches, key=lambda cell: cell.get_area()) if matches else fitz.Rect(column.x0, top, column.x1, bottom)
                        bounds = bounds & fitz.Rect(column.x0, bounds.y0, column.x1, bounds.y1)
                        if name == "工序名称":
                            operation = bounds
                        elif name == "操作描述" and operation is not None:
                            bounds = fitz.Rect(column.x0, operation.y0, column.x1, operation.y1)
                        identity = tuple(bounds)
                        if identity not in readings:
                            locator = PdfPage(page=page.number + 1, region=identity)
                            site = EvidenceSource(file_version_id=carrier.file_version_id, kind="structure", locator=locator)
                            obscured: list[fitz.Rect] = []
                            original = view.text(bounds, obscured=obscured).strip()
                            readings[identity] = Unread("原件流程图格内文字有遮挡。", site) if obscured else Read(original, site)
                        record[name] = readings[identity]
                    title = record["工序名称"]
                    if isinstance(title, Unread) or title.raw:
                        yield record


FLOW_REVIEW = "找到过程流程图表时，两表内容的比对目前不能自动完成，判为无法判断，转人工"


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
    carrier: CarrierWorkbook, batch: GroupContextInput, page: int, fields: dict[str, str], optical: OpticalReads, *, detail_region: fitz.Rect | None = None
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

    facts: dict[str, object] = {}
    if optical.supplied is None:
        try:
            facts = read_original_pdf_visual_facts(audit, fields, witness, source_pages=[page], cache=cache, operation="flow_table_page", detail_region=detail_region)
        except VisualFactsUnavailable:
            return {}
    with fitz.open(carrier.doc.path) as original_pdf:
        original_page = original_pdf[page - 1]
        original_page.set_rotation(0)
        frames = [original_page.rect]
    if detail_region is not None:
        frames.append(detail_region)
    observed: dict[str, tuple[bool, tuple[EvidenceSource, ...]]] = {}
    for field in fields:
        value = facts.get(field)
        sources = witnesses.get((field, value), []) if isinstance(value, bool) else []
        readings = []
        for frame in frames:
            locator = PdfPage(page=page, region=tuple(frame))
            fact = next((Read(value, source) for source in sources if source.locator == locator), None)
            item = optical.bind(field, lambda loc: loc == locator, fact, version=carrier.file_version_id)
            if isinstance(item, Read):
                readings.append(item)
        if len(readings) == len(frames) and all(f.raw is readings[0].raw for f in readings):
            observed[field] = readings[0].raw, tuple(f.source for f in readings)
    return observed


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
