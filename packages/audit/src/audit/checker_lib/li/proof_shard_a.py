"""Li Auto table and form readers for dimensional, supplier, MSA, Cpk and equipment proofs."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any

import fitz
from documents.contracts import ConversionArtifact
from documents.original import Original
from documents.pdf.observations import graphic_inside
from documents.table.address import ref
from openpyxl import load_workbook
from openpyxl.worksheet.worksheet import Worksheet
from pymupdf.table import DEFAULT_SNAP_TOLERANCE

from audit.clauses import PreparedProof, UnreadableOriginal, clause_rule_text, quote_clause
from audit.contracts import AuditInput, GroupContextInput
from audit.engine.checkers.dimension_measurement_policy import normalize_quality_standard_text
from audit.engine.rule_engine import resolver
from audit.engine.rule_engine.excel_ops import DefaultExcelOps
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, PdfPage
from audit.proofs import ClauseProof, InSetExpect, PointOutcome, ReadScope, ScopeDefect, TargetCheckpoint, Violated
from audit.tools.audit_ir import MissingSlot, RawFact, Read, Unread, check_scalar
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    DocxTableContract,
    finish_carrier,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_non_empty,
    violated_scope,
)
from audit.tools.scan_transcription import UNREADABLE
from audit.tools.visual import VisualReadError, VisualReading, observe

CellFact = Read[Any] | Unread

TEXT_BLANKS = ("", "none", "null")
FORM_BLANKS = ("", "none", "nan")

DIMENSION_COLUMNS = {
    "单位": ("单位", "unit", "单位unit"),
    "序号": ("序号",),
    "检查项目": ("检查项目",),
    "测点号": ("测点号", "pointno", "point no", "mp name", "mpname"),
    "类型": ("类型", "type"),
    "坐标X": ("坐标x", "x坐标", "coordx", "coordinatex", "x"),
    "坐标Y": ("坐标y", "y坐标", "coordy", "coordinatey", "y"),
    "坐标Z": ("坐标z", "z坐标", "coordz", "coordinatez", "z"),
    "判定标准": ("判定标准", "质量标准"),
    "基准值": ("基准值", "nom"),
    "名义值": ("名义值", "nominal", "nom"),
    "上公差": ("上公差", "uppertol", "upper tol", "sup"),
    "下公差": ("下公差", "lowertol", "lower tol", "inf"),
    "主要控制方向": ("主要控制方向", "direct", "direction", "control direction"),
    "测量偏差值": ("测量偏差值", "measuredata", "measure data", "deviation"),
    "IQG": ("iqg",),
    "ICM": ("icm",),
    "Centering": ("centering", "中性值"),
    "Range": ("range", "极差值"),
    "测点图/截面": ("测点图/截面", "measurementpoint", "drawing/section", "section"),
    "供方检查方法/检查工具": ("供方检查方法/检查工具", "供方检查方法/检验工具"),
    "检查数据": ("检查数据（可增加列）", "检查数据"),
    "判定结果": ("判定结果",),
}
DIMENSION_FOOTER = ("车型", "零件名称", "零件号", "供应商", "责任人", "日期")
IMPORTANCE_CHECKS = "√X☒■þÖ✓✔×▣▇▄█●◉⊗▅▉▋▆▊"

MATERIAL_FIELDS = ("材料执行标准", "材料类型", "材料牌号", "材料规格/尺寸", "材料供应商名称", "通过何种质量管理体系认证")
SUPPLIER_STATUS = ("自制", "外协-国产", "外协-进口", "领用件")
SUPPLIER_PART_BLANKS = ("", "/", "-", "—", "－", "none", "nan", "na")
SUPPLIER_MATERIAL_BLANKS = ("", "-", "—", "－", "none", "null")
SUPPLIER_SIGNATURE_LABELS = (
    "供应商负责工程师签字",
    "理想汽车材料工程师签字",
    "supplier authorized signature",
    "material engineer signature",
    "design engineer signature",
    "ptc engineer signature",
)
SUPPLIER_COLUMNS = {
    "序号": ("序号", "no."),
    "零件号": ("零件/分部件零件号", "零件/部件零件号", "零件/部件号", "零件号", "part/componentnumber", "partnumber"),
    "单件重量": ("单件重量",),
    "材料执行标准": ("材料执行标准", "材料标准", "材料执行标准materialspecification", "材料执行标准materialspec", "材料执行标准materialstandard", "材料标准materialspecification"),
    "材料类型": ("材料类型", "材料分类"),
    "材料牌号": ("材料牌号",),
    "材料规格/尺寸": (
        "材料规格/尺寸",
        "材料规格尺寸",
        "材料规格/尺寸materialclass",
        "材料规格/尺寸materialspecification/size",
        "材料规格尺寸materialspecification/size",
        "材料规格尺寸materialspec/size",
    ),
    "材料供应商名称": (
        "材料供应商名称",
        "材料供应商名称（包括生产地点）",
        "材料供应商名称(包括生产地点)",
        "材料供应商名称包括生产地点",
        "材料供应商名称suppliername(includingmanufacturinglocation)",
        "材料供应商名称包括生产地点suppliername",
        "材料供应商名称(包括生产地点）rawmaterialsuppliername",
        "材料供应商名称(包括生产地点）rawmaterialsuppliername(productionlocation)",
        "材料供应商",
    ),
    "通过何种质量管理体系认证": ("通过何种质量管理体系认证", "通过何种质量体系认证", "通过何种质量管理体系认证qmspassed", "通过何种质量体系认证qmspassed", "质量管理体系认证qmspassed"),
    "自制": ("自制",),
    "外协-国产": ("外协-国产", "国产local", "国产"),
    "外协-进口": ("外协-进口", "进口import", "进口"),
    "领用件": ("领用件",),
    "完成PPAP": ("完成PPAP",),
}

MSA_PLAN_FIELDS = ("零件名称", "零件号", "被测参数", "基准值", "公差", "量具名称", "量具编号", "测量周期", "测量人数", "产品数量", "测量次数/人", "计划日期", "实际测量日期")
MSA_PLAN_COLUMNS = {
    **{name: (name,) for name in MSA_PLAN_FIELDS},
    "序号": ("序号", "NO", "No", "no", "No."),
    "测量次数/人": ("测量次数/人", "测量次数每人"),
    "备注": ("备注", "Remark", "remark"),
}
MSA_SUMMARY = ("汇总任务页", "汇总页", "summary", "任务状态汇总")
MSA_RR = ("量具重复性和再现性R&R分析报告", "量具重复性和再现性数据", "测量系统分析报告（r&r）", "测量系统分析报告(r&r)")
MSA_ACCEPTABLE = ("%R&R<10%:该量具可接受。", "R&R<10%:该量具可接受。", "%R&R<10%:该量具可接受", "R&R<10%:该量具可接受")

CAPACITY_COLUMNS = {
    "工序流程编号": ("工序/流程编号", "工序流程编号"),
    "P阶段Cpk结果": ("P阶段Cpk结果", "P阶段CPK结果", "P阶段\nCpk结果", "P阶段\nCPK结果"),
    "P阶段结果判定": ("P阶段结果判定", "P阶段\n结果判定"),
}
CAPACITY_CHARTS = ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图")

EQUIPMENT_PROCESS = "产线/工序"
EQUIPMENT_DEVELOPMENT = ("设备", "供应商", "设备型号", "利旧设备数量", "新采购设备数量", "设备通用情况", "计划到位时间")
EQUIPMENT_ACCEPTANCE = ("验收结果", "整改措施", "整改计划")
EQUIPMENT_BLANKS = (*FORM_BLANKS, "na")
EQUIPMENT_HEADERS = (EQUIPMENT_PROCESS, "设备开发", "设备验收", *EQUIPMENT_DEVELOPMENT, *EQUIPMENT_ACCEPTANCE)


def text(value: object) -> str:
    return "" if value is None else str(value).strip()


def compact(value: object) -> str:
    return "".join(text(value).split())


def present(fact: CellFact, blanks: Sequence[str]) -> bool:
    return isinstance(fact, Read) and text(fact.raw).lower() not in blanks


def rule_text(doc: Original, batch: GroupContextInput, clause_id: str) -> str:
    return clause_rule_text(doc, batch, customer="理想", clause_id=clause_id)


@contextmanager
def open_report(doc: Original, *, doc_type: PpapDocumentType, docx_contract: DocxTableContract | None = None) -> Iterator[CarrierWorkbook]:
    """Retain the converted grid for sibling clauses after temporary files are released."""
    key = ("li-table-conversion", doc_type)
    artifact_key = (*key, "artifact")
    if doc.path.suffix.lower() == ".pdf" and key in doc.read_cache:
        try:
            workbook = load_workbook(BytesIO(doc.read_cache[key]), data_only=True)
            artifact = ConversionArtifact.model_validate_json(doc.read_cache[artifact_key])
        except Exception as exc:
            raise UnreadableOriginal("转换后的工作簿无法读取，尚未取得业务结论。", None) from exc
        try:
            yield CarrierWorkbook(doc=doc, workbook=workbook, source_format="pdf", conversion_artifact=artifact)
        finally:
            workbook.close()
        return
    with open_carrier_workbook(doc, doc_type=doc_type, docx_contract=docx_contract) as carrier:
        if carrier.source_format == "pdf" and carrier.workbook is not None and carrier.conversion_artifact is not None:
            converted = BytesIO()
            carrier.workbook.save(converted)
            artifact = carrier.conversion_artifact.model_copy(update={"xlsx_path": None, "temp_files": []})
            doc.read_cache[artifact_key] = artifact.model_dump_json().encode()
            doc.read_cache[key] = converted.getvalue()
        yield carrier


def has_four_decimals(value: object, number_format: str) -> bool:
    try:
        number = Decimal(text(value))
    except InvalidOperation:
        return False
    if not number.is_finite():
        return False
    if ".0000" in number_format and ".00000" not in number_format and "%" not in number_format:
        return True
    return number.as_tuple().exponent == -4


@dataclass(frozen=True)
class TableLayout:
    titles: tuple[str, ...]
    excluded: tuple[str, ...]
    aliases: Mapping[str, tuple[str, ...]]
    header_roles: tuple[str, ...]
    header_hits: int
    header_rows: int
    header_cols: int
    header_band: int
    compact_headers: bool = True


DIMENSION = TableLayout(
    ("主表", "主数据页", "尺寸检验报告", "pointlist", "datum", "gap&flush", "hole&slot", "surface", "trim", "subdatum", "mothersheet"),
    ("说明", "dashboard", "cover", "cmm", "history", "macro", "更新记录", "封面页"),
    DIMENSION_COLUMNS,
    tuple(name for name in DIMENSION_COLUMNS if name not in ("单位", "测点图/截面")),
    2,
    320,
    80,
    2,
)
SUPPLIER = TableLayout(
    ("主表", "清单", "总成", "电机"),
    ("更新履历", "修订历史", "版本", "说明", "template", "模板", "备注"),
    SUPPLIER_COLUMNS,
    tuple(SUPPLIER_COLUMNS),
    2,
    20,
    80,
    2,
)
MSA_PLAN = TableLayout(("测量系统分析计划", "msa"), (), MSA_PLAN_COLUMNS, ("序号",), 1, 80, 80, 2, False)
CAPACITY_TITLE = "产品过程CCSC特性管理清单"
EQUIPMENT = TableLayout(
    ("验收清单", "开发计划"),
    ("变更", "更新", "指南"),
    {name: (name,) for name in EQUIPMENT_HEADERS},
    (EQUIPMENT_PROCESS, "设备开发", "设备验收", *EQUIPMENT_ACCEPTANCE),
    2,
    120,
    120,
    3,
)


@dataclass
class Grid:
    carrier: CarrierWorkbook
    sheet: Worksheet
    ops: DefaultExcelOps = field(default_factory=DefaultExcelOps)

    def source(self, row: int, col: int, excerpt: str = "") -> EvidenceSource:
        return EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=ExcelCell(sheet=self.sheet.title, cell=ref(row, col)), excerpt=excerpt[:500])

    def region(self, start: int = 1, end: int | None = None, *, last_col: int | None = None) -> EvidenceSource:
        return EvidenceSource(
            file_version_id=self.carrier.file_version_id,
            kind="structure",
            locator=ExcelRange(sheet=self.sheet.title, start=ref(start, 1), end=ref(max(start, end or self.sheet.max_row), last_col or self.sheet.max_column)),
        )

    def cell(self, row: int, col: int) -> CellFact:
        merge = self.ops.get_detailed_merge_info(self.sheet, row, col)
        if merge:
            row, col = merge.min_row, merge.min_col
        cell = self.sheet.cell(row, col)
        value = cell.value
        source = self.source(row, col, text(value))
        if cell.data_type == "e":
            return Unread(f"原件单元格 {ref(row, col)} 为 Excel 错误值 {value}。", self.source(row, col))
        if value is None and self.carrier.uncomputed(self.sheet, row, col):
            return Unread(f"原件单元格 {ref(row, col)} 的公式没有可读的计算结果。", self.source(row, col))
        if isinstance(value, str) and UNREADABLE in value:
            return Unread("原件单元格内容未能读清。", self.source(row, col))
        return Read("" if value is None else value, source)

    def header_region(self, layout: TableLayout) -> EvidenceSource:
        return self.region(end=min(self.sheet.max_row, layout.header_rows), last_col=min(self.sheet.max_column, layout.header_cols))

    def header(self, layout: TableLayout) -> int | None:
        return resolver.find_header_row(
            self.ops,
            self.sheet,
            keyword_map={name: layout.aliases[name] for name in layout.header_roles},
            header_hit=layout.header_hits,
            max_row=layout.header_rows,
            max_col=layout.header_cols,
            compact_match=layout.compact_headers,
        )

    def table(self, layout: TableLayout) -> Table | None:
        header = self.header(layout)
        if header is None:
            return None
        columns, _ = resolver.find_columns_near_header(
            self.ops,
            self.sheet,
            header_row=header,
            keyword_map=layout.aliases,
            band=layout.header_band,
            max_col=layout.header_cols,
            compact_match=layout.compact_headers,
        )
        if self.carrier.source_format == "docx":
            columns = {
                name: position
                for name, position in columns.items()
                if compact(self.ops.get_effective_cell_value(self.sheet, *position)).lower() in {compact(alias).lower() for alias in layout.aliases[name]}
            }
        return Table(self, header, columns)

    def right_value(self, label: tuple[int, int], *, width: int = 1, stop_labels: tuple[str, ...] = (), blanks: tuple[str, ...] = TEXT_BLANKS) -> CellFact:
        row, col = label
        merged = self.ops.get_detailed_merge_info(self.sheet, row, col)
        right = (merged.max_col if merged else col) + 1
        stop_keys = {compact(value).lower() for value in stop_labels}
        for value_col in range(right, min(self.sheet.max_column, right + width - 1) + 1):
            fact = self.cell(row, value_col)
            if isinstance(fact, Unread):
                return fact
            key = compact(fact.raw).lower()
            if key in stop_keys:
                break
            if key not in blanks:
                return fact
        return Read("", self.source(row, right) if right <= self.sheet.max_column else self.source(row, col))


@dataclass(frozen=True)
class Table:
    grid: Grid
    header: int
    columns: Mapping[str, tuple[int, int]]

    def cell(self, row: int, role: str) -> CellFact:
        return self.grid.cell(row, self.columns[role][1])

    def data_start(self, anchor: str) -> int:
        header_row, col = self.columns[anchor]
        return resolver.data_start_row(self.grid.ops, self.grid.sheet, header_row, col, direction="down")

    def rows(self, anchor: str, *, stops: tuple[str, ...] = (), expand_anchor: bool = False) -> Iterator[int]:
        col = self.columns[anchor][1]
        start = self.data_start(anchor)
        for row in range(start, self.grid.sheet.max_row + 1):
            if stops and any(marker in value.lower() for value in self.grid.ops.iter_effective_row_values(self.grid.sheet, row) for marker in stops):
                break
            merged = self.grid.ops.get_detailed_merge_info(self.grid.sheet, row, col)
            if expand_anchor or merged is None or merged.min_row == row:
                yield row


def header_search(grids: Sequence[Grid], layout: TableLayout) -> ReadScope:
    """When no table matched, cite every inspected header band, not just the sheet names."""
    sources = tuple(grid.header_region(layout) for grid in grids)
    return ReadScope(total=len(sources), checked=len(sources), searched_sources=sources)


def grids(carrier: CarrierWorkbook, *, titles: tuple[str, ...], excluded: tuple[str, ...] = (), layout: TableLayout | None = None) -> tuple[tuple[Grid, ...], ReadScope]:
    sheets, scope = carrier.select_sheets(include=titles, exclude=excluded)
    if sheets:
        return tuple(Grid(carrier, sheet) for sheet in sheets), scope
    if layout is None:
        return (), scope
    fallback, scope = carrier.select_sheets(exclude=excluded, fallback_all=True)
    candidates = tuple(Grid(carrier, sheet) for sheet in fallback)
    matched = tuple(grid for grid in candidates if grid.header(layout) is not None)
    return matched, scope if matched else header_search(candidates, layout)


def table_grids(carrier: CarrierWorkbook, layout: TableLayout) -> tuple[tuple[Grid, ...], ReadScope]:
    return grids(carrier, titles=layout.titles, excluded=layout.excluded, layout=layout)


def capacity_tables(carrier: CarrierWorkbook) -> tuple[list[tuple[Grid, list[Table]]], ReadScope]:
    """Read exact CCSC column labels and every printed continuation header in sheet order."""
    native_book = carrier.source_format in {"xls", "xlsx", "xlsm"}
    sheets, scope = carrier.select_sheets(include=(CAPACITY_TITLE,) if native_book else (), exclude=("模板",) if native_book else (), fallback_all=True)
    aliases = {compact(alias).lower(): role for role, labels in CAPACITY_COLUMNS.items() for alias in labels}
    result = []
    for sheet in sheets:
        grid = Grid(carrier, sheet)
        anchors = []
        for row, col in grid.ops.iter_filled_cell_positions(sheet, row_min=1, row_max=sheet.max_row, col_min=1, col_max=sheet.max_column):
            role = aliases.get(compact(sheet.cell(row, col).value).lower())
            if role:
                anchors.append((role, row, col, resolver.data_start_row(grid.ops, sheet, row, col)))
        headers = []
        for line in sorted({row for _, row, _, _ in anchors}):
            # A vertically merged heading also belongs to the lower tier of the same header.
            columns = {role: (row, col) for role, row, col, end in anchors if row <= line < end}
            if "工序流程编号" in columns and len(columns) >= 2:
                headers.append(Table(grid, min(r for r, _ in columns.values()), columns))
        if anchors and not headers:
            line = anchors[0][1]
            headers.append(Table(grid, line, {role: (row, col) for role, row, col, _ in anchors if row == line}))
        if headers or native_book and CAPACITY_TITLE.lower() in compact(sheet.title).lower():
            result.append((grid, headers))
    return result, scope


@dataclass
class Findings:
    carrier: CarrierWorkbook
    rule: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    target_checks: list[TargetCheckpoint] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)
    searched: list[EvidenceSource] = field(default_factory=list)

    def point(self, label: str) -> str:
        return unique_point_id(self.seen, label)

    def add_proof(self, proof: ClauseProof) -> None:
        self.outcomes.extend(proof.outcomes)
        self.target_checks.extend(proof.target_checks)

    def add_scope(self, scope: ReadScope) -> None:
        self.searched.extend(scope.searched_sources)

    def gap(self, role: str, reason: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=self.point(role), scope_label=role, reason=reason, sources=sources))

    def read(self, role: str, fact: CellFact) -> Read[Any] | None:
        if isinstance(fact, Read):
            return fact
        self.gap(role, fact.reason, *((fact.source,) if fact.source is not None else ()))
        return None

    def defect(self, role: str, requirement: str, observation: str, *sources: EvidenceSource) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier,
                point_id=self.point(role),
                requirement=requirement,
                observation=observation,
                rule_text=self.rule,
                preferred_quotes=(role,),
                sources=sources,
            )
        )

    def missing(self, role: str, observation: str, sources: Sequence[EvidenceSource], aliases: Sequence[str]) -> None:
        if self.carrier.source_format == "pdf":
            page_text = compact("".join(self.carrier.page_texts())).lower()
            if not page_text or any(compact(alias).lower() in page_text for alias in aliases if alias.strip()):
                self.gap(role, observation + "，原 PDF 中的结构需复核。", *sources)
                return
        self.defect(role, f"原件应包含“{role}”", observation, *sources)

    def nonempty(self, role: str, fact: CellFact, blanks: tuple[str, ...]) -> None:
        read = self.read(role, fact)
        if read is not None and not present(read, blanks):
            if not read.raw and read.source.excerpt:
                self.defect(role, f"“{role}”必须填写有效内容", f"“{role}”为空白", read.source)
            else:
                self.outcomes.append(
                    violated_non_empty(
                        self.carrier,
                        point_id=self.point(role),
                        field=role,
                        source=read.source,
                        blank_tokens=blanks,
                        rule_text=self.rule,
                        preferred_quotes=(role,),
                    )
                )

    def require_set(self, role: str, fact: RawFact[Any], criterion: InSetExpect) -> None:
        if isinstance(fact, Unread):
            self.gap(role, fact.reason, *((fact.source,) if fact.source else ()))
            return
        self.add_proof(check_scalar(self.carrier.translate_fact(fact), criterion, point_id=self.point(role), field=role, rule_quote=quote_clause(self.rule, role)))

    def require_table(self, grid: Grid, layout: TableLayout, required: Sequence[str]) -> Table | None:
        searched = grid.header_region(layout)
        table = grid.table(layout)
        if table is None:
            aliases = tuple(alias for role in layout.header_roles for alias in layout.aliases[role])
            self.missing("明细表头", f"未找到“{'、'.join(required)}”对应的表头", (searched,), aliases)
            return None
        missing = [role for role in required if role not in table.columns]
        for role in missing:
            self.missing(role, f"缺少“{role}”列", (searched,), layout.aliases[role])
        if missing:
            return None
        self.searched.append(grid.region(table.header))
        return table

    def finish(self, *witnesses: EvidenceSource, notes: Sequence[str] = ()) -> ClauseProof | PreparedProof:
        if not self.outcomes:
            self.outcomes.append(met_outcome(self.carrier, *witnesses, *self.searched))
        return finish_carrier(self.carrier, self.outcomes, notes=notes, target_checks=self.target_checks)


def required_label(
    findings: Findings,
    candidates: Iterable[Grid],
    role: str,
    aliases: tuple[str, ...],
    *,
    rows: int | None = None,
    cols: int | None = None,
) -> tuple[Grid, tuple[int, int]] | None:
    searched = []
    names = {compact(alias).lower().rstrip(":：") for alias in aliases}
    for grid in candidates:
        last_row = min(rows or grid.sheet.max_row, grid.sheet.max_row)
        last_col = min(cols or grid.sheet.max_column, grid.sheet.max_column)
        region = grid.region(end=last_row, last_col=last_col)
        searched.append(region)
        error = False
        for row, col in grid.ops.iter_filled_cell_positions(grid.sheet, row_min=1, row_max=last_row, col_min=1, col_max=last_col):
            cell = grid.sheet.cell(row, col)
            if compact(cell.value).lower().rstrip(":：") in names:
                findings.searched.append(grid.source(row, col, text(cell.value)))
                return grid, (row, col)
            error |= cell.data_type == "e"
        if error:
            findings.gap(role, f"“{role}”的搜索区域含不可读单元格。", region)
            return None
    findings.missing(role, f"缺少“{role}”字段", searched, aliases)
    return None


def footer_value(grid: Grid, label: tuple[int, int]) -> RawFact[object]:
    row, col = label
    heading = grid.carrier.translate_fact(grid.cell(row, col))
    if not isinstance(heading, Read):
        return heading
    artifact = grid.carrier.conversion_artifact
    if grid.carrier.source_format == "pdf" and artifact is not None:
        sheet = grid.sheet.parent.index(grid.sheet)
        where = artifact.cell_regions.get(sheet, {}).get(grid.sheet.cell(*label).coordinate)
        if where:
            with fitz.open(grid.carrier.doc.path) as pdf:
                page = pdf[where[0] - 1]
                page.set_rotation(0)
                row_cells = _original_footer_row(page, fitz.Rect(where[1]), str(heading.raw))
                if row_cells is not None:
                    return _first_footer_value(heading, (_pdf_footer_cell(page, box, grid) for box in row_cells))
    merged = grid.ops.get_detailed_merge_info(grid.sheet, row, col)
    first = merged.max_col + 1 if merged else col + 1
    return _first_footer_value(heading, (grid.carrier.translate_fact(grid.cell(row, c)) for c in range(first, grid.sheet.max_column + 1)))


def _first_footer_value(heading: Read, values: Iterable[RawFact]) -> RawFact[object]:
    blank = None
    bounds = [heading.source]
    for fact in values:
        if not isinstance(fact, Read):
            return fact
        if compact(fact.raw).rstrip(":：") in DIMENSION_FOOTER:
            bounds.append(fact.source)
            break
        value = Read(fact.raw, fact.source, heading.source)
        if text(fact.raw):
            return value
        blank = blank or value
    return blank or MissingSlot(ReadScope(total=1, checked=1, searched_sources=tuple(bounds)))


def _original_footer_row(page: fitz.Page, label_box: fitz.Rect, label: str) -> list[tuple[float, float, float, float]] | None:
    """Recover a row split by an original rule that the converted workbook lost."""
    center = (label_box.tl + label_box.br) / 2
    matches = []
    for table in page.find_tables().tables:
        for row in table.rows:
            for index, box in enumerate(row.cells):
                if box and center in fitz.Rect(box) and compact(page.get_textbox(box)) == compact(label):
                    cells = [cell for cell in row.cells[index + 1 :] if cell]
                    # The right-hand row must be continuous. A merged field from the row above is not this label's value.
                    if cells and cells[-1][2] == table.bbox[2] and all(left[2] == right[0] and right[1] == box[1] and right[3] == box[3] for left, right in zip([box, *cells], cells)):
                        matches.append(cells)
    return matches[0] if len(matches) == 1 else None


def _pdf_footer_cell(page: fitz.Page, box: tuple[float, float, float, float], grid: Grid) -> Read[str] | Unread:
    value = page.get_textbox(fitz.Rect(box)).strip()
    source = EvidenceSource(file_version_id=grid.carrier.file_version_id, kind="structure", locator=PdfPage(page=page.number + 1, region=box), excerpt=value[:500])
    # Use the tolerance of the native grid that supplied this cell's four boundaries.
    if not value and graphic_inside(str(grid.carrier.doc.path), page.number + 1, list(box), DEFAULT_SNAP_TOLERANCE):
        return Unread("原件值格中有尚未辨认的图形。", source)
    return Read(value, source)


def short_term_cpk(findings: Findings, candidates: Sequence[Grid], chart: str) -> RawFact[Any] | None:
    """Read the first Cpk field inside a short-term block on a matching chart."""
    searched = []
    for grid in candidates:
        region = grid.region()
        searched.append(region)
        in_short_term = False
        uncertain = False
        for row in grid.sheet.iter_rows():
            for cell in row:
                value = compact(cell.value).casefold().rstrip(":：")
                if value == "短期过程能力":
                    in_short_term = True
                elif value == "长期过程能力":
                    in_short_term = False
                elif value == "cpk" and in_short_term:
                    label = (cell.row, cell.column)
                    fact = grid.right_value(label, width=6, stop_labels=("短期过程能力", "长期过程能力", "Cpk"), blanks=("",))
                    if isinstance(fact, Read) and fact.raw == "":
                        if grid.carrier.source_format == "pdf":
                            return Unread("PDF 转换表中未找到 Cpk 数值，需核对原页。", grid.source(*label, str(cell.value)))
                        return MissingSlot(ReadScope(total=1, checked=1, searched_sources=(grid.region(cell.row, cell.row),)))
                    return fact
                elif cell.data_type == "e" or UNREADABLE in value:
                    uncertain = True
        if uncertain:
            findings.gap(chart, "控制图含未读清的单元格，无法确认短期过程能力区内的第一个 Cpk。", region)
            return None
    findings.missing(f"{chart}的短期过程能力 Cpk", "在匹配的控制图短期过程能力区内未找到 Cpk 字段", searched, ("短期过程能力", "Cpk"))
    return None


@dataclass(frozen=True)
class NativeMeasurements:
    values: tuple[str, ...]
    source: EvidenceSource
    result: str


def _dimension_key(serial: object, standard: object) -> tuple[str, str]:
    return text(serial), compact(normalize_quality_standard_text(standard))


def native_measurements(doc: Original) -> dict[tuple[str, str], list[NativeMeasurements]]:
    if doc.path.suffix.lower() != ".pdf":
        return {}
    records: dict[tuple[str, str], list[NativeMeasurements]] = {}
    try:
        with fitz.open(doc.path) as document:
            for page in document:
                page.set_rotation(0)
                for table in page.find_tables().tables:
                    for index, cells in enumerate(table.extract()):
                        if len(cells) not in (10, 11) or not text(cells[0]).isdigit() or not cells[2] or not cells[-1]:
                            continue
                        locator = PdfPage(page=page.number + 1, region=table.rows[index].bbox)
                        excerpt = page.get_text(clip=fitz.Rect(table.rows[index].bbox))[:500]
                        source = EvidenceSource(file_version_id=doc.file_version_id, kind="structure", locator=locator, excerpt=excerpt)
                        record = NativeMeasurements(tuple(compact(value) for value in cells[-6:-1]), source, text(cells[-1]))
                        records.setdefault(_dimension_key(cells[0], cells[2]), []).append(record)
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnreadableOriginal("原 PDF 表格读取失败，无法核对尺寸数据。", None) from exc
    return records


def match_native(records: Mapping[tuple[str, str], list[NativeMeasurements]], serial: object, standard: object, result: object) -> NativeMeasurements | None:
    matches = records.get(_dimension_key(serial, standard), ())
    return matches[0] if len(matches) == 1 and matches[0].result.lower() == text(result).lower() else None


def native_measurement_defect(findings: Findings, source: EvidenceSource, observation: str) -> None:
    scope = ReadScope(total=1, checked=1, searched_sources=(source,))
    findings.outcomes.append(
        Violated(
            defect=ScopeDefect(
                point_id=findings.point("检查数据"),
                requirement="尺寸检查数据及判定结果应符合判定标准",
                observation=observation,
                rule_quote=quote_clause(findings.rule, "判定标准"),
                scope=scope,
                sources=(source,),
            )
        )
    )


def importance_visual(doc: Original) -> VisualReading:
    fields = {
        "importance_single_option_checked": (
            "原件“重要度区分”字段对应的选项中，是否恰好勾选了一个选项（√、✓、✔、X、×、☒、■、●等勾选符号合计恰好一个）。"
            "只读原件；目录、规则说明或空白图例不能代替实际勾选。字段完整可读且恰好一个勾选为true；"
            "完整可读但没有勾选、勾选多个或找不到该字段为false；不可读、模糊或含义不明为null。"
        )
    }
    try:
        return observe(AuditInput(audit_id=doc.file_version_id, file_url=str(doc.path)), fields, operation="dimension_importance_facts")
    except VisualReadError as exc:
        raise UnreadableOriginal("原件图形读取发生技术错误，未作业务判断。", None) from exc


def dimension_groups(table: Table) -> tuple[tuple[int, str], ...]:
    grid = table.grid
    return resolver.find_section_group_markers(grid.ops, grid.sheet, scan_columns=(1, table.columns["检查项目"][1]), marker_map={"尺寸": ("尺寸",), "非尺寸": ("非尺寸",)})


def measurement_cells(table: Table, row: int) -> tuple[CellFact, ...]:
    first, last = (table.columns[name][1] for name in ("检查数据", "判定结果"))
    facts: list[CellFact] = []
    seen: set[tuple[int, int]] = set()
    for col in range(first, last):
        merged = table.grid.ops.get_detailed_merge_info(table.grid.sheet, row, col)
        anchor = (merged.min_row, merged.min_col) if merged else (row, col)
        if anchor in seen or anchor[0] == row and anchor[1] < first:
            continue
        seen.add(anchor)
        fact = table.grid.cell(*anchor)
        if isinstance(fact, Unread) or text(fact.raw):
            facts.append(fact)
    return tuple(facts)
