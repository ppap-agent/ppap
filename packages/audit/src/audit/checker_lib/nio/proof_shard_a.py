"""Original reads and proof helpers shared by N01, N08, N09, N10 and N13."""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from zipfile import BadZipFile

from documents.original import Original
from documents.table.address import ref
from fitz import FileDataError
from openpyxl.utils.cell import coordinate_to_tuple
from openpyxl.worksheet.worksheet import Worksheet

from audit.clauses import PreparedProof, UnreadableOriginal, clause_rule_text
from audit.contracts import GroupContextInput
from audit.customer_leaves import leaf_rules
from audit.evidence import resolve
from audit.kinds import PpapDocumentType
from audit.models import EvidenceSource, ExcelCell, ExcelRange, FileSpan
from audit.proofs import ClauseProof, PointOutcome, ReadScope, TargetCheckpoint, bound_value, is_blank_token
from audit.tools.audit_ir import RawFact, Read, Unread, check_in_bounds
from audit.tools.carrier_proofs import (
    CarrierWorkbook,
    DocxTableContract,
    finish_carrier,
    issue_proof,
    met_outcome,
    open_carrier_workbook,
    undetermined_unread,
    unique_point_id,
    violated_in_bounds,
    violated_in_set,
    violated_non_empty,
    violated_scope,
)
from audit.tools.compare import compact
from audit.tools.layout_extractors import ColumnBindSpec, DetailRow, scan_detail_rows
from audit.tools.scan_transcription import UNREADABLE

WORKBOOK_BLANKS = ("none", "nan")
MEASUREMENT_BLANKS = ("none", "null")
SUPPLIER_PART_BLANKS = ("/", "-", "—", "－", "none", "nan", "na")
SUPPLIER_MATERIAL_BLANKS = ("-", "—", "－", "none", "null")
EQUIPMENT_BLANKS = (*WORKBOOK_BLANKS, "na")

MEASUREMENT_SHEETS = ("主表", "主数据页", "尺寸检验报告", "pointlist", "datum", "gap&flush", "hole&slot", "surface", "trim", "subdatum", "mothersheet", "测量报告")
MEASUREMENT_EXCLUDE = ("说明", "dashboard", "cover", "cmm", "history", "macro", "更新记录", "封面页")
MEASUREMENT_TARGETS = ("hole&slot", "surface", "trim", "subdatum", "gap&flush")
COVER_SHEETS = ("coversheet", "cover sheet", "封面")
COVER_FIELDS = {
    "零件号": ("零件号", "part no", "part number", "partno", "partnumber"),
    "零件名": ("零件名", "零件名称", "part name", "partname"),
    "项目": ("项目", "project"),
    "项目阶段": ("项目阶段", "timing", "phase"),
    "日期": ("日期", "date"),
}

SUPPLIER_SHEETS = ("主表", "清单", "总成", "电机")
SUPPLIER_EXCLUDE = ("更新履历", "修订历史", "版本", "说明", "template", "模板", "备注")
SUPPLIER_STOP = (
    "注：",
    "note:",
    "供应商负责工程师签字",
    "理想汽车材料工程师签字",
    "supplier authorized signature",
    "material engineer signature",
    "design engineer signature",
    "ptc engineer signature",
)
SUPPLIER_MATERIAL_FIELDS = ("材料执行标准", "材料类型", "材料牌号", "材料规格/尺寸", "材料供应商名称", "通过何种质量管理体系认证")
SUPPLIER_STATUS_FIELDS = ("自制", "外协-国产", "外协-进口", "领用件")

MSA_PLAN_SHEETS = ("测量系统分析计划", "msa")
MSA_SUMMARY_SHEETS = ("汇总页", "summary", "任务状态汇总")
MSA_RR_SHEETS = ("量具重复性和再现性R&R分析报告", "量具重复性和再现性数据", "测量系统分析报告（r&r）", "测量系统分析报告(r&r)")
MSA_TASK_FIELDS = {
    "任务项一": ("任务项一测量系统分析计划", "任务项一测量系统分析计划&监控"),
    "任务项二": ("任务项二测量系统分析报告",),
}
MSA_RR_LABELS = ("%R&R<10%:该量具可接受。", "R&R<10%:该量具可接受。", "%R&R<10%:该量具可接受", "R&R<10%:该量具可接受")
CAPACITY_SHEET = ("产品过程CCSC特性管理清单",)
CAPACITY_CHARTS = ("I-MR单值移动控制图", "Xbar-R控制图", "Xbar-S控制图")
EQUIPMENT_SHEETS = ("验收清单", "开发计划")
EQUIPMENT_EXCLUDE = ("变更", "更新", "指南")
EQUIPMENT_DEVELOPMENT = ("设备", "供应商", "设备型号", "利旧设备数量", "新采购设备数量", "设备通用情况", "计划到位时间")
EQUIPMENT_ACCEPTANCE = ("验收结果", "整改措施", "整改计划")

MEASUREMENT_ALIASES = {
    "测点号": ("测点号", "pointno", "point no", "mp name", "mpname"),
    "类型": ("类型", "type"),
    "坐标X": ("坐标x", "x坐标", "coordx", "coordinatex", "x"),
    "坐标Y": ("坐标y", "y坐标", "coordy", "coordinatey", "y"),
    "坐标Z": ("坐标z", "z坐标", "coordz", "coordinatez", "z"),
    "名义值": ("名义值", "nominal", "nom"),
    "上公差": ("上公差", "uppertol", "upper tol", "sup"),
    "下公差": ("下公差", "lowertol", "lower tol", "inf"),
    "主要控制方向": ("主要控制方向", "direct", "direction", "control direction"),
    "测量偏差值": ("测量偏差值", "measuredata", "measure data", "deviation"),
    "IQG": ("iqg",),
    "Centering": ("centering", "中性值"),
    "Range": ("range", "极差值"),
    "测点图/截面": ("测点图/截面", "measurementpoint", "drawing/section", "section"),
}

SUPPLIER_ALIASES = {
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

MSA_PLAN_ALIASES = {
    "序号": ("序号", "NO", "No", "no", "No."),
    "零件名称": ("零件名称",),
    "零件号": ("零件号",),
    "被测参数": ("被测参数",),
    "基准值": ("基准值",),
    "公差": ("公差",),
    "量具名称": ("量具名称",),
    "量具编号": ("量具编号",),
    "测量周期": ("测量周期",),
    "测量人数": ("测量人数",),
    "产品数量": ("产品数量",),
    "测量次数/人": ("测量次数/人", "测量次数每人"),
    "计划日期": ("计划日期",),
    "实际测量日期": ("实际测量日期",),
    "备注": ("备注", "Remark", "remark"),
}

CAPACITY_ALIASES = {
    "工序流程编号": ("工序/流程编号", "工序流程编号"),
    "P阶段Cpk结果": ("P阶段Cpk结果", "P阶段CPK结果", "P阶段\nCpk结果", "P阶段\nCPK结果"),
    "P阶段结果判定": ("P阶段结果判定", "P阶段\n结果判定"),
}

EQUIPMENT_ALIASES = {
    "产线/工序": ("产线/工序",),
    "设备开发": ("设备开发",),
    "设备": ("设备",),
    "供应商": ("供应商",),
    "设备型号": ("设备型号",),
    "利旧设备数量": ("利旧设备数量",),
    "新采购设备数量": ("新采购设备数量",),
    "设备通用情况": ("设备通用情况",),
    "计划到位时间": ("计划到位时间",),
    "设备验收": ("设备验收",),
    "验收结果": ("验收结果",),
    "整改措施": ("整改措施",),
    "整改计划": ("整改计划",),
}

Fact = RawFact[object]


def cell_source(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int, raw: object = "") -> EvidenceSource:
    return EvidenceSource(
        file_version_id=carrier.file_version_id,
        kind="structure",
        locator=ExcelCell(sheet=sheet.title, cell=ref(row, col)),
        excerpt=("" if raw is None else str(raw))[:500],
    )


def region(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int, end_row: int, end_col: int) -> EvidenceSource:
    return EvidenceSource(
        file_version_id=carrier.file_version_id,
        kind="structure",
        locator=ExcelRange(sheet=sheet.title, start=ref(row, col), end=ref(end_row, end_col)),
    )


def read_cell(carrier: CarrierWorkbook, sheet: Worksheet, row: int, col: int, *, inherit_merge: bool = False) -> Read[object] | Unread:
    if inherit_merge:
        bounds = merge_bounds(sheet, row, col)
        row, col = bounds[:2]
    cell = sheet.cell(row, col)
    value = cell.value
    source = cell_source(carrier, sheet, row, col, value)
    if cell.data_type == "e" or value is None and carrier.uncomputed(sheet, row, col):
        return Unread("单元格没有可核对的计算结果", source)
    if isinstance(value, str) and UNREADABLE in value:
        return Unread("单元格文字看不清", source)
    translated = carrier.translate_fact(Read("" if value is None else value, source))
    assert isinstance(translated, (Read, Unread))
    return translated


def merge_bounds(sheet: Worksheet, row: int, col: int) -> tuple[int, int, int, int]:
    for merged in sheet.merged_cells.ranges:
        if merged.min_row <= row <= merged.max_row and merged.min_col <= col <= merged.max_col:
            return merged.min_row, merged.min_col, merged.max_row, merged.max_col
    return row, col, row, col


def label_cells(sheet: Worksheet, predicate: Callable[[object], bool], *, max_rows: int, max_cols: int) -> Iterator[tuple[int, int]]:
    for row in sheet.iter_rows(max_row=min(sheet.max_row, max_rows), max_col=min(sheet.max_column, max_cols)):
        for cell in row:
            if predicate(cell.value):
                yield cell.row, cell.column


def text(raw: object) -> str:
    """Match written values without folding punctuation or letter case."""
    return "".join(str(raw if raw is not None else "").split())


def decimal_number(raw: object) -> Decimal | None:
    if isinstance(raw, bool):
        return None
    try:
        number = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def measurement_number(raw: object) -> Decimal | None:
    cleaned = str(raw).strip().replace(",", "")
    if cleaned.startswith("#") or cleaned.casefold() in {"none", "nan", "na", "n/a"}:
        return None
    value = decimal_number(cleaned)
    if value is not None:
        return value
    partial = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    return decimal_number(partial[0]) if partial else None


def weight_decimal_places(raw: object, number_format: str) -> int | None:
    if (number := decimal_number(raw)) is None:
        return None
    # A four-place number format is sufficient. Otherwise check the
    # stored numeric representation, including trailing zeros in text cells.
    if ".0000" in number_format and ".00000" not in number_format and "%" not in number_format:
        return 4
    exponent = number.as_tuple().exponent
    return max(0, -exponent) if isinstance(exponent, int) else None


def aliases_match(raw: object, aliases: Sequence[str]) -> bool:
    return compact(raw) in {compact(alias) for alias in aliases}


@dataclass(frozen=True, slots=True)
class ScannedTable:
    sheet: Worksheet
    rows: tuple[DetailRow, ...]
    headers: Mapping[str, EvidenceSource]
    scope: ReadScope
    header_band: int

    @property
    def data_start(self) -> int:
        locator = self.scope.searched_sources[0].locator
        assert isinstance(locator, ExcelRange)
        return coordinate_to_tuple(locator.start)[0] + self.header_band

    def column(self, role: str) -> int:
        locator = self.headers[role].locator
        assert isinstance(locator, ExcelCell)
        return coordinate_to_tuple(locator.cell)[1]

    def present(self, required: Sequence[str]) -> bool:
        return all(role in self.headers for role in required)


def read_table(
    carrier: CarrierWorkbook,
    sheet: Worksheet,
    aliases: Mapping[str, tuple[str, ...]],
    required: Sequence[str],
    *,
    max_header_row: int,
    max_col: int = 80,
    exact: Collection[str] = (),
    inherit: Sequence[str] = (),
    stop: Sequence[str] = (),
) -> ScannedTable:
    columns = {role: ColumnBindSpec(names, exact=role in exact) for role, names in aliases.items()}
    # Try a two-line heading as well as an ordinary header. Prefer the
    # one-line heading on a tie so the first data row remains in scope.
    candidates = []
    for band in (1, 2):
        rows, headers, scope = scan_detail_rows(
            sheet,
            file_version_id=carrier.file_version_id,
            columns=columns,
            required_columns=required,
            header_max_row=max_header_row,
            header_band=band,
            max_cols=max_col,
            inherit_merged=inherit,
            stop_tokens=stop,
            uncomputed=carrier.uncomputed,
        )
        candidates.append(ScannedTable(sheet, rows, headers, scope, band))
    return max(candidates, key=lambda table: (table.present(required), len(table.headers)))


def same_row_header(sheets: Sequence[Worksheet], aliases: Mapping[str, tuple[str, ...]], *, min_hits: int, max_rows: int, max_cols: int) -> tuple[Worksheet, ...]:
    alias_sets = {role: {compact(term) for term in terms} for role, terms in aliases.items()}
    matched = []
    for sheet in sheets:
        for row in sheet.iter_rows(max_row=min(max_rows, sheet.max_row), max_col=min(max_cols, sheet.max_column), values_only=True):
            keys = {compact(value) for value in row if value is not None}
            if sum(not keys.isdisjoint(terms) for terms in alias_sets.values()) >= min_hits:
                matched.append(sheet)
                break
    return tuple(matched)


def fact_sources(*facts: Fact) -> tuple[EvidenceSource, ...]:
    return tuple(dict.fromkeys(fact.source for fact in facts if isinstance(fact, (Read, Unread)) and fact.source is not None))


@lru_cache(maxsize=5)
def _frozen_texts(entry: str) -> dict[str, str]:
    return {str(row["id"]): str(row["rule_to_check"]) for row in leaf_rules("蔚来", entry)["rules"]}


@dataclass
class ClauseEvidence:
    carrier: CarrierWorkbook
    rule_text: str
    outcomes: list[PointOutcome] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    _ids: set[str] = field(default_factory=set)
    target_checks: list[TargetCheckpoint] = field(default_factory=list)

    def _scope_sources(self, sources: Sequence[EvidenceSource]) -> tuple[EvidenceSource, ...]:
        translated = []
        for source in sources:
            original = self.carrier.translate_source(source)
            locator = original.locator
            if isinstance(locator, ExcelRange):
                first_row, first_col = coordinate_to_tuple(locator.start)
                last_row, last_col = coordinate_to_tuple(locator.end)
                # The host checks short ranges cell by cell. A range containing
                # an unrelated unread cell still identifies the file under review.
                if (last_row - first_row + 1) * (last_col - first_col + 1) <= 4096:
                    try:
                        known = resolve(self.carrier.doc.snapshot, locator).known
                    except ValueError:
                        known = False
                    if not known:
                        original = EvidenceSource(file_version_id=self.carrier.file_version_id, kind="structure", locator=FileSpan())
            translated.append(original)
        return tuple(dict.fromkeys(translated))

    def gap(self, field: str, reason: str, sources: Sequence[EvidenceSource] = ()) -> None:
        self.outcomes.append(undetermined_unread(self.carrier, point_id=unique_point_id(self._ids, field), scope_label=field, reason=reason, sources=self._scope_sources(sources)))

    def unread(self, field: str, fact: Fact) -> bool:
        if not isinstance(fact, Unread):
            return False
        self.gap(field, fact.reason, fact_sources(fact))
        return True

    def fail(self, field: str, requirement: str, observation: str, sources: Sequence[EvidenceSource], *, scope: ReadScope | None = None) -> None:
        self.outcomes.append(
            violated_scope(
                self.carrier, point_id=unique_point_id(self._ids, field), requirement=requirement, observation=observation, rule_text=self.rule_text, sources=self._scope_sources(sources), scope=scope
            )
        )

    def missing(self, field: str, observation: str, sources: Sequence[EvidenceSource], *, labels: Sequence[str] = ()) -> None:
        # Missing conversion structure is weaker than a missing original field.
        if self.carrier.source_format == "pdf":
            written = compact("".join(self.carrier.page_texts()))
            if not written or any(compact(label) in written for label in labels):
                self.gap(field, observation + "，转换结果不足以确认原件缺项", sources)
                return
        self.fail(field, f"应提供{field}", observation, sources)

    def table_ready(self, table: ScannedTable, required: Sequence[str], aliases: Mapping[str, tuple[str, ...]]) -> bool:
        if table.present(required):
            # A rule consumes individual unread cell facts only when they apply.
            for gap in table.scope.unread:
                if gap.scope_label == "明细表行数":
                    self.gap(gap.scope_label, gap.reason, gap.sources)
            return True
        missing = [role for role in required if role not in table.headers]
        finding = table.scope.unread[0].reason
        if "出现多处" in finding:
            self.gap("明细表表头", finding, table.scope.searched_sources)
        else:
            labels = tuple(alias for role in missing for alias in aliases[role])
            self.missing("“" + "、".join(missing) + "”列", finding, table.scope.searched_sources, labels=labels)
        return False

    def met(self, *sources: EvidenceSource, summary: str = "") -> None:
        self.outcomes.append(met_outcome(self.carrier, *sources, summary=summary))

    def require(self, field: str, fact: Fact, blanks: Sequence[str] = ()) -> None:
        if isinstance(fact, Read):
            if is_blank_token(fact.raw, blank_tokens=blanks):
                self.outcomes.append(violated_non_empty(self.carrier, point_id=unique_point_id(self._ids, field), field=field, source=fact.source, blank_tokens=blanks, rule_text=self.rule_text))
            else:
                self.met(fact.source)
        else:
            self.unread(field, fact)

    def allowed(self, field: str, fact: Fact, allowed: tuple[str, ...], *, case_insensitive: bool = True) -> None:
        if not isinstance(fact, Read):
            self.unread(field, fact)
            return
        value = text(fact.raw)
        options = {item.casefold() for item in allowed} if case_insensitive else set(allowed)
        if (value.casefold() if case_insensitive else value) in options:
            self.met(fact.source)
        else:
            self.outcomes.append(
                violated_in_set(self.carrier, point_id=unique_point_id(self._ids, field), field=field, source=fact.source, allowed=allowed, case_insensitive=case_insensitive, rule_text=self.rule_text)
            )

    def bounds(
        self,
        field: str,
        fact: Read[object],
        value: Decimal,
        low: Decimal | None,
        high: Decimal | None,
        *,
        lower_inclusive: bool = True,
        observation: str | None = None,
        requirement: str | None = None,
        basis: Sequence[EvidenceSource] = (),
    ) -> None:
        source = self.carrier.translate_source(fact.source)
        if not basis and isinstance(source.locator, ExcelCell) and bound_value(source.excerpt, "原值") == value:
            proof = check_in_bounds(
                Read(source.excerpt, source), point_id=unique_point_id(self._ids, field), field=field, rule_quote=self.rule_text, unit="原值", lower=low, upper=high, lower_inclusive=lower_inclusive
            )
            self.outcomes.extend(proof.outcomes)
            self.target_checks.extend(proof.target_checks)
            return
        if (low is None or value > low or lower_inclusive and value == low) and (high is None or value <= high):
            self.met(fact.source, *basis)
            return
        self.outcomes.append(
            violated_in_bounds(
                self.carrier,
                point_id=unique_point_id(self._ids, field),
                field=field,
                source=fact.source,
                value=value,
                unit="原值",
                lower=low,
                upper=high,
                lower_inclusive=lower_inclusive,
                rule_text=self.rule_text,
                unit_sources=basis,
                requirement=requirement,
                observation=observation,
            )
        )


def check_workbook(
    doc: Original,
    batch: GroupContextInput,
    identifier: str,
    doc_type: PpapDocumentType,
    check: Callable[[ClauseEvidence], None],
    *,
    docx_contract: DocxTableContract | None = None,
) -> ClauseProof | PreparedProof:
    rule_text = clause_rule_text(doc, batch, default=_frozen_texts(identifier.split(":")[0])[identifier])
    try:
        # Snapshot creation also checks source size and establishes the citation coordinate space.
        doc.snapshot
    except (OSError, ValueError, BadZipFile, FileDataError) as exc:
        raise UnreadableOriginal(str(exc), None) from exc
    with open_carrier_workbook(doc, doc_type=doc_type, docx_contract=docx_contract) as carrier:
        if carrier.issue is not None:
            proof = issue_proof(carrier, rule_text=rule_text, requirement=doc_type.get_type_name())
            return finish_carrier(carrier, proof.outcomes, scope=proof.scope)
        evidence = ClauseEvidence(carrier, rule_text)
        check(evidence)
        return finish_carrier(carrier, evidence.outcomes, notes=evidence.notes, target_checks=evidence.target_checks)
